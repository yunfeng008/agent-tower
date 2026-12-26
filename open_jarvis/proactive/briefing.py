"""每日早报生成器（并发采集天气 + 待办 + 日历 + 工单 -> 口语播报稿 + 语音缓存）。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from typing import Any

from open_jarvis.brain import memory, tools
from open_jarvis.config import get_data_dir, load_profile, now_local
from open_jarvis.connectors import apple, hub_connectors, wxbot
from open_jarvis.hub import control_tower
from open_jarvis.proactive import ops_sentinel
from open_jarvis.voice import engine as voice_engine


def _brief_dir() -> str:
    d = os.path.join(get_data_dir(), "briefings")
    os.makedirs(d, exist_ok=True)
    return d


def _today_path(period: str = "morning") -> str:
    p = (period or "morning").strip().lower()
    suffix = ".evening.json" if p == "evening" else ".json"
    return os.path.join(_brief_dir(), f"{now_local().strftime('%Y-%m-%d')}{suffix}")


def get_today_briefing(period: str = "morning") -> dict[str, Any]:
    p = _today_path(period)
    if not os.path.isfile(p):
        return {"ok": True, "exists": False, "date": now_local().strftime("%Y-%m-%d"), "period": period}
    try:
        d = json.load(open(p, encoding="utf-8"))
        return {"ok": True, "exists": True, "period": period, **d}
    except Exception as exc:
        return {"ok": False, "exists": False, "period": period, "error": str(exc)}


def _gather_recent_wechat_24h() -> str:
    """采集白名单微信群近 24 小时新消息摘要，严格过滤 24 小时前旧消息防重复播报。"""
    try:
        st = wxbot.get_status()
        if not st.get("running"):
            return ""
        chats = list(st.get("allowed_chats") or [])[:4]
        parts: list[str] = []
        for ch in chats:
            txt = wxbot.read_group_messages(ch, limit=12, hours=24.0)
            if txt and "暂无新消息" not in txt and "暂无旁听" not in txt and "不在微信机器人白名单" not in txt:
                parts.append(f"【{ch}】\n" + "\n".join(txt.splitlines()[-5:]))
        return "\n".join(parts)[:700]
    except Exception:
        return ""


def generate_briefing(*, force: bool = False, period: str = "morning") -> dict[str, Any]:
    p_norm = "evening" if (period or "").strip().lower() in ("evening", "night", "晚报", "晚间") else "morning"
    if not force:
        cached = get_today_briefing(p_norm)
        if cached.get("exists") and cached.get("text"):
            return cached

    prof = load_profile()
    # 简报生成前自动对账：若长期记忆 todo 关联的工单已进入 done/cancelled 终态，自动销账避免重复播报
    try:
        memory.reconcile_todos_with_tickets(control_tower.list_tickets(limit=100))
    except Exception:
        pass
    with ThreadPoolExecutor(max_workers=7) as pool:
        f_weather = pool.submit(tools.get_weather, str(prof.get("default_city") or "北京"))
        f_todos = pool.submit(lambda: "\n".join(f"- {it['content']}" for it in memory.list_memories(category="todo", include_done=False)[-8:]) or "暂无待办")
        f_cal = pool.submit(apple.list_calendar_events, 2) if apple.is_available() else None
        f_rem = pool.submit(apple.list_reminders, 8) if apple.is_available() else None
        f_mail = pool.submit(hub_connectors.list_recent_emails, limit=5, unread_only=True) if hub_connectors.is_email_configured() else None
        f_tk = pool.submit(control_tower.build_tickets_prompt_brief)
        f_wx = pool.submit(_gather_recent_wechat_24h)
        f_ops = pool.submit(lambda: ops_sentinel.run_ops_check(notify=False, run_guard=False))
        blocks = [
            f"【天气】\n{f_weather.result()}",
            f"【长期记忆待办】\n{f_todos.result()}",
            f"【Apple 日历（近 2 天）】\n{f_cal.result() if f_cal else '未接入日历'}",
            f"【Apple 提醒事项】\n{f_rem.result() if f_rem else '未接入提醒事项'}",
            f"【工单】\n{f_tk.result() or '暂无近期工单'}",
        ]
        if f_mail:
            blocks.append(f"【邮箱未读摘要】\n{f_mail.result()}")
        wx_recent = f_wx.result()
        if wx_recent:
            blocks.append(f"【近 24 小时微信群动态】\n{wx_recent}")
        ops_res = f_ops.result()
        if not ops_res.get("ok"):
            blocks.append(f"【运维哨兵异常】\n{ops_res.get('summary', '')}")

    if p_norm == "evening":
        prompt = (
            f"今天是 {now_local(prof).strftime('%Y年%m月%d日')} 晚间。请根据以下真实素材为{prof.get('owner_name', '主人')}播报一份轻松凝练的晚间复盘简报"
            "（200~300 字自然口语，绝不用 Markdown 符号：重点回顾今日进展、提醒尚未收尾的待办和明日日程，最后一句温暖收尾）：\n\n"
            + "\n\n".join(blocks)
        )
        sys_role = f"你是私人管家{prof.get('assistant_name', '贾维斯')}，用自然口语播报晚间复盘简报。"
    else:
        prompt = (
            f"今天是 {now_local(prof).strftime('%Y年%m月%d日')}。请根据以下真实素材为{prof.get('owner_name', '主人')}播报一份简洁温暖的晨间早报"
            "（200~320 字自然口语，绝不用 Markdown 符号）：\n\n" + "\n\n".join(blocks)
        )
        sys_role = f"你是私人管家{prof.get('assistant_name', '贾维斯')}，用自然口语播报晨间早报。"

    ok, text = tools.run_chat_with_tools([
        {"role": "system", "content": sys_role},
        {"role": "user", "content": prompt},
    ], max_rounds=0)
    if not ok or not text:
        text = "\n".join(blocks)

    fn, eng = voice_engine.synthesize_tts(text)
    payload = {
        "date": now_local(prof).strftime("%Y-%m-%d"),
        "period": p_norm,
        "generated_at": now_local(prof).strftime("%H:%M:%S"),
        "text": text,
        "audio_url": (f"/api/jarvis/audio/{fn}" if fn else ""),
        "engine": eng,
    }
    with open(_today_path(p_norm), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return {"ok": True, "exists": True, **payload}
