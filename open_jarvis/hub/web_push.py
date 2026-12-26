"""标准 Web Push 系统级通知推送引擎（支持 iOS 16.4+ PWA 锁屏通知 / Chrome / Edge / Firefox）。

严格遵循：
- RFC 8292 (VAPID ES256 JWT)
- RFC 8291 & RFC 8188 (aes128gcm 端到端加密载荷)

仅在需要发送加密推送时按需使用标准 cryptography 库（云端 Ubuntu 默认自带），
未安装 cryptography 的环境自动优雅降级，绝不影响主服务启动。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from open_jarvis.config import get_data_dir, now_local

_LOCK = threading.RLock()


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    s = (text or "").strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def is_crypto_ready() -> bool:
    try:
        from cryptography.hazmat.primitives.asymmetric import ec  # noqa: F401
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except Exception:
        return False


def _vapid_path() -> str:
    return os.path.join(get_data_dir(), "vapid_keys.json")


def _subs_path() -> str:
    return os.path.join(get_data_dir(), "push_subscriptions.json")


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def ensure_vapid_keys() -> dict[str, str]:
    """读取或自动生成持久化 VAPID P-256 密钥对（确保手机订阅重启不失效）。"""
    p = _vapid_path()
    with _LOCK:
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("public_key") and d.get("private_pem"):
                    return {
                        "public_key": str(d["public_key"]),
                        "private_pem": str(d["private_pem"]),
                        "subject": str(d.get("subject") or "mailto:push@open-jarvis.app"),
                    }
            except Exception:
                pass
        if not is_crypto_ready():
            return {"public_key": "", "private_pem": "", "subject": "mailto:push@open-jarvis.app"}

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        priv = ec.generate_private_key(ec.SECP256R1())
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        priv_pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        data = {
            "public_key": _b64u_encode(pub_bytes),
            "private_pem": priv_pem,
            "subject": "mailto:push@open-jarvis.app",
            "created_at": now_local().strftime("%Y-%m-%d %H:%M"),
        }
        _atomic_write_json(p, data)
        return {
            "public_key": data["public_key"],
            "private_pem": data["private_pem"],
            "subject": data["subject"],
        }


def get_public_status() -> dict[str, Any]:
    ready = is_crypto_ready()
    keys = ensure_vapid_keys() if ready else {"public_key": ""}
    subs = list_subscriptions()
    return {
        "ok": True,
        "ready": bool(ready and keys.get("public_key")),
        "public_key": keys.get("public_key", ""),
        "subscription_count": len(subs),
    }


def list_subscriptions() -> list[dict[str, Any]]:
    p = _subs_path()
    with _LOCK:
        if not os.path.isfile(p):
            return []
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            return [x for x in d if isinstance(x, dict) and x.get("endpoint")] if isinstance(d, list) else []
        except Exception:
            return []


def save_subscription(sub: dict[str, Any], *, user_agent: str = "") -> dict[str, Any]:
    if not isinstance(sub, dict):
        return {"ok": False, "message": "订阅参数格式无效"}
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "").strip() if isinstance(keys, dict) else ""
    auth = str(keys.get("auth") or "").strip() if isinstance(keys, dict) else ""
    if not endpoint.startswith("https://") or not p256dh or not auth:
        return {"ok": False, "message": "缺少合法的 Push endpoint 或加密密钥"}

    entry = {
        "endpoint": endpoint,
        "keys": {"p256dh": p256dh, "auth": auth},
        "user_agent": (user_agent or "")[:140],
        "updated_at": now_local().strftime("%Y-%m-%d %H:%M"),
    }
    with _LOCK:
        items = list_subscriptions()
        kept = [x for x in items if x.get("endpoint") != endpoint]
        kept.append(entry)
        _atomic_write_json(_subs_path(), kept[-20:])
    return {"ok": True, "count": len(kept), "message": "已开启手机系统推送通知！"}


def remove_subscription(endpoint: str) -> dict[str, Any]:
    ep = (endpoint or "").strip()
    with _LOCK:
        items = list_subscriptions()
        kept = [x for x in items if x.get("endpoint") != ep]
        _atomic_write_json(_subs_path(), kept)
    return {"ok": True, "count": len(kept), "message": "已关闭当前设备的系统推送"}


def _build_vapid_jwt(endpoint: str, private_pem: str, subject: str) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    u = urllib.parse.urlparse(endpoint)
    aud = f"{u.scheme}://{u.netloc}"
    header = _b64u_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    claims = _b64u_encode(json.dumps({
        "aud": aud,
        "exp": int(time.time()) + 43200,
        "sub": subject or "mailto:push@open-jarvis.app",
    }, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{claims}".encode("ascii")

    priv = serialization.load_pem_private_key(private_pem.encode("ascii"), password=None)
    der_sig = priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{header}.{claims}.{_b64u_encode(raw_sig)}"


def encrypt_payload_aes128gcm(plaintext: bytes, ua_p256dh_b64: str, auth_b64: str) -> bytes:
    """RFC 8291 + RFC 8188 aes128gcm 加密，兼容 Apple Push (web.push.apple.com) / FCM / Mozilla。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    ua_pub_bytes = _b64u_decode(ua_p256dh_b64)
    auth_secret = _b64u_decode(auth_b64)
    ua_pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)

    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    ecdh_secret = as_priv.exchange(ec.ECDH(), ua_pub_key)

    # RFC 8291 §3.3: IKM = HKDF(salt=auth_secret, ikm=ecdh_secret, info="WebPush: info\0"||ua_pub||as_pub, L=32)
    prk_key = hmac.new(auth_secret, ecdh_secret, hashlib.sha256).digest()
    key_info = b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes
    ikm = hmac.new(prk_key, key_info + b"\x01", hashlib.sha256).digest()

    # RFC 8188 §2.2-2.3: 从随机 16B salt 与 IKM 派生 CEK(16B) 与 NONCE(12B)
    salt = os.urandom(16)
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    cek = hmac.new(prk, b"Content-Encoding: aes128gcm\x00\x01", hashlib.sha256).digest()[:16]
    nonce = hmac.new(prk, b"Content-Encoding: nonce\x00\x01", hashlib.sha256).digest()[:12]

    # 单块记录分隔符 0x02 + AES-128-GCM 密文
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + struct.pack("!I", 4096) + bytes([len(as_pub_bytes)]) + as_pub_bytes
    return header + ciphertext


