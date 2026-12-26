"""通用邮箱（QQ / 163 / Gmail / 企业邮箱 IMAP）与 GitHub 轻量连接器及统一连接器状态汇总。

纯 Python 3.9+ 标准库实现（imaplib + email + urllib），零第三方依赖：
- 凭据仅保存在 gitignored 的 local/data/connectors.json（权限 0600），绝不返回前端明文；
- 支持一键连通性测试、获取最近未读/收件箱摘要、按关键词搜索邮件、查看 GitHub 通知与仓库动态。
"""

from __future__ import annotations

import email
from email.header import decode_header
import imaplib
import json
import os
import re
import threading
import urllib.request
from typing import Any

from open_jarvis.config import get_data_dir, load_config, now_local

_LOCK = threading.RLock()

EMAIL_PRESETS: dict[str, dict[str, Any]] = {
    "qq": {"label": "QQ 邮箱", "host": "imap.qq.com", "port": 993},
    "163": {"label": "163 邮箱", "host": "imap.163.com", "port": 993},
    "gmail": {"label": "Gmail", "host": "imap.gmail.com", "port": 993},
    "exmail": {"label": "腾讯企业邮", "host": "imap.exmail.qq.com", "port": 993},
    "custom": {"label": "自定义 IMAP", "host": "", "port": 993},
}


def _store_path() -> str:
    return os.path.join(get_data_dir(), "connectors.json")


def _load_store() -> dict[str, Any]:
    p = _store_path()
    with _LOCK:
        if not os.path.isfile(p):
            return {}
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}


def _save_store(data: dict[str, Any]) -> None:
    p = _store_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with _LOCK:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, p)


def _mask_email(addr: str) -> str:
    s = (addr or "").strip()
    if "@" not in s:
        return s[:2] + "***" if len(s) > 2 else s
    name, dom = s.split("@", 1)
    if len(name) <= 2:
        return f"{name[:1]}***@{dom}"
    return f"{name[:2]}***{name[-1:]}@{dom}"


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except Exception:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return re.sub(r"\s+", " ", "".join(parts)).strip()


# ----------------------------------------------------------------------
# 邮箱 IMAP 连接器（QQ / 163 / Gmail / 企业邮箱通用）
# ----------------------------------------------------------------------

def is_email_configured() -> bool:
    em = _load_store().get("email") or {}
    return bool(isinstance(em, dict) and em.get("enabled") and em.get("host") and em.get("username") and em.get("password"))


def _connect_imap(em: dict[str, Any], timeout: int = 12) -> imaplib.IMAP4_SSL:
    host = str(em.get("host") or "").strip()
    port = int(em.get("port") or 993)
    user = str(em.get("username") or "").strip()
    pwd = str(em.get("password") or "").strip()
    conn = imaplib.IMAP4_SSL(host, port, timeout=timeout)
    conn.login(user, pwd)
    return conn


def save_email_config(
    *,
    provider: str = "qq",
    host: str = "",
    port: int = 993,
    username: str = "",
    password: str = "",
    test_conn: bool = True,
) -> dict[str, Any]:
    prov = (provider or "qq").strip().lower()
    preset = EMAIL_PRESETS.get(prov) or EMAIL_PRESETS["custom"]
    final_host = (host or "").strip() or str(preset.get("host") or "")
    final_port = int(port or preset.get("port") or 993)
    user = (username or "").strip()
    pwd = (password or "").strip()

    store = _load_store()
    old_em = store.get("email") if isinstance(store.get("email"), dict) else {}
    if not pwd and old_em.get("password"):
        pwd = str(old_em["password"])
    if not final_host or not user or not pwd:
        return {"ok": False, "message": "请填写完整的邮箱地址、IMAP 服务器与授权码"}

    candidate = {
        "enabled": True,
        "provider": prov,
        "host": final_host,
        "port": final_port,
        "username": user,
        "password": pwd,
        "updated_at": now_local().strftime("%Y-%m-%d %H:%M"),
    }
    unread_cnt = 0
    if test_conn:
        try:
            conn = _connect_imap(candidate, timeout=12)
            try:
                conn.select("INBOX", readonly=True)
                typ, data = conn.search(None, "UNSEEN")
                if typ == "OK" and data and data[0]:
                    unread_cnt = len(data[0].split())
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
        except Exception as exc:
            return {"ok": False, "message": f"邮箱登录验证失败（请确认已开启 IMAP 并使用授权码而非登录密码）：{exc}"}

    store["email"] = candidate
    _save_store(store)
    return {
        "ok": True,
        "unread_count": unread_cnt,
        "message": f"邮箱 {_mask_email(user)} 已连接成功（当前未读 {unread_cnt} 封）！",
    }


