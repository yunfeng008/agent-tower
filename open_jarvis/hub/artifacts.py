"""轻量产物收件箱（灵感源自 openx）：统一登记 AI 生成的报告、网页、图表、PDF、CSV 等，提供只读安全预览链接。"""

from __future__ import annotations

import base64
import csv
import io
import json
import mimetypes
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
import uuid
from typing import Any

from open_jarvis.config import get_data_dir, load_config, now_local

_STORE_LOCK = threading.RLock()

# 单文件上限 20 MB，避免误塞超大视频或打包产物撑爆本地/同步目录
MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
MAX_PREVIEW_TEXT_CHARS = 250_000
MAX_CSV_ROWS = 200

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]")
_AUTO_REGISTER_EXTS = {
    ".md", ".markdown", ".html", ".htm", ".pdf",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".csv", ".tsv", ".json", ".txt",
}

_EXT_KIND_MAP: dict[str, str] = {
    ".md": "md",
    ".markdown": "md",
    ".mdx": "md",
    ".html": "html",
    ".htm": "html",
    ".pdf": "pdf",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".gif": "image",
    ".svg": "image",
    ".csv": "csv",
    ".tsv": "csv",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
    ".ogg": "audio",
    ".aiff": "audio",
    ".mp4": "video",
    ".webm": "video",
    ".mov": "video",
    ".txt": "text",
    ".log": "text",
    ".py": "code",
    ".js": "code",
    ".ts": "code",
    ".tsx": "code",
    ".jsx": "code",
    ".css": "code",
    ".json": "code",
    ".yaml": "code",
    ".yml": "code",
    ".toml": "code",
    ".sh": "code",
    ".sql": "code",
    ".xml": "code",
    ".swift": "code",
    ".go": "code",
    ".rs": "code",
}

