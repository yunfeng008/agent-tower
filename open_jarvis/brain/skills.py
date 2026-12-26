"""Personal Skills 个人套路引擎（程序性记忆 SOP，对标 Grok Skills）。

- 区别于“事实记忆（MEMORY.md）”，Personal Skills 用来沉淀你的固定做事流程（如周报模板、素材成稿、巡检清单）。
- 渐进式披露：系统提示词仅注入极简索引（名称 + 触发词），命中后再按需调用 load_personal_skill 加载完整步骤，零 Token 浪费。
- 私有套路保存在 local/skills/*.md（可自由增删改）；也可在 local/config.json 的 skills.extra_dirs 挂载只读外部技能目录。
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any

from open_jarvis.config import get_local_dir, load_config, resolve_path

_LOCK = threading.RLock()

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
    return {
        "name": name[:60],
        "description": desc[:180],
        "triggers": triggers[:10],
        "triggers_text": "、".join(triggers[:10]),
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
            out.append({
                "id": sid,
                "name": parsed["name"],
                "description": parsed["description"],
                "triggers": parsed["triggers"],
                "triggers_text": parsed["triggers_text"],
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
    md = (
        "---\n"
        f"name: {clean_name}\n"
        f"description: {clean_desc}\n"
        f"triggers: {clean_trig}\n"
        "---\n\n"
        f"{clean_body}\n"
    )
    fp = os.path.join(skills_dir(), f"{sid}.md")
    with _LOCK:
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(md)
        os.replace(tmp, fp)
    return {"ok": True, "id": sid, "message": f"已保存个人套路「{clean_name}」（ID: {sid}），以后说到相关场景会自动按此流程执行。"}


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
    lines = ["【已掌握个人套路（Personal Skills · 命中场景请先调 load_personal_skill 加载完整步骤）】"]
    for sk in skills:
        trig = f"（触发：{sk['triggers_text']}）" if sk.get("triggers_text") else ""
        lines.append(f"- `{sk['id']}` {sk['name']}：{sk['description']}{trig}")
    return "\n".join(lines)
