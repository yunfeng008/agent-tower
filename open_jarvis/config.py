"""统一配置与个人画像加载器（严格隔离开源代码与 local/ 私有数据）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_local_dir() -> str:
    """获取本机私有配置与运行数据根目录（优先读取环境变量 OPEN_JARVIS_HOME）。"""
    env_home = os.environ.get("OPEN_JARVIS_HOME", "").strip()
    if env_home:
        return os.path.abspath(os.path.expanduser(env_home))
    return os.path.join(REPO_ROOT, "local")


def resolve_path(raw: str, base_dir: str | None = None) -> str:
    """展开 ~ 与相对路径（相对路径默认以仓库根目录为基准）。"""
    s = (raw or "").strip()
    if not s:
        return ""
    exp = os.path.expanduser(s)
    if os.path.isabs(exp):
        return os.path.abspath(exp)
    root = base_dir or REPO_ROOT
    return os.path.abspath(os.path.join(root, exp))


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_json(path: str) -> dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_config() -> dict[str, Any]:
    """加载运行配置：config.example.json 为默认基线，local/config.json 覆盖。"""
    base = _read_json(os.path.join(REPO_ROOT, "config.example.json"))
    override = _read_json(os.path.join(get_local_dir(), "config.json"))
    return _deep_merge(base, override)


def load_profile() -> dict[str, Any]:
    """加载个人画像与知识库映射：profile.example.json 为基线，local/profile.json 覆盖。"""
    base = _read_json(os.path.join(REPO_ROOT, "profile.example.json"))
    override = _read_json(os.path.join(get_local_dir(), "profile.json"))
    merged = _deep_merge(base, override)
    # 知识库清单与同音词映射一旦由用户显式声明，即以用户配置为准，不混入模板示例项
    for replace_key in ("knowledge_bases", "homophones"):
        if replace_key in override and isinstance(override[replace_key], dict):
            merged[replace_key] = override[replace_key]
    return merged


def get_data_dir(cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_config()
    raw = str((cfg.get("paths") or {}).get("data_dir") or "local/data")
    d = resolve_path(raw)
    os.makedirs(d, exist_ok=True)
    return d


def get_api_key(cfg: dict[str, Any] | None = None, *, kind: str = "ai") -> str:
    """按环境变量 -> 密钥文件的优先级读取 API Key（绝不把密钥硬编码进配置）。"""
    cfg = cfg or load_config()
    ai = cfg.get("ai") or {}
    if kind == "vision":
        env_key = os.environ.get("OPEN_JARVIS_VISION_API_KEY", "").strip()
        if env_key:
            return env_key
        kf = resolve_path(str(ai.get("vision_api_key_file") or ""))
        if kf and os.path.isfile(kf):
            try:
                with open(kf, encoding="utf-8") as f:
                    return f.read().strip()
            except Exception:
                return ""
        return get_api_key(cfg, kind="ai")

    if kind == "stt":
        env_key = os.environ.get("OPEN_JARVIS_STT_API_KEY", "").strip()
        if env_key:
            return env_key
        vcfg = cfg.get("voice") or {}
        kf = resolve_path(str(vcfg.get("stt_api_key_file") or ""))
        if kf and os.path.isfile(kf):
            try:
                with open(kf, encoding="utf-8") as f:
                    return f.read().strip()
            except Exception:
                return ""
        return get_api_key(cfg, kind="ai")

    env_name = str(ai.get("api_key_env") or "OPEN_JARVIS_API_KEY").strip()
    if env_name:
        ev = os.environ.get(env_name, "").strip()
        if ev:
            return ev
    kf = resolve_path(str(ai.get("api_key_file") or ""))
    if kf and os.path.isfile(kf):
        try:
            with open(kf, encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""
    return ""


def get_auth_token(cfg: dict[str, Any] | None = None) -> str:
    """读取公网 Web 访问口令（空字符串表示仅本地内网免鉴权模式）。"""
    env_tok = os.environ.get("OPEN_JARVIS_AUTH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    cfg = cfg or load_config()
    srv = cfg.get("server") or {}
    direct = str(srv.get("auth_token") or "").strip()
    if direct:
        return direct
    tf = resolve_path(str(srv.get("auth_token_file") or ""))
    if tf and os.path.isfile(tf):
        try:
            with open(tf, encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""
    return ""


def now_local(profile: dict[str, Any] | None = None) -> datetime:
    """按配置时区返回精确本地时间，杜绝云主机 UTC 时区漂移。"""
    profile = profile or load_profile()
    try:
        offset = int(profile.get("timezone_offset_hours", 8))
    except Exception:
        offset = 8
    return datetime.now(timezone(timedelta(hours=offset)))


def now_time_desc(profile: dict[str, Any] | None = None) -> str:
    dt = now_local(profile)
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    return f"{dt.strftime('%Y年%m月%d日')} {weekdays[dt.weekday()]} {dt.strftime('%H:%M:%S')}"
