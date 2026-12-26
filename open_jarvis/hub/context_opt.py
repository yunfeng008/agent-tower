"""控制塔上下文缓存与降本提速引擎（纯 Python 3.9+ 标准库）。

四层组合优化：
1. 项目知识卡稳定前缀缓存（contexts/context.md + README.md + AGENTS.md + 目录结构）+ 完工自动滚动沉淀；
2. 30 分钟 / 8 轮短时热会话池（复用 claude / agy / minimax 的 session_id，失效自动清理重试）；
3. 轻量只读任务低成本 API 分流（未命中深度排查词的只读问答直走主模型 API，返回 NEED_CLI: 自动回退编码 CLI）；
4. 同项目 180 秒窗口排队合单判断（避免短时间连续派单反复冷启动）。
"""

from __future__ import annotations

from datetime import datetime
import json
import os
import re
import subprocess
import threading
import time
from typing import Any

from open_jarvis.config import get_data_dir, load_config, now_local

_CARD_LOCK = threading.RLock()
_CARD_CACHE: dict[str, tuple[tuple[int, int, int], str]] = {}

_SESSION_LOCK = threading.RLock()
_RESUMABLE_AGENTS = {"claude", "agy", "minimax"}

_DEEP_READ_KEYWORDS = (
    "根因", "排查", "追踪", "堆栈", "traceback", "报错", "异常", "日志", "日志里",
    "为什么失败", "为什么挂", "内存泄漏", "性能", "重构方案", "全面审查", "安全审计",
    "对比差异", "git diff", "git log", "单测", "测试失败", "源码链路", "全链路",
)

_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache",
    "dist", "build", ".next", "target", "logs", "snapshots", "tts_audio",
}


def get_opt_config() -> dict[str, Any]:
    cfg = load_config()
    hub = cfg.get("hub") or {}
    opt = hub.get("context_opt") if isinstance(hub.get("context_opt"), dict) else {}
    return {
        "prefix_card_enabled": bool(opt.get("prefix_card_enabled", True)),
        "prefix_card_max_chars": int(opt.get("prefix_card_max_chars", 3200)),
        "auto_record_context": bool(opt.get("auto_record_context", True)),
        "warm_session_enabled": bool(opt.get("warm_session_enabled", True)),
        "warm_session_ttl_sec": int(opt.get("warm_session_ttl_sec", 1800)),
        "warm_session_max_turns": int(opt.get("warm_session_max_turns", 8)),
        "light_read_api_enabled": bool(opt.get("light_read_api_enabled", True)),
        "light_read_max_task_chars": int(opt.get("light_read_max_task_chars", 160)),
        "coalesce_queued_window_sec": int(opt.get("coalesce_queued_window_sec", 180)),
    }


def _session_pool_path() -> str:
    d = get_data_dir()
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "warm_sessions.json")


def _safe_mtime(path: str) -> int:
    try:
        return int(os.path.getmtime(path)) if os.path.isfile(path) else 0
    except Exception:
        return 0


def _read_trimmed(path: str, limit: int) -> str:
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit + 200)[:limit].strip()
    except Exception:
        return ""


def build_project_prefix_card(project_dir: str, max_chars: int = 3200) -> str:
    """构建稳定项目知识卡（置顶注入 Prompt，最大化各家 CLI Prompt Cache 命中率）。"""
    pdir = os.path.abspath(project_dir or "")
    if not pdir or not os.path.isdir(pdir):
        return ""

    ctx_p = os.path.join(pdir, "contexts", "context.md")
    readme_p = os.path.join(pdir, "README.md")
    agents_p = os.path.join(pdir, "AGENTS.md")
    sig = (_safe_mtime(ctx_p), _safe_mtime(readme_p), _safe_mtime(agents_p))

    with _CARD_LOCK:
        hit = _CARD_CACHE.get(pdir)
        if hit and hit[0] == sig:
            return hit[1]

    sections: list[str] = []
    # 顶层目录概览（保持排序稳定，避免破坏前缀缓存）
    try:
        entries = sorted(
            e for e in os.listdir(pdir)
            if not e.startswith(".") and e not in _SKIP_DIRS
        )[:28]
        if entries:
            sections.append("【目录概览】" + ", ".join(entries))
    except Exception:
        pass

    ctx_txt = _read_trimmed(ctx_p, 1500)
    if ctx_txt:
        sections.append("【contexts/context.md 摘要】\n" + ctx_txt)

    agents_txt = _read_trimmed(agents_p, 700)
    if agents_txt:
        sections.append("【AGENTS.md 约定】\n" + agents_txt)

    if not ctx_txt:
        readme_txt = _read_trimmed(readme_p, 900)
        if readme_txt:
            sections.append("【README.md 摘要】\n" + readme_txt)

    if not sections:
        return ""

    card = "【项目稳定知识卡（可直接复用，避免重复通读无关文件）】\n" + "\n\n".join(sections)
    if len(card) > max_chars:
        card = card[: max_chars - 20].rstrip() + "\n…(已截断)"

    with _CARD_LOCK:
        _CARD_CACHE[pdir] = (sig, card)
    return card


