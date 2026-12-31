"""Open-Jarvis 多线程 HTTP + SSE 服务端（纯 Python 标准库，支持本地与云端模式）。"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import traceback
from urllib.parse import parse_qs, urlparse

from open_jarvis import __version__
from open_jarvis.brain import assistant, evolution, memory, skills
from open_jarvis.config import load_config, load_profile
from open_jarvis.connectors import apple, hub_connectors, mcp_client, wecom as wecom_conn, wxbot
from open_jarvis.hub import artifacts, control_tower, events, notifier, registry, scheduler, web_push
from open_jarvis.kb import engine as kb_engine
from open_jarvis.proactive import briefing
from open_jarvis.vision import ocr
from open_jarvis.voice import engine as voice_engine
from open_jarvis.web import auth

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class JarvisHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _send(self, code: int, body: bytes | str, ctype: str = "text/plain; charset=utf-8", extra_headers: dict[str, str] | None = None) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj: dict, code: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", extra_headers=extra_headers)

    def _start_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _send_sse(self, obj: dict) -> bool:
        try:
            chunk = f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(chunk)
            self.wfile.flush()
            return True
        except Exception:
            return False

    def _require_auth(self, is_api: bool) -> bool:
        cfg = load_config()
        srv = cfg.get("server") or {}
        peer_ip = str((self.client_address or ("", 0))[0])
        if srv.get("bypass_localhost_auth") and peer_ip in ("127.0.0.1", "::1"):
            return True
        if auth.check_request_auth(self.headers, cfg):
            return True
        auth_raw = str(self.headers.get("Authorization") or "")
        print(
            f"[Open-Jarvis 401] {self.command} {self.path!r} hdrs={list(self.headers.keys())} auth_len={len(auth_raw)} bearer={auth_raw.lower().startswith('bearer ')}",
            file=sys.stderr,
            flush=True,
        )
        if is_api:
            self._json({"ok": False, "error": "unauthorized", "message": "未授权，请先验证访问口令"}, code=401)
        else:
            self._send(401, auth.LOGIN_HTML, "text/html; charset=utf-8")
        return False

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            cfg = load_config()
            return self._json({
                "ok": True,
                "version": __version__,
                "mode": cfg.get("mode", "local"),
                "stt_ready": voice_engine.is_stt_configured(cfg),
            })

        if u.path == "/sw.js":
            sw_path = os.path.join(STATIC_DIR, "sw.js")
            with open(sw_path, encoding="utf-8") as sf:
                sw_js = sf.read()
            return self._send(
                200,
                sw_js,
                "application/javascript; charset=utf-8",
                extra_headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Service-Worker-Allowed": "/"},
            )

        if u.path == "/icon.svg":
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">'
                '<rect width="192" height="192" rx="44" fill="#1c1c1e"/>'
                '<circle cx="96" cy="96" r="52" fill="none" stroke="#ffffff" stroke-width="10"/>'
                '<circle cx="96" cy="96" r="18" fill="#007aff"/>'
                '</svg>'
            )
            return self._send(200, svg, "image/svg+xml; charset=utf-8", extra_headers={"Cache-Control": "public, max-age=86400"})

        if u.path == "/manifest.json":
            prof = load_profile()
            asst = str(prof.get("assistant_name") or "Open-Jarvis")
            return self._json({
                "name": asst,
                "short_name": asst,
                "start_url": "/jarvis",
                "scope": "/",
                "display": "standalone",
                "background_color": "#ffffff",
                "theme_color": "#ffffff",
                "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
            })

        is_api = u.path.startswith("/api/")
        if not self._require_auth(is_api):
            return

        if u.path in ("/", "/jarvis", "/m"):
            html_path = os.path.join(STATIC_DIR, "index.html")
            with open(html_path, encoding="utf-8") as hf:
                html = hf.read()
            prof = load_profile()
            asst = str(prof.get("assistant_name") or "贾维斯")
            html = html.replace("__ASSISTANT_NAME__", asst)
            return self._send(
                200,
                html,
                "text/html; charset=utf-8",
                extra_headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
            )

        if u.path == "/api/jarvis/threads":
            qs = parse_qs(u.query)
            q = qs.get("q", [""])[0]
            return self._json({"ok": True, "items": assistant.list_threads(query=q)})

        if u.path == "/api/jarvis/search":
            qs = parse_qs(u.query)
            q = qs.get("q", [""])[0]
            try:
                lim = int(qs.get("limit", ["40"])[0] or 40)
            except Exception:
                lim = 40
            return self._json({"ok": True, "query": q, "items": assistant.search_messages(q, limit=lim)})

        if u.path == "/api/jarvis/history":
            qs = parse_qs(u.query)
            tid = qs.get("thread_id", ["main"])[0]
            try:
                lim = max(10, min(int(qs.get("limit", ["80"])[0] or 80), 80))
            except Exception:
                lim = 80
            return self._json({
                "ok": True,
                "thread": assistant.get_thread_meta(tid),
                "items": assistant.load_dialog(lim, thread_id=tid),
            })

        if u.path.startswith("/api/jarvis/audio/"):
            fname = os.path.basename(u.path.split("/api/jarvis/audio/", 1)[1])
            fp = os.path.join(voice_engine.tts_audio_dir(), fname)
            if os.path.isfile(fp):
                ctype = "audio/aiff" if fname.endswith(".aiff") else "audio/mpeg"
                with open(fp, "rb") as af:
                    return self._send(200, af.read(), ctype)
            return self._send(404, "audio not found")

        if u.path == "/api/jarvis/agents":
            qs = parse_qs(u.query)
            force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            return self._json({"ok": True, "items": registry.list_agents_public(force=force)})

        if u.path == "/api/jarvis/tickets":
            qs = parse_qs(u.query)
            st = qs.get("status", ["all"])[0]
            items = control_tower.list_tickets(limit=30, status_filter=st)
            pending_cnt = sum(1 for x in items if x.get("status") == "awaiting_approval")
            running_cnt = sum(1 for x in items if x.get("status") in ("running", "planning", "queued", "verifying"))
            return self._json({"ok": True, "items": items, "pending_count": pending_cnt, "running_count": running_cnt})

        if u.path == "/api/jarvis/tickets/why" or (u.path.startswith("/api/jarvis/tickets/") and u.path.endswith("/why")):
            qs = parse_qs(u.query)
            if u.path == "/api/jarvis/tickets/why":
                tid = qs.get("id", [""])[0]
            else:
                tid = u.path.split("/api/jarvis/tickets/", 1)[1].rsplit("/why", 1)[0].strip("/")
            return self._json(control_tower.explain_ticket_why(tid))

        if u.path == "/api/jarvis/tickets/report":
            qs = parse_qs(u.query)
            tid = qs.get("id", [""])[0]
            return self._json(control_tower.get_ticket_report(tid))

        if u.path == "/api/jarvis/artifacts":
            qs = parse_qs(u.query)
            try:
                lim = int((qs.get("limit") or ["50"])[0] or 50)
            except Exception:
                lim = 50
            items = artifacts.list_artifacts(
                limit=lim,
                kind=(qs.get("kind") or [""])[0],
                source=(qs.get("source") or [""])[0],
            )
            return self._json({"ok": True, "items": items})

        if u.path == "/api/jarvis/artifacts/meta":
            qs = parse_qs(u.query)
            aid = (qs.get("id") or [""])[0]
            it = artifacts.get_artifact(aid)
            if not it:
                return self._json({"ok": False, "message": "未找到该产物"}, code=404)
            return self._json({"ok": True, "artifact": it})

        if u.path == "/api/jarvis/artifacts/preview":
            qs = parse_qs(u.query)
            aid = (qs.get("id") or [""])[0]
            res = artifacts.preview_artifact(aid)
            return self._json(res, code=(200 if res.get("ok") else 404))

        if u.path == "/api/jarvis/artifacts/raw":
            qs = parse_qs(u.query)
            aid = (qs.get("id") or [""])[0]
            raw = artifacts.read_artifact_raw(aid)
            if not raw.get("ok"):
                return self._send(404, str(raw.get("message") or "not found"))
            art = raw["artifact"]
            ext = str(art.get("ext") or "").lower()
            extra = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=300"}
            # 对 HTML/SVG 强制施加严格 CSP 沙箱头，彻底杜绝内联脚本 XSS
            if ext in (".html", ".htm", ".svg"):
                extra["Content-Security-Policy"] = (
                    "sandbox; default-src 'none'; img-src data: blob: 'self'; "
                    "style-src 'unsafe-inline' data:; font-src data:; media-src data: blob:;"
                )
            return self._send(200, raw["bytes"], str(raw["content_type"]), extra_headers=extra)

        if u.path == "/api/jarvis/schedules":
            inbox = scheduler.list_inbox(limit=30)
            return self._json({
                "ok": True,
                "items": scheduler.list_schedules(),
                "inbox": inbox.get("items") or [],
                "unread_count": int(inbox.get("unread_count") or 0),
                "apple_available": apple.is_available(),
            })

        if u.path == "/api/jarvis/skills":
            return self._json({"ok": True, "items": skills.list_skills()})

        if u.path == "/api/jarvis/evolution":
            return self._json(evolution.get_evolution_overview())

        if u.path == "/api/jarvis/push/status":
            return self._json(web_push.get_public_status())

        if u.path == "/api/jarvis/connectors":
            return self._json(hub_connectors.get_connectors_overview())

        if u.path == "/api/jarvis/apple/reminders":
            qs = parse_qs(u.query)
            try:
                lim = int(qs.get("limit", ["20"])[0] or 20)
            except Exception:
                lim = 20
            return self._json({"ok": True, "text": apple.list_reminders(limit=lim)})

        if u.path == "/api/jarvis/apple/calendar":
            qs = parse_qs(u.query)
            try:
                days = int(qs.get("days", ["3"])[0] or 3)
            except Exception:
                days = 3
            return self._json({"ok": True, "text": apple.list_calendar_events(days=days)})

        if u.path == "/api/events/rules":
            return self._json({"ok": True, "items": events.load_event_rules()})

        if u.path == "/api/jarvis/memories":
            return self._json({"ok": True, "items": memory.list_memories(), "labels": memory.CATEGORY_LABELS})

        if u.path == "/api/jarvis/memories/files":
            return self._json(memory.list_memory_files())

        if u.path == "/api/jarvis/briefing":
            return self._json(briefing.get_today_briefing())

        if u.path == "/api/jarvis/kbs":
            return self._json({"ok": True, "items": kb_engine.list_knowledge_bases()})

        return self._send(404, "not found")

    def do_POST(self):
        try:
            self._handle_post()
        except Exception:
            tb = traceback.format_exc()
            print(f"[Open-Jarvis POST ERROR] {self.path}\n{tb}", file=sys.stderr, flush=True)
            self._json({"ok": False, "message": f"服务端异常：{tb.splitlines()[-1]}", "error": tb[-500:]}, code=500)

    def _read_json_body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", errors="replace") if n > 0 else ""
        try:
            d = json.loads(raw) if raw else {}
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _real_client_ip(self) -> str:
        """提取真实来访 IP（经本地/Docker 反代如 Caddy 时优先取 X-Forwarded-For 第一段）。"""
        peer = str((self.client_address or ("", 0))[0])
        if peer in ("127.0.0.1", "::1") or peer.startswith("172."):
            xff = str(self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                return xff.split(",", 1)[0].strip()
        return peer

    def _handle_post(self):
        u = urlparse(self.path)
        if u.path == "/api/auth/login":
            client_ip = self._real_client_ip()
            allowed, retry_after = auth.check_login_rate_limit(client_ip)
            if not allowed:
                mins = max(1, (retry_after + 59) // 60)
                return self._json(
                    {"ok": False, "message": f"错误次数过多，已暂时锁定，请约 {mins} 分钟后再试。"},
                    code=429,
                    extra_headers={"Retry-After": str(retry_after)},
                )
            body = self._read_json_body()
            tok = str(body.get("token") or "").strip()
            cfg = load_config()
            if auth.verify_token(tok, cfg):
                auth.clear_login_failures(client_ip)
                is_https = str(self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
                hdrs = {"Set-Cookie": auth.make_session_cookie(tok, secure=is_https)} if auth.is_auth_enabled(cfg) else None
                return self._json({"ok": True}, extra_headers=hdrs)
            left, lock_sec = auth.record_login_failure(client_ip)
            if lock_sec:
                return self._json(
                    {"ok": False, "message": "口令连续错误 5 次，已锁定 10 分钟。"},
                    code=429,
                    extra_headers={"Retry-After": str(lock_sec)},
                )
            return self._json({"ok": False, "message": f"访问口令不正确（还可尝试 {left} 次）"}, code=401)

        if u.path == "/api/events/webhook":
            cfg = load_config()
            secret = str((cfg.get("events") or {}).get("webhook_secret") or "").strip()
            req_secret = str(self.headers.get("X-Webhook-Secret") or "").strip()
            if secret:
                if req_secret != secret and not auth.check_request_auth(dict(self.headers), cfg):
                    return self._json({"ok": False, "error": "webhook secret invalid"}, code=401)
            elif not self._require_auth(is_api=True):
                return
            body = self._read_json_body()
            return self._json(events.ingest_event(body))

        if not self._require_auth(is_api=True):
            return

        if u.path == "/api/jarvis/transcribe":
            # 纯语音转文字接口：把录音转成文字回填到前端输入框，方便用户编辑或撤销后再决定是否发送
            n = int(self.headers.get("Content-Length") or 0)
            raw_bytes = self.rfile.read(n) if n > 0 else b""
            qs = parse_qs(u.query)
            ext = qs.get("ext", [".webm"])[0]
            local_only = str(qs.get("local_only", [""])[0]).lower() in ("1", "true", "yes")
            ok, text_or_err = voice_engine.transcribe_audio_bytes(raw_bytes, ext=ext, local_only=local_only)
            return self._json({
                "ok": ok,
                "transcript": text_or_err if ok else "",
                "error": "" if ok else text_or_err,
            })

        if u.path == "/api/jarvis/voice_stream":
            n = int(self.headers.get("Content-Length") or 0)
            raw_bytes = self.rfile.read(n) if n > 0 else b""
            qs = parse_qs(u.query)
            ext = qs.get("ext", [".webm"])[0]
            tid = qs.get("thread_id", ["main"])[0]
            self._start_sse()
            # 电话实时通话追求低延迟：云端模式直走智谱 GLM-ASR，不经过 Mac 声文桥接
            ok, text_or_err = voice_engine.transcribe_audio_bytes(raw_bytes, ext=ext, prefer_mac=False)
            if not ok:
                self._send_sse({"type": "done", "ok": False, "error": text_or_err})
                return
            if not self._send_sse({"type": "transcript", "transcript": text_or_err}):
                return
            for ev in assistant.ask_stream(text_or_err, with_tts=True, thread_id=tid):
                if not self._send_sse(ev):
                    break
            return

        body = self._read_json_body()

        if u.path == "/api/jarvis/threads/create":
            return self._json(assistant.create_thread(str(body.get("title") or "")))

        if u.path == "/api/jarvis/threads/rename":
            return self._json(assistant.rename_thread(str(body.get("id") or ""), str(body.get("title") or "")))

        if u.path == "/api/jarvis/threads/pin":
            p_raw = body.get("pinned")
            p_val = None if p_raw is None else bool(p_raw)
            return self._json(assistant.pin_thread(str(body.get("id") or ""), pinned=p_val))

        if u.path == "/api/jarvis/threads/delete":
            return self._json(assistant.delete_thread(str(body.get("id") or "")))

        if u.path == "/api/jarvis/threads/compact":
            return self._json(assistant.compact_thread_context(
                str(body.get("thread_id") or body.get("id") or "main"),
                keep_recent=int(body.get("keep_recent") or 4),
                async_llm=False,
            ))

        if u.path == "/api/jarvis/ask_stream":
            self._start_sse()
            tid = str(body.get("thread_id") or "main")
            for ev in assistant.ask_stream(str(body.get("text") or ""), with_tts=True, thread_id=tid):
                if not self._send_sse(ev):
                    break
            return

        if u.path == "/api/jarvis/upload_image":
            res = ocr.save_uploaded_image(
                str(body.get("image_b64") or ""),
                mime=str(body.get("mime") or "image/jpeg"),
                thread_id=str(body.get("thread_id") or "main"),
                sync_to_mac=True,
            )
            return self._json(res)

        if u.path == "/api/jarvis/uploads/receive":
            # 供云端经 Tailscale 桥接把原图落盘到家里 Mac，绝不再二次回传
            res = ocr.save_uploaded_image(
                str(body.get("image_b64") or ""),
                mime=str(body.get("mime") or "image/jpeg"),
                filename=str(body.get("filename") or ""),
                thread_id=str(body.get("thread_id") or "main"),
                sync_to_mac=False,
            )
            return self._json(res)

        if u.path == "/api/jarvis/vision_stream":
            self._start_sse()
            tid = str(body.get("thread_id") or "main")
            for ev in assistant.ask_image_stream(
                str(body.get("image_b64") or ""),
                mime=str(body.get("mime") or "image/jpeg"),
                prompt=str(body.get("prompt") or ""),
                thread_id=tid,
                image_id=str(body.get("image_id") or ""),
                skip_ocr=bool(body.get("skip_ocr", False)),
            ):
                if not self._send_sse(ev):
                    break
            return

        if u.path.rstrip("/") == "/api/jarvis/siri":
            res = assistant.ask_text_only(str(body.get("text") or ""), fast_voice=True)
            print(f"[Open-Jarvis SIRI] ok={res.get('ok')} q_len={len(str(body.get('text') or ''))} reply_len={len(str(res.get('reply') or ''))}", file=sys.stderr, flush=True)
            return self._json(res)

        if u.path == "/api/send":
            q = str(body.get("text") or "").strip()
            if not q:
                return self._json({"ok": True, "type": "empty"})
            res = assistant.ask_text_only(q)
            return self._json({"ok": bool(res.get("ok")), "type": "answer", "reply": res.get("reply", "")})

        if u.path == "/api/jarvis/wecom_text":
            q = str(body.get("text") or "").strip()
            if not q:
                return self._json({"ok": False, "reply": ""})
            res = assistant.ask_text_only(q)
            reply = str(res.get("reply") or "").strip() or "收到，我已记录。"
            prof = load_profile()
            asst = str(prof.get("assistant_name") or "贾维斯")
            wecom_conn.send_reply(f"【机器人通报】🤖 {asst}：\n{reply[:1400]}")
            return self._json({"ok": True, "reply": reply})

        if u.path == "/api/wx_event":
            chat_name = str(body.get("chat_name") or "").strip()
            sender = str(body.get("sender") or "").strip()
            summary = str(body.get("summary") or body.get("content") or "").strip()
            transcript = str(body.get("transcript") or "").strip()
            project_hint = str(body.get("project_hint") or "").strip()
            wx_mode = str(body.get("mode") or "investigate").strip().lower()
            if not chat_name or not summary:
                return self._json({"ok": False, "message": "缺少 chat_name 或 summary"})
            if wx_mode == "ask":
                wecom_conn.send_reply(
                    f"【机器人通报】📩 微信群「{chat_name}」来活了（项目：{project_hint or '待确认'}）\n"
                    f"发言人：{sender}\n摘要：{summary}\n请在贾维斯确认处理方式。"
                )
                return self._json({"ok": True, "action": "asked_user", "message": "已通知主人确认"})
            hub_mode = "plan_then_edit" if wx_mode == "auto_fix" else "read"
            ev_res = events.ingest_event({
                "source": "wx_bot",
                "event_type": wx_mode,
                "title": f"微信群「{chat_name}」{sender}",
                "summary": summary,
                "body": f"发言人：{sender}\n摘要：{summary}\n对话记录：{transcript[:800]}",
                "project_hint": project_hint,
                "mode": hub_mode,
                "subject_key": f"wx_bot:{chat_name}:{project_hint or 'general'}",
            })
            if ev_res.get("ok"):
                wecom_conn.send_reply(
                    f"【机器人通报】🔍 微信群「{chat_name}」来活了（项目：{project_hint or '自动识别'}）\n"
                    f"发言人：{sender}：{summary[:180]}\n{ev_res.get('message', '')}"
                )
            return self._json(ev_res)

        if u.path == "/api/jarvis/tickets/create":
            return self._json(control_tower.submit_ticket(
                task=str(body.get("task") or ""),
                project_hint=str(body.get("project_hint") or ""),
                mode=str(body.get("mode") or "plan_then_edit"),
                agent=str(body.get("agent") or "auto"),
                image_paths=list(body.get("image_paths") or []),
            ))

        if u.path == "/api/jarvis/tickets/action":
            return self._json(control_tower.respond_ticket(
                ticket_id=str(body.get("ticket_id") or ""),
                decision=str(body.get("decision") or "approve"),
                feedback=str(body.get("feedback") or ""),
                new_agent=str(body.get("new_agent") or ""),
            ))

        if u.path == "/api/jarvis/tickets/decide_text":
            return self._json(control_tower.decide_ticket_by_text(str(body.get("text") or "")))

        if u.path == "/api/jarvis/tickets/save_report_material":
            tid = str(body.get("ticket_id") or "").strip()
            rep = control_tower.get_ticket_report(tid)
            if not rep.get("ok"):
                return self._json(rep)
            title = str(body.get("title") or f"深度调研报告_{tid}").strip()
            msg = kb_engine.save_material_note(str(rep.get("content") or ""), title=title)
            return self._json({"ok": True, "message": msg})

        if u.path == "/api/jarvis/artifacts/register":
            res = artifacts.register_from_api_payload(body)
            return self._json(res, code=(200 if res.get("ok") else 400))

        if u.path == "/api/jarvis/artifacts/delete":
            res = artifacts.delete_artifact(str(body.get("id") or ""))
            return self._json(res, code=(200 if res.get("ok") else 404))

        if u.path == "/api/jarvis/schedules/create":
            return self._json(scheduler.create_schedule(
                title=str(body.get("title") or ""),
                when=str(body.get("when") or ""),
                kind=str(body.get("kind") or "reminder"),
                content=str(body.get("content") or ""),
                url=str(body.get("url") or ""),
                sync_apple=bool(body.get("sync_apple", False)),
            ))
        if u.path == "/api/jarvis/schedules/toggle":
            en = body.get("enabled")
            return self._json(scheduler.toggle_schedule(str(body.get("id") or ""), enabled=(None if en is None else bool(en))))
        if u.path == "/api/jarvis/schedules/delete":
            return self._json(scheduler.delete_schedule(str(body.get("id") or "")))
        if u.path == "/api/jarvis/schedules/run":
            return self._json(scheduler.run_schedule_now(str(body.get("id") or ""), async_heavy=True))
        if u.path == "/api/jarvis/inbox/read":
            return self._json(scheduler.mark_inbox_read(str(body.get("id") or "")))

        if u.path == "/api/jarvis/push/subscribe":
            ua = str(self.headers.get("User-Agent") or "")
            return self._json(web_push.save_subscription(body.get("subscription") or body, user_agent=ua))
        if u.path == "/api/jarvis/push/unsubscribe":
            return self._json(web_push.remove_subscription(str(body.get("endpoint") or "")))
        if u.path == "/api/jarvis/push/test":
            return self._json(web_push.send_web_push(
                "🔔 贾维斯系统推送测试",
                "恭喜！锁屏与后台系统通知已打通，到点提醒、每日早报与盯盘变化都会直接弹出提醒。",
                tag="test",
            ))

        if u.path == "/api/jarvis/connectors/email/save":
            return self._json(hub_connectors.save_email_config(
                provider=str(body.get("provider") or "qq"),
                host=str(body.get("host") or ""),
                port=int(body.get("port") or 993),
                username=str(body.get("username") or ""),
                password=str(body.get("password") or ""),
                test_conn=bool(body.get("test", True)),
            ))
        if u.path == "/api/jarvis/connectors/email/disconnect":
            return self._json(hub_connectors.disconnect_email())
        if u.path == "/api/jarvis/connectors/email/test":
            txt = hub_connectors.list_recent_emails(limit=3, unread_only=False)
            return self._json({"ok": not txt.startswith(("读取邮箱失败", "尚未连接邮箱")), "message": txt})
        if u.path == "/api/jarvis/connectors/github/save":
            return self._json(hub_connectors.save_github_config(
                token=str(body.get("token") or ""),
                test_conn=bool(body.get("test", True)),
            ))
        if u.path == "/api/jarvis/connectors/github/disconnect":
            return self._json(hub_connectors.disconnect_github())
        if u.path == "/api/jarvis/connectors/mcp/save":
            return self._json(mcp_client.save_mcp_server(
                name=str(body.get("name") or ""),
                url=str(body.get("url") or ""),
                token=str(body.get("token") or ""),
                server_id=str(body.get("id") or ""),
                test_conn=bool(body.get("test", True)),
            ))
        if u.path == "/api/jarvis/connectors/mcp/refresh":
            return self._json(mcp_client.refresh_mcp_server(str(body.get("id") or "")))
        if u.path == "/api/jarvis/connectors/mcp/disconnect":
            return self._json(mcp_client.disconnect_mcp_server(str(body.get("id") or "")))

        if u.path == "/api/jarvis/skills/save":
            return self._json(skills.save_skill(
                name=str(body.get("name") or ""),
                description=str(body.get("description") or ""),
                triggers=str(body.get("triggers") or ""),
                instructions=str(body.get("instructions") or ""),
                skill_id=str(body.get("id") or ""),
            ))
        if u.path == "/api/jarvis/skills/delete":
            return self._json(skills.delete_skill(str(body.get("id") or "")))

        if u.path == "/api/jarvis/evolution/run":
            return self._json(evolution.run_evolution_cycle(force=bool(body.get("force", True))))
        if u.path == "/api/jarvis/evolution/accept":
            return self._json(evolution.accept_proposal(str(body.get("id") or "")))
        if u.path == "/api/jarvis/evolution/dismiss":
            return self._json(evolution.dismiss_proposal(str(body.get("id") or "")))
        if u.path == "/api/jarvis/evolution/dismiss_all":
            return self._json(evolution.dismiss_all_proposals())
        if u.path == "/api/jarvis/evolution/delete_lesson":
            return self._json(evolution.delete_project_lesson(str(body.get("id") or "")))

        if u.path == "/api/jarvis/apple/reminders/create":
            txt = apple.create_reminder(
                str(body.get("title") or ""),
                due_time=str(body.get("due_time") or ""),
                notes=str(body.get("notes") or ""),
            )
            return self._json({"ok": not txt.startswith("创建提醒失败"), "text": txt})
        if u.path == "/api/jarvis/apple/calendar/create":
            txt = apple.create_calendar_event(
                str(body.get("title") or ""),
                start_time=str(body.get("start_time") or ""),
                duration_minutes=int(body.get("duration_minutes") or 60),
                location=str(body.get("location") or ""),
            )
            return self._json({"ok": not txt.startswith(("创建日程失败", "写入日历失败")), "text": txt})

        if u.path == "/api/jarvis/notify/relay":
            # 供云端经 Tailscale 委托家里 Mac 代发企微/微信等本机通知通道（异步发送，秒回不阻塞云端）
            res = notifier.notify_text(
                str(body.get("title") or "贾维斯通知"),
                str(body.get("body") or ""),
                event_kind=str(body.get("event_kind") or "info"),
                record_inbox=False,
                async_channels=True,
            )
            return self._json({"ok": True, "results": res})

        if u.path == "/api/jarvis/wxbot/proxy":
            # 供云端经鉴权隧道访问 Mac 本机 127.0.0.1:8096 的 wx_bot，无需裸露端口
            if load_config().get("mode") == "cloud":
                return self._json({"ok": False, "error": "wxbot proxy only runs on local Mac"}, code=400)
            m = str(body.get("method") or "GET").strip().upper()
            if m not in ("GET", "POST"):
                return self._json({"ok": False, "error": "unsupported method"}, code=400)
            p = str(body.get("path") or "/status").strip()
            if not p.startswith("/") or ".." in p:
                return self._json({"ok": False, "error": "invalid path"}, code=400)
            to_override = 45.0 if p.startswith("/archive/summarize") else (18.0 if p == "/send" else None)
            ok_wx, data_or_err = wxbot._req_json(m, p, body.get("payload"), timeout_override=to_override)
            if ok_wx:
                return self._json({"ok": True, "data": data_or_err})
            return self._json({"ok": False, "error": str(data_or_err)})

        if u.path == "/api/jarvis/memories/add":
            return self._json(memory.add_memory(str(body.get("category") or "profile"), str(body.get("content") or ""), source="网页添加"))
        if u.path == "/api/jarvis/memories/update":
            return self._json(memory.update_memory(
                item_id=str(body.get("id") or ""),
                match_keyword=str(body.get("match_keyword") or ""),
                new_content=str(body.get("content") or body.get("new_content") or ""),
                category=str(body.get("category") or ""),
            ))
        if u.path == "/api/jarvis/memories/done":
            return self._json(memory.complete_todo(str(body.get("id") or "")))
        if u.path == "/api/jarvis/memories/delete":
            return self._json(memory.delete_memory(
                item_id=str(body.get("id") or ""),
                keyword=str(body.get("keyword") or ""),
            ))
        if u.path == "/api/jarvis/memories/save_file":
            return self._json(memory.save_memory_file(str(body.get("name") or ""), str(body.get("content") or "")))
        if u.path == "/api/jarvis/memories/distill":
            mode = str(body.get("mode") or "hourly")
            if mode not in ("hourly", "nightly"):
                mode = "hourly"
            return self._json(memory.distill_recent_dialogs(mode=mode, force=bool(body.get("force", True))))

        if u.path == "/api/jarvis/briefing/generate":
            return self._json(briefing.generate_briefing(
                force=bool(body.get("force", True)),
                period=str(body.get("period") or "morning"),
            ))

        if u.path == "/api/jarvis/kbs/sync":
            return self._json({"ok": True, "message": kb_engine.sync_kb_mirrors(str(body.get("kb_id") or ""))})

        return self._json({"ok": False, "error": "not found"}, code=404)


def run_server(host: str | None = None, port: int | None = None) -> None:
    cfg = load_config()
    srv_cfg = cfg.get("server") or {}
    bind_host = host or str(srv_cfg.get("host") or "127.0.0.1")
    bind_port = int(port or srv_cfg.get("port") or 8099)
    cron_on = events.start_cron_scheduler()
    print(f"Open-Jarvis v{__version__} listening on http://{bind_host}:{bind_port} (mode={cfg.get('mode', 'local')}, auth={'on' if auth.is_auth_enabled(cfg) else 'off'}, cron={'on' if cron_on else 'off'})", flush=True)
    ThreadingHTTPServer((bind_host, bind_port), JarvisHandler).serve_forever()
