"""三层文件记忆引擎（精简 MEMORY.md + 主题文件 + 按日轨迹 + BM25 检索 + 后台整理 + 安全护栏）。

核心能力：
1. 第一层（Markdown 文件存储，位于 local/data/memory/）：
   - MEMORY.md：精简核心记忆（一条一事、带日期与来源，每次必注入，上限 ~1800 字）；
   - 主题文件：people.md / preferences.md / goals.md；
   - memory-archive.md：超限或过期条目的瘦身归档（不常驻注入，可被 BM25 检索）；
   - memory-conflicts.md：后台复盘发现语义冲突但拿不准时暂存待主人拍板，绝不擅自误删；
   - memory-backup/YYYY-MM-DD.md：每日自动备份（保留 30 天，改坏一键找回）；
   - daily/YYYY-MM-DD.md：按本地日期只追加的完整对话轨迹（自动脱敏秘密，纠正旧事也不丢历史）。
2. 第二层（按需 BM25 + 中文 2-gram 检索）：
   - search_memory_archive(query) 在 daily/*.md、主题文件、归档与 MEMORY.md 中按需检出片段。
3. 第三层（后台整理 + 即时覆盖纠正 + 秘密硬过滤）：
   - 秘密硬过滤：API Key / Token / 密码 / 验证码 / 私钥一律拦截，绝不写入长期记忆，日记自动脱敏；
   - 即时：remember / update（纠正即覆盖旧记忆，旧记录留在 daily/）/ forget；
   - 后台：每小时增量提炼（无新对话 0 Token）+ 每晚复盘（先备份、再冲突检测、去重与瘦身归档）。
"""

from __future__ import annotations

from collections import Counter
import json
import math
import os
import re
import threading
import time
import urllib.request
import uuid
from typing import Any

from open_jarvis.config import get_api_key, get_data_dir, load_config, now_local, resolve_path
from open_jarvis.kb import engine as kb_engine

_LOCK = threading.RLock()

CATEGORY_LABELS: dict[str, str] = {
    "profile": "个人画像与偏好",
    "project": "项目备忘与决策",
    "todo": "待办事项",
    "lesson": "经验原则与避坑",
    "people": "人物与关系",
    "preferences": "偏好与习惯",
    "goals": "目标与计划",
}

TOPIC_FILES: dict[str, tuple[str, str]] = {
    "MEMORY.md": ("核心精简记忆", "长期影响回答的关键事实、偏好、决定与关系要点"),
    "people.md": ("人物与关系", "家人、同事、伙伴及常用称呼与背景"),
    "preferences.md": ("偏好与习惯", "作息、城市、表达风格、工具与生活偏好"),
    "goals.md": ("目标与待办", "中长期目标、重点项目方向与待办脉络"),
    "memory-conflicts.md": ("待确认冲突", "后台整理发现的新旧矛盾项，等你确认后覆盖"),
    "memory-archive.md": ("瘦身归档", "从核心记忆迁出的历史条目，仍可按需检索"),
}

_CATEGORY_TO_TOPIC: dict[str, str] = {
    "people": "people.md",
    "profile": "preferences.md",
    "preferences": "preferences.md",
    "lesson": "preferences.md",
    "todo": "goals.md",
    "goals": "goals.md",
    "project": "goals.md",
}

# 秘密硬过滤正则（拦截 API Key、私钥、Bearer Token、明文密码/口令/验证码）
_SECRET_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE)),
    ("openai_or_api_key", re.compile(r"\b(?:sk-[a-zA-Z0-9_-]{16,}|ghp_[a-zA-Z0-9]{20,}|gho_[a-zA-Z0-9]{20,}|AKIA[0-9A-Z]{16})\b")),
    ("zhipu_key", re.compile(r"\b[0-9a-f]{32}\.[A-Za-z0-9]{10,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("kv_secret", re.compile(r"(?i)(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|password|passwd|pwd)\s*[:=：]\s*['\"]?[^\s'\"，。；,;]{6,}")),
    ("cn_secret", re.compile(r"(?:访问口令|登录密码|服务器密码|开机密码|银行卡密码|支付密码|密钥|验证码)\s*(?:[是为]\s*[:：=]?|[:：=])\s*[A-Za-z0-9._~+/!@#$%^&*-]{4,}")),
]


def detect_secret_reason(text: str) -> str:
    """检测文本是否包含疑似密钥、口令、密码或验证码；命中时返回规则名，否则返回空字符串。"""
    s = (text or "").strip()
    if not s:
        return ""
    for name, pat in _SECRET_PATTERNS:
        if pat.search(s):
            return name
    return ""


def contains_secret(text: str) -> bool:
    return bool(detect_secret_reason(text))


def redact_secrets(text: str) -> str:
    """对日记/摘要文本中的疑似秘密做脱敏替换，保证轨迹可读且不留明文凭据。"""
    out = text or ""
    for _name, pat in _SECRET_PATTERNS:
        out = pat.sub("[已拦截脱敏]", out)
    return out


def memory_root_dir() -> str:
    d = os.path.join(get_data_dir(), "memory")
    os.makedirs(d, exist_ok=True)
    return d


def daily_dir() -> str:
    d = os.path.join(memory_root_dir(), "daily")
    os.makedirs(d, exist_ok=True)
    return d


def backup_dir() -> str:
    d = os.path.join(memory_root_dir(), "memory-backup")
    os.makedirs(d, exist_ok=True)
    return d


def _memory_path() -> str:
    return os.path.join(get_data_dir(), "memory.json")


def _core_md_path() -> str:
    return os.path.join(memory_root_dir(), "MEMORY.md")


def _archive_md_path() -> str:
    return os.path.join(memory_root_dir(), "memory-archive.md")


def _conflicts_md_path() -> str:
    return os.path.join(memory_root_dir(), "memory-conflicts.md")