def disconnect_email() -> dict[str, Any]:
    store = _load_store()
    if "email" in store:
        del store["email"]
        _save_store(store)
    return {"ok": True, "message": "已断开邮箱连接"}


def list_recent_emails(*, limit: int = 8, unread_only: bool = False, keyword: str = "") -> str:
    em = _load_store().get("email") or {}
    if not is_email_configured():
        return "尚未连接邮箱，请在「设置 → 连接器」中配置 QQ 邮箱或其它 IMAP 邮箱。"
    lim = max(1, min(int(limit or 8), 20))
    kw = (keyword or "").strip().lower()
    try:
        conn = _connect_imap(em, timeout=12)
        try:
            conn.select("INBOX", readonly=True)
            criteria = "UNSEEN" if unread_only else "ALL"
            typ, data = conn.search(None, criteria)
            if typ != "OK" or not data or not data[0]:
                return "收件箱暂无符合条件的邮件。"
            ids = data[0].split()
            # 按最新倒序抓取（若带关键词则多扫描最近 35 封）
            scan_n = 35 if kw else lim
            picked = list(reversed(ids[-scan_n:]))
            rows: list[str] = []
            for mid in picked:
                typ_f, msg_data = conn.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])")
                if typ_f != "OK" or not msg_data:
                    continue
                raw_hdr = b""
                for part in msg_data:
                    if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                        raw_hdr += bytes(part[1])
                msg = email.message_from_bytes(raw_hdr)
                subj = _decode_mime_header(msg.get("Subject")) or "（无主题）"
                sender = _decode_mime_header(msg.get("From"))[:48]
                date_s = _decode_mime_header(msg.get("Date"))[:28]
                if kw and kw not in f"{subj} {sender}".lower():
                    continue
                rows.append(f"- {subj}（发件人：{sender} · {date_s}）")
                if len(rows) >= lim:
                    break
            if not rows:
                return f"最近邮件中未找到包含「{keyword}」的主题或发件人。" if kw else "收件箱暂无邮件。"
            tag = "未读邮件" if unread_only else (f"匹配「{keyword}」的邮件" if kw else "最新邮件")
            return f"邮箱（{_mask_email(str(em.get('username') or ''))}）{tag}：\n" + "\n".join(rows)
        finally:
            try:
                conn.logout()
            except Exception:
                pass
    except Exception as exc:
        return f"读取邮箱失败：{exc}"


# ----------------------------------------------------------------------
# GitHub 连接器（Personal Access Token，纯 REST API）
# ----------------------------------------------------------------------

def is_github_configured() -> bool:
    gh = _load_store().get("github") or {}
    return bool(isinstance(gh, dict) and gh.get("enabled") and gh.get("token"))


def _gh_api_get(path: str, token: str, timeout: int = 10) -> tuple[bool, Any]:
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Open-Jarvis/0.1",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return False, str(exc)


def save_github_config(*, token: str, test_conn: bool = True) -> dict[str, Any]:
    tok = (token or "").strip()
    if not tok:
        return {"ok": False, "message": "请提供 GitHub Personal Access Token"}
    login = ""
    public_repos = 0
    if test_conn:
        ok, res = _gh_api_get("/user", tok, timeout=10)
        if not ok or not isinstance(res, dict) or not res.get("login"):
            return {"ok": False, "message": f"GitHub Token 验证失败：{res}"}
        login = str(res.get("login") or "")
        public_repos = int(res.get("public_repos") or 0)

    store = _load_store()
    store["github"] = {
        "enabled": True,
        "token": tok,
        "login": login,
        "public_repos": public_repos,
        "updated_at": now_local().strftime("%Y-%m-%d %H:%M"),
    }
    _save_store(store)
    return {"ok": True, "login": login, "message": f"GitHub @{login or 'user'} 已连接成功！"}


def disconnect_github() -> dict[str, Any]:
    store = _load_store()
    if "github" in store:
        del store["github"]
        _save_store(store)
    return {"ok": True, "message": "已断开 GitHub 连接"}


