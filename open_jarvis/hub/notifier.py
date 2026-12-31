"""多通道审批通知与双向文本批复器（企业微信 / 飞书 / 钉钉 / wx_bot / 自定义 Webhook）。

纯 Python 3.9+ 标准库实现，零第三方依赖：
- 当控制塔工单进入 awaiting_approval（零 Token 挂起）、done、failed、rolled_back 时，
  按 local/config.json 的 notifications 配置自动推送卡片/摘要。
- 支持通过自然语言或快捷指令（如“同意 T1206-xxxx”“拒绝 T1206-xxxx”“回滚 T1206-xxxx”）
  快速解析审批决策并唤醒休眠工单。
"""

from __future__ import annotations

import json
import re
import threading
import urllib.request
from typing import Any

from open_jarvis.config import load_config, load_profile


def _post_json(url: str, payload: dict[str, Any], timeout: int = 8) -> tuple[bool, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Open-Jarvis/0.1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")[:200]
            return 200 <= resp.status < 300, body
    except Exception as exc:
        return False, str(exc)


def _truncate_sentence_safe(text: str, limit: int = 520) -> str:
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    best = max(cut.rfind("。"), cut.rfind("！"), cut.rfind("？"), cut.rfind("\n"), cut.rfind("；"))
    if best >= int(limit * 0.45):
        return cut[:best + 1].strip()
    return cut.rstrip("，,、：: ") + "…"


_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_API_KEY_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{16,}")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)((?:password|passwd|pwd|api[_-]?key|secret|token|密码|口令)\s*(?:[:=：]|是)\s*)([^\s，。；;,\"']{4,})"
)
_BANK_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)")
_CN_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")


def _is_luhn_card(raw: str) -> bool:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not (16 <= len(digits) <= 19):
        return False
    total = 0
    alt = False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def redact_notification_text(text: str) -> str:
    """推送到外部 IM / Web Push 前自动脱敏高危凭据与隐私（避免明文命令片段外泄）。"""
    out = str(text or "")
    if not out:
        return ""
    out = _PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", out)
    out = _API_KEY_RE.sub("[REDACTED_API_KEY]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED_TOKEN]", out)
    out = _SECRET_ASSIGN_RE.sub(r"\1[REDACTED]", out)
    out = _BANK_CARD_RE.sub(
        lambda m: (lambda d: f"{d[:4]}****{d[-4:]}")("".join(c for c in m.group(0) if c.isdigit()))
        if _is_luhn_card(m.group(0))
        else m.group(0),
        out,
    )
    out = _CN_PHONE_RE.sub(r"\1****\2", out)
    return out


def short_ticket_id(ticket_id: str) -> str:
    """提取工单 4 位短编号（如 T1206-175001-a1b2 -> a1b2），方便手机端秒回。"""
    tid = str(ticket_id or "").strip()
    if "-" in tid:
        tail = tid.rsplit("-", 1)[-1].strip()
        if re.fullmatch(r"[0-9a-fA-F]{4,6}", tail):
            return tail.lower()
    return tid