def record_completion_to_context(
    project_dir: str,
    *,
    ticket_id: str,
    agent: str,
    summary: str,
    changed_files: list[str] | None = None,
) -> bool:
    """工单顺利完工后，自动滚动沉淀到 <project>/contexts/context.md（最多保留 12 条）。"""
    opt = get_opt_config()
    if not opt.get("auto_record_context", True):
        return False
    pdir = os.path.abspath(project_dir or "")
    if not pdir or not os.path.isdir(pdir):
        return False
    ctx_dir = os.path.join(pdir, "contexts")
    ctx_p = os.path.join(ctx_dir, "context.md")
    # 仅在已有 contexts/context.md 或代码项目内沉淀，不污染任意空目录
    if not os.path.isfile(ctx_p) and not os.path.isdir(os.path.join(pdir, ".git")):
        return False
    try:
        os.makedirs(ctx_dir, exist_ok=True)
        existing = ""
        if os.path.isfile(ctx_p):
            with open(ctx_p, encoding="utf-8", errors="replace") as f:
                existing = f.read()

        marker = "## 近期施工记录（自动沉淀）"
        files_part = (" · 改动：" + "、".join((changed_files or [])[:5])) if changed_files else ""
        clean_sum = re.sub(r"\s+", " ", (summary or "").strip())[:180]
        entry = f"- [{now_local().strftime('%Y-%m-%d %H:%M')}] `{ticket_id}` ({agent}): {clean_sum}{files_part}"

        if marker in existing:
            head, tail = existing.split(marker, 1)
            old_lines = [ln for ln in tail.splitlines() if ln.strip().startswith("- ")]
            old_lines = [ln for ln in old_lines if f"`{ticket_id}`" not in ln]
            new_lines = [entry] + old_lines[:11]
            content = head.rstrip() + "\n\n" + marker + "\n" + "\n".join(new_lines) + "\n"
        else:
            base = existing.rstrip() if existing.strip() else f"# {os.path.basename(pdir)} 项目上下文"
            content = base + "\n\n" + marker + "\n" + entry + "\n"

        with open(ctx_p, "w", encoding="utf-8") as f:
            f.write(content)
        with _CARD_LOCK:
            _CARD_CACHE.pop(pdir, None)
        return True
    except Exception:
        return False


# ----------------------------------------------------------------------
# ② 30 分钟 / 8 轮短时热会话池
# ----------------------------------------------------------------------

def _session_key(project_dir: str, agent_id: str, readonly: bool) -> str:
    return f"{os.path.abspath(project_dir)}::{agent_id}::{'ro' if readonly else 'rw'}"


