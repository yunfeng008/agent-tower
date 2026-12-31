"""可选个人微信机器人（wx_bot HTTP API）连接器，支持本机直连与云端经 Tailscale 桥接。"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode
from typing import Any

from open_jarvis.config import load_config

_STATUS_LOCK = threading.RLock()
_STATUS_CACHE_TS = 0.0
_STATUS_CACHE_VAL: dict[str, Any] | None = None
_STATUS_TTL_SEC = 30.0


def invalidate_status_cache() -> None:
    global _STATUS_CACHE_TS, _STATUS_CACHE_VAL
    with _STATUS_LOCK:
        _STATUS_CACHE_TS = 0.0
        _STATUS_CACHE_VAL = None


def _base_url() -> tuple[bool, str, float]:
    cfg = load_config()
    if cfg.get("mode") == "cloud":
        br = cfg.get("cloud_bridge") or {}
        if br.get("enabled") and (br.get("mac_wxbot_url") or br.get("mac_hub_url")):
            return True, str(br.get("mac_wxbot_url") or br.get("mac_hub_url")).rstrip("/"), float(br.get("probe_timeout_sec") or 2) + 3
        return False, "", 3.0
    wx = (cfg.get("connectors") or {}).get("wx_bot") or {}
    if not wx.get("enabled"):
        return False, "", 3.0
    return True, str(wx.get("base_url") or "http://127.0.0.1:8096").rstrip("/"), 5.0


def _req_json(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout_override: float | None = None,
) -> tuple[bool, Any]:
    cfg = load_config()
    # 云端模式优先经已鉴权的 Mac 控制塔桥接转发至 Mac 本机 127.0.0.1:8096（无需把 wx_bot 暴露到 0.0.0.0）
    if cfg.get("mode") == "cloud":
        br = cfg.get("cloud_bridge") or {}
        if br.get("enabled") and str(br.get("mac_hub_url") or "").strip():
            hub_base = str(br["mac_hub_url"]).rstrip("/")
            hdrs = {"Content-Type": "application/json"}
            if br.get("bridge_token"):
                hdrs["Authorization"] = f"Bearer {br['bridge_token']}"
            body = json.dumps(
                {"method": method.upper(), "path": path, "payload": payload},
                ensure_ascii=False,
            ).encode("utf-8")
            req = urllib.request.Request(hub_base + "/api/jarvis/wxbot/proxy", data=body, headers=hdrs, method="POST")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base_to = max(6.0, float(br.get("probe_timeout_sec") or 2) + 5.0)
            timeout = max(base_to, float(timeout_override)) if timeout_override else base_to
            try:
                with opener.open(req, timeout=timeout) as resp:
                    wrap = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(wrap, dict) and "ok" in wrap:
                    if wrap.get("ok"):
                        return True, wrap.get("data")
                    return False, str(wrap.get("error") or wrap.get("message") or "wx_bot 桥接调用失败")
            except Exception as exc:
                return False, f"微信机器人桥接失败（Mac 可能休眠或未启动）：{exc}"

    ok, base, timeout = _base_url()
    if not ok:
        return False, "未启用微信机器人连接器（或当前为云端离线模式）。"
    if timeout_override is not None:
        timeout = max(float(timeout), float(timeout_override))
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw_err = exc.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw_err) if raw_err.startswith("{") else {}
            detail = str(parsed.get("error") or parsed.get("message") or raw_err)[:200]
        except Exception:
            detail = str(exc)
        return False, f"微信机器人拒绝请求（HTTP {exc.code}）：{detail or exc.reason}"
    except Exception as exc:
        return False, f"微信机器人连接失败（Mac 可能休眠或未启动）：{exc}"


def get_status(*, force: bool = False) -> dict[str, Any]:
    global _STATUS_CACHE_TS, _STATUS_CACHE_VAL
    if not force:
        with _STATUS_LOCK:
            if _STATUS_CACHE_VAL is not None and (time.time() - _STATUS_CACHE_TS) < _STATUS_TTL_SEC:
                return dict(_STATUS_CACHE_VAL)
    ok, data = _req_json("GET", "/status")
    if not ok or not isinstance(data, dict):
        res = {"enabled": _base_url()[0], "running": False, "allowed_chats": [], "error": str(data)}
    else:
        res = {"enabled": True, "running": True, **data}
    with _STATUS_LOCK:
        _STATUS_CACHE_TS = time.time()
        _STATUS_CACHE_VAL = dict(res)
    return res


def _strip_group_suffix(name: str) -> str:
    return re.sub(r"(的?微信群|微信群|的群|群)$", "", (name or "").strip()).strip()


def resolve_chat_name(chat_hint: str, allowed_chats: list[str] | None = None) -> tuple[bool, str, str]:
    """将口语群名（如「家人群」）对齐到 wx_bot 白名单中的真实群名（如「家人」）。"""
    raw = (chat_hint or "").strip()
    if not raw:
        return False, "", "未指定目标微信群名。"
    chats = list(allowed_chats) if allowed_chats is not None else list(get_status().get("allowed_chats") or [])
    if not chats:
        return True, raw, ""

    # 1. 精确命中
    if raw in chats:
        return True, raw, ""

    # 2. 去掉常见“群/微信群”后缀后精确命中
    stripped = _strip_group_suffix(raw)
    if stripped:
        for c in chats:
            if c == stripped or _strip_group_suffix(c) == stripped:
                return True, c, ""

    # 3. 大小写无关的唯一子串命中
    low = (stripped or raw).lower()
    hits = [c for c in chats if low in c.lower() or c.lower() in low]
    if len(hits) == 1:
        return True, hits[0], ""
    if len(hits) > 1:
        return False, "", f"群名「{raw}」匹配到多个白名单群（{'、'.join(hits)}），请明确指定哪一个。"

    return False, "", f"「{raw}」不在微信机器人白名单内（当前白名单群：{'、'.join(chats)}）。"


def _is_within_hours(ts_str: str, hours: float) -> bool:
    """过滤超出近 N 小时的历史群消息（兼容 YYYY-MM-DD HH:MM / MM-DD HH:MM，自动处理跨年）。"""
    if hours <= 0:
        return True
    s = (ts_str or "").strip()
    if not s:
        return True
    from datetime import datetime, timedelta
    now = datetime.now()
    parsed = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            parsed = datetime.strptime(s[:19], fmt)
            break
        except Exception:
            pass
    if parsed is None:
        m = re.match(r"^(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})", s)
        if m:
            try:
                parsed = datetime(now.year, int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
                if parsed > now + timedelta(days=2):
                    parsed = parsed.replace(year=now.year - 1)
            except Exception:
                parsed = None
    if parsed is None:
        return True
    return (now - parsed).total_seconds() <= hours * 3600.0


def read_group_messages(
    chat_name: str,
    sender: str = "",
    limit: int = 80,
    hours: float = 0.0,
    since: str = "",
    until: str = "",
) -> str:
    """读取白名单微信群聊天记录：优先查 wx_bot 永久 SQLite 归档，旧版自动回退 /memory。"""
    ok_name, resolved, err = resolve_chat_name(chat_name)
    if not ok_name:
        return err

    lim = max(1, min(500, int(limit or 80)))
    eff_since = (since or "").strip()
    if not eff_since and hours > 0:
        eff_since = f"{max(1, int(round(hours)))}h"

    # 1. 优先走永久归档接口 /archive/history（不受 200 条滑窗限制，含后台窗口 OCR 补录）
    arch_params: dict[str, str] = {"chat": resolved, "limit": str(lim)}
    if sender.strip():
        arch_params["sender"] = sender.strip()
    if eff_since:
        arch_params["since"] = eff_since
    if (until or "").strip():
        arch_params["until"] = until.strip()

    ok_arch, arch_data = _req_json("GET", f"/archive/history?{urlencode(arch_params)}")
    if ok_arch and isinstance(arch_data, dict) and arch_data.get("ok"):
        items = arch_data.get("items") or []
        if not items:
            if eff_since:
                return f"「{resolved}」群在 {eff_since} 至今暂无归档消息。"
            return f"「{resolved}」群暂无归档聊天记录。"
        lines = []
        for e in items[-lim:]:
            ts_val = str(e.get("timestamp") or "")
            content = str(e.get("content") or "").strip()
            if content:
                tag = "[主人]" if e.get("is_self") and not e.get("is_bot") else ("[助手]" if e.get("is_bot") else "")
                lines.append(f"[{ts_val}] {e.get('sender', '未知')}{tag}: {content}")
        if lines:
            return "\n".join(lines)

    # 2. 兼容旧版 wx_bot：回退 /memory 内存滑窗
    q = urlencode({"chat": resolved, "limit": str(lim), "sender": sender})
    ok, data = _req_json("GET", f"/memory?{q}")
    if not ok or not isinstance(data, dict):
        return str(data)
    items = data.get("items") or []
    if not items:
        return f"「{resolved}」群暂无旁听聊天记录。"
    lines = []
    for e in items[-lim:]:
        ts_val = str(e.get("timestamp") or "")
        if hours > 0 and not _is_within_hours(ts_val, hours):
            continue
        content = str(e.get("content") or "").strip()
        if content:
            lines.append(f"[{ts_val}] {e.get('sender', '未知')}: {content}")
    if not lines:
        return f"「{resolved}」群近 {int(hours)} 小时内暂无新消息。" if hours > 0 else f"「{resolved}」群暂无记录。"
    return "\n".join(lines)


def list_archived_chats() -> str:
    """列出 wx_bot 永久归档库中所有群聊及消息数统计。"""
    ok, data = _req_json("GET", "/archive/chats")
    if not ok or not isinstance(data, dict):
        return str(data)
    chats = data.get("chats") or []
    if not chats:
        return "微信永久归档库中暂无群聊记录。"
    lines = [
        f"- {c.get('chat_name', '')}：共 {c.get('count', 0)} 条（{c.get('first_timestamp', '')} ~ {c.get('last_timestamp', '')}）"
        for c in chats
    ]
    return "已归档微信群清单：\n" + "\n".join(lines)


def search_group_messages(
    query: str = "",
    chat_name: str = "",
    sender: str = "",
    since: str = "",
    until: str = "",
    limit: int = 40,
) -> str:
    """全文检索 wx_bot 永久聊天归档（支持按群名、关键词、发言人、时间范围）。"""
    resolved_chat = ""
    if (chat_name or "").strip():
        ok_name, resolved_chat, err = resolve_chat_name(chat_name)
        if not ok_name:
            return err

    params: dict[str, str] = {"limit": str(max(1, min(200, int(limit or 40))))}
    if (query or "").strip():
        params["q"] = query.strip()
    if resolved_chat:
        params["chat"] = resolved_chat
    if (sender or "").strip():
        params["sender"] = sender.strip()
    if (since or "").strip():
        params["since"] = since.strip()
    if (until or "").strip():
        params["until"] = until.strip()

    ok, data = _req_json("GET", f"/archive/search?{urlencode(params)}", timeout_override=10.0)
    if not ok or not isinstance(data, dict):
        return str(data)
    items = data.get("items") or []
    if not items:
        scope = f"「{resolved_chat}」群" if resolved_chat else "全部归档微信群"
        kw = f"包含「{query.strip()}」的" if (query or "").strip() else ""
        return f"在{scope}中未检索到{kw}历史记录。"

    # 按时间正序展示，便于模型直接理解上下文因果
    lines = []
    for e in reversed(items):
        tag = "[主人]" if e.get("is_self") and not e.get("is_bot") else ("[助手]" if e.get("is_bot") else "")
        lines.append(f"[{e.get('timestamp', '')}] ({e.get('chat_name', '')}) {e.get('sender', '未知')}{tag}: {e.get('content', '')}")
    return f"检索命中 {len(lines)} 条微信归档记录：\n" + "\n".join(lines)


def summarize_group_messages(
    chat_name: str,
    since: str = "today",
    until: str = "",
    query: str = "",
    limit: int = 300,
) -> str:
    """调用 wx_bot 对指定微信群某时间段的归档聊天记录生成结构化总结。"""
    ok_name, resolved, err = resolve_chat_name(chat_name)
    if not ok_name:
        return err

    payload: dict[str, Any] = {
        "chat": resolved,
        "since": (since or "today").strip() or "today",
        "limit": max(10, min(1000, int(limit or 300))),
    }
    if (until or "").strip():
        payload["until"] = until.strip()
    if (query or "").strip():
        payload["query"] = query.strip()

    ok, data = _req_json("POST", "/archive/summarize", payload, timeout_override=45.0)
    if not ok or not isinstance(data, dict):
        return str(data)
    if not data.get("ok"):
        return str(data.get("error") or "微信群总结失败")
    summary = str(data.get("summary") or "").strip()
    count = int(data.get("count") or 0)
    first_ts = str(data.get("first_timestamp") or "")
    last_ts = str(data.get("last_timestamp") or "")
    header = (
        f"【微信群「{resolved}」总结｜共 {count} 条（{first_ts} ~ {last_ts}）】\n"
        if count > 0 and first_ts
        else f"【微信群「{resolved}」总结】\n"
    )
    return header + summary


def send_wechat(
    chat_name: str,
    message: str,
    at_users: list[str] | None = None,
    at_all: bool = False,
) -> dict[str, Any]:
    """向 wx_bot 白名单会话发送消息并返回结构化结果（供通知器与内部工具统一调用）。"""
    ok_name, resolved, err = resolve_chat_name(chat_name)
    if not ok_name:
        return {"ok": False, "status": "blocked", "chat_name": chat_name, "message": f"安全拦截：{err}"}
    ok, res = _req_json(
        "POST",
        "/send",
        {
            "chat_name": resolved,
            "text": message,
            "at_users": at_users or [],
            "at_all": at_all,
            "skip_prefix": True,
            "timeout_sec": 14.0,
        },
        timeout_override=18.0,
    )
    if not ok:
        return {"ok": False, "status": "request_error", "chat_name": resolved, "message": str(res)}
    if isinstance(res, dict) and res.get("ok"):
        status = str(res.get("status") or "sent")
        detail = str(res.get("detail") or res.get("message") or "").strip()
        if status == "screen_locked":
            return {
                "ok": False,
                "status": status,
                "chat_name": resolved,
                "message": f"发送未执行（Mac 屏幕已锁定或屏保中，已拦截防误报）：{detail or '请解锁屏幕后重试'}",
            }
        if status == "screen_recording_denied":
            return {
                "ok": False,
                "status": status,
                "chat_name": resolved,
                "message": f"发送未确认（缺少 macOS「屏幕录制」权限）：{detail or '请在系统设置→屏幕录制勾选 WxBot 并重启'}",
            }
        if res.get("verified") is False:
            return {
                "ok": False,
                "status": status or "unverified",
                "chat_name": resolved,
                "message": f"发送未通过回查校验（{status or 'unverified'}）：{detail or '请检查微信窗口状态'}",
            }
        return {
            "ok": True,
            "status": status,
            "chat_name": resolved,
            "message": f"已发送并回查确认，发往「{resolved}」：{message[:80]}",
        }
    if isinstance(res, dict):
        detail = str(res.get("detail") or res.get("error") or res.get("message") or res)
        return {"ok": False, "status": "failed", "chat_name": resolved, "message": f"发送失败：{detail}"}
    return {"ok": False, "status": "rejected", "chat_name": resolved, "message": f"发送被拒：{res}"}


def send_group_message(chat_name: str, message: str, at_users: list[str] | None = None, at_all: bool = False) -> str:
    return str(send_wechat(chat_name, message, at_users=at_users, at_all=at_all).get("message") or "")


def pause_or_resume(action: str) -> str:
    act = action.strip().lower()
    if act not in ("pause", "resume"):
        return "仅支持 pause 或 resume。"
    ok, res = _req_json("POST", f"/{act}", {})
    if not ok:
        return str(res)
    if isinstance(res, dict) and res.get("ok"):
        return "微信机器人已暂停。" if act == "pause" else "微信机器人已恢复运行。"
    return f"操作失败：{res}"