def _format_ticket_card(ticket: dict[str, Any], event_kind: str, extra: str = "") -> tuple[str, str]:
    """生成通用的标题与 Markdown 正文，适配企微/飞书/钉钉/微信。"""
    prof = load_profile()
    asst = str(prof.get("assistant_name") or "贾维斯")
    tid = str(ticket.get("id") or "")
    sid = short_ticket_id(tid)
    proj = str(ticket.get("project_name") or "未指定项目")
    agent = str(ticket.get("agent") or "")
    status = str(ticket.get("status") or "")
    merged_cnt = len(ticket.get("merged_events") or [])
    merged_note = f"\n- 合并同类事件：{merged_cnt} 条" if merged_cnt else ""

    if event_kind == "awaiting_approval":
        title = f"[{asst}] 待你拍板 · #{sid}（{proj}）"
        prompt = _truncate_sentence_safe(str(ticket.get("approval_prompt") or ticket.get("result_summary") or ticket.get("title") or ""), 480)
        opts = [o for o in (ticket.get("approval_options") or []) if isinstance(o, dict)]
        opts_block = ""
        if opts:
            lines = [f"  - `{idx}`：{str(o.get('label') or o.get('key') or '').strip()}" for idx, o in enumerate(opts, 1)]
            opts_block = "- **可选方案**：\n" + "\n".join(lines) + "\n"
            reply_tip = f"直接回 `1`~`{len(opts)}` 选方案（或 `{sid} 1`），回 `0` 拒绝"
        else:
            reply_tip = f"直接回 `1`（或 `同意`）批准继续，回 `0`（或 `拒绝`）取消；多单可回 `同意 {sid}`"
        md = (
            f"### {title}\n"
            f"- **工单**：`{tid}` | **执行器**：`{agent}` | **阶段**：`{ticket.get('current_phase', '')}`\n"
            f"- **状态**：已挂起等待审批（**子进程已退出 · 零 Token 消耗**）{merged_note}\n"
            f"- **请拍板**：{prompt}\n"
            f"{opts_block}"
            f"- **快捷回复**：{reply_tip}"
        )
    elif event_kind == "done":
        title = f"[{asst}] 工单完成 · {tid}（{proj}）"
        summary = _truncate_sentence_safe(str(ticket.get("result_summary") or ""), 640)
        diff = str(ticket.get("diff_summary") or "")
        md = (
            f"### {title}\n"
            f"- **执行器**：`{agent}` | **耗时**：{ticket.get('elapsed_sec', 0)}s{merged_note}\n"
            + (f"- **文件变更**：{diff}\n" if diff else "")
            + f"- **结论**：{summary}\n"
            + (f"- **安全保障**：如需撤回可回复 `回滚 {tid}`" if ticket.get("snapshot_path") else "")
        )
    elif event_kind == "rolled_back":
        title = f"[{asst}] 已自动回滚保护 · {tid}（{proj}）"
        md = (
            f"### {title}\n"
            f"- **执行器**：`{agent}` | **状态**：`{status}`\n"
            f"- **说明**：{_truncate_sentence_safe(str(ticket.get('result_summary') or extra), 480)}"
        )
    else:
        title = f"[{asst}] 工单通知({event_kind}) · {tid}（{proj}）"
        md = (
            f"### {title}\n"
            f"- **执行器**：`{agent}` | **状态**：`{status}`{merged_note}\n"
            f"- **详情**：{_truncate_sentence_safe(str(ticket.get('result_summary') or extra), 480)}"
        )
    return title, md


def _strip_markdown(text: str) -> str:
    """移除 Markdown 标题/粗体/反引号语法，同时保留 138****5678 这类脱敏星号。"""
    s = re.sub(r"(?m)^#{1,6}\s+", "", text or "")
    s = re.sub(r"\*\*([^\*\n]+?)\*\*", r"\1", s)
    return s.replace("`", "").strip()


