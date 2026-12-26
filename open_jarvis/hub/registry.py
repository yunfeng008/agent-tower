"""多 Agent CLI 自动探测注册表与场景智能路由（BYOS：复用本机已登录订阅）。

支持自动探测：agy / claude / codex / gemini / minimax(mcode) / zcode / cursor-agent，
并支持在 local/executors_custom.json 中热插拔任意自定义 CLI。
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from open_jarvis.config import get_local_dir, load_config, load_profile

_CACHE_LOCK = threading.RLock()
_CACHE_TS = 0.0
_CACHE_AGENTS: dict[str, dict[str, Any]] = {}
_CACHE_TTL = 300.0
_BRIDGE_AGENTS_TS = 0.0
_BRIDGE_AGENTS_ITEMS: list[dict[str, Any]] = []
_BRIDGE_AGENTS_ONLINE = False
_BRIDGE_AGENTS_TTL = 20.0

AGENT_ALIASES: dict[str, str] = {
    "agy": "agy",
    "antigravity": "agy",
    "反重力": "agy",
    "claude": "claude",
    "claudecode": "claude",
    "claude code": "claude",
    "克劳德": "claude",
    "codex": "codex",
    "openai": "codex",
    "gemini": "gemini",
    "geminicli": "gemini",
    "gemini cli": "gemini",
    "谷歌": "gemini",
    "zcode": "zcode",
    "幕僚长": "zcode",
    "智谱": "zcode",
    "cursor": "cursor-agent",
    "cursor-agent": "cursor-agent",
    "minimax": "minimax",
    "mcode": "minimax",
    "海螺": "minimax",
}


def _find_node_bins() -> list[str]:
    home = os.path.expanduser("~")
    nvm_dirs = sorted(glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin")), reverse=True)
    return [d for d in nvm_dirs if os.path.isdir(d)]


def build_exec_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """构造后台守护进程下完整可用的 PATH 与环境变量。"""
    home = os.path.expanduser("~")
    path_parts = [
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".minimax-code", "bin"),
        *_find_node_bins(),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    old_path = os.environ.get("PATH", "")
    if old_path:
        path_parts.append(old_path)
    seen: set[str] = set()
    clean: list[str] = []
    for seg_group in path_parts:
        for seg in seg_group.split(":"):
            if seg and seg not in seen:
                seen.add(seg)
                clean.append(seg)
    env = dict(os.environ)
    env["HOME"] = home
    env["PATH"] = ":".join(clean)
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return env


def find_bin(name: str, extra_candidates: list[str] | None = None) -> str:
    env = build_exec_env()
    for cand in (extra_candidates or []):
        p = os.path.expanduser(cand)
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name, path=env["PATH"]) or ""


def normalize_agent_name(raw: str) -> str:
    s = (raw or "").strip().lower()
    if not s or s in ("auto", "自动", "默认"):
        return "auto"
    if s in AGENT_ALIASES:
        return AGENT_ALIASES[s]
    compact = s.replace(" ", "").replace("_", "-")
    return AGENT_ALIASES.get(compact, s)


def _load_custom_executors() -> dict[str, Any]:
    p = os.path.join(get_local_dir(), "executors_custom.json")
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def discover_agents(*, force: bool = False) -> dict[str, dict[str, Any]]:
    """扫描本机全部内置与自定义 Agent CLI，返回可用状态字典。"""
    global _CACHE_TS, _CACHE_AGENTS
    now = time.time()
    with _CACHE_LOCK:
        if not force and _CACHE_AGENTS and (now - _CACHE_TS) < _CACHE_TTL:
            return dict(_CACHE_AGENTS)

    home = os.path.expanduser("~")
    cfg = load_config()
    node_bin = find_bin("node")
    zcode_js = os.path.expanduser(
        str((cfg.get("paths") or {}).get("zcode_cli") or "/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs")
    )

    agy_bin = find_bin("agy", [os.path.join(home, ".local", "bin", "agy")])
    claude_bin = find_bin("claude", [os.path.join(home, ".local", "bin", "claude")])
    codex_bin = find_bin("codex")
    gemini_bin = find_bin("gemini")
    cursor_bin = find_bin("cursor-agent", [os.path.join(home, ".local", "bin", "cursor-agent")])
    mcode_bin = find_bin("mcode", [os.path.join(home, ".minimax-code", "bin", "mcode")]) or find_bin("minimax")

    agents: dict[str, dict[str, Any]] = {
        "agy": {
            "id": "agy",
            "name": "Antigravity (agy)",
            "available": bool(agy_bin),
            "binary": agy_bin,
            "supports_resume": True,
            "specialties": ["全栈排障", "疑难修复", "通用开发"],
            "note": "本机已装" if agy_bin else "未检测到 agy CLI",
        },
        "claude": {
            "id": "claude",
            "name": "Claude Code",
            "available": bool(claude_bin),
            "binary": claude_bin,
            "supports_resume": True,
            "specialties": ["架构重构", "深度代码审查", "多文件改造"],
            "note": "本机已装" if claude_bin else "未检测到 claude CLI",
        },
        "codex": {
            "id": "codex",
            "name": "OpenAI Codex",
            "available": bool(codex_bin),
            "binary": codex_bin,
            "supports_resume": True,
            "specialties": ["工程实现", "沙箱改代码", "系统排障"],
            "note": "本机已装" if codex_bin else "未检测到 codex CLI",
        },
        "gemini": {
            "id": "gemini",
            "name": "Gemini CLI",
            "available": bool(gemini_bin),
            "binary": gemini_bin,
            "supports_resume": False,
            "specialties": ["长文档调研", "大上下文分析", "跨文件盘点"],
            "note": "本机已装" if gemini_bin else "未检测到 gemini CLI",
        },
        "minimax": {
            "id": "minimax",
            "name": "MiniMax Agent",
            "available": bool(mcode_bin),
            "binary": mcode_bin,
            "supports_resume": False,
            "specialties": ["极速写代码", "长文本编码"],
            "note": f"本机已装 {os.path.basename(mcode_bin)} CLI" if mcode_bin else "未检测到 mcode/minimax CLI",
        },
        "zcode": {
            "id": "zcode",
            "name": "ZCode CLI",
            "available": bool(node_bin and os.path.isfile(zcode_js)),
            "binary": zcode_js if (node_bin and os.path.isfile(zcode_js)) else "",
            "node_bin": node_bin,
            "supports_resume": False,
            "specialties": ["专栏写作", "常规项目任务"],
            "note": "本机已装" if (node_bin and os.path.isfile(zcode_js)) else "未检测到 ZCode CLI",
        },
        "cursor-agent": {
            "id": "cursor-agent",
            "name": "Cursor Agent",
            "available": bool(cursor_bin),
            "binary": cursor_bin,
            "supports_resume": False,
            "specialties": ["快速改代码", "备用执行器"],
            "note": "本机已装" if cursor_bin else "未检测到 cursor-agent",
        },
    }

    for cid, spec in _load_custom_executors().items():
        if not isinstance(spec, dict):
            continue
        cbin = find_bin(str(spec.get("binary") or cid), [str(spec.get("binary") or "")])
        agents[cid] = {
            "id": cid,
            "name": str(spec.get("name") or cid),
            "available": bool(cbin) and bool(spec.get("enabled", True)),
            "binary": cbin,
            "custom_spec": spec,
            "supports_resume": False,
            "specialties": list(spec.get("specialties") or ["自定义 CLI"]),
            "note": "自定义 CLI 已就绪" if cbin else f"未找到 {spec.get('binary') or cid}",
        }

    with _CACHE_LOCK:
        _CACHE_AGENTS = dict(agents)
        _CACHE_TS = now
    return agents


def _fetch_bridged_agents(*, force: bool = False) -> tuple[bool, list[dict[str, Any]]]:
    """云端模式下经 Tailscale 桥接拉取家里 Mac 的真实可用 Agent 列表。"""
    global _BRIDGE_AGENTS_TS, _BRIDGE_AGENTS_ITEMS, _BRIDGE_AGENTS_ONLINE
    cfg = load_config()
    if cfg.get("mode") != "cloud":
        return False, []
    br = cfg.get("cloud_bridge") or {}
    if not br.get("enabled") or not br.get("mac_hub_url"):
        return False, []

    now = time.time()
    with _CACHE_LOCK:
        if not force and _BRIDGE_AGENTS_ITEMS and (now - _BRIDGE_AGENTS_TS) < _BRIDGE_AGENTS_TTL:
            return True, [dict(x) for x in _BRIDGE_AGENTS_ITEMS]

    base = str(br["mac_hub_url"]).rstrip("/")
    path = "/api/jarvis/agents" + ("?refresh=1" if force else "")
    headers: dict[str, str] = {}
    if br.get("bridge_token"):
        headers["Authorization"] = f"Bearer {br['bridge_token']}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    timeout = max(8.0, float(br.get("probe_timeout_sec") or 2) + 6.0)
    if force:
        timeout = max(timeout, 12.0)

    # 最多尝试 2 次，防止 Tailscale 瞬时握手抖动或 Mac 刚重启时误报全灰
    for attempt in range(2):
        req = urllib.request.Request(base + path, headers=headers, method="GET")
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            raw_items = data.get("items") if isinstance(data, dict) else None
            if isinstance(raw_items, list) and raw_items:
                enriched: list[dict[str, Any]] = []
                for it in raw_items:
                    if not isinstance(it, dict):
                        continue
                    row = dict(it)
                    if row.get("available"):
                        row["note"] = f"经 Mac 桥接就绪（{row.get('note') or '已安装'}）"
                    enriched.append(row)
                with _CACHE_LOCK:
                    _BRIDGE_AGENTS_ITEMS = enriched
                    _BRIDGE_AGENTS_ONLINE = True
                    _BRIDGE_AGENTS_TS = time.time()
                return True, [dict(x) for x in enriched]
        except Exception:
            if attempt == 0:
                time.sleep(0.4)

    # 若非强制刷新且 3 分钟内刚拉到过有效在线列表，避免单次网络闪断导致前端瞬间全灰
    with _CACHE_LOCK:
        if not force and _BRIDGE_AGENTS_ITEMS and _BRIDGE_AGENTS_ONLINE and (now - _BRIDGE_AGENTS_TS) < 180:
            return True, [dict(x) for x in _BRIDGE_AGENTS_ITEMS]
        _BRIDGE_AGENTS_ONLINE = False
        _BRIDGE_AGENTS_TS = now - _BRIDGE_AGENTS_TTL + 5.0
    local_tpl = discover_agents(force=False)
    order = ["agy", "claude", "codex", "gemini", "minimax", "zcode", "cursor-agent"]
    keys = [k for k in order if k in local_tpl] + [k for k in local_tpl if k not in order]
    offline_items = [
        {
            "id": local_tpl[k]["id"],
            "name": local_tpl[k]["name"],
            "available": False,
            "supports_resume": bool(local_tpl[k].get("supports_resume")),
            "specialties": list(local_tpl[k].get("specialties") or []),
            "note": "家里 Mac 当前休眠/离线，开盖后自动恢复",
        }
        for k in keys
    ]
    return True, offline_items


def list_agents_public(*, force: bool = False) -> list[dict[str, Any]]:
    bridged, b_items = _fetch_bridged_agents(force=force)
    if bridged:
        return b_items
    agents = discover_agents(force=force)
    order = ["agy", "claude", "codex", "gemini", "minimax", "zcode", "cursor-agent"]
    keys = [k for k in order if k in agents] + [k for k in agents if k not in order]
    return [
        {
            "id": agents[k]["id"],
            "name": agents[k]["name"],
            "available": bool(agents[k]["available"]),
            "supports_resume": bool(agents[k].get("supports_resume")),
            "specialties": list(agents[k].get("specialties") or []),
            "note": str(agents[k].get("note") or ""),
        }
        for k in keys
    ]


def select_agent(
    requested: str,
    *,
    project_dir: str = "",
    task: str = "",
    mode: str = "read",
) -> tuple[str, str, bool, str]:
    """按点名或场景智能分流选出执行 Agent。"""
    agents = discover_agents(force=False)
    norm = normalize_agent_name(requested)
    if norm != "auto":
        if norm not in agents:
            avail = "、".join(k for k, v in agents.items() if v["available"])
            return norm, "", False, f"未识别的 Agent「{requested}」。当前可用：{avail or '无'}"
        if not agents[norm]["available"]:
            avail = "、".join(k for k, v in agents.items() if v["available"])
            return norm, "", False, f"「{agents[norm]['name']}」当前不可用（{agents[norm]['note']}）。可改派：{avail or '无'}"
        return norm, f"按点名指派 {agents[norm]['name']}", True, ""

    cfg = load_config()
    prof = load_profile()
    default_order = list((cfg.get("hub") or {}).get("default_route_order") or ["codex", "claude", "minimax", "agy", "zcode", "gemini"])
    t_low = (task or "").lower()

    def _pick(cands: list[str], reason: str) -> tuple[str, str, bool, str]:
        for c in cands:
            if c in agents and agents[c]["available"]:
                return c, f"{reason} -> {agents[c]['name']}", True, ""
        for c in default_order:
            if c in agents and agents[c]["available"]:
                return c, f"默认可用 -> {agents[c]['name']}", True, ""
        return "", "", False, "本机未检测到任何可用的编码 Agent CLI。"

    writer_agent = str((prof.get("writer_profile") or {}).get("agent") or "zcode")
    if mode == "write" or any(k in t_low for k in ("写一篇", "来一篇", "公众号", "排版", "封面")):
        return _pick([writer_agent, "zcode", "agy", "claude"], "文章写作场景")
    if any(k in t_low for k in ("调研", "盘点", "全面对比", "大文档", "评估方案")):
        return _pick(["gemini", "agy", "minimax", "claude"], "长文档调研场景")
    if any(k in t_low for k in ("重构", "架构", "代码审查", "review", "深度优化")):
        return _pick(["codex", "claude", "agy", "minimax"], "复杂重构与审查场景")
    return _pick(default_order, "常规编码与排障场景")


def _load_agy_proxy_env() -> dict[str, str]:
    """若本机存在 Antigravity 代理配置且代理端口可达，自动注入代理环境变量避免裸连鉴权超时。"""
    home = os.path.expanduser("~")
    env_file = os.path.join(home, ".gemini", "antigravity-cli", "starlight-proxy.env")
    if not os.path.isfile(env_file):
        return {}
    proxy_url = ""
    try:
        with open(env_file, encoding="utf-8", errors="replace") as f:
            for raw_ln in f:
                s = raw_ln.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                if s.startswith("export "):
                    s = s[7:].strip()
                k, v = s.split("=", 1)
                k_up = k.strip().upper()
                val = v.strip().strip('"').strip("'")
                if k_up in ("STARLIGHT_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY") and val:
                    proxy_url = val
                    if k_up == "STARLIGHT_PROXY":
                        break
    except Exception:
        return {}
    if not proxy_url:
        return {}
    # 快速探测本地代理端口是否存活（<=0.5s），避免代理未启动时误注入导致断网
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            return {}
        with socket.create_connection((host, port), timeout=0.5):
            pass
    except Exception:
        return {}
    no_proxy = "localhost,127.0.0.1,::1"
    return {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "ALL_PROXY": proxy_url,
        "GRPC_PROXY_EXP": proxy_url,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "all_proxy": proxy_url,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }


def build_agent_command(
    agent_id: str,
    *,
    prompt: str,
    cwd: str,
    readonly: bool,
    session_id: str = "",
    image_paths: list[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """为指定 Agent 构造无界面命令行与安全环境变量（原生支持把参考原图传给本地 CLI）。"""
    agents = discover_agents(force=False)
    spec = agents.get(agent_id)
    if not spec or not spec.get("available"):
        raise RuntimeError(f"Agent {agent_id} 不可用")

    binary = str(spec["binary"])
    extra_env: dict[str, str] = {}
    valid_imgs = [os.path.abspath(p) for p in (image_paths or []) if p and os.path.isfile(p)]

    if agent_id == "agy":
        cmd = [binary, "-p", prompt, "--mode", "plan" if readonly else "accept-edits", "--add-dir", cwd]
        for img_dir in dict.fromkeys(os.path.dirname(p) for p in valid_imgs):
            if img_dir and img_dir != os.path.abspath(cwd):
                cmd.extend(["--add-dir", img_dir])
        if session_id:
            cmd.extend(["-r", session_id])
        return cmd, build_exec_env(_load_agy_proxy_env())

    if agent_id == "claude":
        cmd = [
            binary, "-p", prompt, "--bare", "--permission-mode", "bypassPermissions",
            "--output-format", "json",
            "--max-turns", "20" if readonly else "32",
        ]
        if readonly:
            cmd.extend(["--disallowedTools", "Edit,Write,NotebookEdit"])
        if session_id:
            cmd.extend(["--resume", session_id])
        return cmd, build_exec_env()

    if agent_id == "codex":
        sandbox = "read-only" if readonly else "workspace-write"
        cmd = [binary, "exec", "--skip-git-repo-check", "--sandbox", sandbox, "-C", cwd]
        for img_p in valid_imgs[:4]:
            cmd.extend(["-i", img_p])
        # codex 的 -i <FILE>... 是贪婪多值参数，必须加 -- 终止后再传 prompt，否则会把 prompt 当第二个图片路径吞掉
        cmd.extend(["--", prompt])
        return cmd, build_exec_env()

    if agent_id == "gemini":
        extra_env["GEMINI_CLI_TRUST_WORKSPACE"] = "true"
        env_file = os.path.expanduser("~/.gemini/.env")
        if os.path.isfile(env_file):
            try:
                with open(env_file, encoding="utf-8", errors="replace") as ef:
                    for raw_ln in ef:
                        s = raw_ln.strip()
                        if not s or s.startswith("#") or "=" not in s:
                            continue
                        k, v = s.split("=", 1)
                        extra_env[k.strip()] = v.strip().strip('"').strip("'")
            except Exception:
                pass
        cmd = [binary, "-p", prompt] if readonly else [binary, "-p", prompt, "-y"]
        return cmd, build_exec_env(extra_env)

    if agent_id == "minimax":
        if os.path.basename(binary) == "mcode":
            return [binary, "exec", "--cwd", cwd, prompt], build_exec_env()
        return [binary, "-p", prompt], build_exec_env()

    if agent_id == "zcode":
        node_bin = str(spec.get("node_bin") or find_bin("node") or "node")
        home = os.path.expanduser("~")
        extra_env["ZCODE_DATA_BASE_DIR"] = os.path.join(home, ".zcode-headless")
        extra_env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = os.path.join(
            os.path.dirname(binary), "..", "config", "provider", "zcode-builtin.json"
        )
        return [node_bin, binary, "-p", prompt], build_exec_env(extra_env)

    if agent_id == "cursor-agent":
        return [binary, "-p", prompt], build_exec_env()

    cspec = spec.get("custom_spec") or {}
    tpl = cspec.get("readonly_args" if readonly else "edit_args") or ["-p", "{prompt}"]
    cmd = [binary] + [str(arg).replace("{prompt}", prompt).replace("{cwd}", cwd) for arg in tpl]
    return cmd, build_exec_env(cspec.get("env") or {})


def build_agents_prompt_brief() -> str:
    cfg = load_config()
    items = list_agents_public(force=False)
    avail = [f"{it['id']}({it['name']}:{'/'.join(it['specialties'][:2])})" for it in items if it["available"]]
    if cfg.get("mode") == "cloud" and (cfg.get("cloud_bridge") or {}).get("enabled"):
        if avail:
            return "【家里 Mac 桥接可用编码 Agent 施工队】" + "；".join(avail)
        return "【家里 Mac 桥接状态】当前 Mac 休眠或暂不可达，暂无法执行本地代码工单"
    return "【本机可用编码 Agent 施工队】" + ("；".join(avail) if avail else "暂无")
