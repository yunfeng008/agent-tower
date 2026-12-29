"""Personal Skills 个人套路引擎（程序性记忆 SOP，对标 Grok Skills）。

- 区别于“事实记忆（MEMORY.md）”，Personal Skills 用来沉淀你的固定做事流程（如周报模板、素材成稿、巡检清单）。
- 渐进式披露：系统提示词仅注入极简索引（名称 + 触发词），命中后再按需调用 load_personal_skill 加载完整步骤，零 Token 浪费。
- 私有套路保存在 local/skills/*.md（可自由增删改）；也可在 local/config.json 的 skills.extra_dirs 挂载只读外部技能目录。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from typing import Any

from open_jarvis.config import get_data_dir, get_local_dir, load_config, now_local, resolve_path

_LOCK = threading.RLock()
_ALLOWED_SCRIPT_EXTS = (".py", ".sh")

_SEED_SKILLS: list[tuple[str, str]] = [
    (
        "weekly-review.md",
        """---
name: 周报与本周复盘
description: 汇总本周对话日记、已完成工单与待办进展，生成简洁清晰的周报与下周重点。
triggers: 写周报, 本周复盘, 周总结, 每周总结
---

## 执行步骤
1. 调用 `search_memory_archive` 检索本周关键进展与决定，同时调用 `list_coding_tickets` 查看本周工单状态。
2. 如有接入 Apple 日历，调用 `list_calendar_events(days=7)` 查看下周已排日程。
3. 按以下三段简洁输出（避免空话，用具体事实和数据）：
   - **本周核心完成**：列出 3~5 项最有价值的产出；
   - **未完结与卡点**：明确当前待推进事项或待审批工单；
   - **下周 3 个优先动作**：结合待办与日程给出可执行建议。
4. 询问主人是否需要把这份周报调用 `save_material` 归档到素材库。
""",
    ),
    (
        "draft-from-notes.md",
        """---
name: 口述素材成稿
description: 把碎片化口述灵感或近期素材库笔记整理成结构完整、口语自然的文章初稿。
triggers: 整理素材, 写初稿, 素材成稿, 扩写成文章
---

