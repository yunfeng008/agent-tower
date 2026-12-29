"""轻量事件驱动引擎（Webhook / Cron 规则路由 + 同主题事件合并 Coalescing）。

参考事件驱动 Agent 调度最佳实践，用纯 Python 3.9+ 标准库实现：
1. 规则匹配：读取 local/events.json，根据 source / event_type / 关键词匹配目标项目与执行模式；
2. 同主题合并：同一 subject_key 若已有未完结工单（排队/执行/待审批），自动并入该工单并写审计账本，
   防止告警风暴连环建单、浪费 Token；
3. 内置零依赖 Cron 调度器：支持标准 5 段表达式（分 时 日 月 周），可定时触发早报或巡检工单。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any

from open_jarvis.config import get_local_dir, load_config, now_local
from open_jarvis.hub import control_tower, notifier


def _events_file() -> str:
    return os.path.join(get_local_dir(), "events.json")


def load_event_rules() -> list[dict[str, Any]]:
    """读取用户私有事件规则（local/events.json；不存在时返回空列表）。"""
    fp = _events_file()
    if not os.path.isfile(fp):
        return []
    try:
        with open(fp, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("rules"), list):
            return [r for r in data["rules"] if isinstance(r, dict)]
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
    except Exception:
        pass
    return []


def match_event_rule(event: dict[str, Any], rules: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any] | None, str]:
    """按顺序匹配第一条启用的 webhook/事件规则。"""
    source = str(event.get("source") or "webhook").strip().lower()
    ev_type = str(event.get("event_type") or event.get("type") or "").strip().lower()
    hay = f"{event.get('title', '')} {event.get('summary', '')} {event.get('body', '')}".lower()

    for rule in (rules if rules is not None else load_event_rules()):
        if not rule.get("enabled", True):
            continue
        if str(rule.get("trigger") or "webhook").lower() != "webhook":
            continue
        m = rule.get("match") or {}
        if not isinstance(m, dict):
            m = {}
        r_src = str(m.get("source") or "").strip().lower()
        if r_src and r_src != "*" and r_src != source:
            continue
        r_type = str(m.get("event_type") or "").strip().lower()
        if r_type and r_type != "*" and r_type != ev_type:
            continue
        kws = m.get("contains") or []
        if isinstance(kws, str):
            kws = [kws]
        if kws and not any(str(k).lower() in hay for k in kws if str(k).strip()):
            continue
        rid = str(rule.get("id") or rule.get("name") or "unnamed")
        return rule, f"命中规则 {rid}（source={source or '*'}, event_type={ev_type or '*'}）"
    return None, "未命中自定义事件规则"


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return ""


def _render_task(template: str, event: dict[str, Any]) -> str:
    ctx = _SafeFormatDict({
        "source": str(event.get("source") or "webhook"),
        "event_type": str(event.get("event_type") or event.get("type") or "event"),
        "title": str(event.get("title") or ""),
        "summary": str(event.get("summary") or event.get("body") or ""),
        "body": str(event.get("body") or event.get("summary") or ""),
        "url": str(event.get("url") or ""),
        "project": str(event.get("project") or event.get("project_hint") or ""),
    })
    if template.strip():
        try:
            return template.format_map(ctx).strip()
        except Exception:
            pass
    parts = [p for p in [ctx["title"], ctx["summary"], ctx["url"]] if p]
    return "\n".join(parts).strip() or "收到外部事件，请只读排查相关日志与代码状态。"


def ingest_event(event: dict[str, Any]) -> dict[str, Any]:
    """统一事件接入入口：规则匹配 → 同主题合并检查 → 建单或追加合并。"""
    if not isinstance(event, dict):
        return {"ok": False, "message": "事件负载必须为 JSON 对象"}

    source = str(event.get("source") or "webhook").strip()
    rule, reason = match_event_rule(event)

    # 允许外部调用显式指定 project_hint + task，也允许完全由规则模板驱动
    if rule:
        project_hint = str(event.get("project") or event.get("project_hint") or rule.get("project") or "").strip()
        mode = str(rule.get("mode") or event.get("mode") or "plan_then_edit").strip()
        agent = str(rule.get("agent") or event.get("agent") or "auto").strip()
        task = _render_task(str(rule.get("task_template") or ""), event)
        rule_id = str(rule.get("id") or rule.get("name") or "")
        subj_tpl = str(rule.get("subject_key") or "{source}:{project}:{rule_id}")
        subject_key = str(event.get("subject_key") or "").strip() or subj_tpl.format_map(
            _SafeFormatDict({"source": source, "project": project_hint, "rule_id": rule_id, "title": str(event.get("title") or "")[:32]})
        )
    else:
        project_hint = str(event.get("project") or event.get("project_hint") or "").strip()
        mode = str(event.get("mode") or "read").strip()
        agent = str(event.get("agent") or "auto").strip()
        task = str(event.get("task") or "").strip() or _render_task("", event)
        rule_id = ""
        subject_key = str(event.get("subject_key") or "").strip() or (f"{source}:{project_hint}" if project_hint else "")

    if not project_hint and not rule:
        return {"ok": False, "ignored": True, "message": f"{reason}，且请求未指定 project，已安全忽略。"}

    # 同主题事件合并（Coalescing）：若同一 subject_key 已有活动工单，则合并而不重复建单
    if subject_key:
        brief = f"[{source}] {str(event.get('title') or task[:80])}"
        merged = control_tower.merge_event_into_ticket(
            subject_key=subject_key,
            event_summary=brief,
            source=source,
            raw_detail=task[:400],
        )
        if merged is not None:
            return {
                "ok": True,
                "coalesced": True,
                "ticket": merged,
                "message": f"同主题事件已合并到活动工单 {merged['id']}（累计合并 {len(merged.get('merged_events') or [])} 条），避免重复消耗 Token。",
            }

    res = control_tower.submit_ticket(
        task=task,
        project_hint=project_hint,
        mode=mode,
        agent=agent,
        source=f"event:{source}",
        subject_key=subject_key,
        rule_id=rule_id,
    )
    res["rule_reason"] = reason
    return res


def _match_cron_field(field: str, value: int, min_v: int, max_v: int) -> bool:
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "*":
            return True
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = max(1, int(step_s))
            except ValueError:
                continue
            if base == "*":
                if (value - min_v) % step == 0:
                    return True
            elif "-" in base:
                a_s, b_s = base.split("-", 1)
                try:
                    a, b = int(a_s), int(b_s)
                    if a <= value <= b and (value - a) % step == 0:
                        return True
                except ValueError:
                    continue
        elif "-" in part:
            a_s, b_s = part.split("-", 1)
            try:
                if int(a_s) <= value <= int(b_s):
                    return True
            except ValueError:
                continue
        else:
            try:
                num = int(part)
                # 支持周日写成 7 或 0
                if max_v == 6 and num == 7:
                    num = 0
                if value == num:
                    return True
            except ValueError:
                continue
    return False


def cron_matches(expr: str, dt: datetime) -> bool:
    """检查标准 5 段 Cron 表达式（分 时 日 月 周，周日=0）是否命中指定时间。"""
    parts = (expr or "").strip().split()
    if len(parts) != 5:
        return False
    # Python weekday(): 周一=0..周日=6 -> 转标准 cron 周日=0, 周一=1..周六=6
    cron_dow = (dt.weekday() + 1) % 7
    return (
        _match_cron_field(parts[0], dt.minute, 0, 59)
        and _match_cron_field(parts[1], dt.hour, 0, 23)
        and _match_cron_field(parts[2], dt.day, 1, 31)
        and _match_cron_field(parts[3], dt.month, 1, 12)
        and _match_cron_field(parts[4], cron_dow, 0, 6)
    )


_CRON_STARTED = False
_CRON_LOCK = threading.Lock()


def _run_cron_rule(rule: dict[str, Any]) -> None:
    action = str(rule.get("action") or "ticket").strip().lower()
    if action == "briefing":
        from open_jarvis.proactive import briefing
        res = briefing.generate_briefing(force=True)
        txt = str(res.get("text") or "").strip()
        if txt:
            notifier.notify_text("今日主动早报", txt, event_kind="briefing")
        return

    event = {
        "source": "cron",
        "event_type": str(rule.get("id") or "schedule"),
        "title": str(rule.get("name") or rule.get("id") or "定时巡检"),
        "summary": str(rule.get("task_template") or "执行定时巡检"),
        "project_hint": str(rule.get("project") or ""),
        "mode": str(rule.get("mode") or "read"),
        "agent": str(rule.get("agent") or "auto"),
        "subject_key": str(rule.get("subject_key") or f"cron:{rule.get('id') or rule.get('project') or 'default'}"),
    }
    ingest_event(event)


def start_cron_scheduler() -> bool:
    """启动轻量后台 Cron 调度线程（纯标准库，每 30 秒检查一次，防同分钟重复触发）。"""
    global _CRON_STARTED
    cfg = load_config()
    if not (cfg.get("events") or {}).get("cron_enabled", True):
        return False
    with _CRON_LOCK:
        if _CRON_STARTED:
            return False
        _CRON_STARTED = True

    last_fired: dict[str, str] = {}

    def _loop() -> None:
        while True:
            try:
                now = now_local()
                minute_key = now.strftime("%Y-%m-%d %H:%M")
                for idx, rule in enumerate(load_event_rules()):
                    if not rule.get("enabled", True):
                        continue
                    if str(rule.get("trigger") or "").lower() != "cron":
                        continue
                    expr = str(rule.get("cron") or "").strip()
                    rid = str(rule.get("id") or f"cron-{idx}")
                    if expr and last_fired.get(rid) != minute_key and cron_matches(expr, now):
                        last_fired[rid] = minute_key
                        threading.Thread(target=_run_cron_rule, args=(rule,), daemon=True).start()

                # 计划提醒、07:30 自动早报与网页变更盯盘
                from open_jarvis.hub import scheduler as _sched
                _sched.tick_due_tasks(now=now, last_fired=last_fired)

                # 内置三层记忆后台整理（每小时增量提炼 + 每晚 23:00 复盘，无新对话时 0 Token 直接跳过）
                mem_cfg = (load_config().get("memory") or {})
                if mem_cfg.get("auto_distill_enabled", True):
                    h_cron = str(mem_cfg.get("hourly_cron") or "5 * * * *").strip()
                    n_cron = str(mem_cfg.get("nightly_cron") or "0 23 * * *").strip()
                    if h_cron and last_fired.get("__mem_hourly__") != minute_key and cron_matches(h_cron, now):
                        last_fired["__mem_hourly__"] = minute_key
                        from open_jarvis.brain import memory as _mem
                        threading.Thread(target=_mem.distill_recent_dialogs, kwargs={"mode": "hourly"}, daemon=True).start()
                    if n_cron and last_fired.get("__mem_nightly__") != minute_key and cron_matches(n_cron, now):
                        last_fired["__mem_nightly__"] = minute_key
                        def _nightly_distill_and_evolve() -> None:
                            from open_jarvis.brain import evolution as _evo, memory as _mem
                            try:
                                _mem.distill_recent_dialogs(mode="nightly")
                            except Exception as exc:
                                _evo.log_evolution_event(f"夜间记忆复盘异常：{exc}")
                            try:
                                _evo.run_evolution_cycle(force=False)
                            except Exception as exc:
                                _evo.log_evolution_event(f"夜间自进化复盘异常：{exc}")
                        threading.Thread(target=_nightly_distill_and_evolve, daemon=True, name="oj-nightly-evolve").start()
                    else:
                        # 错过 23:00（如电脑休眠）时，次日启动/轮询自动补跑一次（每天最多一次，无新内容 0 Token 跳过）
                        today_key = now.strftime("%Y-%m-%d")
                        if last_fired.get("__evo_catchup__") != today_key:
                            from open_jarvis.brain import evolution as _evo
                            if _evo.should_run_evolution_catchup(now_dt=now):
                                last_fired["__evo_catchup__"] = today_key
                                def _catchup_evolve() -> None:
                                    try:
                                        _evo.log_evolution_event("检测到错过夜间复盘窗口，触发自动补跑")
                                        _evo.run_evolution_cycle(force=False)
                                    except Exception as exc:
                                        _evo.log_evolution_event(f"补跑自进化异常：{exc}")
                                threading.Thread(target=_catchup_evolve, daemon=True, name="oj-evolve-catchup").start()
            except Exception:
                pass
            time.sleep(30)

    threading.Thread(target=_loop, daemon=True, name="open-jarvis-cron").start()
    return True