def _conflicts_json_path() -> str:
    return os.path.join(memory_root_dir(), "conflicts.json")


def _distill_state_path() -> str:
    return os.path.join(memory_root_dir(), "distill_state.json")


def _topic_path(filename: str) -> str:
    safe = os.path.basename((filename or "").strip())
    if safe not in TOPIC_FILES:
        raise ValueError(f"不支持的记忆文件：{filename}")
    return os.path.join(memory_root_dir(), safe)


def _atomic_write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _load_raw() -> list[dict[str, Any]]:
    p = _memory_path()
    if not os.path.isfile(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_raw(items: list[dict[str, Any]]) -> None:
    p = _memory_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _read_text(path: str) -> str:
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


def _max_core_chars() -> int:
    cfg = load_config()
    try:
        return max(600, min(4000, int((cfg.get("memory") or {}).get("max_core_chars") or 1800)))
    except Exception:
        return 1800


def _max_active_per_category() -> int:
    cfg = load_config()
    try:
        return max(6, min(40, int((cfg.get("memory") or {}).get("max_active_per_category") or 12)))
    except Exception:
        return 12


def ensure_memory_files() -> None:
    """初始化 MEMORY.md、主题文件、归档与冲突文件，并在首次升级时无缝迁移已有 memory.json。"""
    with _LOCK:
        root = memory_root_dir()
        os.makedirs(daily_dir(), exist_ok=True)
        os.makedirs(backup_dir(), exist_ok=True)
        core_p = _core_md_path()
        items = _load_raw()
        if not os.path.isfile(core_p):
            _rebuild_markdown_views(items, preserve_custom_notes=False)
        for fname, (title, desc) in TOPIC_FILES.items():
            fp = os.path.join(root, fname)
            if not os.path.isfile(fp):
                _atomic_write_text(fp, f"# {title}\n\n> {desc}\n")


def _extract_manual_section(existing_md: str) -> str:
    marker = "## 补充笔记"
    idx = existing_md.find(marker)
    if idx < 0:
        return ""
    return existing_md[idx:].strip()


def _format_item_date(it: dict[str, Any]) -> str:
    raw = str(it.get("updated_at") or it.get("created_at") or "")
    return raw[:10] if len(raw) >= 10 else now_local().strftime("%Y-%m-%d")


def _rebuild_markdown_views(items: list[dict[str, Any]], *, preserve_custom_notes: bool = True) -> None:
    """根据结构化记忆条目渲染精简版 MEMORY.md（一条一事、带日期与来源）与主题文件。"""
    active = [it for it in items if not it.get("done") and not it.get("archived")]
    ts_str = now_local().strftime("%Y-%m-%d %H:%M")
    per_cat_cap = _max_active_per_category()

    # 1. 渲染精简核心 MEMORY.md
    core_lines = [
        "# 核心长期记忆（MEMORY）",
        f"> 自动维护于 {ts_str}；规范：一条一事、带日期与来源、不记推测。完整历史在 daily/ 与 memory-archive.md 按需检索。",
        "",
    ]
    sec_order = [
        ("people", "人物与关系"),
        ("preferences", "偏好与习惯"),
        ("profile", "个人画像与偏好"),
        ("project", "项目备忘与决策"),
        ("goals", "目标与计划"),
        ("todo", "进行中待办"),
        ("lesson", "经验原则与避坑"),
    ]
    for cat, title in sec_order:
        sub = [it for it in active if it.get("category") == cat]
        if not sub:
            continue
        core_lines.append(f"## {title}")
        for it in sub[-per_cat_cap:]:
            d_str = _format_item_date(it)
            src = str(it.get("source") or "口述").strip()
            core_lines.append(f"- {d_str} [{it['id']}] {it['content']}（来源：{src}）")
        core_lines.append("")

    if preserve_custom_notes:
        extra = _extract_manual_section(_read_text(_core_md_path()))
        if extra:
            core_lines.append(extra)
            core_lines.append("")

    core_text = "\n".join(core_lines).strip() + "\n"
    _atomic_write_text(_core_md_path(), core_text)

    # 2. 渲染三个主题文件（people.md / preferences.md / goals.md）
    topic_groups: dict[str, list[dict[str, Any]]] = {
        "people.md": [],
        "preferences.md": [],
        "goals.md": [],
    }
    for it in active:
        cat = str(it.get("category") or "profile")
        tf = _CATEGORY_TO_TOPIC.get(cat, "preferences.md")
        topic_groups[tf].append(it)

    for fname in ("people.md", "preferences.md", "goals.md"):
        title, desc = TOPIC_FILES[fname]
        fp = _topic_path(fname)
        lines = [f"# {title}", f"> {desc}（更新于 {ts_str}）", ""]
        sub = topic_groups[fname]
        if sub:
            for it in sub[-40:]:
                d_str = _format_item_date(it)
                cat_lbl = CATEGORY_LABELS.get(str(it.get("category") or ""), "")
                src = str(it.get("source") or "口述").strip()
                lines.append(f"- {d_str} [{it['id']}]（{cat_lbl}）{it['content']}（来源：{src}）")
        else:
            lines.append("- （暂无条目）")
        if preserve_custom_notes:
            extra = _extract_manual_section(_read_text(fp))
            if extra:
                lines.append("")
                lines.append(extra)
        _atomic_write_text(fp, "\n".join(lines).strip() + "\n")


# ----------------------------------------------------------------------
# 每日 30 天备份 & 超限瘦身归档（memory-backup/ + memory-archive.md）
# ----------------------------------------------------------------------

def backup_core_memory(*, retention_days: int = 30) -> str:
    """将当前 MEMORY.md 备份到 memory-backup/YYYY-MM-DD.md，并清理超过保留天数的旧备份。"""
    ensure_memory_files()
    core_txt = _read_text(_core_md_path())
    if not core_txt.strip():
        return ""
    day_str = now_local().strftime("%Y-%m-%d")
    bdir = backup_dir()
    dst = os.path.join(bdir, f"{day_str}.md")
    with _LOCK:
        _atomic_write_text(dst, core_txt)
        try:
            bfiles = sorted([fn for fn in os.listdir(bdir) if fn.endswith(".md") and not fn.startswith(".")])
            keep = max(1, int(retention_days))
            if len(bfiles) > keep:
                for old_fn in bfiles[:-keep]:
                    try:
                        os.remove(os.path.join(bdir, old_fn))
                    except Exception:
                        pass
        except Exception:
            pass
    return dst


def archive_overflow_memories(*, max_per_category: int | None = None) -> int:
    """将超限的陈旧条目与已完成旧待办迁入 memory-archive.md，保持 MEMORY.md 长期精干。"""
    ensure_memory_files()
    cap = max_per_category if max_per_category is not None else _max_active_per_category()
    day_str = now_local().strftime("%Y-%m-%d")
    archived_rows: list[str] = []

    with _LOCK:
        items = _load_raw()
        by_cat: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            if it.get("done") or it.get("archived"):
                continue
            by_cat.setdefault(str(it.get("category") or "profile"), []).append(it)

        archive_ids: set[str] = set()
        for _cat, sub in by_cat.items():
            if len(sub) > cap:
                for old_it in sub[:-cap]:
                    archive_ids.add(str(old_it.get("id") or ""))

        # 已完成待办保留最新 15 条，更早的迁入归档
        done_items = [it for it in items if it.get("done") and not it.get("archived")]
        if len(done_items) > 15:
            for old_done in done_items[:-15]:
                archive_ids.add(str(old_done.get("id") or ""))

        if not archive_ids:
            return 0

        kept: list[dict[str, Any]] = []
        for it in items:
            iid = str(it.get("id") or "")
            if iid in archive_ids:
                cat_lbl = CATEGORY_LABELS.get(str(it.get("category") or ""), str(it.get("category") or ""))
                status_tag = "已完成" if it.get("done") else "超限瘦身"
                archived_rows.append(
                    f"- {day_str}归档（{status_tag}·{cat_lbl}）[{iid}] {_format_item_date(it)} {it.get('content', '')}"
                )
            else:
                kept.append(it)

        _save_raw(kept)
        _rebuild_markdown_views(kept)

        arch_p = _archive_md_path()
        prev = _read_text(arch_p).strip()
        if not prev:
            prev = "# 瘦身归档（memory-archive）\n\n> 从核心记忆迁出的历史条目，不常驻注入，仍可通过 search_memory_archive 按需检索。"
        new_block = f"\n\n## {day_str} 归档（{len(archived_rows)} 条）\n" + "\n".join(archived_rows)
        _atomic_write_text(arch_p, prev + new_block + "\n")

    return len(archived_rows)


# ----------------------------------------------------------------------
# 冲突待确认队列（memory-conflicts.md）
# ----------------------------------------------------------------------

def _load_conflicts_raw() -> list[dict[str, Any]]:
    p = _conflicts_json_path()
    if not os.path.isfile(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _save_conflicts(items: list[dict[str, Any]]) -> None:
    _atomic_write_text(_conflicts_json_path(), json.dumps(items[-60:], ensure_ascii=False, indent=2))
    pending = [x for x in items if not x.get("resolved")]
    ts_str = now_local().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# 待确认记忆冲突（memory-conflicts）",
        f"> 更新于 {ts_str}；后台整理发现矛盾时不擅自删除，待你确认后覆盖。",
        "",
    ]
    if pending:
        for c in pending:
            lines.append(f"## [{c['id']}] {c.get('topic') or '待确认项'}（{c.get('created_at', '')}）")
            lines.append(f"- 旧记录：{c.get('old', '')}")
            lines.append(f"- 新记录：{c.get('new', '')}")
            if c.get("question"):
                lines.append(f"- 待确认：{c['question']}")
            lines.append("")
    else:
        lines.append("- （当前无待确认冲突）")
    _atomic_write_text(_conflicts_md_path(), "\n".join(lines).strip() + "\n")


def add_memory_conflict(topic: str, old_text: str, new_text: str, question: str = "") -> dict[str, Any]:
    """登记一条待主人确认的记忆冲突（同样经过秘密硬过滤）。"""
    t = redact_secrets((topic or "记忆冲突").strip())[:60]
    o = redact_secrets((old_text or "").strip())[:240]
    n = redact_secrets((new_text or "").strip())[:240]
    q = redact_secrets((question or f"关于「{t}」有新旧两条记录，以哪条为准？").strip())[:200]
    if not o and not n:
        return {"ok": False, "message": "冲突内容为空"}
    with _LOCK:
        items = _load_conflicts_raw()
        for ex in items:
            if not ex.get("resolved") and ex.get("old") == o and ex.get("new") == n:
                return {"ok": True, "item": ex, "message": "该冲突已在待确认列表中。"}
        item = {
            "id": "C" + uuid.uuid4().hex[:6],
            "topic": t,
            "old": o,
            "new": n,
            "question": q,
            "resolved": False,
            "created_at": now_local().strftime("%Y-%m-%d %H:%M"),
        }
        items.append(item)
        _save_conflicts(items)
    return {"ok": True, "item": item, "message": f"已记录待确认冲突 [{item['id']}]：{t}"}


def list_pending_conflicts() -> list[dict[str, Any]]:
    with _LOCK:
        return [x for x in _load_conflicts_raw() if not x.get("resolved")]


def resolve_conflict(conflict_id: str, *, resolution: str = "") -> dict[str, Any]:
    cid = (conflict_id or "").strip()
    with _LOCK:
        items = _load_conflicts_raw()
        for it in items:
            if it.get("id") == cid:
                it["resolved"] = True
                it["resolved_at"] = now_local().strftime("%Y-%m-%d %H:%M")
                it["resolution"] = (resolution or "").strip()[:200]
                _save_conflicts(items)
                return {"ok": True, "item": it, "message": f"已关闭冲突 {cid}"}
    return {"ok": False, "message": f"未找到冲突 {cid}"}


# ----------------------------------------------------------------------
# 第一层：每日完整轨迹（daily/YYYY-MM-DD.md）
# ----------------------------------------------------------------------

def append_daily_trace(
    user_text: str,
    assistant_text: str,
    *,
    thread_id: str = "main",
    thread_title: str = "主聊天",
    kind: str = "chat",
) -> str:
    """将一轮对话或记忆变更轨迹追加到 daily/YYYY-MM-DD.md（只追加、自动脱敏秘密）。"""
    u_txt = redact_secrets((user_text or "").strip())
    a_txt = redact_secrets((assistant_text or "").strip())
    if not u_txt and not a_txt:
        return ""
    ensure_memory_files()
    dt = now_local()
    day_str = dt.strftime("%Y-%m-%d")
    time_str = dt.strftime("%H:%M:%S")
    fp = os.path.join(daily_dir(), f"{day_str}.md")
    label = f"{thread_title or '主聊天'} ({thread_id or 'main'})"
    if kind == "memory_event":
        block = f"\n## {time_str} · 记忆变更 [{label}]\n- 变更：{u_txt}\n- 说明：{a_txt}\n"
    else:
        block = f"\n## {time_str} · {label}\n- **主人**：{u_txt[:1200]}\n- **管家**：{a_txt[:1600]}\n"
    with _LOCK:
        is_new = not os.path.isfile(fp)
        with open(fp, "a", encoding="utf-8") as f:
            if is_new:
                f.write(f"# {day_str} 对话与记忆日记\n")
            f.write(block)
    return fp


# ----------------------------------------------------------------------
# 结构化记忆 CRUD + 秘密硬过滤 + 覆盖纠正 + 遗忘
# ----------------------------------------------------------------------

def list_memories(*, category: str = "all", include_done: bool = True) -> list[dict[str, Any]]:
    ensure_memory_files()
    with _LOCK:
        items = _load_raw()
    out = []
    for it in items:
        if it.get("archived"):
            continue
        if category and category != "all" and it.get("category") != category:
            continue
        if not include_done and it.get("done"):
            continue
        out.append(it)
    return out


def add_memory(category: str, content: str, source: str = "对话自动沉淀") -> dict[str, Any]:
    cat = (category or "profile").strip().lower()
    if cat not in CATEGORY_LABELS:
        cat = "profile"
    text = (content or "").strip()
    if not text:
        return {"ok": False, "message": "记忆内容为空"}

    # 秘密硬过滤：绝不允许口令、密钥、验证码进入长期记忆
    sec_reason = detect_secret_reason(text)
    if sec_reason:
        append_daily_trace(
            f"【安全拦截】尝试写入长期记忆被拒绝（命中规则：{sec_reason}）",
            "根据安全红线，密钥、口令、密码与验证码绝不写入记忆文件。",
            kind="memory_event",
        )
        return {"ok": False, "blocked_secret": True, "message": "安全拦截：检测到疑似密钥、密码、口令或验证码，已拒绝写入长期记忆。"}

    with _LOCK:
        items = _load_raw()
        for existing in items:
            if existing.get("category") == cat and str(existing.get("content") or "").strip() == text and not existing.get("done"):
                _rebuild_markdown_views(items)
                return {"ok": True, "item": existing, "message": "这条记忆已经在册了。"}
        item = {
            "id": uuid.uuid4().hex[:8],
            "category": cat,
            "content": text,
            "source": source,
            "done": False,
            "created_at": now_local().strftime("%Y-%m-%d %H:%M"),
            "ts": time.time(),
        }
        items.append(item)
        items = items[-300:]
        _save_raw(items)
        _rebuild_markdown_views(items)
    return {"ok": True, "item": item, "message": f"已记入「{CATEGORY_LABELS[cat]}」：{text}"}


def update_memory(
    *,
    item_id: str = "",
    match_keyword: str = "",
    new_content: str = "",
    category: str = "",
) -> dict[str, Any]:
    """纠正并覆盖已有记忆（新记忆覆盖 MEMORY.md/主题页，旧记录保留在 daily/ 日记可查）。"""
    new_txt = (new_content or "").strip()
    if not new_txt:
        return {"ok": False, "message": "新记忆内容为空"}
    sec_reason = detect_secret_reason(new_txt)
    if sec_reason:
        append_daily_trace(
            f"【安全拦截】更新长期记忆被拒绝（命中规则：{sec_reason}）",
            "密钥、口令、密码与验证码绝不写入记忆文件。",
            kind="memory_event",
        )
        return {"ok": False, "blocked_secret": True, "message": "安全拦截：新内容疑似包含密钥、密码或验证码，已拒绝写入长期记忆。"}

    tid = (item_id or "").strip()
    kw = (match_keyword or "").strip().lower()
    cat_override = (category or "").strip().lower()
    if cat_override and cat_override not in CATEGORY_LABELS:
        cat_override = ""

    with _LOCK:
        items = _load_raw()
        target: dict[str, Any] | None = None
        if tid:
            for it in items:
                if it.get("id") == tid:
                    target = it
                    break
        if target is None and kw:
            for it in reversed(items):
                if not it.get("done") and kw in str(it.get("content") or "").lower():
                    target = it
                    break

        if target is None:
            added = add_memory(cat_override or "profile", new_txt, source="纠正写入")
            append_daily_trace(f"新增/纠正：{new_txt}", added.get("message", ""), kind="memory_event")
            return added

        old_txt = str(target.get("content") or "")
        target["content"] = new_txt
        if cat_override:
            target["category"] = cat_override
        target["updated_at"] = now_local().strftime("%Y-%m-%d %H:%M")
        target["ts"] = time.time()
        _save_raw(items)
        _rebuild_markdown_views(items)

    append_daily_trace(
        f"覆盖纠正 [{target['id']}]：旧「{old_txt}」 -> 新「{new_txt}」（已被今日条目取代）",
        "已覆盖更新 MEMORY.md 与主题文件，旧记录仍保留于今日日记。",
        kind="memory_event",
    )
    return {
        "ok": True,
        "item": target,
        "old_content": old_txt,
        "message": f"已覆盖更新记忆 [{target['id']}]：「{old_txt}」→「{new_txt}」（旧记录仍可在日记中追溯）。",
    }


def complete_todo(item_id: str) -> dict[str, Any]:
    tid = (item_id or "").strip()
    with _LOCK:
        items = _load_raw()
        for it in items:
            if it.get("id") == tid:
                it["done"] = True
                it["done_at"] = now_local().strftime("%Y-%m-%d %H:%M")
                _save_raw(items)
                _rebuild_markdown_views(items)
                return {"ok": True, "item": it, "message": f"已完成待办：{it.get('content', '')}"}
    return {"ok": False, "message": f"未找到记忆 ID：{tid}"}


_TICKET_ID_RE = re.compile(r"\bT\d{4}-\d{6}-[a-zA-Z0-9]{4,8}\b")


def reconcile_todos_with_tickets(
    tickets: list[dict[str, Any]],
    *,
    ticket_id: str = "",
) -> list[dict[str, Any]]:
    """根据工单终态自动销账长期记忆里关联该工单号的未完成 todo（防早报反复播报已解决工单）。"""
    terminal_states = {"done", "cancelled"}
    status_by_id: dict[str, str] = {}
    for tk in (tickets or []):
        if not isinstance(tk, dict):
            continue
        tid = str(tk.get("id") or "").strip()
        st = str(tk.get("status") or "").strip().lower()
        if tid and st in terminal_states:
            status_by_id[tid] = st

    if ticket_id:
        tid_clean = ticket_id.strip()
        if tid_clean not in status_by_id:
            return []
        status_by_id = {tid_clean: status_by_id[tid_clean]}

    if not status_by_id:
        return []

    closed: list[dict[str, Any]] = []
    now_str = now_local().strftime("%Y-%m-%d %H:%M")
    with _LOCK:
        items = _load_raw()
        changed = False
        for it in items:
            if it.get("category") != "todo" or it.get("done") or it.get("archived"):
                continue
            content = str(it.get("content") or "")
            mentioned = _TICKET_ID_RE.findall(content)
            if not mentioned:
                continue
            hit_tids = [m for m in mentioned if m in status_by_id]
            if hit_tids:
                first_tid = hit_tids[0]
                st_zh = "已完成" if status_by_id[first_tid] == "done" else "已取消"
                it["done"] = True
                it["done_at"] = now_str
                it["done_reason"] = f"关联工单 {first_tid} {st_zh}，系统自动销账"
                changed = True
                closed.append(dict(it))
        if changed:
            _save_raw(items)
            _rebuild_markdown_views(items)

    if closed:
        summary = "；".join(str(x.get("content") or "")[:60] for x in closed[:5])
        append_daily_trace(
            f"自动销账已终结工单关联待办（{len(closed)} 条）：{summary}",
            "对应工单已进入终态，已自动标为完成并移出 MEMORY.md 进行中待办。",
            kind="memory_event",
        )
    return closed


def delete_memory(item_id: str = "", keyword: str = "") -> dict[str, Any]:
    """按 ID 或关键词忘掉长期记忆（同时从 MEMORY.md/主题页移除，日记中留痕防误删）。"""
    tid = (item_id or "").strip()
    kw = (keyword or "").strip().lower()
    if not tid and not kw:
        return {"ok": False, "message": "请提供要遗忘的记忆 ID 或关键词"}
    removed: list[dict[str, Any]] = []
    with _LOCK:
        items = _load_raw()
        kept: list[dict[str, Any]] = []
        for it in items:
            hit = (tid and it.get("id") == tid) or (not tid and kw and kw in str(it.get("content") or "").lower())
            if hit:
                removed.append(it)
            else:
                kept.append(it)
        if not removed:
            return {"ok": False, "message": f"未找到匹配的记忆（{tid or keyword}）"}
        _save_raw(kept)
        _rebuild_markdown_views(kept)

    summary = "；".join(str(x.get("content") or "")[:60] for x in removed[:5])
    append_daily_trace(f"遗忘记忆（{len(removed)} 条）：{summary}", "已从精简长期记忆移除。", kind="memory_event")
    return {"ok": True, "removed_count": len(removed), "message": f"已遗忘 {len(removed)} 条长期记忆：{summary}"}


def search_memories(keyword: str = "", category: str = "all") -> list[dict[str, Any]]:
    kw = (keyword or "").strip().lower()
    items = list_memories(category=category, include_done=True)
    if not kw:
        return items
    return [it for it in items if kw in str(it.get("content") or "").lower()]


# ----------------------------------------------------------------------
# 第二层：按需 BM25 记忆档案检索（daily/*.md + 主题文件 + 归档 + MEMORY.md）
# ----------------------------------------------------------------------

def _collect_archive_chunks() -> list[dict[str, Any]]:
    ensure_memory_files()
    chunks: list[dict[str, Any]] = []
    root = memory_root_dir()

    for fname, (title, _desc) in TOPIC_FILES.items():
        fp = os.path.join(root, fname)
        raw = _read_text(fp).strip()
        if not raw:
            continue
        boost = 1.05 if fname == "memory-archive.md" else 1.15
        parts = re.split(r"(?m)^(#{2,3}\s+.+)$", raw)
        if len(parts) <= 1:
            chunks.append({"source": fname, "title": title, "section": title, "date": "", "text": raw[:1400], "boost": boost})
        else:
            for i in range(1, len(parts), 2):
                sec = parts[i].lstrip("#").strip()
                body = (parts[i + 1] if i + 1 < len(parts) else "").strip()
                if body:
                    chunks.append({"source": fname, "title": title, "section": sec, "date": "", "text": body[:1400], "boost": boost})

    ddir = daily_dir()
    if os.path.isdir(ddir):
        day_files = sorted([fn for fn in os.listdir(ddir) if fn.endswith(".md") and not fn.startswith(".")], reverse=True)[:120]
        for rank, fn in enumerate(day_files):
            fp = os.path.join(ddir, fn)
            raw = _read_text(fp).strip()
            if not raw:
                continue
            day_label = fn[:-3]
            recency_boost = 1.0 + max(0.0, 0.12 - rank * 0.005)
            parts = re.split(r"(?m)^(#{2}\s+.+)$", raw)
            if len(parts) <= 1:
                chunks.append({"source": f"daily/{fn}", "title": f"{day_label} 日记", "section": day_label, "date": day_label, "text": raw[:1400], "boost": recency_boost})
            else:
                for i in range(1, len(parts), 2):
                    sec = parts[i].lstrip("#").strip()
                    body = (parts[i + 1] if i + 1 < len(parts) else "").strip()
                    if body:
                        chunks.append({"source": f"daily/{fn}", "title": f"{day_label} 对话记录", "section": sec, "date": day_label, "text": body[:1400], "boost": recency_boost})
    return chunks


def search_memory_archive(query: str, *, top_k: int = 5) -> str:
    """用 BM25 + 中文 2-gram 按需检索长期记忆、主题文件、瘦身归档与历史每日对话轨迹。"""
    q = (query or "").strip()
    if not q:
        return "请提供要检索的记忆关键词或问题。"

    chunks = _collect_archive_chunks()
    if not chunks:
        return "当前记忆档案为空。"

    q_tokens = kb_engine._tokenize(q)
    if not q_tokens:
        return "未提取到有效检索词，请换更具体的关键词。"

    doc_tokens: list[Counter] = []
    df: Counter = Counter()
    total_len = 0
    for ch in chunks:
        toks = kb_engine._tokenize(f"{ch['title']} {ch['section']} {ch['text']}")
        c = Counter(toks)
        doc_tokens.append(c)
        total_len += len(toks)
        for tk in c:
            df[tk] += 1

    n_docs = len(chunks)
    avgdl = max(1.0, total_len / n_docs)
    k1, b = 1.5, 0.75
    q_low = q.lower()
    scored: list[tuple[float, dict[str, Any]]] = []
    for ch, tf_map in zip(chunks, doc_tokens):
        dl = sum(tf_map.values())
        score = 0.0
        for qt in set(q_tokens):
            tf = tf_map.get(qt, 0)
            if tf <= 0:
                continue
            idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
            score += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avgdl))
        if score > 0:
            score *= float(ch.get("boost") or 1.0)
            if q_low in ch["text"].lower():
                score *= 1.25
            scored.append((score, ch))

    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored:
        return f"在长期记忆与历史对话日记中未找到与「{q}」相关的片段。"

    limit = max(1, min(int(top_k or 5), 8))
    lines = [f"共在长期记忆与历史对话轨迹中命中 {min(limit, len(scored))} 条相关片段："]
    for idx, (_sc, ch) in enumerate(scored[:limit], 1):
        snippet = re.sub(r"\n{3,}", "\n\n", ch["text"]).strip()[:460]
        lines.append(f"[{idx}]《{ch['source']} · {ch['section']}》\n{snippet}")
    return "\n\n".join(lines)