_MIME_OVERRIDE: dict[str, str] = {
    ".md": "text/markdown; charset=utf-8",
    ".markdown": "text/markdown; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".mp3": "audio/mpeg",
    ".aiff": "audio/aiff",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


def artifacts_dir() -> str:
    """产物安全存储目录（独立于 ~/Documents，避免 macOS TCC 权限拦截）。"""
    d = os.path.join(get_data_dir(), "artifacts")
    os.makedirs(d, exist_ok=True)
    return d


def _index_path() -> str:
    return os.path.join(get_data_dir(), "artifacts.jsonl")


def _safe_id(artifact_id: str) -> str:
    return _SAFE_ID_RE.sub("", (artifact_id or "").strip())


def _safe_ext(filename: str) -> str:
    _, ext = os.path.splitext((filename or "").strip().lower())
    ext = re.sub(r"[^a-z0-9.]", "", ext)
    if ext and not ext.startswith("."):
        ext = "." + ext
    return ext[:12]


def _now_str() -> str:
    return now_local().strftime("%Y-%m-%d %H:%M:%S")


def infer_kind(filename: str, explicit_kind: str = "") -> str:
    ek = (explicit_kind or "").strip().lower()
    if ek in {"md", "html", "pdf", "image", "csv", "audio", "video", "code", "text", "other"}:
        return ek
    ext = _safe_ext(filename)
    return _EXT_KIND_MAP.get(ext, "other")


def guess_content_type(filename: str) -> str:
    ext = _safe_ext(filename)
    if ext in _MIME_OVERRIDE:
        return _MIME_OVERRIDE[ext]
    ctype, _ = mimetypes.guess_type(filename)
    if ctype:
        if ctype.startswith("text/") and "charset=" not in ctype:
            return ctype + "; charset=utf-8"
        return ctype
    return "application/octet-stream"


def should_auto_register(rel_path: str) -> bool:
    """判断工单新建文件是否适合自动收入产物收件箱。"""
    ext = _safe_ext(rel_path)
    low = (rel_path or "").replace("\\", "/").lower()
    if ext not in _AUTO_REGISTER_EXTS:
        return False
    # 过滤构建产物、测试快照、锁文件、源码配置文件
    skip_parts = ("node_modules/", ".git/", "__pycache__/", "dist/", "build/", ".venv/")
    if any(p in low for p in skip_parts):
        return False
    base = os.path.basename(low)
    if base in {"package.json", "package-lock.json", "tsconfig.json", "manifest.json"}:
        return False
    return True


def _make_id(prefix: str = "A") -> str:
    return f"{prefix}{now_local().strftime('%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"


def _append_index(entry: dict[str, Any]) -> None:
    os.makedirs(get_data_dir(), exist_ok=True)
    with _STORE_LOCK:
        with open(_index_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _load_local_items_map() -> dict[str, dict[str, Any]]:
    p = _index_path()
    if not os.path.isfile(p):
        return {}
    items: dict[str, dict[str, Any]] = {}
    deleted: set[str] = set()
    with _STORE_LOCK:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        rec = json.loads(ln)
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    aid = _safe_id(str(rec.get("id") or ""))
                    if not aid:
                        continue
                    if rec.get("op") == "delete":
                        deleted.add(aid)
                        items.pop(aid, None)
                    else:
                        if aid in deleted:
                            deleted.discard(aid)
                        items[aid] = rec
        except Exception:
            return {}
    return items


def _public_item(rec: dict[str, Any]) -> dict[str, Any]:
    aid = str(rec.get("id") or "")
    out = dict(rec)
    out["raw_url"] = f"/api/jarvis/artifacts/raw?id={urllib.parse.quote(aid)}"
    out["preview_url"] = f"/api/jarvis/artifacts/preview?id={urllib.parse.quote(aid)}"
    out["open_url"] = f"/jarvis?artifact={urllib.parse.quote(aid)}"
    return out


def _resolve_stored_path(rec: dict[str, Any]) -> str | None:
    """严格校验产物存储路径必须位于 artifacts_dir 内，杜绝路径穿越。"""
    stored_name = os.path.basename(str(rec.get("stored_name") or ""))
    if not stored_name or stored_name in (".", ".."):
        return None
    root = os.path.realpath(artifacts_dir())
    fp = os.path.realpath(os.path.join(root, stored_name))
    if os.path.commonpath([root, fp]) != root:
        return None
    return fp if os.path.isfile(fp) else None


def _call_cloud_bridge(path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any] | None:
    cfg = load_config()
    br = cfg.get("cloud_bridge") or {}
    if cfg.get("mode") != "cloud" or not br.get("enabled") or not br.get("mac_hub_url"):
        return None
    base = str(br["mac_hub_url"]).rstrip("/")
    headers = {"Content-Type": "application/json"}
    if br.get("bridge_token"):
        headers["Authorization"] = f"Bearer {br['bridge_token']}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        timeout = float(br.get("probe_timeout_sec") or 2) + (6 if method == "POST" else 3)
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _write_record_and_file(
    data: bytes,
    *,
    filename: str,
    title: str = "",
    source: str = "cli",
    source_id: str = "",
    kind: str = "",
    origin_name: str = "",
    max_bytes: int = MAX_ARTIFACT_BYTES,
) -> dict[str, Any]:
    if len(data) > max_bytes:
        mb = round(max_bytes / (1024 * 1024), 1)
        return {"ok": False, "message": f"文件超过 {mb} MB 上限，未收入产物收件箱。"}

    ext = _safe_ext(filename) or ".bin"
    aid = _make_id("A")
    stored_name = f"{aid}{ext}"
    dst = os.path.join(artifacts_dir(), stored_name)
    tmp = dst + ".tmp"
    with _STORE_LOCK:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dst)

    clean_name = os.path.basename((origin_name or filename or stored_name).strip()) or stored_name
    clean_title = (title or os.path.splitext(clean_name)[0] or clean_name).strip()[:80]
    art_kind = infer_kind(clean_name, kind)
    rec: dict[str, Any] = {
        "op": "add",
        "id": aid,
        "title": clean_title,
        "filename": clean_name,
        "stored_name": stored_name,
        "ext": ext,
        "kind": art_kind,
        "content_type": guess_content_type(clean_name),
        "size_bytes": len(data),
        "source": (source or "cli").strip()[:32],
        "source_id": (source_id or "").strip()[:64],
        "created_at": _now_str(),
        "created_ts": round(time.time(), 3),
    }
    _append_index(rec)
    pub = _public_item(rec)
    return {
        "ok": True,
        "artifact": pub,
        "url": pub["open_url"],
        "message": f"已收入产物收件箱：{clean_title}（{art_kind}）",
    }


def register_artifact(
    file_path: str,
    *,
    title: str = "",
    source: str = "cli",
    source_id: str = "",
    kind: str = "",
    max_bytes: int = MAX_ARTIFACT_BYTES,
) -> dict[str, Any]:
    """将本地文件安全镜像并登记进产物收件箱。"""
    fp = os.path.abspath(os.path.expanduser((file_path or "").strip()))
    if not fp or not os.path.isfile(fp):
        return {"ok": False, "message": f"文件不存在：{file_path}"}
    try:
        sz = os.path.getsize(fp)
    except OSError as exc:
        return {"ok": False, "message": f"无法读取文件大小：{exc}"}
    if sz > max_bytes:
        mb = round(max_bytes / (1024 * 1024), 1)
        return {"ok": False, "message": f"文件超过 {mb} MB 上限（当前 {round(sz / (1024 * 1024), 1)} MB）。"}

    ext = _safe_ext(fp) or ".bin"
    aid = _make_id("A")
    stored_name = f"{aid}{ext}"
    dst = os.path.join(artifacts_dir(), stored_name)
    tmp = dst + ".tmp"
    try:
        with _STORE_LOCK:
            shutil.copyfile(fp, tmp)
            os.replace(tmp, dst)
    except OSError as exc:
        return {"ok": False, "message": f"镜像产物失败：{exc}"}

    clean_name = os.path.basename(fp)
    clean_title = (title or os.path.splitext(clean_name)[0] or clean_name).strip()[:80]
    art_kind = infer_kind(clean_name, kind)
    rec: dict[str, Any] = {
        "op": "add",
        "id": aid,
        "title": clean_title,
        "filename": clean_name,
        "stored_name": stored_name,
        "ext": ext,
        "kind": art_kind,
        "content_type": guess_content_type(clean_name),
        "size_bytes": sz,
        "source": (source or "cli").strip()[:32],
        "source_id": (source_id or "").strip()[:64],
        "created_at": _now_str(),
        "created_ts": round(time.time(), 3),
    }
    _append_index(rec)
    pub = _public_item(rec)
    return {
        "ok": True,
        "artifact": pub,
        "url": pub["open_url"],
        "message": f"已收入产物收件箱：{clean_title}（{art_kind}）",
    }


def register_artifact_bytes(
    content_bytes: bytes,
    *,
    filename: str,
    title: str = "",
    source: str = "cli",
    source_id: str = "",
    kind: str = "",
) -> dict[str, Any]:
    """直接用内存字节写入并登记产物（适合 API / base64 推送）。"""
    return _write_record_and_file(
        content_bytes,
        filename=filename,
        title=title,
        source=source,
        source_id=source_id,
        kind=kind,
        origin_name=filename,
    )


def register_from_api_payload(body: dict[str, Any]) -> dict[str, Any]:
    """处理 POST /api/jarvis/artifacts/register：支持本地 file_path 或 text/content_base64。"""
    title = str(body.get("title") or "").strip()
    source = str(body.get("source") or "api").strip()
    source_id = str(body.get("source_id") or "").strip()
    kind = str(body.get("kind") or "").strip()
    filename = str(body.get("filename") or "").strip()

    b64 = body.get("content_base64")
    if isinstance(b64, str) and b64.strip():
        try:
            raw = base64.b64decode(b64.strip(), validate=False)
        except Exception as exc:
            return {"ok": False, "message": f"content_base64 解码失败：{exc}"}
        if not filename:
            filename = (title or "artifact") + ".bin"
        return register_artifact_bytes(raw, filename=filename, title=title, source=source, source_id=source_id, kind=kind)

    text = body.get("text")
    if isinstance(text, str):
        if not filename:
            ext = ".md" if kind == "md" else (".html" if kind == "html" else ".txt")
            filename = (title or "artifact") + ext
        return register_artifact_bytes(text.encode("utf-8"), filename=filename, title=title, source=source, source_id=source_id, kind=kind)

    file_path = str(body.get("file_path") or "").strip()
    if file_path:
        return register_artifact(file_path, title=title, source=source, source_id=source_id, kind=kind)

    return {"ok": False, "message": "请提供 file_path、text 或 content_base64。"}


def list_artifacts(*, limit: int = 50, kind: str = "", source: str = "") -> list[dict[str, Any]]:
    """按时间倒排返回产物清单；云端模式会尽量合并家里 Mac 的本地产物。"""
    items = list(_load_local_items_map().values())
    seen = {str(x.get("id") or "") for x in items}

    q_parts = [f"limit={max(1, min(100, int(limit or 50)))}"]
    if kind.strip():
        q_parts.append(f"kind={urllib.parse.quote(kind.strip())}")
    if source.strip():
        q_parts.append(f"source={urllib.parse.quote(source.strip())}")
    bridged = _call_cloud_bridge("/api/jarvis/artifacts?" + "&".join(q_parts), method="GET")
    if isinstance(bridged, dict) and bridged.get("ok"):
        for it in (bridged.get("items") or []):
            if isinstance(it, dict) and it.get("id") and it["id"] not in seen:
                it_copy = dict(it)
                it_copy["remote"] = True
                items.append(it_copy)
                seen.add(str(it["id"]))

    kf = (kind or "").strip().lower()
    sf = (source or "").strip().lower()
    if kf and kf != "all":
        items = [x for x in items if str(x.get("kind") or "").lower() == kf]
    if sf and sf != "all":
        items = [x for x in items if str(x.get("source") or "").lower() == sf]

    items.sort(key=lambda x: float(x.get("created_ts") or 0), reverse=True)
    return [_public_item(x) for x in items[: max(1, min(200, int(limit or 50)))]]


def get_artifact(artifact_id: str) -> dict[str, Any] | None:
    aid = _safe_id(artifact_id)
    if not aid:
        return None
    rec = _load_local_items_map().get(aid)
    if rec:
        return _public_item(rec)
    return None


def csv_to_table(text: str, *, delimiter: str = ",", max_rows: int = MAX_CSV_ROWS) -> dict[str, Any]:
    """轻量解析 CSV/TSV 前 N 行，供前端直接渲染表格。"""
    reader = csv.reader(io.StringIO(text or ""), delimiter=delimiter)
    rows: list[list[str]] = []
    truncated = False
    for row in reader:
        if len(rows) >= max_rows + 1:
            truncated = True
            break
        rows.append([c[:240] for c in row[:40]])
    headers = rows[0] if rows else []
    body = rows[1:] if len(rows) > 1 else []
    return {"headers": headers, "rows": body, "truncated": truncated}


def read_artifact_raw(artifact_id: str) -> dict[str, Any]:
    """读取产物原始字节及 Content-Type；若本地不存在且为云端模式则经桥接读取。"""
    aid = _safe_id(artifact_id)
    if not aid:
        return {"ok": False, "message": "无效的产物 ID。"}
    rec = _load_local_items_map().get(aid)
    if rec:
        fp = _resolve_stored_path(rec)
        if not fp:
            return {"ok": False, "message": "产物文件已丢失。"}
        try:
            with open(fp, "rb") as f:
                data = f.read()
        except OSError as exc:
            return {"ok": False, "message": f"读取产物失败：{exc}"}
        return {
            "ok": True,
            "artifact": _public_item(rec),
            "bytes": data,
            "content_type": str(rec.get("content_type") or guess_content_type(str(rec.get("filename") or ""))),
        }
    return {"ok": False, "message": f"未找到产物 {aid}。"}


def preview_artifact(artifact_id: str) -> dict[str, Any]:
    """返回适合手机/PWA 直接渲染的结构化预览信息。"""
    aid = _safe_id(artifact_id)
    if not aid:
        return {"ok": False, "message": "无效的产物 ID。"}
    rec = _load_local_items_map().get(aid)
    if not rec:
        bridged = _call_cloud_bridge(f"/api/jarvis/artifacts/preview?id={urllib.parse.quote(aid)}", method="GET")
        if isinstance(bridged, dict) and bridged.get("ok"):
            return bridged
        return {"ok": False, "message": f"未找到产物 {aid}。"}

    pub = _public_item(rec)
    kind = str(pub.get("kind") or "other")
    res: dict[str, Any] = {"ok": True, "artifact": pub}
    if kind in {"md", "code", "text", "csv", "html"}:
        raw = read_artifact_raw(aid)
        if not raw.get("ok"):
            return raw
        text = raw["bytes"].decode("utf-8", errors="replace")
        truncated = len(text) > MAX_PREVIEW_TEXT_CHARS
        if truncated:
            text = text[:MAX_PREVIEW_TEXT_CHARS]
        res["truncated"] = truncated
        if kind == "csv":
            delim = "\t" if str(pub.get("ext") or "") == ".tsv" else ","
            res["table"] = csv_to_table(text, delimiter=delim)
            res["text"] = text[:20_000]
        elif kind != "html":
            res["text"] = text
    return res


def delete_artifact(artifact_id: str) -> dict[str, Any]:
    """从收件箱移除产物（索引写入 delete 记录并清理镜像文件）。"""
    aid = _safe_id(artifact_id)
    if not aid:
        return {"ok": False, "message": "无效的产物 ID。"}
    rec = _load_local_items_map().get(aid)
    if not rec:
        bridged = _call_cloud_bridge("/api/jarvis/artifacts/delete", method="POST", payload={"id": aid})
        if isinstance(bridged, dict) and bridged.get("ok"):
            return bridged
        return {"ok": False, "message": f"未找到产物 {aid}。"}
    fp = _resolve_stored_path(rec)
    _append_index({"op": "delete", "id": aid, "deleted_at": _now_str(), "created_ts": round(time.time(), 3)})
    if fp:
        try:
            os.remove(fp)
        except OSError:
            pass
    return {"ok": True, "message": f"已移除产物：{rec.get('title') or aid}"}