def notify_text(
    title: str,
    markdown_body: str,
    *,
    event_kind: str = "info",
    raw_payload: dict[str, Any] | None = None,
    record_inbox: bool = True,
    async_channels: bool = False,
) -> list[dict[str, Any]]:
    """向所有已启用的通知通道发送文本/卡片通知，并写入应用内收件箱，返回各通道投递结果。"""
    if record_inbox:
        try:
            from open_jarvis.hub import scheduler
            scheduler.record_inbox_notice(title, markdown_body, kind=event_kind, extra=raw_payload)
        except Exception:
            pass

    if async_channels:
        threading.Thread(
            target=notify_text,
            args=(title, markdown_body),
            kwargs={"event_kind": event_kind, "raw_payload": raw_payload, "record_inbox": False, "async_channels": False},
            daemon=True,
            name="oj-notify-async",
        ).start()
        return [{"channel": "async_dispatched", "ok": True, "detail": "queued"}]

    # 统一在出站前对标题与正文脱敏（应用内收件箱仍保留原上下文供本人内网排查）
    title = redact_notification_text(title)
    markdown_body = redact_notification_text(markdown_body)

    cfg = load_config()
    ncfg = cfg.get("notifications") or {}
    if not isinstance(ncfg, dict):
        return []

    results: list[dict[str, Any]] = []

    # 0. iOS PWA / 浏览器原生系统级锁屏推送（Web Push · VAPID）
    try:
        from open_jarvis.hub import web_push
        if web_push.list_subscriptions():
            plain_push = _strip_markdown(markdown_body)
            wp_res = web_push.send_web_push(title, plain_push[:280], tag=event_kind or "open-jarvis")
            results.append({"channel": "web_push", "ok": bool(wp_res.get("ok")), "detail": str(wp_res.get("message") or "")[:120]})
    except Exception as exc:
        results.append({"channel": "web_push", "ok": False, "detail": str(exc)[:120]})

    # 1. 企业微信群机器人 Webhook
    wecom_url = str((ncfg.get("wecom_webhook") or {}).get("url") or "").strip() if isinstance(ncfg.get("wecom_webhook"), dict) else ""
    if wecom_url and (ncfg.get("wecom_webhook") or {}).get("enabled"):
        ok, msg = _post_json(wecom_url, {"msgtype": "markdown", "markdown": {"content": markdown_body}})
        results.append({"channel": "wecom_webhook", "ok": ok, "detail": msg})

    # 2. 飞书自定义机器人 Webhook（交互式卡片样式）
    feishu_cfg = ncfg.get("feishu_webhook") if isinstance(ncfg.get("feishu_webhook"), dict) else {}
    feishu_url = str(feishu_cfg.get("url") or "").strip()
    if feishu_url and feishu_cfg.get("enabled"):
        tpl = "orange" if event_kind == "awaiting_approval" else ("green" if event_kind == "done" else "red")
        card = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}, "template": tpl},
                "elements": [{"tag": "markdown", "content": markdown_body}],
            },
        }
        ok, msg = _post_json(feishu_url, card)
        results.append({"channel": "feishu_webhook", "ok": ok, "detail": msg})

    # 3. 钉钉自定义机器人 Webhook
    ding_cfg = ncfg.get("dingtalk_webhook") if isinstance(ncfg.get("dingtalk_webhook"), dict) else {}
    ding_url = str(ding_cfg.get("url") or "").strip()
    if ding_url and ding_cfg.get("enabled"):
        ok, msg = _post_json(ding_url, {"msgtype": "markdown", "markdown": {"title": title, "text": markdown_body}})
        results.append({"channel": "dingtalk_webhook", "ok": ok, "detail": msg})

    # 4. 本机企业微信 CLI 通道（复用 connectors.wecom）
    wcli_cfg = ncfg.get("wecom_cli") if isinstance(ncfg.get("wecom_cli"), dict) else {}
    if wcli_cfg.get("enabled"):
        try:
            from open_jarvis.connectors import wecom as wecom_conn
            plain = _strip_markdown(markdown_body)
            ok, msg = wecom_conn.send_reply(plain[:1200], cfg)
            results.append({"channel": "wecom_cli", "ok": ok, "detail": msg})
        except Exception as exc:
            results.append({"channel": "wecom_cli", "ok": False, "detail": str(exc)})

    # 5. wx_bot 微信桥接推送（如发给“文件传输助手”）
    wx_cfg = ncfg.get("wx_bot") if isinstance(ncfg.get("wx_bot"), dict) else {}
    if wx_cfg.get("enabled") and wx_cfg.get("target"):
        try:
            from open_jarvis.connectors import wxbot
            plain = _strip_markdown(markdown_body)
            res = wxbot.send_wechat(str(wx_cfg["target"]), plain[:900])
            results.append({"channel": "wx_bot", "ok": bool(res.get("ok")), "detail": str(res.get("message") or "")[:120]})
        except Exception as exc:
            results.append({"channel": "wx_bot", "ok": False, "detail": str(exc)})

    # 6. 自定义通用 Webhook（便于接入任意自有平台 / Slack / Discord / n8n）
    gen_cfg = ncfg.get("generic_webhook") if isinstance(ncfg.get("generic_webhook"), dict) else {}
    gen_url = str(gen_cfg.get("url") or "").strip()
    if gen_url and gen_cfg.get("enabled"):
        payload = {"event": event_kind, "title": title, "markdown": markdown_body, "data": raw_payload or {}}
        ok, msg = _post_json(gen_url, payload)
        results.append({"channel": "generic_webhook", "ok": ok, "detail": msg})

    # 7. 云端模式兜底：若本机未开启外部直连通道，经 Tailscale 委托家里 Mac 的企微/微信通道代发提醒（与 Web Push 双保险并行）
    br = cfg.get("cloud_bridge") or {}
    has_direct_external = any(r.get("channel") != "web_push" for r in results)
    if cfg.get("mode") == "cloud" and not has_direct_external and br.get("enabled") and str(br.get("mac_hub_url") or "").strip():
        try:
            base = str(br["mac_hub_url"]).rstrip("/")
            hdrs = {"Content-Type": "application/json"}
            if br.get("bridge_token"):
                hdrs["Authorization"] = f"Bearer {br['bridge_token']}"
            req = urllib.request.Request(
                base + "/api/jarvis/notify/relay",
                data=json.dumps({"title": title, "body": markdown_body, "event_kind": event_kind}, ensure_ascii=False).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=6) as resp:
                ok_r = 200 <= resp.status < 300
            results.append({"channel": "mac_relay", "ok": ok_r, "detail": "relayed_to_mac"})
        except Exception as exc:
            results.append({"channel": "mac_relay", "ok": False, "detail": str(exc)[:120]})

    return results