# ----------------------------------------------------------------------
# 第三层：后台整理（每小时增量提炼 + 每晚备份/复盘/冲突暂存/瘦身归档）
# ----------------------------------------------------------------------

def _load_distill_state() -> dict[str, Any]:
    p = _distill_state_path()
    if not os.path.isfile(p):
        return {"cursors": {}, "last_hourly_at": "", "last_nightly_date": ""}
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {"cursors": {}}
    except Exception:
        return {"cursors": {}}


def _save_distill_state(st: dict[str, Any]) -> None:
    _atomic_write_text(_distill_state_path(), json.dumps(st, ensure_ascii=False, indent=2))


def _collect_new_daily_snippets(cursors: dict[str, int]) -> tuple[str, dict[str, int]]:
    """仅读取上次游标之后的新增日记内容，避免重复消耗 Token。"""
    ddir = daily_dir()
    if not os.path.isdir(ddir):
        return "", dict(cursors)
    files = sorted([fn for fn in os.listdir(ddir) if fn.endswith(".md") and not fn.startswith(".")])[-7:]
    new_cursors = dict(cursors)
    parts: list[str] = []
    for fn in files:
        fp = os.path.join(ddir, fn)
        raw = _read_text(fp)
        prev = int(cursors.get(fn) or 0)
        if prev > len(raw):
            prev = 0
        delta = raw[prev:].strip()
        if delta:
            parts.append(f"=== {fn} ===\n{delta}")
            new_cursors[fn] = len(raw)
    return "\n\n".join(parts)[:7000], new_cursors