def list_github_summary(*, kind: str = "notifications", limit: int = 8) -> str:
    gh = _load_store().get("github") or {}
    if not is_github_configured():
        return "尚未连接 GitHub，请在「设置 → 连接器」中填入 Personal Access Token。"
    tok = str(gh.get("token") or "")
    lim = max(1, min(int(limit or 8), 20))
    if kind == "repos":
        ok, data = _gh_api_get(f"/user/repos?sort=updated&per_page={lim}", tok)
        if not ok or not isinstance(data, list):
            return f"查询 GitHub 仓库失败：{data}"
        if not data:
            return "当前 GitHub 账号下暂无仓库。"
        lines = [
            f"- {r.get('full_name')}（★{r.get('stargazers_count', 0)} · {r.get('language') or 'Docs'} · 更新于 {str(r.get('updated_at') or '')[:10]}）"
            for r in data[:lim]
        ]
        return "最近活跃 GitHub 仓库：\n" + "\n".join(lines)

    ok, data = _gh_api_get(f"/notifications?per_page={lim}", tok)
    if not ok or not isinstance(data, list):
        return f"读取 GitHub 通知失败：{data}"
    if not data:
        return "GitHub 当前没有未读通知。"
    lines = []
    for n in data[:lim]:
        repo = (n.get("repository") or {}).get("full_name") or ""
        subj = n.get("subject") or {}
        lines.append(f"- [{repo}] ({subj.get('type', '')}) {subj.get('title', '')}")
    return "GitHub 未读通知：\n" + "\n".join(lines)


# ----------------------------------------------------------------------
# 统一连接器面板状态汇总（已连接 / 可连接）
# ----------------------------------------------------------------------