def notify_ticket_event(ticket: dict[str, Any], event_kind: str, extra: str = "", *, async_send: bool = True) -> list[dict[str, Any]]:
    """按配置决定是否推送某类工单事件（默认异步发送，不阻塞主调度线程）。"""
    cfg = load_config()
    ncfg = cfg.get("notifications") or {}
    events_filter = ncfg.get("notify_on") if isinstance(ncfg, dict) else None
    allowed = set(events_filter) if isinstance(events_filter, list) and events_filter else {"awaiting_approval", "done", "failed", "rolled_back"}
    if event_kind not in allowed:
        return []

    title, md = _format_ticket_card(ticket, event_kind, extra=extra)
    raw = {
        "ticket_id": ticket.get("id"),
        "project_name": ticket.get("project_name"),
        "agent": ticket.get("agent"),
        "mode": ticket.get("mode") or "",
        "has_report": bool(ticket.get("report_path")),
        "status": ticket.get("status"),
    }

    def _send() -> list[dict[str, Any]]:
        return notify_text(title, md, event_kind=event_kind, raw_payload=raw)

    if async_send:
        threading.Thread(target=_send, daemon=True).start()
        return []
    return _send()


_TICKET_ID_RE = re.compile(r"\b(T\d{4}-\d{6}-[0-9a-fA-F]{4})\b")
_SHORT_ID_RE = re.compile(r"#?([0-9a-fA-F]{4})\b")
_NUMERIC_ONLY_RE = re.compile(r"^([0-9])(?:\s+([\s\S]+))?$")
_SHORT_NUMERIC_RE = re.compile(r"^#?([0-9a-fA-F]{4})\s+([0-9])(?:\s+([\s\S]+))?$")


def looks_like_numeric_decision(text: str) -> bool:
    """快速判断是否可能为数字审批指令（避免平时聊天频繁查询待审工单）。"""
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_NUMERIC_ONLY_RE.fullmatch(raw) or _SHORT_NUMERIC_RE.fullmatch(raw))