def _call_distill_llm(system_prompt: str, user_prompt: str) -> dict[str, Any] | None:
    cfg = load_config()
    key = get_api_key(cfg)
    if not key:
        return None
    ai = cfg.get("ai") or {}
    api_base = str(ai.get("api_base") or "https://open.bigmodel.cn/api/coding/paas/v4").rstrip("/")
    model = str(ai.get("model") or "glm-5.4")
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if "bigmodel.cn" in api_base.lower():
        payload["thinking"] = {"type": "disabled"}
    req = urllib.request.Request(
        api_base + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    opener = urllib.request.build_opener()
    with opener.open(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    content = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    m = re.search(r"\{[\s\S]*\}", content)
    if not m:
        return None
    parsed = json.loads(m.group(0))
    return parsed if isinstance(parsed, dict) else None


def _apply_distill_ops(ops: dict[str, Any], *, source_label: str) -> dict[str, int]:
    stats = {"added": 0, "updated": 0, "forgotten": 0, "conflicts": 0, "blocked_secrets": 0}
    for upd in (ops.get("update") or [])[:12]:
        if not isinstance(upd, dict):
            continue
        new_c = str(upd.get("new_content") or "").strip()
        old_kw = str(upd.get("match_keyword") or upd.get("old_keyword") or "").strip()
        tid = str(upd.get("id") or "").strip()
        cat = str(upd.get("category") or "").strip()
        if new_c and (tid or old_kw):
            r = update_memory(item_id=tid, match_keyword=old_kw, new_content=new_c, category=cat)
            if r.get("blocked_secret"):
                stats["blocked_secrets"] += 1
            elif r.get("ok"):
                stats["updated"] += 1
    for fgt in (ops.get("forget") or [])[:8]:
        if isinstance(fgt, str) and fgt.strip():
            r = delete_memory(keyword=fgt.strip())
            if r.get("ok"):
                stats["forgotten"] += 1
        elif isinstance(fgt, dict):
            r = delete_memory(item_id=str(fgt.get("id") or ""), keyword=str(fgt.get("keyword") or ""))
            if r.get("ok"):
                stats["forgotten"] += 1
    for add in (ops.get("add") or [])[:12]:
        if not isinstance(add, dict):
            continue
        cat = str(add.get("category") or "profile").strip().lower()
        content = str(add.get("content") or "").strip()
        src = str(add.get("source") or source_label).strip() or source_label
        if content:
            r = add_memory(cat, content, source=src)
            if r.get("blocked_secret"):
                stats["blocked_secrets"] += 1
            elif r.get("ok") and "已经在册" not in str(r.get("message") or ""):
                stats["added"] += 1
    for cf in (ops.get("conflicts") or [])[:6]:
        if not isinstance(cf, dict):
            continue
        r = add_memory_conflict(
            topic=str(cf.get("topic") or "待确认冲突"),
            old_text=str(cf.get("old") or ""),
            new_text=str(cf.get("new") or ""),
            question=str(cf.get("question") or ""),
        )
        if r.get("ok") and "已在待确认" not in str(r.get("message") or ""):
            stats["conflicts"] += 1
    return stats


def distill_recent_dialogs(*, mode: str = "hourly", force: bool = False) -> dict[str, Any]:
    """后台记忆整理：hourly=按游标增量提炼（无新对话 0 Token）；nightly=先备份再复盘、冲突暂存与瘦身归档。"""
    ensure_memory_files()
    st = _load_distill_state()
    cursors = st.get("cursors") if isinstance(st.get("cursors"), dict) else {}
    delta_text, new_cursors = _collect_new_daily_snippets(cursors)

    if mode == "hourly" and not delta_text and not force:
        return {"ok": True, "skipped": True, "message": "暂无新增对话，跳过本小时整理（0 Token 消耗）。"}

    # 整理前先做当日快照备份（保留 30 天），确保任何误操作可还原
    backup_core_memory(retention_days=30)

    core_now = _read_text(_core_md_path())[:2500]
    total_stats = {"added": 0, "updated": 0, "forgotten": 0, "conflicts": 0, "archived": 0, "blocked_secrets": 0}

    if delta_text:
        sys_p = (
            "你是个人 AI 管家的长期记忆整理器。阅读新增对话轨迹与现有精简记忆，严格遵守以下规则：\n"
            "1. 只提取会长期改变未来回答的【确定事实/偏好/决定/人物关系/项目状态变化/待办】。\n"
            "2. 一条一事、简明准确，不写“可能/大概/猜测”，绝不记闲聊、一次性天气查询、密钥/口令/密码/验证码。\n"
            "3. 若主人明确纠正旧信息，放进 update（match_keyword + new_content）覆盖旧条。\n"
            "4. 若发现新旧说法疑似冲突但拿不准该留哪条，绝不擅自删除，放进 conflicts 等主人下次确认。\n"
            "严格只输出 JSON："
            '{"add":[{"category":"people|preferences|profile|project|goals|todo|lesson","content":"...","source":"口述|实测|文件"}],'
            '"update":[{"match_keyword":"旧关键词","new_content":"新表述","category":"可选"}],'
            '"forget":["明确过时需忘掉的关键词"],'
            '"conflicts":[{"topic":"主题","old":"旧记录","new":"新记录","question":"一句简短确认问题"}]}'
        )
        usr_p = f"【现有精简记忆】\n{core_now or '（空）'}\n\n【新增对话轨迹】\n{delta_text}"
        try:
            ops = _call_distill_llm(sys_p, usr_p)
            if ops:
                s1 = _apply_distill_ops(ops, source_label="后台增量提炼")
                for k, v in s1.items():
                    total_stats[k] = total_stats.get(k, 0) + v
            st["cursors"] = new_cursors
            st["last_hourly_at"] = now_local().strftime("%Y-%m-%d %H:%M")
            _save_distill_state(st)
        except Exception as exc:
            return {"ok": False, "message": f"增量提炼失败：{exc}"}

    if mode == "nightly":
        active_items = list_memories(include_done=False)
        if len(active_items) >= 4:
            snapshot = "\n".join(f"[{it['id']}] ({it['category']}·{_format_item_date(it)}) {it['content']}" for it in active_items[-80:])
            sys_n = (
                "你是夜间记忆复盘整理器。请检查以下长期记忆条目：\n"
                "1. 明显语义重复的，合并进 update 并把多余旧 ID 放入 forget；\n"
                "2. 若两条记录互相矛盾且无法确定主人最新意图，绝不擅自删除，请写入 conflicts 等主人确认。\n"
                "严格只输出 JSON："
                '{"update":[{"id":"旧ID","new_content":"合并精炼后的表述"}],'
                '"forget":[{"id":"需删除的重复或过时ID"}],'
                '"conflicts":[{"topic":"冲突主题","old":"旧记录","new":"新记录","question":"问主人的确认语"}]}'
            )
            try:
                ops_n = _call_distill_llm(sys_n, f"【当前全部活动记忆】\n{snapshot}")
                if ops_n:
                    s2 = _apply_distill_ops(ops_n, source_label="夜间复盘")
                    for k, v in s2.items():
                        total_stats[k] = total_stats.get(k, 0) + v
            except Exception:
                pass
        # 超限瘦身归档到 memory-archive.md
        total_stats["archived"] = archive_overflow_memories()
        with _LOCK:
            _rebuild_markdown_views(_load_raw())
        st["last_nightly_date"] = now_local().strftime("%Y-%m-%d")
        st["last_nightly_at"] = now_local().strftime("%Y-%m-%d %H:%M")
        _save_distill_state(st)

    return {
        "ok": True,
        "skipped": False,
        "mode": mode,
        "stats": total_stats,
        "message": (
            f"记忆整理完成（{mode}）：新增 {total_stats['added']} 条、更新覆盖 {total_stats['updated']} 条、"
            f"清理 {total_stats['forgotten']} 条、待确认冲突 {total_stats['conflicts']} 条、瘦身归档 {total_stats['archived']} 条。"
        ),
    }


# ----------------------------------------------------------------------
# Web / 面板文件查看与手动保存 + Prompt 注入
# ----------------------------------------------------------------------

def list_memory_files() -> dict[str, Any]:
    """返回核心记忆文件、冲突/归档文件与最近 7 天日记内容，供 Web 记忆面板直接查阅与编辑。"""
    ensure_memory_files()
    topics = []
    for fname, (title, desc) in TOPIC_FILES.items():
        fp = _topic_path(fname)
        topics.append({
            "name": fname,
            "title": title,
            "description": desc,
            "editable": fname not in ("memory-archive.md",),
            "content": _read_text(fp),
        })
    dailies = []
    ddir = daily_dir()
    if os.path.isdir(ddir):
        for fn in sorted([x for x in os.listdir(ddir) if x.endswith(".md") and not x.startswith(".")], reverse=True)[:7]:
            dailies.append({
                "name": f"daily/{fn}",
                "title": f"{fn[:-3]} 对话日记",
                "editable": False,
                "content": _read_text(os.path.join(ddir, fn))[-6000:],
            })
    st = _load_distill_state()
    return {
        "ok": True,
        "topics": topics,
        "dailies": dailies,
        "pending_conflicts": len(list_pending_conflicts()),
        "distill_state": {
            "last_hourly_at": st.get("last_hourly_at", ""),
            "last_nightly_at": st.get("last_nightly_at", ""),
        },
    }


def save_memory_file(filename: str, content: str) -> dict[str, Any]:
    """允许用户在 Web 面板直接微调 MEMORY.md 或主题文件（同样经过秘密硬过滤与改前备份）。"""
    ensure_memory_files()
    sec_reason = detect_secret_reason(content or "")
    if sec_reason:
        return {"ok": False, "blocked_secret": True, "message": "安全拦截：文件内容疑似包含密钥、密码或验证码，已拒绝保存。"}
    try:
        fp = _topic_path(filename)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    backup_core_memory(retention_days=30)
    with _LOCK:
        _atomic_write_text(fp, (content or "").strip() + "\n")
    return {"ok": True, "message": f"已保存 {os.path.basename(fp)}"}


def build_memory_prompt_block() -> str:
    """构造注入系统提示词的精简 MEMORY.md、待确认冲突与已登记项目索引。"""
    ensure_memory_files()
    core_md = _read_text(_core_md_path()).strip()
    max_chars = _max_core_chars()
    lines: list[str] = []
    if core_md:
        if len(core_md) > max_chars:
            core_md = core_md[:max_chars].rstrip() + "\n…（更多细节请调用 search_memory_archive 按需检索）"
        lines.append(core_md)

    # 若存在待确认的记忆冲突，附带精简提示，供大脑在合适时机顺便向主人确认
    conflicts = list_pending_conflicts()
    if conflicts:
        c_lines = ["【待向主人顺便确认的记忆冲突（勿擅自猜测，合适时机问一句确认后调 manage_memory 更新）】"]
        for c in conflicts[:3]:
            c_lines.append(f"- [{c['id']}] {c.get('topic', '')}：旧「{c.get('old', '')}」vs 新「{c.get('new', '')}」")
        lines.append("\n".join(c_lines))

    # 同步附带 projects.md 摘要，保证大脑知晓所有项目名称
    cfg = load_config()
    pmd = resolve_path(str((cfg.get("paths") or {}).get("projects_md") or "local/projects.md"))
    if os.path.isfile(pmd):
        proj_lines: list[str] = []
        try:
            with open(pmd, encoding="utf-8") as f:
                for ln in f:
                    if not ln.strip().startswith("|"):
                        continue
                    cols = [c.strip() for c in ln.strip().strip("|").split("|")]
                    if len(cols) >= 2 and cols[0] != "项目目录" and not (set(cols[0]) <= {"-", " "}):
                        desc = cols[2] if len(cols) > 2 else ""
                        proj_lines.append(f"- {cols[0]}（别名：{cols[1]}）：{desc[:60]}")
        except Exception:
            pass
        if proj_lines:
            lines.append("【本机已登记项目清单（projects.md 单一数据源）】")
            lines.extend(proj_lines[:30])

    return "\n\n".join(lines)
