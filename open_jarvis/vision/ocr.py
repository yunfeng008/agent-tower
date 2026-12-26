"""双引擎识图 + 原图附件持久化与云端→Mac 桥接同步。

核心能力：
1. 原图安全落盘到 local/data/uploads/（滚动保留最近 100 张），云端模式下自动经 Tailscale 同步一份原图到家里 Mac；
2. 按 thread_id 记录最近上传的图片元信息，供对话派单时自动将 Mac 高清原图路径交给本地 Agent（codex -i / claude / agy 等）；
3. 多模态视觉 API（支持关思考提速 + 多模型容错回退）+ macOS 本地 Apple Vision OCR 兜底。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from open_jarvis.config import get_api_key, get_data_dir, load_config, now_local, resolve_path

_UPLOAD_LOCK = threading.RLock()
_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def uploads_dir() -> str:
    d = os.path.join(get_data_dir(), "uploads")
    os.makedirs(d, exist_ok=True)
    return d


def _uploads_index_path() -> str:
    return os.path.join(uploads_dir(), "index.json")


def _load_uploads_index() -> dict[str, Any]:
    p = _uploads_index_path()
    if not os.path.isfile(p):
        return {"by_id": {}, "by_thread": {}}
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("by_id", {})
            d.setdefault("by_thread", {})
            return d
    except Exception:
        pass
    return {"by_id": {}, "by_thread": {}}


def _save_uploads_index(idx: dict[str, Any]) -> None:
    p = _uploads_index_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _prune_old_uploads(keep: int = 100) -> None:
    udir = uploads_dir()
    try:
        imgs = sorted(
            [fn for fn in os.listdir(udir) if fn.startswith("img_") and os.path.isfile(os.path.join(udir, fn))]
        )
        if len(imgs) > keep:
            for old in imgs[:-keep]:
                try:
                    os.remove(os.path.join(udir, old))
                except Exception:
                    pass
    except Exception:
        pass


def _strip_data_url(image_b64: str, mime: str) -> tuple[str, str]:
    raw = (image_b64 or "").strip()
    m_out = (mime or "image/jpeg").strip().lower()
    if raw.startswith("data:") and "," in raw:
        head, raw = raw.split(",", 1)
        m = re.match(r"^data:([^;]+);base64$", head.strip(), re.IGNORECASE)
        if m:
            m_out = m.group(1).strip().lower()
    return raw.strip(), m_out


def _sync_image_to_mac(raw_b64: str, mime: str, filename: str, thread_id: str) -> tuple[bool, str, str]:
    """云端模式下经 Tailscale 桥接把原图同步到家里 Mac 的 local/data/uploads/，返回 (ok, mac_path, err)。"""
    cfg = load_config()
    if cfg.get("mode") != "cloud":
        return False, "", ""
    br = cfg.get("cloud_bridge") or {}
    if not br.get("enabled") or not br.get("mac_hub_url"):
        return False, "", "未启用 Mac 桥接"

    base = str(br["mac_hub_url"]).rstrip("/")
    headers = {"Content-Type": "application/json"}
    if br.get("bridge_token"):
        headers["Authorization"] = f"Bearer {br['bridge_token']}"
    body = json.dumps(
        {"image_b64": raw_b64, "mime": mime, "filename": filename, "thread_id": thread_id},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(base + "/api/jarvis/uploads/receive", data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    timeout = max(5.0, float(br.get("probe_timeout_sec") or 2) + 8.0)
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(data, dict) and data.get("ok") and data.get("local_path"):
            return True, str(data["local_path"]), ""
        return False, "", str((data or {}).get("message") or "Mac 拒收图片")
    except Exception as exc:
        return False, "", f"Mac 当前离线或同步超时({exc})"


def save_uploaded_image(
    image_b64: str,
    *,
    mime: str = "image/jpeg",
    filename: str = "",
    thread_id: str = "main",
    sync_to_mac: bool = True,
) -> dict[str, Any]:
    """将上传图片解码落盘（云端模式下自动经 Tailscale 同步原图到 Mac），并登记到当前会话附件表。"""
    raw_b64, clean_mime = _strip_data_url(image_b64, mime)
    if not raw_b64:
        return {"ok": False, "message": "图片数据为空"}
    try:
        img_bytes = base64.b64decode(raw_b64)
    except Exception as exc:
        return {"ok": False, "message": f"图片 base64 解码失败：{exc}"}
    if len(img_bytes) < 32:
        return {"ok": False, "message": "图片内容过小或已损坏"}

    ext = _MIME_TO_EXT.get(clean_mime, ".jpg")
    safe_fn = ""
    if filename:
        base_fn = os.path.basename(filename.strip())
        if re.fullmatch(r"img_[0-9A-Za-z_-]+\.(?:jpg|jpeg|png|webp|gif)", base_fn):
            safe_fn = base_fn
    if not safe_fn:
        img_id = f"img_{now_local().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        safe_fn = img_id + ext
    else:
        img_id = os.path.splitext(safe_fn)[0]

    local_path = os.path.abspath(os.path.join(uploads_dir(), safe_fn))
    with _UPLOAD_LOCK:
        with open(local_path, "wb") as f:
            f.write(img_bytes)
        _prune_old_uploads(keep=100)

    cfg = load_config()
    is_cloud = cfg.get("mode") == "cloud"
    synced_to_mac = not is_cloud
    mac_path = local_path if not is_cloud else ""
    sync_note = ""
    if is_cloud and sync_to_mac:
        ok_sync, m_path, err_sync = _sync_image_to_mac(raw_b64, clean_mime, safe_fn, thread_id or "main")
        synced_to_mac = ok_sync
        mac_path = m_path
        sync_note = "" if ok_sync else err_sync

    meta = {
        "image_id": img_id,
        "filename": safe_fn,
        "mime": clean_mime,
        "size": len(img_bytes),
        "local_path": local_path,
        "mac_path": mac_path,
        "synced_to_mac": synced_to_mac,
        "sync_note": sync_note,
        "thread_id": (thread_id or "main").strip() or "main",
        "ts": time.time(),
        "created_at": now_local().strftime("%Y-%m-%d %H:%M:%S"),
    }

    with _UPLOAD_LOCK:
        idx = _load_uploads_index()
        by_id = idx["by_id"]
        by_id[img_id] = meta
        # 索引最多保留最近 120 条
        if len(by_id) > 120:
            oldest = sorted(by_id.items(), key=lambda kv: float(kv[1].get("ts") or 0))[:-120]
            for k, _ in oldest:
                by_id.pop(k, None)
        tid = meta["thread_id"]
        t_list = [x for x in (idx["by_thread"].get(tid) or []) if x != img_id]
        t_list.append(img_id)
        idx["by_thread"][tid] = t_list[-5:]
        _save_uploads_index(idx)

    return {"ok": True, **meta}


def get_uploaded_image(image_id: str) -> dict[str, Any] | None:
    iid = (image_id or "").strip()
    if not iid:
        return None
    with _UPLOAD_LOCK:
        idx = _load_uploads_index()
        meta = idx["by_id"].get(iid)
        return dict(meta) if isinstance(meta, dict) else None


def load_uploaded_image_b64(image_id: str) -> tuple[str, str, dict[str, Any] | None]:
    meta = get_uploaded_image(image_id)
    if not meta:
        return "", "image/jpeg", None
    lp = str(meta.get("local_path") or "")
    if not lp or not os.path.isfile(lp):
        return "", "image/jpeg", meta
    try:
        with open(lp, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return b64, str(meta.get("mime") or "image/jpeg"), meta
    except Exception:
        return "", "image/jpeg", meta


def get_recent_thread_images(thread_id: str = "main", *, max_age_sec: int = 1800, limit: int = 3) -> list[dict[str, Any]]:
    """获取当前话题近期上传的图片附件（默认 30 分钟内），供派单给本地 Agent 自动附带高清原图。"""
    tid = (thread_id or "main").strip() or "main"
    now = time.time()
    out: list[dict[str, Any]] = []
    with _UPLOAD_LOCK:
        idx = _load_uploads_index()
        ids = list(idx["by_thread"].get(tid) or [])
        for iid in reversed(ids):
            meta = idx["by_id"].get(iid)
            if not isinstance(meta, dict):
                continue
            if now - float(meta.get("ts") or 0) > max_age_sec:
                continue
            out.append(dict(meta))
            if len(out) >= limit:
                break
    return list(reversed(out))


def _call_vision_endpoint(
    api_base: str,
    model: str,
    api_key: str,
    *,
    raw_b64: str,
    mime: str,
    prompt: str,
    disable_thinking: bool = True,
    timeout: int = 40,
) -> tuple[bool, str]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt or "请准确提取图片中的所有文字与关键信息。"},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{raw_b64}"}},
            ],
        }],
    }
    # 智谱 glm-4.6v / glm-4.5v 默认开启深度思考耗时 13~40s，关闭思考后 2~3s 即返同等准确结果
    if disable_thinking and "bigmodel.cn" in api_base.lower() and model.lower().startswith(("glm-4.6v", "glm-4.5v")):
        payload["thinking"] = {"type": "disabled"}

    req = urllib.request.Request(
        api_base.rstrip("/") + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        txt = str(msg.get("content") or "").strip()
        if txt:
            return True, txt
        return False, f"{model} 返回空内容"
    except urllib.error.HTTPError as he:
        err_body = ""
        try:
            err_body = he.read().decode("utf-8", errors="replace").strip()[:220]
        except Exception:
            pass
        return False, f"HTTP {he.code}({model}): {err_body or he.reason}"
    except Exception as exc:
        return False, f"{model} 调用异常: {exc}"


def extract_image_context(image_b64: str, mime: str = "image/jpeg", prompt: str = "") -> tuple[bool, str]:
    """将图片解析为文字摘要/OCR 文本，交给大脑执行后续理解或日程入库。"""
    raw_b64, clean_mime = _strip_data_url(image_b64, mime)
    if not raw_b64:
        return False, "图片数据为空。"

    cfg = load_config()
    ai = cfg.get("ai") or {}
    v_base = str(ai.get("vision_api_base") or ai.get("api_base") or "").strip().rstrip("/")
    v_model = str(ai.get("vision_model") or "").strip()
    v_key = get_api_key(cfg, kind="vision")
    errors: list[str] = []

    # 1. 多模态视觉 API（支持自动容错回退：主模型 -> 备选同平台视觉模型）
    if v_base and v_model and v_key:
        candidates: list[tuple[str, str]] = [(v_base, v_model)]
        if "bigmodel.cn" in v_base.lower():
            for fb_base, fb_model in [
                (v_base, "glm-4.5v"),
                ("https://open.bigmodel.cn/api/paas/v4", "glm-4v-flash"),
            ]:
                if (fb_base, fb_model) not in candidates:
                    candidates.append((fb_base, fb_model))

        for c_base, c_model in candidates:
            ok, res = _call_vision_endpoint(
                c_base,
                c_model,
                v_key,
                raw_b64=raw_b64,
                mime=clean_mime,
                prompt=prompt,
                disable_thinking=bool(ai.get("disable_thinking_for_fast", True)),
                timeout=35,
            )
            if ok:
                return True, f"【视觉模型识别结果】\n{res}"
            errors.append(res)
            print(f"[vision] fallback after error: {res}", file=sys.stderr, flush=True)

    # 2. 回退到 macOS 本地 Apple Vision 离线 OCR 可执行文件（如配置了 ocr_bin）
    ocr_bin = resolve_path(str((cfg.get("paths") or {}).get("ocr_bin") or ""))
    if ocr_bin and os.path.isfile(ocr_bin) and os.access(ocr_bin, os.X_OK):
        try:
            img_bytes = base64.b64decode(raw_b64)
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
                tf.write(img_bytes)
                tmp_path = tf.name
            try:
                p = subprocess.run([ocr_bin, tmp_path], capture_output=True, text=True, timeout=20, check=False)
                if p.returncode == 0 and (p.stdout or "").strip():
                    return True, f"【本机 Apple Vision 离线 OCR 识别文字】\n{p.stdout.strip()}"
            finally:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
        except Exception as exc:
            errors.append(f"本机 OCR 异常: {exc}")

    if errors:
        return False, "识图失败：" + "；".join(errors[:2])[:260]
    return False, "未配置视觉模型(ai.vision_model)且本机未提供离线 OCR 工具。"
