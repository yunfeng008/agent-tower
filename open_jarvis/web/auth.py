"""公网部署口令鉴权模块（支持 Bearer Token 与签名 HttpOnly Cookie，本地免密模式自动跳过）。"""

from __future__ import annotations

import hashlib
import hmac
from http.cookies import SimpleCookie
import threading
import time
from typing import Any

from open_jarvis.config import get_auth_token

COOKIE_NAME = "open_jarvis_session"

# 登录防爆破限流：同一 IP 在 10 分钟内输错 5 次，锁定 10 分钟
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW_SEC = 600
_LOGIN_LOCK_SEC = 600
_RATE_LOCK = threading.Lock()
_FAIL_TS: dict[str, list[float]] = {}
_LOCK_UNTIL: dict[str, float] = {}


def check_login_rate_limit(client_ip: str) -> tuple[bool, int]:
    """检查该 IP 当前是否允许尝试登录；被锁定时返回 (False, 剩余秒数)。"""
    ip = (client_ip or "unknown").strip()
    now = time.time()
    with _RATE_LOCK:
        until = _LOCK_UNTIL.get(ip, 0.0)
        if until > now:
            return False, max(1, int(until - now))
        if until:
            _LOCK_UNTIL.pop(ip, None)
        return True, 0


def record_login_failure(client_ip: str) -> tuple[int, int]:
    """记录一次登录口令错误，返回 (剩余可试次数, 若触发锁定则返回锁定秒数否则 0)。"""
    ip = (client_ip or "unknown").strip()
    now = time.time()
    with _RATE_LOCK:
        hist = [t for t in _FAIL_TS.get(ip, []) if now - t < _LOGIN_WINDOW_SEC]
        hist.append(now)
        _FAIL_TS[ip] = hist
        if len(hist) >= _LOGIN_MAX_ATTEMPTS:
            _LOCK_UNTIL[ip] = now + _LOGIN_LOCK_SEC
            _FAIL_TS.pop(ip, None)
            return 0, _LOGIN_LOCK_SEC
        # 防止极端扫描下字典无限增长
        if len(_FAIL_TS) > 2000:
            _FAIL_TS.clear()
        return max(0, _LOGIN_MAX_ATTEMPTS - len(hist)), 0


def clear_login_failures(client_ip: str) -> None:
    """登录成功后清空该 IP 的失败计数。"""
    ip = (client_ip or "unknown").strip()
    with _RATE_LOCK:
        _FAIL_TS.pop(ip, None)
        _LOCK_UNTIL.pop(ip, None)


def _cookie_sig(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"open-jarvis-v1-session", hashlib.sha256).hexdigest()


def is_auth_enabled(cfg: dict[str, Any] | None = None) -> bool:
    return bool(get_auth_token(cfg))


def verify_token(candidate: str, cfg: dict[str, Any] | None = None) -> bool:
    expected = get_auth_token(cfg)
    if not expected:
        return True
    return hmac.compare_digest((candidate or "").strip(), expected)


def make_session_cookie(token: str, *, secure: bool = False) -> str:
    sig = _cookie_sig(token)
    sec = "; Secure" if secure else ""
    return f"{COOKIE_NAME}={sig}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000{sec}"


def check_request_auth(headers: Any, cfg: dict[str, Any] | None = None) -> bool:
    """校验 HTTP 请求头中的 Bearer Token 或 Session Cookie。"""
    expected = get_auth_token(cfg)
    if not expected:
        return True

    auth_hdr = str(headers.get("Authorization") or "").strip()
    if auth_hdr:
        cand = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else auth_hdr
        if cand and hmac.compare_digest(cand, expected):
            return True

    raw_cookie = str(headers.get("Cookie") or "")
    if raw_cookie:
        c = SimpleCookie()
        try:
            c.load(raw_cookie)
            if COOKIE_NAME in c and hmac.compare_digest(c[COOKIE_NAME].value, _cookie_sig(expected)):
                return True
        except Exception:
            pass
    return False


LOGIN_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Open-Jarvis · 访问验证</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b1220;color:#e2e8f0;font-family:-apple-system,sans-serif;padding:20px;box-sizing:border-box}
.card{width:100%;max-width:340px;background:#111a2e;border:1px solid #1e293b;border-radius:16px;padding:24px;box-shadow:0 16px 40px rgba(0,0,0,.4)}
h1{margin:0 0 8px;font-size:20px;color:#38bdf8}
p{margin:0 0 18px;font-size:13px;color:#94a3b8}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #334155;background:#0b1220;color:#fff;font-size:15px}
button{width:100%;margin-top:12px;padding:12px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}
.err{margin-top:10px;color:#f87171;font-size:13px;min-height:18px}
</style></head><body>
<div class=card>
  <h1>🎙 Open-Jarvis</h1>
  <p>公网访问保护已启用，请输入访问口令</p>
  <input type=password id=tok placeholder="输入访问口令…" onkeydown="if(event.key==='Enter')doLogin()">
  <button onclick="doLogin()">进入控制台</button>
  <div class=err id=err></div>
</div>
<script>
async function doLogin(){
  const token=document.getElementById('tok').value.trim();
  const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token})});
  const d=await r.json();
  if(d.ok){location.reload();}else{document.getElementById('err').textContent=d.message||'口令错误';}
}
</script></body></html>"""
