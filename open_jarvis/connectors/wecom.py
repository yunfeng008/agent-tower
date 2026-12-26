"""可选企业微信 CLI 连接器（支持 wecom-cli 消息回传，零硬编码配置驱动）。"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
from typing import Any

from open_jarvis.config import load_config, resolve_path


def _find_wecom_cli(cfg: dict[str, Any]) -> str:
    wcfg = ((cfg.get("connectors") or {}).get("wecom") or {})
    explicit = resolve_path(str(wcfg.get("cli_bin") or ""))
    if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
        return explicit

    found = shutil.which("wecom-cli")
    if found:
        return found

    candidates = [
        "/opt/homebrew/bin/wecom-cli",
        "/usr/local/bin/wecom-cli",
        os.path.expanduser("~/.local/bin/wecom-cli"),
    ]
    candidates.extend(sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/wecom-cli")), reverse=True))
    for p in candidates:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def is_enabled(cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg or load_config()
    wcfg = ((cfg.get("connectors") or {}).get("wecom") or {})
    return bool(isinstance(wcfg, dict) and wcfg.get("enabled"))


def send_reply(text: str, cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    """通过本机 wecom-cli 向指定会话发送消息（自动附带防自循环前缀）。"""
    cfg = cfg or load_config()
    wcfg = ((cfg.get("connectors") or {}).get("wecom") or {})
    if not isinstance(wcfg, dict) or not wcfg.get("enabled"):
        return False, "wecom 连接器未启用"

    chat_id_file = resolve_path(str(wcfg.get("chat_id_file") or ""))
    if not chat_id_file or not os.path.isfile(chat_id_file):
        return False, f"缺少 chat_id_file: {chat_id_file or '(未配置)'}"
    try:
        with open(chat_id_file, encoding="utf-8") as f:
            chat_id = f.readline().strip()
    except Exception as exc:
        return False, f"读取 chat_id 失败：{exc}"
    if not chat_id:
        return False, "chat_id 为空"

    wcli = _find_wecom_cli(cfg)
    if not wcli:
        return False, "未找到 wecom-cli 可执行文件"

    msg = (text or "").strip()
    if not msg:
        return False, "消息内容为空"
    prefix = str(wcfg.get("reply_prefix") or "【机器人通报】")
    if prefix and prefix not in msg:
        msg = prefix + msg

    payload = json.dumps({"content": msg[:1500]}, ensure_ascii=False)
    env = dict(os.environ)
    cli_dir = os.path.dirname(wcli)
    env["PATH"] = f"{cli_dir}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + env.get("PATH", "")
    try:
        proc = subprocess.run(
            [wcli, "message", "send", "--chat-id", chat_id, "--msg-type", "text", "--text", payload],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
            check=False,
        )
        if proc.returncode == 0:
            return True, "ok"
        return False, (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:180]
    except Exception as exc:
        return False, str(exc)