## 执行步骤
1. 先检查用户当轮提供的素材；若用户提到“之前记的素材”，调用 `search_knowledge_base` 或 `search_memory_archive` 找齐上下文。
2. 提炼 1 个抓人的核心观点 + 3 个支撑论点/真实案例，去除口水话与重复表达。
3. 输出结构化初稿：**备选标题（3 个）→ 开头切入 → 正文分段（每段有小标题）→ 结尾金句与互动提问**。
4. 完成后提示主人：满意的话可以帮你调用 `save_material` 保存，或派写作工单进一步润色排版。
""",
    ),
]


def skills_dir() -> str:
    d = os.path.join(get_local_dir(), "skills")
    os.makedirs(d, exist_ok=True)
    return d


def scripts_dir() -> str:
    d = os.path.join(skills_dir(), "scripts")
    os.makedirs(d, exist_ok=True)
    return d


def _stats_path() -> str:
    return os.path.join(get_data_dir(), "skill_stats.json")


def _load_stats() -> dict[str, dict[str, Any]]:
    p = _stats_path()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def record_skill_usage(skill_id: str, *, kind: str = "skill", ok: bool = True) -> None:
    """记录个人套路或固化脚本的复用次数与最近使用时间。"""
    sid = (skill_id or "").strip()
    if not sid:
        return
    now_s = now_local().strftime("%Y-%m-%d %H:%M")
    with _LOCK:
        stats = _load_stats()
        cur = stats.get(sid) if isinstance(stats.get(sid), dict) else {}
        cur["calls"] = int(cur.get("calls") or 0) + 1
        if ok:
            cur["successes"] = int(cur.get("successes") or 0) + 1
        if kind == "script":
            cur["script_calls"] = int(cur.get("script_calls") or 0) + 1
        cur["last_used_at"] = now_s
        stats[sid] = cur
        p = _stats_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)


def _resolve_safe_script(script_ref: str) -> tuple[bool, str, str]:
    """校验脚本必须位于 local/skills/scripts/ 目录内且为 .py/.sh，防路径穿越。"""
    ref = (script_ref or "").strip()
    if not ref:
        return False, "", "未指定脚本路径"
    base_name = ref[8:] if ref.startswith("scripts/") else ref
    if "/" in base_name or "\\" in base_name or ".." in base_name:
        return False, "", f"非法脚本路径：{ref}（仅允许 local/skills/scripts/ 下的单文件名）"
    if os.path.splitext(base_name)[1].lower() not in _ALLOWED_SCRIPT_EXTS:
        return False, "", f"仅允许 .py 或 .sh 脚本：{base_name}"
    root = os.path.realpath(scripts_dir())
    full = os.path.realpath(os.path.join(root, base_name))
    if not full.startswith(root + os.sep):
        return False, "", "脚本路径越界，已安全拦截"
    if not os.path.isfile(full):
        return False, "", f"未找到固化脚本：{base_name}"
    return True, full, f"scripts/{base_name}"


def _slugify(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff_-]+", "-", (raw or "").strip()).strip("-_").lower()
    return s[:48] or "custom-skill"


def _parse_skill_md(raw_text: str, *, fallback_id: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    meta: dict[str, str] = {}
    body = text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if m:
        fm, body = m.group(1), m.group(2).strip()
        for ln in fm.splitlines():
            if ":" in ln:
                k, v = ln.split(":", 1)
                meta[k.strip().lower()] = v.strip().strip("\"'")
    name = meta.get("name") or ""
    if not name:
        h1 = re.search(r"^#\s+(.+)$", body, re.M)
        name = h1.group(1).strip() if h1 else fallback_id
    desc = meta.get("description") or ""
    if not desc:
        first_ln = next((ln.strip("- >#") for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
        desc = first_ln[:100]
    triggers_raw = meta.get("triggers") or ""
    triggers = [t.strip() for t in re.split(r"[,，、;；]+", triggers_raw) if t.strip()]
    script_ref = meta.get("script") or ""
    return {
        "name": name[:60],
        "description": desc[:180],
        "triggers": triggers[:10],
        "triggers_text": "、".join(triggers[:10]),
        "script": script_ref[:120],
        "body": body,
        "raw": text,
    }


def ensure_seed_skills() -> None:
    """首次初始化时写入通用个人套路示例（若用户已自行创建或清空后存在标记则不覆盖）。"""
    d = skills_dir()
    marker = os.path.join(d, ".seeded")
    if os.path.isfile(marker):
        return
    with _LOCK:
        if os.path.isfile(marker):
            return
        existing = [fn for fn in os.listdir(d) if fn.endswith(".md")]
        if not existing:
            for fn, content in _SEED_SKILLS:
                fp = os.path.join(d, fn)
                if not os.path.isfile(fp):
                    with open(fp, "w", encoding="utf-8") as f:
                        f.write(content.strip() + "\n")
        try:
            with open(marker, "w", encoding="utf-8") as mf:
                mf.write("1\n")
        except Exception:
            pass


def _iter_extra_skill_files() -> list[tuple[str, str]]:
    """扫描 config.json 中 skills.extra_dirs 配置的外部只读技能目录（默认空）。"""
    cfg = load_config()
    extra_dirs = (cfg.get("skills") or {}).get("extra_dirs") or []
    if not isinstance(extra_dirs, list):
        return []
    found: list[tuple[str, str]] = []
    for raw_d in extra_dirs:
        d = resolve_path(str(raw_d or ""))
        if not d or not os.path.isdir(d):
            continue
        try:
            for entry in sorted(os.listdir(d)):
                full = os.path.join(d, entry)
                if os.path.isfile(full) and entry.endswith(".md"):
                    found.append((f"ext:{entry[:-3]}", full))
                elif os.path.isdir(full):
                    sm = os.path.join(full, "SKILL.md")
                    if os.path.isfile(sm):
                        found.append((f"ext:{entry}", sm))
        except Exception:
            continue
    return found[:40]


def list_skills() -> list[dict[str, Any]]:
    ensure_seed_skills()
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # 1. 本地个人可编辑套路（local/skills/*.md）
    stats = _load_stats()
    d = skills_dir()
    with _LOCK:
        fns = sorted(fn for fn in os.listdir(d) if fn.endswith(".md"))
        for fn in fns:
            sid = fn[:-3]
            fp = os.path.join(d, fn)
            try:
                with open(fp, encoding="utf-8") as f:
                    raw = f.read()
            except Exception:
                continue
            parsed = _parse_skill_md(raw, fallback_id=sid)
            seen_ids.add(sid)
            sref = parsed.get("script") or ""
            s_ok, _s_path, s_norm = _resolve_safe_script(sref) if sref else (False, "", "")
            st = stats.get(sid) if isinstance(stats.get(sid), dict) else {}
            out.append({
                "id": sid,
                "name": parsed["name"],
                "description": parsed["description"],
                "triggers": parsed["triggers"],
                "triggers_text": parsed["triggers_text"],
                "script": s_norm if s_ok else sref,
                "script_ready": s_ok,
                "usage": {
                    "calls": int(st.get("calls") or 0),
                    "successes": int(st.get("successes") or 0),
                    "script_calls": int(st.get("script_calls") or 0),
                    "last_used_at": str(st.get("last_used_at") or ""),
                },
                "body": parsed["body"],
                "raw": parsed["raw"],
                "editable": True,
                "source": "personal",
            })

    # 2. 外部只读挂载技能目录（选配）
    for sid, fp in _iter_extra_skill_files():
        if sid in seen_ids:
            continue
        try:
            with open(fp, encoding="utf-8") as f:
                raw = f.read()
        except Exception:
            continue
        parsed = _parse_skill_md(raw, fallback_id=sid.replace("ext:", ""))
        out.append({
            "id": sid,
            "name": parsed["name"],
            "description": parsed["description"],
            "triggers": parsed["triggers"],
            "triggers_text": parsed["triggers_text"],
            "script": "",
            "script_ready": False,
            "usage": {"calls": 0, "successes": 0, "script_calls": 0, "last_used_at": ""},
            "body": parsed["body"][:4000],
            "raw": parsed["raw"][:4500],
            "editable": False,
            "source": "external",
        })
    return out


def load_skill(name_or_id: str) -> dict[str, Any]:
    q = (name_or_id or "").strip().lower()
    if not q:
        return {"ok": False, "message": "请提供要加载的套路名称或 ID。"}
    all_sk = list_skills()
    for sk in all_sk:
        if q in (sk["id"].lower(), sk["name"].lower()):
            return {"ok": True, "skill": sk}
    for sk in all_sk:
        hay = f"{sk['id']} {sk['name']} {sk['description']} {sk['triggers_text']}".lower()
        if q in hay:
            return {"ok": True, "skill": sk}
    return {"ok": False, "message": f"未找到名为「{name_or_id}」的个人套路。"}


def save_skill(
    *,
    name: str,
    instructions: str,
    description: str = "",
    triggers: str = "",
    skill_id: str = "",
    script_name: str = "",
    script_content: str = "",
) -> dict[str, Any]:
    clean_name = (name or "").strip()[:60]
    clean_body = (instructions or "").strip()
    if not clean_name or not clean_body:
        return {"ok": False, "message": "套路名称和执行步骤不能为空。"}
    sid = _slugify(skill_id or clean_name)
    if sid.startswith("ext:"):
        return {"ok": False, "message": "外部挂载技能为只读，不能覆盖。"}
    clean_desc = (description or "").strip()[:180] or clean_body.splitlines()[0].strip("- #*")[:80]
    clean_trig = (triggers or "").strip()[:200]

    script_ref = ""
    raw_sname = (script_name or "").strip()
    raw_sbody = script_content or ""
    if raw_sname:
        base_sn = raw_sname[8:] if raw_sname.startswith("scripts/") else raw_sname
        ext = os.path.splitext(base_sn)[1].lower()
        if "/" in base_sn or "\\" in base_sn or ".." in base_sn or ext not in _ALLOWED_SCRIPT_EXTS:
            return {"ok": False, "message": f"脚本名无效：{raw_sname}（仅支持 local/skills/scripts/ 下的 .py 或 .sh 单文件名）"}
        if raw_sbody.strip():
            from open_jarvis.brain import memory as _mem
            if _mem.detect_secret_reason(raw_sbody):
                return {"ok": False, "message": "检测到脚本内容含敏感凭据，已安全拦截未写入。"}
            sp = os.path.join(scripts_dir(), base_sn)
            with _LOCK:
                stmp = sp + ".tmp"
                with open(stmp, "w", encoding="utf-8") as sf:
                    sf.write(raw_sbody.rstrip() + "\n")
                os.chmod(stmp, 0o755)
                os.replace(stmp, sp)
        script_ref = f"scripts/{base_sn}"

    fm_lines = [
        f"name: {clean_name}",
        f"description: {clean_desc}",
        f"triggers: {clean_trig}",
    ]
    if script_ref:
        fm_lines.append(f"script: {script_ref}")
    md = "---\n" + "\n".join(fm_lines) + "\n---\n\n" + clean_body + "\n"
    fp = os.path.join(skills_dir(), f"{sid}.md")
    with _LOCK:
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(md)
        os.replace(tmp, fp)
    extra = f"，并挂载固化脚本 `{script_ref}`" if script_ref else ""
    return {"ok": True, "id": sid, "script": script_ref, "message": f"已保存个人套路「{clean_name}」（ID: {sid}）{extra}，以后说到相关场景会自动按此流程执行。"}


def run_skill_script(
    name_or_id: str,
    args: list[str] | None = None,
    *,
    timeout: int = 60,
) -> dict[str, Any]:
    """安全执行某个个人套路挂载的白名单参数化脚本（shell=False，零推理 Token）。"""
    res = load_skill(name_or_id)
    if not res.get("ok"):
        return res
    sk = res["skill"]
    sid = str(sk.get("id") or "")
    sref = str(sk.get("script") or "").strip()
    if not sref:
        return {"ok": False, "message": f"套路「{sk.get('name')}」尚未挂载可执行脚本。"}
    ok_s, full_path, norm_ref = _resolve_safe_script(sref)
    if not ok_s:
        return {"ok": False, "message": full_path or norm_ref}

    clean_args = [str(x) for x in (args or [])][:12]
    ext = os.path.splitext(full_path)[1].lower()
    cmd = ([sys.executable, full_path] if ext == ".py" else ["/bin/bash", full_path]) + clean_args
    try:
        proc = subprocess.run(
            cmd,
            cwd=scripts_dir(),
            capture_output=True,
            text=True,
            timeout=max(5, min(int(timeout or 60), 180)),
            shell=False,
        )
        ok_run = proc.returncode == 0
        record_skill_usage(sid, kind="script", ok=ok_run)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        merged = out if out else err
        if out and err and not ok_run:
            merged = f"{out}\n[stderr]\n{err}"
        if len(merged) > 3000:
            merged = merged[:3000] + "…（输出已截断）"
        return {
            "ok": ok_run,
            "skill_id": sid,
            "script": norm_ref,
            "returncode": proc.returncode,
            "output": merged or ("执行完成（无输出）" if ok_run else f"脚本退出码 {proc.returncode}"),
            "message": merged or ("执行完成（无输出）" if ok_run else f"脚本执行失败（rc={proc.returncode}）"),
        }
    except subprocess.TimeoutExpired:
        record_skill_usage(sid, kind="script", ok=False)
        return {"ok": False, "skill_id": sid, "script": norm_ref, "message": f"脚本执行超时（>{timeout}s）。"}
    except Exception as exc:
        record_skill_usage(sid, kind="script", ok=False)
        return {"ok": False, "skill_id": sid, "script": norm_ref, "message": f"脚本执行异常：{exc}"}


def delete_skill(skill_id: str) -> dict[str, Any]:
    sid = (skill_id or "").strip()
    if not sid or sid.startswith("ext:") or "/" in sid or "\\" in sid or ".." in sid:
        return {"ok": False, "message": "无效或只读的套路 ID，无法删除。"}
    fp = os.path.join(skills_dir(), f"{sid}.md")
    with _LOCK:
        if not os.path.isfile(fp):
            return {"ok": False, "message": f"未找到个人套路 {sid}"}
        os.remove(fp)
    return {"ok": True, "message": f"已删除个人套路 {sid}"}


def build_skills_prompt_index(*, max_items: int = 16) -> str:
    """构建极简个人套路索引注入系统提示词（按需加载正文，省 Token）。"""
    skills = list_skills()[:max_items]
    if not skills:
        return ""
    lines = ["【已掌握个人套路（Personal Skills · 命中场景先调 load_personal_skill；标有 [脚本] 的可直接调 run_skill_script）】"]
    for sk in skills:
        tags = []
        if sk.get("script_ready"):
            tags.append("脚本")
        calls = int(((sk.get("usage") or {}).get("calls")) or 0)
        if calls > 0:
            tags.append(f"已复用{calls}次")
        tag_str = f" [{' · '.join(tags)}]" if tags else ""
        trig = f"（触发：{sk['triggers_text']}）" if sk.get("triggers_text") else ""
        lines.append(f"- `{sk['id']}` {sk['name']}{tag_str}：{sk['description']}{trig}")
    return "\n".join(lines)
