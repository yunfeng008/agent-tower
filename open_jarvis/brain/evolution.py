"""自进化闭环引擎（Self-Evolution Loop，对标 Hermes Agent 自学习循环）。

核心闭环：
1. 夜间 / 手动复盘最近对话日记与工单轨迹（无新内容时 0 Token 直接跳过）；
2. 自动提炼可复用的「新个人套路」或对已有套路的「纠偏升级建议」，进入待采纳队列（skill_proposals.json）并通知主人；
3. 主人点「采纳生效」（或对话一句话同意）后自动写入 local/skills/*.md；点「忽略」则记住不再重复打扰；
4. 工单踩坑反哺：先失败/回滚、后重试成功的工单自动沉淀为项目级避坑经验（project_lessons.json），下次再给该项目派活时自动带给施工 Agent。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import os
import re
import threading
import time
import urllib.request
import uuid
from typing import Any

from open_jarvis.brain import memory, skills
from open_jarvis.config import get_api_key, get_data_dir, load_config, now_local

_LOCK = threading.RLock()


def _proposals_path() -> str:
    return os.path.join(get_data_dir(), "skill_proposals.json")


def _lessons_path() -> str:
    return os.path.join(get_data_dir(), "project_lessons.json")


def _state_path() -> str:
    return os.path.join(get_data_dir(), "evolution_state.json")


def _tool_traces_path() -> str:
    return os.path.join(get_data_dir(), "tool_traces.jsonl")


def _evolution_log_path() -> str:
    d = os.path.join(get_data_dir(), "logs")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "evolution.log")


def log_evolution_event(msg: str) -> None:
    """记录自进化调度与异常日志，避免静默失败。"""
    try:
        clean = re.sub(r"[\r\n]+", " ", str(msg or ""))[:500]
        line = f"{_now_str()} {clean}\n"
        with _LOCK:
            with open(_evolution_log_path(), "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def record_tool_trace(
    tools_used: list[str],
    user_hint: str,
    *,
    outcome_summary: str = "",
) -> dict[str, Any]:
    """记录成功完成的多步工具调用链（自动脱敏、滚动保留 80 条），供自进化提炼可复用工作流。"""
    cleaned_tools = [re.sub(r"[^a-zA-Z0-9_.:-]", "", str(t or "")) for t in (tools_used or []) if str(t or "").strip()]
    if len(cleaned_tools) < 2:
        return {"ok": False, "skipped": True}
    entry = {
        "ts": _now_str(),
        "tools": cleaned_tools[:12],
        "user_hint": memory.redact_secrets(str(user_hint or "")).replace("\n", " ").strip()[:160],
        "outcome": memory.redact_secrets(str(outcome_summary or "")).replace("\n", " ").strip()[:140],
    }
    p = _tool_traces_path()
    with _LOCK:
        lines: list[str] = []
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    lines = [ln for ln in f.read().splitlines() if ln.strip()]
            except Exception:
                lines = []
        lines.append(json.dumps(entry, ensure_ascii=False))
        lines = lines[-80:]
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, p)
    return {"ok": True, "entry": entry}


def load_recent_tool_traces(*, limit: int = 20) -> list[dict[str, Any]]:
    p = _tool_traces_path()
    if not os.path.isfile(p):
        return []
    out: list[dict[str, Any]] = []
    try:
        with open(p, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    item = json.loads(ln)
                    if isinstance(item, dict) and item.get("tools"):
                        out.append(item)
                except Exception:
                    continue
    except Exception:
        return []
    return out[-max(1, limit):]


def should_run_evolution_catchup(*, now_dt: Any | None = None) -> bool:
    """判断今天是否错过了夜间 23:00 复盘（如电脑休眠导致停跑），需开机补跑一次。"""
    dt = now_dt or now_local()
    today_str = dt.strftime("%Y-%m-%d")
    state = _read_json(_state_path(), {})
    if not isinstance(state, dict):
        return True
    last_attempt = str(state.get("last_attempt_date") or "").strip()
    last_run_at = str(state.get("last_run_at") or "").strip()
    last_run_date = last_run_at[:10] if len(last_run_at) >= 10 else ""
    if last_attempt == today_str or last_run_date == today_str:
        return False
    # 距上次成功不足 18 小时时不急着补跑（避免刚在昨夜 23:00 跑完、次日早上又重复跑）
    if last_run_at:
        try:
            from datetime import datetime
            prev_dt = datetime.strptime(last_run_at[:16], "%Y-%m-%d %H:%M")
            if (dt.replace(tzinfo=None) - prev_dt).total_seconds() < 18 * 3600:
                return False
        except Exception:
            pass
    return True


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_json(path: str, default: Any) -> Any:
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _now_str() -> str:
    return now_local().strftime("%Y-%m-%d %H:%M")


# ----------------------------------------------------------------------
# 技能进化提案队列（skill_proposals.json）
# ----------------------------------------------------------------------

MAX_PENDING_PROPOSALS = 5
PROPOSAL_EXPIRE_DAYS = 14


def _parse_ts(ts_str: str) -> datetime | None:
    s = (ts_str or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            pass
    return None


def _prune_pending_proposals(items: list[dict[str, Any]], *, now_dt: datetime | None = None) -> tuple[list[dict[str, Any]], bool]:
    """清理超期（14天）与超额（仅保留最新 5 条）的待采纳提案，防止长期未看越积越多。"""
    now = now_dt or now_local().replace(tzinfo=None)
    cutoff = now - timedelta(days=PROPOSAL_EXPIRE_DAYS)
    changed = False
    active_indices: list[int] = []

    for idx, it in enumerate(items):
        if str(it.get("status") or "pending") != "pending":
            continue
        dt = _parse_ts(str(it.get("created_at") or ""))
        if dt is not None and dt < cutoff:
            it["status"] = "expired"
            it["resolved_at"] = _now_str()
            changed = True
        else:
            active_indices.append(idx)

    if len(active_indices) > MAX_PENDING_PROPOSALS:
        overflow = active_indices[:-MAX_PENDING_PROPOSALS]
        for idx in overflow:
            items[idx]["status"] = "expired"
            items[idx]["resolved_at"] = _now_str()
            changed = True

    return items, changed


def _load_proposals_raw(*, prune: bool = True) -> list[dict[str, Any]]:
    with _LOCK:
        d = _read_json(_proposals_path(), [])
        items = [x for x in d if isinstance(x, dict) and x.get("id")] if isinstance(d, list) else []
        if prune and items:
            items, changed = _prune_pending_proposals(items)
            if changed:
                _atomic_write_json(_proposals_path(), items[-50:])
        return items


def list_proposals(*, status: str = "pending") -> list[dict[str, Any]]:
    items = _load_proposals_raw()
    st = (status or "pending").strip().lower()
    if st != "all":
        items = [x for x in items if str(x.get("status") or "pending") == st]
    return list(reversed(items))


def add_proposal(
    *,
    action: str = "create",
    name: str,
    instructions: str,
    description: str = "",
    triggers: str = "",
    reason: str = "",
    target_skill_id: str = "",
    source: str = "auto_review",
) -> dict[str, Any]:
    clean_name = memory.redact_secrets((name or "").strip())[:60]
    clean_body = memory.redact_secrets((instructions or "").strip())[:2400]
    if not clean_name or not clean_body:
        return {"ok": False, "message": "提案名称或步骤为空"}
    if memory.detect_secret_reason(clean_name) or memory.detect_secret_reason(clean_body):
        return {"ok": False, "message": "检测到敏感凭据，已安全拦截不写入套路提案"}

    act = "refine" if (action or "").strip().lower() == "refine" else "create"
    clean_desc = memory.redact_secrets((description or "").strip())[:180] or clean_body.splitlines()[0].strip("- #*")[:80]
    clean_trig = memory.redact_secrets((triggers or "").strip())[:200]
    clean_reason = memory.redact_secrets((reason or "").strip())[:240]
    target_id = (target_skill_id or "").strip()

    with _LOCK:
        items = _load_proposals_raw()
        norm_name = re.sub(r"\s+", "", clean_name).lower()
        for ex in items:
            ex_name = re.sub(r"\s+", "", str(ex.get("name") or "")).lower()
            ex_st = str(ex.get("status") or "pending")
            if ex_name == norm_name and ex_st in ("pending", "dismissed"):
                return {"ok": True, "duplicate": True, "item": ex, "message": f"已存在同名提案（{ex_st}），跳过重复提醒"}

        item = {
            "id": "P" + uuid.uuid4().hex[:7],
            "action": act,
            "target_skill_id": target_id,
            "name": clean_name,
            "description": clean_desc,
            "triggers": clean_trig,
            "instructions": clean_body,
            "reason": clean_reason or ("从近期习惯提炼的新套路" if act == "create" else "根据近期纠偏优化已有套路"),
            "source": source or "auto_review",
            "status": "pending",
            "created_at": _now_str(),
            "resolved_at": "",
        }
        items.append(item)
        items, _ = _prune_pending_proposals(items)
        _atomic_write_json(_proposals_path(), items[-50:])
    return {"ok": True, "duplicate": False, "item": item, "message": f"已生成技能进化建议 [{item['id']}]：{clean_name}"}


def accept_proposal(proposal_id: str) -> dict[str, Any]:
    """一键采纳某条技能进化提案，自动写入/升级对应 Personal Skill。"""
    pid = (proposal_id or "").strip()
    with _LOCK:
        items = _load_proposals_raw()
        target = None
        for it in items:
            if it.get("id") == pid:
                target = it
                break
            if not pid and it.get("status") == "pending":
                target = it
        if not target:
            return {"ok": False, "message": f"未找到待采纳的进化建议 {pid or ''}".strip()}

        saved = skills.save_skill(
            name=str(target.get("name") or ""),
            description=str(target.get("description") or ""),
            triggers=str(target.get("triggers") or ""),
            instructions=str(target.get("instructions") or ""),
            skill_id=str(target.get("target_skill_id") or ""),
        )
        if not saved.get("ok"):
            return saved
        target["status"] = "accepted"
        target["resolved_at"] = _now_str()
        target["applied_skill_id"] = str(saved.get("id") or "")
        _atomic_write_json(_proposals_path(), items)

    act_lbl = "升级" if target.get("action") == "refine" else "新增"
    return {
        "ok": True,
        "skill_id": saved.get("id", ""),
        "proposal": target,
        "message": f"已采纳并{act_lbl}个人套路「{target['name']}」（以后命中触发词自动照做）。",
    }


def dismiss_proposal(proposal_id: str) -> dict[str, Any]:
    pid = (proposal_id or "").strip()
    if pid.lower() == "all":
        return dismiss_all_proposals()
    with _LOCK:
        items = _load_proposals_raw()
        for it in items:
            if it.get("id") == pid:
                it["status"] = "dismissed"
                it["resolved_at"] = _now_str()
                _atomic_write_json(_proposals_path(), items)
                return {"ok": True, "message": f"已忽略建议「{it.get('name')}」，后续不再重复提醒。"}
    return {"ok": False, "message": f"未找到建议 {pid}"}


def dismiss_all_proposals() -> dict[str, Any]:
    """一键忽略当前全部待采纳提案，且记录为已忽略不再重复打扰。"""
    with _LOCK:
        items = _load_proposals_raw(prune=False)
        cnt = 0
        ts = _now_str()
        for it in items:
            if str(it.get("status") or "pending") == "pending":
                it["status"] = "dismissed"
                it["resolved_at"] = ts
                cnt += 1
        if cnt > 0:
            _atomic_write_json(_proposals_path(), items[-50:])
    return {"ok": True, "dismissed_count": cnt, "message": f"已一键忽略 {cnt} 条待采纳建议。" if cnt else "当前没有待处理的建议。"}


# ----------------------------------------------------------------------
# 项目级工单避坑经验（project_lessons.json）
# ----------------------------------------------------------------------

def _load_lessons_raw() -> list[dict[str, Any]]:
    with _LOCK:
        d = _read_json(_lessons_path(), [])
        return [x for x in d if isinstance(x, dict) and x.get("id")] if isinstance(d, list) else []


def list_project_lessons(*, project_name: str = "") -> list[dict[str, Any]]:
    items = _load_lessons_raw()
    pn = (project_name or "").strip().lower()
    if pn:
        items = [x for x in items if str(x.get("project_name") or "").strip().lower() == pn]
    return list(reversed(items))


def add_project_lesson(project_name: str, lesson: str, *, ticket_id: str = "") -> dict[str, Any]:
    proj = (project_name or "").strip()[:60]
    text = memory.redact_secrets((lesson or "").strip())[:280]
    if not proj or not text:
        return {"ok": False, "message": "项目名或避坑经验为空"}
    if memory.detect_secret_reason(text):
        return {"ok": False, "message": "检测到敏感凭据，已跳过写入"}
    with _LOCK:
        items = _load_lessons_raw()
        fp = re.sub(r"\s+", "", text)[:40].lower()
        for ex in items:
            if str(ex.get("project_name") or "").lower() == proj.lower():
                ex_fp = re.sub(r"\s+", "", str(ex.get("lesson") or ""))[:40].lower()
                if ex_fp == fp:
                    return {"ok": True, "duplicate": True, "item": ex}
        item = {
            "id": "L" + uuid.uuid4().hex[:7],
            "project_name": proj,
            "lesson": text,
            "ticket_id": (ticket_id or "").strip(),
            "created_at": _now_str(),
        }
        items.append(item)
        _atomic_write_json(_lessons_path(), items[-80:])
    return {"ok": True, "duplicate": False, "item": item}


def delete_project_lesson(lesson_id: str) -> dict[str, Any]:
    lid = (lesson_id or "").strip()
    with _LOCK:
        items = _load_lessons_raw()
        kept = [x for x in items if x.get("id") != lid]
        if len(kept) == len(items):
            return {"ok": False, "message": f"未找到避坑记录 {lid}"}
        _atomic_write_json(_lessons_path(), kept)
    return {"ok": True, "message": f"已删除避坑经验 {lid}"}


def build_project_lessons_prompt(project_name: str, *, max_items: int = 5) -> str:
    """为控制塔施工 Agent 自动注入该项目的历史踩坑与避坑经验。"""
    sub = list_project_lessons(project_name=project_name)[:max_items]
    if not sub:
        return ""
    lines = [f"\n【项目「{project_name}」历史避坑经验（自进化沉淀，务必遵守避免重踩）】"]
    for it in sub:
        lines.append(f"- {it['lesson']}" + (f"（来源工单 {it['ticket_id']}）" if it.get("ticket_id") else ""))
    return "\n".join(lines) + "\n"


def _call_evolution_llm(system_prompt: str, user_prompt: str, *, timeout: int = 35) -> tuple[bool, str]:
    cfg = load_config()
    ai = cfg.get("ai") or {}
    key = get_api_key(cfg)
    if not key:
        return False, "未配置 API Key"
    api_base = str(ai.get("api_base") or "https://open.bigmodel.cn/api/coding/paas/v4").rstrip("/")
    model = str(ai.get("model") or "glm-5.4")
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.2,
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
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
        txt = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        return bool(txt), txt
    except Exception as exc:
        return False, str(exc)


def learn_from_ticket(ticket: dict[str, Any]) -> dict[str, Any]:
    """工单自学习：既提炼“遇阻重试修好”的避坑经验，也提炼“一次顺利改动通过门禁”的高效复用做法。"""
    if not isinstance(ticket, dict) or ticket.get("status") != "done":
        return {"ok": False, "skipped": True}
    if ticket.get("mode") in ("research", "write"):
        return {"ok": False, "skipped": True}
    proj = str(ticket.get("project_name") or "").strip()
    if not proj:
        return {"ok": False, "skipped": True}

    rounds = list(ticket.get("rounds") or [])
    had_bump = len(rounds) >= 2 or any(int(r.get("rc", 0) or 0) != 0 for r in rounds)
    changed_files = list(ticket.get("changed_files") or [])
    clean_edit_success = (not had_bump) and ticket.get("mode") in ("edit", "plan_then_edit") and len(changed_files) > 0
    if not had_bump and not clean_edit_success:
        return {"ok": False, "skipped": True, "reason": "single_clean_pass"}

    tid = str(ticket.get("id") or "")
    round_lines = [
        f"- 第{i+1}轮 ({r.get('agent', '')}/{r.get('phase', '')}, rc={r.get('rc', 0)}): {str(r.get('summary') or '')[:220]}"
        for i, r in enumerate(rounds[-4:])
    ]
    if had_bump:
        ctx = f"项目：{proj}\n任务：{str(ticket.get('task') or '')[:300]}\n各轮经过：\n" + "\n".join(round_lines)
        sys_msg = (
            "你是工程复盘提炼器。根据这次“先遇阻/重试、最终修好”的工单经过，用 1 句话（不超过 80 字）提炼一条给后续施工 Agent 的具体避坑经验；"
            "严禁包含任何密码、Token 或空话。如无明确可复用经验，只回复 SKIP。"
        )
    else:
        cf_txt = ", ".join(str(x) for x in changed_files[:8])
        ctx = (
            f"项目：{proj}\n任务：{str(ticket.get('task') or '')[:300]}\n"
            f"一次通过改动文件：{cf_txt}\n总结：{str(ticket.get('result_summary') or '')[:260]}"
        )
        sys_msg = (
            "你是工程复盘提炼器。根据这次“一次改完并通过校验门禁”的成功工单，用 1 句话（不超过 80 字）提炼可复用的项目经验"
            "（如关键入口文件、验证方式或固定改法）；严禁空话、复述需求或含敏感凭据。若无跨任务复用价值，只回复 SKIP。"
        )

    lesson_txt = ""
    ok_llm, out = _call_evolution_llm(sys_msg, ctx, timeout=20)
    if ok_llm and out and "SKIP" not in out.upper():
        lesson_txt = re.sub(r"\s+", " ", out).strip().strip("-• ")[:180]
    elif (not ok_llm) and had_bump:
        # 仅遇阻重试场景保留零延迟规则兜底，避免给单次成功工单塞低价值废话
        final_sum = str(ticket.get("result_summary") or "").splitlines()[0].strip()[:120]
        if final_sum:
            lesson_txt = f"多轮重试修通要点（{ticket.get('agent', '')}）：{final_sum}"

    if not lesson_txt:
        return {"ok": False, "skipped": True}
    return add_project_lesson(proj, lesson_txt, ticket_id=tid)


# ----------------------------------------------------------------------
# 周期自进化复盘（每日日记 + 近期工单 -> 技能进化提案）
# ----------------------------------------------------------------------

def _collect_recent_evidence(*, days: int = 3) -> tuple[str, str]:
    """收集最近几天的对话日记片段与近期工单记录，并返回 (evidence_text, fingerprint)。"""
    parts: list[str] = []
    ddir = memory.daily_dir()
    if os.path.isdir(ddir):
        fns = sorted([f for f in os.listdir(ddir) if f.endswith(".md")], reverse=True)[:max(1, days)]
        for fn in fns:
            try:
                with open(os.path.join(ddir, fn), encoding="utf-8") as f:
                    txt = f.read().strip()
                if txt:
                    parts.append(f"### 日记 {fn}\n{txt[-2200:]}")
            except Exception:
                continue

    try:
        from open_jarvis.hub import control_tower
        tks = control_tower.list_tickets(limit=8)
        tk_lines = []
        for t in tks:
            if t.get("status") in ("done", "failed", "rolled_back"):
                tk_lines.append(
                    f"- [{t.get('status')}] {t.get('project_name')}/{t.get('agent')} ({t.get('mode')}): "
                    f"{str(t.get('title') or '')} -> {str(t.get('result_summary') or '')[:140]}"
                )
        if tk_lines:
            parts.append("### 近期工单记录\n" + "\n".join(tk_lines))
    except Exception:
        pass

    traces = load_recent_tool_traces(limit=15)
    if traces:
        tr_lines = [
            f"- [{t.get('ts', '')}] {' → '.join(t.get('tools') or [])} | 任务：{str(t.get('user_hint') or '')[:80]}"
            for t in traces
        ]
        parts.append("### 近期成功多步工具链轨迹\n" + "\n".join(tr_lines))

    merged = "\n\n".join(parts).strip()
    fp = hashlib.sha256(merged.encode("utf-8", errors="ignore")).hexdigest()[:24] if merged else ""
    return merged[:7000], fp


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    s = (raw or "").strip()
    if not s:
        return None
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", s)
    if m:
        s = m.group(1)
    else:
        i, j = s.find("{"), s.rfind("}")
        if i >= 0 and j > i:
            s = s[i:j + 1]
    try:
        d = json.loads(s)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def get_evolution_overview() -> dict[str, Any]:
    state = _read_json(_state_path(), {})
    all_p = _load_proposals_raw()
    pending = [x for x in all_p if x.get("status") == "pending"]
    accepted_cnt = sum(1 for x in all_p if x.get("status") == "accepted")
    lessons = list_project_lessons()
    return {
        "ok": True,
        "pending_proposals": list(reversed(pending)),
        "pending_count": len(pending),
        "accepted_count": accepted_cnt,
        "project_lessons": lessons[:20],
        "state": state if isinstance(state, dict) else {},
    }


def run_evolution_cycle(*, force: bool = False) -> dict[str, Any]:
    """执行一次自进化复盘：无新对话/工单时 0 Token 直接跳过；发现高价值可复用套路则生成待采纳建议。"""
    today_str = now_local().strftime("%Y-%m-%d")
    prev_state = _read_json(_state_path(), {})
    if not isinstance(prev_state, dict):
        prev_state = {}

    evidence, fp = _collect_recent_evidence(days=3)
    if not evidence:
        prev_state["last_attempt_date"] = today_str
        _atomic_write_json(_state_path(), prev_state)
        return {"ok": True, "skipped": True, "created": 0, "message": "近期暂无新对话或工单可复盘。"}

    if not force and prev_state.get("last_fingerprint") == fp:
        prev_state["last_attempt_date"] = today_str
        _atomic_write_json(_state_path(), prev_state)
        return {"ok": True, "skipped": True, "created": 0, "message": "距上次进化复盘暂无新变化（0 Token 跳过）。"}

    cur_skills = skills.list_skills()
    sk_brief = "\n".join(
        f"- id={s['id']} | 名称={s['name']} | 触发词={s.get('triggers_text', '')} | 简介={s.get('description', '')}"
        for s in cur_skills[:20]
    ) or "（暂无已有套路）"

    sys_prompt = (
        "你是个人 AI 助理的「自进化复盘器」。你要从主人最近几天的对话日记和工单记录中，判断是否值得提炼新的可复用个人套路（Personal Skill），或升级已有套路、沉淀项目避坑经验。\n"
        "严格原则：\n"
        "1. 宁缺毋滥！偶发闲聊、一次性查询绝对不要生成套路，只有主人反复做、明确纠偏过输出风格/流程、或可长期复用的工作流才提炼；\n"
        "2. 严禁写入任何密码、API Key、验证码或隐私凭据；\n"
        "3. 严格返回合法 JSON 对象（不要额外解释）：\n"
        "{\n"
        '  "proposals": [\n'
        "    {\n"
        '      "action": "create 或 refine",\n'
        '      "target_skill_id": "refine 时填已有 skill id，create 留空",\n'
        '      "name": "简洁套路名",\n'
        '      "description": "一句话简介",\n'
        '      "triggers": "逗号分隔触发词",\n'
        '      "instructions": "编号清晰的可执行步骤",\n'
        '      "reason": "为何建议此进化（引用观察到的习惯/纠偏）"\n'
        "    }\n"
        "  ],\n"
        '  "project_lessons": [\n'
        '    {"project_name": "项目名", "lesson": "一句具体避坑经验"}\n'
        "  ]\n"
        "}\n"
        "最多输出 2 条 proposals 和 2 条 project_lessons；如果没有高价值发现，数组留空 []。"
    )
    user_prompt = f"【已有个人套路】\n{sk_brief}\n\n【最近 3 天对话日记与工单】\n{evidence}"

    ok_llm, raw = _call_evolution_llm(sys_prompt, user_prompt, timeout=45)
    if not ok_llm:
        err_msg = f"自进化复盘调用模型失败：{raw}"
        prev_state["last_attempt_date"] = today_str
        prev_state["last_error"] = err_msg[:240]
        _atomic_write_json(_state_path(), prev_state)
        log_evolution_event(err_msg)
        return {"ok": False, "created": 0, "message": err_msg}

    parsed = _extract_json_obj(raw)
    if not parsed:
        err_msg = "模型返回未解析出有效进化建议 JSON"
        prev_state["last_attempt_date"] = today_str
        prev_state["last_error"] = err_msg
        _atomic_write_json(_state_path(), prev_state)
        log_evolution_event(err_msg)
        return {"ok": False, "created": 0, "message": err_msg}

    new_proposals: list[dict[str, Any]] = []
    for p in (parsed.get("proposals") or [])[:2]:
        if not isinstance(p, dict):
            continue
        res_p = add_proposal(
            action=str(p.get("action") or "create"),
            target_skill_id=str(p.get("target_skill_id") or ""),
            name=str(p.get("name") or ""),
            description=str(p.get("description") or ""),
            triggers=str(p.get("triggers") or ""),
            instructions=str(p.get("instructions") or ""),
            reason=str(p.get("reason") or ""),
            source="nightly_evolution" if not force else "manual_evolution",
        )
        if res_p.get("ok") and not res_p.get("duplicate"):
            new_proposals.append(res_p["item"])

    new_lessons = 0
    for ls in (parsed.get("project_lessons") or [])[:2]:
        if not isinstance(ls, dict):
            continue
        res_l = add_project_lesson(str(ls.get("project_name") or ""), str(ls.get("lesson") or ""))
        if res_l.get("ok") and not res_l.get("duplicate"):
            new_lessons += 1

    state_data = {
        "last_run_at": _now_str(),
        "last_attempt_date": today_str,
        "last_fingerprint": fp,
        "last_created_proposals": len(new_proposals),
        "last_created_lessons": new_lessons,
        "last_error": "",
    }
    _atomic_write_json(_state_path(), state_data)
    log_evolution_event(f"复盘完成：proposals={len(new_proposals)}, lessons={new_lessons}")

    if new_proposals:
        try:
            from open_jarvis.hub import notifier
            names = "、".join(f"「{x['name']}」" for x in new_proposals)
            notifier.notify_text(
                f"🧬 发现 {len(new_proposals)} 条技能进化建议",
                f"复盘近期对话后，提炼出新的套路建议：{names}。可到「三层记忆与套路 → 个人套路」一键采纳生效。",
                event_kind="evolution",
                async_channels=True,
            )
        except Exception:
            pass

    if not new_proposals and not new_lessons:
        msg = "复盘完成，近期习惯已覆盖，暂无需新增或修改套路。"
    else:
        msg = f"自进化复盘完成：新生成 {len(new_proposals)} 条技能进化建议、{new_lessons} 条项目避坑经验。"
    return {
        "ok": True,
        "skipped": False,
        "created": len(new_proposals),
        "created_lessons": new_lessons,
        "proposals": new_proposals,
        "message": msg,
    }