def get_connectors_overview() -> dict[str, Any]:
    """实时汇总所有内置与外部连接器状态，供「设置 → 连接器」分组展示（绝不泄露密钥）。"""
    from open_jarvis.connectors import apple, mcp_client, wecom, wxbot
    from open_jarvis.hub import registry, scheduler, web_push
    from open_jarvis.kb import engine as kb_engine

    cfg = load_config()
    store = _load_store()
    connected: list[dict[str, Any]] = []
    available: list[dict[str, Any]] = []

    def _put(item: dict[str, Any]) -> None:
        if item.get("connected"):
            connected.append(item)
        else:
            available.append(item)

    # 1. Apple 日历与提醒事项
    ap_ok = apple.is_available()
    ap_note = "经 Mac 桥接实时同步" if cfg.get("mode") == "cloud" else "Mac 本机原生直连"
    _put({
        "id": "apple_calendar",
        "name": "Apple 日历",
        "icon": "📅",
        "category": "你的设备",
        "connected": ap_ok,
        "configurable": False,
        "detail": ap_note if ap_ok else "需开启 Mac 桥接或运行在 macOS",
    })
    _put({
        "id": "apple_reminders",
        "name": "Apple 提醒事项",
        "icon": "☑️",
        "category": "你的设备",
        "connected": ap_ok,
        "configurable": False,
        "detail": (ap_note + "（同步 iPhone 原生提醒）") if ap_ok else "需开启 Mac 桥接或运行在 macOS",
    })

    # 2. 家里 Mac 多 Agent 控制塔
    ags = registry.list_agents_public(force=False)
    online_ags = [a["id"] for a in ags if a.get("available")]
    _put({
        "id": "mac_control_tower",
        "name": "多 Agent 代码控制塔",
        "icon": "💻",
        "category": "你的设备",
        "connected": len(online_ags) > 0,
        "configurable": False,
        "detail": f"{len(online_ags)} 个智能体就绪（{', '.join(online_ags[:4])}{'…' if len(online_ags) > 4 else ''}）" if online_ags else "家里 Mac 离线或未检测到 CLI",
    })

    # 3. 本地知识库与素材库
    kbs = kb_engine.list_knowledge_bases()
    total_docs = sum(int(k.get("doc_count") or 0) for k in kbs)
    _put({
        "id": "knowledge_base",
        "name": "本地知识库与素材库",
        "icon": "📚",
        "category": "你的设备",
        "connected": len(kbs) > 0,
        "configurable": False,
        "detail": f"已挂载 {len(kbs)} 个知识库 · 共 {total_docs} 篇文档" if kbs else "尚未挂载知识库",
    })

    # 4. iPhone 系统锁屏推送 (Web Push)
    wp_st = web_push.get_public_status()
    wp_cnt = int(wp_st.get("subscription_count") or 0)
    _put({
        "id": "web_push",
        "name": "iPhone 锁屏推送",
        "icon": "🔔",
        "category": "消息渠道",
        "connected": wp_cnt > 0,
        "configurable": False,
        "action_hint": "push",
        "detail": f"已绑定 {wp_cnt} 台设备（关掉应用也能弹锁屏通知）" if wp_cnt > 0 else "点击设置页「开启推送」即可绑定当前手机",
    })

    # 5. 企业微信推送
    br_on = bool(cfg.get("mode") == "cloud" and (cfg.get("cloud_bridge") or {}).get("enabled"))
    wecom_on = wecom.is_enabled(cfg) or bool(((cfg.get("notifications") or {}).get("wecom_webhook") or {}).get("enabled")) or br_on
    _put({
        "id": "wecom",
        "name": "企业微信通知",
        "icon": "💼",
        "category": "消息渠道",
        "connected": wecom_on,
        "configurable": False,
        "detail": "经 Mac 桥接代发企微通报" if (br_on and not wecom.is_enabled(cfg)) else ("已启用本机企微通道" if wecom_on else "未配置"),
    })

    # 6. 微信机器人 wx_bot
    wx_st = wxbot.get_status()
    _put({
        "id": "wx_bot",
        "name": "微信机器人 (wx_bot)",
        "icon": "💬",
        "category": "消息渠道",
        "connected": bool(wx_st.get("running")),
        "configurable": False,
        "detail": f"在线（白名单 {len(wx_st.get('allowed_chats') or [])} 个群）" if wx_st.get("running") else ("已配置但当前离线" if wx_st.get("enabled") else "未启用"),
    })

    # 7. 邮箱（QQ / 163 / Gmail / 企业邮箱 · 可在设置页直接连接）
    em = store.get("email") if isinstance(store.get("email"), dict) else {}
    em_ok = is_email_configured()
    _put({
        "id": "email_imap",
        "name": "邮箱 (QQ / 163 / Gmail)",
        "icon": "✉️",
        "category": "外部服务",
        "connected": em_ok,
        "configurable": True,
        "provider": str(em.get("provider") or "qq"),
        "host": str(em.get("host") or ""),
        "port": int(em.get("port") or 993),
        "account": _mask_email(str(em.get("username") or "")) if em_ok else "",
        "detail": f"已连接 {_mask_email(str(em.get('username') or ''))}（支持查未读/搜邮件/进早报）" if em_ok else "支持 QQ 邮箱授权码、163、Gmail 及企业邮箱",
    })

    # 8. GitHub（可在设置页直接连接）
    gh = store.get("github") if isinstance(store.get("github"), dict) else {}
    gh_ok = is_github_configured()
    _put({
        "id": "github",
        "name": "GitHub",
        "icon": "🐙",
        "category": "外部服务",
        "connected": gh_ok,
        "configurable": True,
        "account": ("@" + str(gh.get("login") or "")) if gh_ok and gh.get("login") else "",
        "detail": f"已连接 @{gh.get('login') or 'user'}（可查未读通知与仓库动态）" if gh_ok else "填入只读 Token 即可查 Issue / PR / 仓库动态",
    })

    # 9. 标准 MCP 外部服务（已连接项 + 始终常驻的「新增自定义 MCP」入口）
    mcp_servers = mcp_client.list_mcp_servers_public()
    for srv in mcp_servers:
        tcnt = int(srv.get("tool_count") or 0)
        preview = "、".join(srv.get("tools_preview") or [])
        _put({
            "id": f"mcp_srv_{srv['id']}",
            "mcp_id": srv["id"],
            "kind": "mcp",
            "name": f"MCP · {srv['name']}",
            "icon": "🧩",
            "category": "MCP 扩展",
            "connected": bool(srv.get("enabled", True)),
            "configurable": True,
            "url": srv.get("url", ""),
            "tool_count": tcnt,
            "tools_preview": srv.get("tools_preview") or [],
            "detail": f"已挂载 {tcnt} 个工具" + (f"（{preview}{'…' if tcnt > 6 else ''}）" if preview else f" · {srv.get('url', '')}"),
        })
    available.append({
        "id": "custom_mcp",
        "name": "自定义 MCP 服务 (标准协议)",
        "icon": "🔌",
        "category": "MCP 扩展",
        "connected": False,
        "configurable": True,
        "detail": "接入任意 Streamable HTTP MCP Server（Notion / Linear / 飞书 / 自建工具）",
    })

    sched_cnt = sum(1 for x in scheduler.list_schedules() if x.get("enabled", True))
    return {
        "ok": True,
        "mode": str(cfg.get("mode") or "local"),
        "bridge_enabled": bool((cfg.get("cloud_bridge") or {}).get("enabled")),
        "connected_count": len(connected),
        "available_count": len(available),
        "active_schedules": sched_cnt,
        "connected": connected,
        "available": available,
    }