def _load_pool() -> dict[str, dict[str, Any]]:
    p = _session_pool_path()
    if not os.path.isfile(p):
        return {}
    try:
        d = json.load(open(p, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_pool(pool: dict[str, dict[str, Any]]) -> None:
    p = _session_pool_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pool, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def get_warm_session(project_dir: str, agent_id: str, readonly: bool) -> str:
    opt = get_opt_config()
    if not opt.get("warm_session_enabled") or agent_id not in _RESUMABLE_AGENTS:
        return ""
    key = _session_key(project_dir, agent_id, readonly)
    now = time.time()
    ttl = max(60, int(opt.get("warm_session_ttl_sec", 1800)))
    max_turns = max(1, int(opt.get("warm_session_max_turns", 8)))
    with _SESSION_LOCK:
        pool = _load_pool()
        rec = pool.get(key)
        if not isinstance(rec, dict):
            return ""
        sid = str(rec.get("session_id") or "").strip()
        ts = float(rec.get("updated_ts") or 0)
        turns = int(rec.get("turns") or 0)
        if not sid or (now - ts) > ttl or turns >= max_turns:
            pool.pop(key, None)
            _save_pool(pool)
            return ""
        return sid


def save_warm_session(project_dir: str, agent_id: str, readonly: bool, session_id: str) -> None:
    sid = (session_id or "").strip()
    if not sid or agent_id not in _RESUMABLE_AGENTS:
        return
    opt = get_opt_config()
    if not opt.get("warm_session_enabled"):
        return
    key = _session_key(project_dir, agent_id, readonly)
    with _SESSION_LOCK:
        pool = _load_pool()
        prev = pool.get(key) if isinstance(pool.get(key), dict) else {}
        turns = int(prev.get("turns") or 0) + 1 if prev.get("session_id") == sid else 1
        pool[key] = {"session_id": sid, "updated_ts": time.time(), "turns": turns}
        _save_pool(pool)


def clear_warm_session(project_dir: str, agent_id: str, readonly: bool) -> None:
    key = _session_key(project_dir, agent_id, readonly)
    with _SESSION_LOCK:
        pool = _load_pool()
        if key in pool:
            pool.pop(key, None)
            _save_pool(pool)


def parse_cli_json_output(agent_id: str, raw_output: str) -> tuple[str, str]:
    """解析支持 JSON 输出的 CLI（如 claude --output-format json），返回 (干净文本, session_id)。"""
    text = (raw_output or "").strip()
    if not text:
        return "", ""
    if agent_id not in ("claude", "minimax"):
        return text, ""

    # 从最后一行 JSON 对象提取，兼容前面可能混入的 stderr 警告行
    candidates = [text] + [ln.strip() for ln in reversed(text.splitlines()) if ln.strip().startswith("{")]
    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict) and ("result" in obj or "session_id" in obj):
            sid = str(obj.get("session_id") or "").strip()
            res = obj.get("result")
            if isinstance(res, str) and res.strip():
                return res.strip(), sid
            if isinstance(obj.get("message"), str) and obj["message"].strip():
                return obj["message"].strip(), sid
            return text, sid
    return text, ""


# ----------------------------------------------------------------------
# ③ 轻量只读任务直走低成本 API 分流
# ----------------------------------------------------------------------

def is_light_readonly_candidate(task: str, *, phase: str, mode: str, has_images: bool = False) -> bool:
    opt = get_opt_config()
    if not opt.get("light_read_api_enabled"):
        return False
    if phase != "read" or mode != "read" or has_images:
        return False
    t = (task or "").strip()
    if not t or len(t) > int(opt.get("light_read_max_task_chars", 160)):
        return False
    low = t.lower()
    if any(k in low for k in _DEEP_READ_KEYWORDS):
        return False
    return True


def _pick_relevant_files(project_dir: str, task: str, *, max_files: int = 4, max_total_chars: int = 12000) -> list[tuple[str, str]]:
    """根据任务关键词挑选项目里最相关的少量小文本文件。"""
    pdir = os.path.abspath(project_dir or "")
    if not pdir or not os.path.isdir(pdir):
        return []
    tokens = set(re.findall(r"[a-zA-Z0-9_.\-]{2,}|[\u4e00-\u9fff]{2,}", (task or "").lower()))
    scored: list[tuple[int, str]] = []
    for dp, dirnames, fnames in os.walk(pdir):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS]
        depth = dp[len(pdir):].count(os.sep)
        if depth > 3:
            continue
        for fn in fnames:
            if not fn.endswith((".md", ".py", ".ts", ".js", ".json", ".toml", ".yaml", ".yml", ".sh", ".txt")):
                continue
            fp = os.path.join(dp, fn)
            rel = os.path.relpath(fp, pdir)
            low_rel = rel.lower()
            score = 0
            for tk in tokens:
                if tk in low_rel:
                    score += 3
            if fn in ("README.md", "context.md", "config.json", "package.json"):
                score += 1
            if score > 0:
                scored.append((score, fp))
    scored.sort(key=lambda x: (-x[0], len(x[1])))
    out: list[tuple[str, str]] = []
    total = 0
    for _sc, fp in scored[: max_files * 2]:
        if len(out) >= max_files or total >= max_total_chars:
            break
        try:
            if os.path.getsize(fp) > 40000:
                continue
            txt = open(fp, encoding="utf-8", errors="replace").read(3500)
        except Exception:
            continue
        rel = os.path.relpath(fp, pdir)
        out.append((rel, txt))
        total += len(txt)
    return out


def try_light_readonly_via_api(project_dir: str, project_name: str, task: str) -> tuple[bool, str]:
    """尝试用主模型单次 API 回答轻量只读问题；无法确认时返回 (False, reason) 自动降级给编码 CLI。"""
    from open_jarvis.brain import tools

    card = build_project_prefix_card(project_dir, max_chars=2600)
    files = _pick_relevant_files(project_dir, task)
    if not card and not files:
        return False, "缺少足够上下文，转交编码 CLI"

    blocks = []
    if card:
        blocks.append(card)
    for rel, txt in files:
        blocks.append(f"【文件：{rel}】\n{txt}")

    sys_prompt = (
        "你是项目只读速答助手。请仅根据提供的项目知识卡与文件片段准确回答问题。"
        "如果提供的材料不足以给出 100% 确切答案（例如需要查看未提供的代码、运行命令或查 git 历史），"
        "请只输出一行 `NEED_CLI: <缺少什么信息>`，绝不要编造。"
        "如果材料足够，请在最后一行输出 `结论：<简洁准确的回答>`。"
    )
    user_prompt = f"项目：{project_name}\n问题：{task}\n\n" + "\n\n".join(blocks)
    ok, reply = tools.run_chat_with_tools([
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ], max_rounds=0)
    if not ok or not (reply or "").strip():
        return False, "API 调用失败，降级给编码 CLI"
    txt = reply.strip()
    if txt.startswith("NEED_CLI:") or "\nNEED_CLI:" in txt:
        return False, txt
    return True, txt