def parse_text_decision(text: str) -> dict[str, str] | None:
    """解析来自企微/微信/终端的快捷审批指令（支持完整工单号与 4 位短编号）。

    支持格式示例：
    - 同意 / 批准 / 同意 T1206-175001-a1b2 / 同意 a1b2 / 同意 #a1b2
    - 继续 T1206-175001-a1b2 顺便把超时改大一点
    - 拒绝 T1206-175001-a1b2 暂不修改
    - 回滚 T1206-175001-a1b2
    - 重试 T1206-175001-a1b2 codex
    """
    raw = (text or "").strip()
    if not raw:
        return None
    m_tid = _TICKET_ID_RE.search(raw)
    tid = m_tid.group(1) if m_tid else ""
    rest = _TICKET_ID_RE.sub("", raw, count=1).strip() if m_tid else raw

    action_map = [
        (("同意", "批准", "通过", "准了", "approve", "yes", "ok"), "approve"),
        (("继续", "补充", "reply", "continue"), "reply"),
        (("拒绝", "取消", "算了", "不要改", "reject", "cancel", "no"), "reject"),
        (("回滚", "撤回", "还原", "rollback", "revert"), "rollback"),
        (("重试", "换人重试", "retry"), "retry"),
    ]
    low = rest.lower()
    for words, decision in action_map:
        for w in words:
            if low == w or low.startswith(w + " ") or low.startswith(w + ":") or low.startswith(w + "："):
                fb = rest[len(w):].lstrip(" :：，,")
                # 若未显式给完整工单号，尝试从指令后首个 token 解析 4 位短编号（如“同意 a1b2 补充”）
                if not tid and fb:
                    parts = fb.split(None, 1)
                    head = parts[0]
                    if re.fullmatch(r"#[0-9a-fA-F]{4}", head) or (
                        re.fullmatch(r"[0-9a-fA-F]{4}", head) and any(c.isdigit() for c in head)
                    ):
                        m_short = _SHORT_ID_RE.fullmatch(head)
                        if m_short:
                            tid = m_short.group(1).lower()
                            fb = parts[1].strip() if len(parts) > 1 else ""
                new_agent = ""
                if decision == "retry" and fb:
                    parts = fb.split(None, 1)
                    if parts[0].lower() in ("agy", "claude", "codex", "gemini", "minimax", "zcode", "cursor-agent"):
                        new_agent = parts[0].lower()
                        fb = parts[1].strip() if len(parts) > 1 else ""
                return {"ticket_id": tid, "decision": decision, "feedback": fb, "new_agent": new_agent}
    return None


def resolve_numeric_decision(
    text: str,
    awaiting_tickets: list[dict[str, Any]],
) -> dict[str, str] | None:
    """上下文感知的数字秒批解析（仅在存在 awaiting_approval 工单时生效，绝不误伤普通聊天数字）。

    支持：
    - `1` / `2`（选择分叉方案或单审批同意）
    - `1 顺便加日志`（附带补充要求）
    - `0`（拒绝/取消当前待审工单）
    - `a1b2 1` / `#a1b2 2 补充` / `a1b2 0`（多单并行时精确指定短编号）
    """
    if not awaiting_tickets:
        return None
    raw = (text or "").strip()
    if not raw:
        return None

    target: dict[str, Any] | None = None
    digit_str = ""
    extra_fb = ""

    m_sn = _SHORT_NUMERIC_RE.fullmatch(raw)
    if m_sn:
        sid = m_sn.group(1).lower()
        digit_str = m_sn.group(2)
        extra_fb = (m_sn.group(3) or "").strip()
        for tk in awaiting_tickets:
            if short_ticket_id(str(tk.get("id") or "")) == sid:
                target = tk
                break
        if target is None:
            return None
    else:
        m_num = _NUMERIC_ONLY_RE.fullmatch(raw)
        if not m_num:
            return None
        digit_str = m_num.group(1)
        extra_fb = (m_num.group(2) or "").strip()
        target = awaiting_tickets[0]

    tid = str(target.get("id") or "")
    num = int(digit_str)
    if num == 0:
        return {"ticket_id": tid, "decision": "reject", "feedback": extra_fb, "new_agent": ""}

    opts = [o for o in (target.get("approval_options") or []) if isinstance(o, dict)]
    if opts:
        if 1 <= num <= len(opts):
            chosen = opts[num - 1]
            label = str(chosen.get("label") or "").strip()
            key = str(chosen.get("key") or num).strip()
            fb = f"选择 {key}: {label}" if label else f"选择 {key}"
            if extra_fb:
                fb = f"{fb}；补充：{extra_fb}"
            return {"ticket_id": tid, "decision": "approve", "feedback": fb, "new_agent": ""}
        return None

    if num == 1:
        return {"ticket_id": tid, "decision": "approve", "feedback": extra_fb, "new_agent": ""}
    return None
