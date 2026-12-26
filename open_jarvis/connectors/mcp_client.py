"""标准 MCP（Model Context Protocol）客户端连接器（纯 Python 3.9+ 标准库）。

支持现代 MCP Streamable HTTP（JSON-RPC 2.0 over HTTP / SSE 响应），零第三方依赖：
- 配置与 Bearer Token 统一保存在 gitignored 的 local/data/connectors.json（0600 权限），绝不回显明文密钥；
- 支持一键验证连通（initialize + tools/list）、缓存工具 Schema、随时刷新与断开；
- 动态暴露给大脑 Function Calling（命名空间 mcp__<server_id>__<tool>），所有返回结果自动经过防提示词注入护栏。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from open_jarvis.config import get_api_key, load_config, now_local
from open_jarvis.connectors import hub_connectors

_LOCK = threading.RLock()
_MCP_PROTOCOL_VERSION = "2025-03-26"
_MAX_TOOLS_PER_SERVER = 24
_MAX_TOTAL_MCP_TOOLS = 16


def _safe_slug(raw: str, max_len: int = 24) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]", "_", (raw or "").strip())
    s = re.sub(r"_+", "_", s).strip("_")
    return s[:max_len] or "tool"


def _make_tool_alias(server_id: str, tool_name: str) -> str:
    """生成严格符合 OpenAI/GLM/Anthropic 工具名规范（<=64 字符）的唯一别名。"""
    sid = _safe_slug(server_id, 14)
    tname = _safe_slug(tool_name, 34)
    alias = f"mcp__{sid}__{tname}"
    if len(alias) <= 64:
        return alias
    digest = hashlib.sha1(f"{server_id}:{tool_name}".encode("utf-8")).hexdigest()[:6]
    return f"mcp__{sid[:10]}__{tname[:30]}_{digest}"[:64]


def _validate_mcp_url(url: str) -> tuple[bool, str]:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False, "MCP 服务地址必须以 http:// 或 https:// 开头"
    parsed = urllib.parse.urlparse(u)
    if not parsed.hostname:
        return False, "MCP 服务地址格式无效（缺少主机名）"
    return True, u


def _mask_url(url: str) -> str:
    try:
        p = urllib.parse.urlparse(url)
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
        path = p.path or ""
        return f"{p.scheme}://{host}{port}{path}"
    except Exception:
        return (url or "")[:64]


def _parse_rpc_response(content_type: str, raw_bytes: bytes, expected_id: int | str | None = None) -> dict[str, Any]:
    """兼容 application/json 与 text/event-stream（Streamable HTTP SSE）两种 MCP 响应格式。"""
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    ctype = (content_type or "").lower()
    if "text/event-stream" in ctype or text.startswith("event:") or text.startswith("data:"):
        objs: list[dict[str, Any]] = []
        buf_lines: list[str] = []

        def _flush() -> None:
            if not buf_lines:
                return
            payload = "\n".join(buf_lines).strip()
            buf_lines.clear()
            if not payload or payload == "[DONE]":
                return
            try:
                obj = json.loads(payload)
                if isinstance(obj, dict):
                    objs.append(obj)
            except Exception:
                pass

        for ln in text.splitlines():
            if not ln.strip():
                _flush()
                continue
            if ln.startswith("data:"):
                buf_lines.append(ln[5:].lstrip())
        _flush()

        if expected_id is not None:
            for obj in reversed(objs):
                if obj.get("id") == expected_id:
                    return obj
        for obj in reversed(objs):
            if "result" in obj or "error" in obj:
                return obj
        return objs[-1] if objs else {}

    data = json.loads(text)
    if isinstance(data, list):
        if expected_id is not None:
            for obj in data:
                if isinstance(obj, dict) and obj.get("id") == expected_id:
                    return obj
        for obj in data:
            if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                return obj
        return {}
    return data if isinstance(data, dict) else {}


def _rpc_post(
    url: str,
    payload: dict[str, Any],
    *,
    token: str = "",
    session_id: str = "",
    timeout: int = 15,
) -> tuple[bool, dict[str, Any], str, str]:
    """向 MCP Server 发送 JSON-RPC 2.0 POST，返回 (ok, resp_dict, new_session_id, err_msg)。"""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "Open-Jarvis-MCP/0.1",
        "MCP-Protocol-Version": _MCP_PROTOCOL_VERSION,
    }
    if token:
        headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    if session_id:
        headers["Mcp-Session-Id"] = session_id

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            new_sid = str(resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or session_id or "").strip()
            ctype = str(resp.headers.get("Content-Type") or "")
            raw = resp.read(512_000)
        if payload.get("id") is None:
            return True, {}, new_sid, ""
        parsed = _parse_rpc_response(ctype, raw, expected_id=payload.get("id"))
        if "error" in parsed and isinstance(parsed["error"], dict):
            emsg = str(parsed["error"].get("message") or parsed["error"])
            return False, parsed, new_sid, f"MCP 错误：{emsg}"
        return True, parsed, new_sid, ""
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(400).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        return False, {}, session_id, f"HTTP {exc.code}" + (f": {detail[:140]}" if detail else "")
    except Exception as exc:
        return False, {}, session_id, str(exc)


def _handshake_session(url: str, *, token: str = "", timeout: int = 12) -> tuple[bool, str, dict[str, Any], str]:
    """执行标准 MCP initialize + notifications/initialized 握手，返回 (ok, session_id, server_info, err)。"""
    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": _MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "Open-Jarvis", "version": "0.1.0"},
        },
    }
    ok, data, sid, err = _rpc_post(url, init_req, token=token, timeout=timeout)
    if not ok:
        return False, "", {}, err
    res = data.get("result") if isinstance(data.get("result"), dict) else {}
    # 规范要求发送 initialized 通知（部分轻量服务端返回 202/204 或忽略，失败不阻断）
    _rpc_post(
        url,
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        token=token,
        session_id=sid,
        timeout=min(timeout, 6),
    )
    return True, sid, res, ""


def _sanitize_tool_schema(raw_schema: Any) -> dict[str, Any]:
    """清理外部 MCP 工具的 JSON Schema，确保兼容主流 OpenAI-compatible Function Calling 接口。"""
    if not isinstance(raw_schema, dict):
        return {"type": "object", "properties": {}, "required": []}
    props_in = raw_schema.get("properties")
    props: dict[str, Any] = {}
    if isinstance(props_in, dict):
        for k, v in list(props_in.items())[:24]:
            if not isinstance(v, dict):
                continue
            item: dict[str, Any] = {"type": str(v.get("type") or "string")}
            if v.get("description"):
                item["description"] = str(v["description"])[:160]
            if isinstance(v.get("enum"), list) and v["enum"]:
                item["enum"] = v["enum"][:20]
            if item["type"] == "array":
                sub = v.get("items")
                item["items"] = {"type": str(sub.get("type") or "string")} if isinstance(sub, dict) else {"type": "string"}
            props[str(k)] = item
    req = [str(r) for r in (raw_schema.get("required") or []) if str(r) in props]
    return {"type": "object", "properties": props, "required": req}


def discover_mcp_tools(url: str, *, token: str = "", timeout: int = 12) -> tuple[bool, list[dict[str, Any]], str, str]:
    """连接 MCP Server 并拉取可用工具列表，返回 (ok, tools, server_title, err)。"""
    ok_init, sid, info, err = _handshake_session(url, token=token, timeout=timeout)
    if not ok_init:
        return False, [], "", err
    server_title = str(((info.get("serverInfo") or {}) if isinstance(info, dict) else {}).get("name") or "").strip()
    ok_ls, data, _sid2, err_ls = _rpc_post(
        url,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        token=token,
        session_id=sid,
        timeout=timeout,
    )
    if not ok_ls:
        return False, [], server_title, err_ls
    raw_tools = ((data.get("result") or {}) if isinstance(data.get("result"), dict) else {}).get("tools") or []
    cleaned: list[dict[str, Any]] = []
    for t in raw_tools[:_MAX_TOOLS_PER_SERVER]:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        cleaned.append({
            "name": str(t["name"]).strip(),
            "description": str(t.get("description") or "").strip()[:220],
            "inputSchema": _sanitize_tool_schema(t.get("inputSchema")),
        })
    return True, cleaned, server_title, ""


def _load_mcp_servers() -> list[dict[str, Any]]:
    store = hub_connectors._load_store()
    raw = store.get("mcp_servers")
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, dict) and x.get("id") and x.get("url")]


def _save_mcp_servers(servers: list[dict[str, Any]]) -> None:
    store = hub_connectors._load_store()
    store["mcp_servers"] = servers
    hub_connectors._save_store(store)


def _resolve_server_token(srv: dict[str, Any]) -> str:
    """解析 MCP 服务鉴权 Token：支持 token_source='ai_key' 动态复用主模型 API Key（换 Key 自动同步）。"""
    if str(srv.get("token_source") or "").strip().lower() == "ai_key":
        return get_api_key(load_config())
    return str(srv.get("token") or "").strip()


def list_mcp_servers_public() -> list[dict[str, Any]]:
    """返回已配置的 MCP 服务列表（绝不返回 token 明文）。"""
    out: list[dict[str, Any]] = []
    with _LOCK:
        servers = _load_mcp_servers()
    for srv in servers:
        tools_list = srv.get("tools") if isinstance(srv.get("tools"), list) else []
        out.append({
            "id": str(srv.get("id") or ""),
            "name": str(srv.get("name") or srv.get("id") or "MCP 服务"),
            "url": _mask_url(str(srv.get("url") or "")),
            "enabled": bool(srv.get("enabled", True)),
            "has_token": bool(_resolve_server_token(srv)),
            "token_source": str(srv.get("token_source") or ""),
            "tool_count": len(tools_list),
            "tools_preview": [str(t.get("name") or "") for t in tools_list[:6] if isinstance(t, dict)],
            "updated_at": str(srv.get("updated_at") or ""),
        })
    return out


def save_mcp_server(
    *,
    name: str = "",
    url: str = "",
    token: str = "",
    token_source: str = "",
    server_id: str = "",
    test_conn: bool = True,
) -> dict[str, Any]:
    """新增或更新一个标准 MCP 服务连接，并在 test_conn=True 时自动握手拉取工具清单。"""
    ok_u, clean_url = _validate_mcp_url(url)
    if not ok_u:
        return {"ok": False, "message": clean_url}

    clean_source = (token_source or "").strip().lower()
    if clean_source not in ("", "ai_key"):
        clean_source = ""
    clean_tok = "" if clean_source == "ai_key" else (token or "").strip()
    clean_name = (name or "").strip()[:40]

    with _LOCK:
        servers = _load_mcp_servers()
        existing = next((s for s in servers if server_id and s.get("id") == server_id), None)
        if existing and not clean_source and not clean_tok:
            clean_source = str(existing.get("token_source") or "").strip().lower()
            clean_tok = "" if clean_source == "ai_key" else str(existing.get("token") or "")

    effective_tok = get_api_key(load_config()) if clean_source == "ai_key" else clean_tok

    discovered: list[dict[str, Any]] = []
    server_title = ""
    if test_conn:
        ok_d, discovered, server_title, err = discover_mcp_tools(clean_url, token=effective_tok, timeout=15)
        if not ok_d:
            return {"ok": False, "message": f"MCP 握手失败（请确认服务支持 Streamable HTTP JSON-RPC）：{err}"}

    final_name = clean_name or server_title or (urllib.parse.urlparse(clean_url).hostname or "MCP 服务")
    sid = (existing["id"] if existing else (server_id.strip() or f"mcp_{uuid.uuid4().hex[:6]}"))
    sid = _safe_slug(sid, 18)

    record = {
        "id": sid,
        "name": final_name,
        "url": clean_url,
        "token": clean_tok,
        "token_source": clean_source,
        "enabled": True,
        "tools": discovered if test_conn else (existing.get("tools", []) if existing else []),
        "updated_at": now_local().strftime("%Y-%m-%d %H:%M"),
    }

    with _LOCK:
        servers = _load_mcp_servers()
        replaced = False
        for i, s in enumerate(servers):
            if s.get("id") == sid:
                servers[i] = record
                replaced = True
                break
        if not replaced:
            servers.append(record)
        _save_mcp_servers(servers)

    return {
        "ok": True,
        "id": sid,
        "name": final_name,
        "tool_count": len(record["tools"]),
        "message": f"MCP 服务「{final_name}」已连接（发现 {len(record['tools'])} 个工具）！",
    }


def refresh_mcp_server(server_id: str) -> dict[str, Any]:
    """重新连接指定 MCP Server 刷新其暴露的工具清单。"""
    sid = (server_id or "").strip()
    with _LOCK:
        servers = _load_mcp_servers()
        target = next((s for s in servers if s.get("id") == sid), None)
    if not target:
        return {"ok": False, "message": f"未找到 MCP 服务：{sid}"}
    ok_d, discovered, _title, err = discover_mcp_tools(str(target.get("url") or ""), token=_resolve_server_token(target), timeout=15)
    if not ok_d:
        return {"ok": False, "message": f"刷新 MCP 工具失败：{err}"}
    with _LOCK:
        servers = _load_mcp_servers()
        for s in servers:
            if s.get("id") == sid:
                s["tools"] = discovered
                s["updated_at"] = now_local().strftime("%Y-%m-%d %H:%M")
                break
        _save_mcp_servers(servers)
    return {"ok": True, "tool_count": len(discovered), "message": f"已刷新「{target.get('name')}」，当前可用 {len(discovered)} 个工具。"}


def disconnect_mcp_server(server_id: str) -> dict[str, Any]:
    """断开并移除指定 MCP 服务配置。"""
    sid = (server_id or "").strip()
    with _LOCK:
        servers = _load_mcp_servers()
        kept = [s for s in servers if s.get("id") != sid]
        if len(kept) == len(servers):
            return {"ok": False, "message": f"未找到 MCP 服务：{sid}"}
        _save_mcp_servers(kept)
    return {"ok": True, "message": "已断开该 MCP 服务连接"}


def build_mcp_tool_schemas(max_total: int = _MAX_TOTAL_MCP_TOOLS) -> list[dict[str, Any]]:
    """将已启用 MCP 服务发现的工具转换为 OpenAI Function Calling Tool Schemas。"""
    schemas: list[dict[str, Any]] = []
    with _LOCK:
        servers = _load_mcp_servers()
    for srv in servers:
        if not srv.get("enabled", True):
            continue
        sid = str(srv.get("id") or "")
        sname = str(srv.get("name") or sid)
        for t in (srv.get("tools") or []):
            if len(schemas) >= max_total:
                return schemas
            if not isinstance(t, dict) or not t.get("name"):
                continue
            alias = _make_tool_alias(sid, str(t["name"]))
            desc = str(t.get("description") or t["name"]).strip()
            schemas.append({
                "type": "function",
                "function": {
                    "name": alias,
                    "description": f"[MCP:{sname}] {desc}"[:240],
                    "parameters": _sanitize_tool_schema(t.get("inputSchema")),
                },
            })
    return schemas


def resolve_mcp_alias(alias: str) -> tuple[str, str, str] | None:
    """根据函数别名反查 (server_id, server_name, real_tool_name)。"""
    al = (alias or "").strip()
    if not al.startswith("mcp__"):
        return None
    with _LOCK:
        servers = _load_mcp_servers()
    for srv in servers:
        if not srv.get("enabled", True):
            continue
        sid = str(srv.get("id") or "")
        sname = str(srv.get("name") or sid)
        for t in (srv.get("tools") or []):
            if not isinstance(t, dict) or not t.get("name"):
                continue
            if _make_tool_alias(sid, str(t["name"])) == al:
                return sid, sname, str(t["name"])
    return None


def _format_mcp_call_result(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result or "")
    content = result.get("content")
    parts: list[str] = []
    if isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            if btype == "text" and blk.get("text") is not None:
                parts.append(str(blk["text"]))
            elif btype == "resource" and isinstance(blk.get("resource"), dict):
                res = blk["resource"]
                parts.append(str(res.get("text") or res.get("uri") or ""))
            else:
                parts.append(json.dumps(blk, ensure_ascii=False)[:400])
    text = "\n".join(p for p in parts if p).strip()
    if not text:
        text = json.dumps(result, ensure_ascii=False)[:1800]
    if result.get("isError"):
        return f"MCP 工具返回错误：{text}"
    return text


def call_remote_mcp_tool(
    url: str,
    tool_name: str,
    args: dict[str, Any] | None = None,
    *,
    token: str = "",
    timeout: int = 20,
) -> tuple[bool, str]:
    """直接对指定 Streamable HTTP MCP 端点执行一次握手 + tools/call，返回 (ok, text_or_err)。"""
    ok_h, session_id, _info, err_h = _handshake_session(url, token=token, timeout=min(timeout, 12))
    if not ok_h:
        return False, err_h
    ok_c, data, _sid2, err_c = _rpc_post(
        url,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": args if isinstance(args, dict) else {}},
        },
        token=token,
        session_id=session_id,
        timeout=timeout,
    )
    if not ok_c:
        return False, err_c
    res = data.get("result")
    text = _format_mcp_call_result(res)
    if isinstance(res, dict) and res.get("isError"):
        return False, text
    return True, text


def call_mcp_tool_by_alias(alias: str, args: dict[str, Any] | None = None, *, timeout: int = 20) -> str:
    """通过函数别名执行远端 MCP Server 工具（tools/call）。"""
    resolved = resolve_mcp_alias(alias)
    if not resolved:
        return f"未找到已连接的 MCP 工具：{alias}"
    sid, sname, real_name = resolved
    with _LOCK:
        servers = _load_mcp_servers()
        srv = next((s for s in servers if s.get("id") == sid), None)
    if not srv:
        return f"MCP 服务已断开：{sname}"

    url = str(srv.get("url") or "")
    token = _resolve_server_token(srv)
    ok_call, text = call_remote_mcp_tool(url, real_name, args, token=token, timeout=timeout)
    if not ok_call:
        return f"调用 MCP 工具「{sname}/{real_name}」失败：{text}"
    return text