def send_web_push(
    title: str,
    body: str,
    *,
    tag: str = "open-jarvis",
    url: str = "/jarvis",
    view: str = "sched",
) -> dict[str, Any]:
    """向所有已订阅设备发送系统级 Web Push 通知，自动清理 404/410 过期订阅。"""
    subs = list_subscriptions()
    if not subs:
        return {"ok": False, "sent": 0, "total": 0, "message": "当前还没有设备开启手机系统推送"}
    if not is_crypto_ready():
        return {"ok": False, "sent": 0, "total": len(subs), "message": "当前运行环境缺少 cryptography，无法发送加密 Web Push"}

    vapid = ensure_vapid_keys()
    if not vapid.get("public_key") or not vapid.get("private_pem"):
        return {"ok": False, "sent": 0, "total": len(subs), "message": "VAPID 密钥初始化失败"}

    payload_bytes = json.dumps(
        {
            "title": (title or "贾维斯提醒").strip()[:80],
            "body": (body or "").strip()[:300],
            "tag": (tag or "open-jarvis")[:40],
            "url": url or "/jarvis",
            "view": view or "sched",
        },
        ensure_ascii=False,
    ).encode("utf-8")

    sent = 0
    errors: list[str] = []
    expired_endpoints: list[str] = []
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    for sub in subs:
        ep = str(sub.get("endpoint") or "")
        k = sub.get("keys") or {}
        try:
            enc_body = encrypt_payload_aes128gcm(payload_bytes, str(k.get("p256dh") or ""), str(k.get("auth") or ""))
            jwt_tok = _build_vapid_jwt(ep, vapid["private_pem"], vapid["subject"])
            req = urllib.request.Request(
                ep,
                data=enc_body,
                headers={
                    "Authorization": f"vapid t={jwt_tok}, k={vapid['public_key']}",
                    "Content-Encoding": "aes128gcm",
                    "Content-Type": "application/octet-stream",
                    "TTL": "86400",
                    "Urgency": "high",
                },
                method="POST",
            )
            with opener.open(req, timeout=12) as resp:
                if 200 <= resp.status < 300:
                    sent += 1
                else:
                    errors.append(f"HTTP {resp.status}")
        except urllib.error.HTTPError as he:
            if he.code in (404, 410):
                expired_endpoints.append(ep)
            detail = ""
            try:
                detail = he.read().decode("utf-8", errors="replace")[:120]
            except Exception:
                pass
            errors.append(f"HTTP {he.code} {detail}".strip())
        except Exception as exc:
            errors.append(str(exc)[:120])

    if expired_endpoints:
        for bad_ep in expired_endpoints:
            remove_subscription(bad_ep)

    return {
        "ok": sent > 0,
        "sent": sent,
        "total": len(subs),
        "expired_removed": len(expired_endpoints),
        "errors": errors,
        "message": (f"已向 {sent} 台设备发送系统通知" if sent > 0 else f"推送失败：{'; '.join(errors[:2]) or '未知原因'}"),
    }
