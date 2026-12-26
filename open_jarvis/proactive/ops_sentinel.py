"""0-Token 静默运维哨兵与白名单安全自愈（纯 Python 3.9+ 标准库）。

原则：
- 巡检本身 0 LLM Token：仅做本机端口探活、磁盘余量与可选只读巡检脚本检查；
- 正常 0 打扰：仅在新故障出现（4 小时冷却去重）或故障恢复时才触发通知；
- 严格白名单自愈：仅允许重启已配置的本机辅助服务或重跑只读巡检脚本，绝不触碰线上回滚/删除/容器变更。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from typing import Any
from urllib.parse import urlparse

from open_jarvis.config import get_data_dir, load_config, now_local, resolve_path


def _state_path() -> str:
    d = get_data_dir()
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "ops_sentinel_state.json")


def _load_state() -> dict[str, Any]:
    p = _state_path()
    if not os.path.isfile(p):
        return {"active_alerts": {}, "last_guard_date": "", "last_run_at": ""}
    try:
        d = json.load(open(p, encoding="utf-8"))
        return d if isinstance(d, dict) else {"active_alerts": {}, "last_guard_date": "", "last_run_at": ""}
    except Exception:
        return {"active_alerts": {}, "last_guard_date": "", "last_run_at": ""}


def _save_state(st: dict[str, Any]) -> None:
    p = _state_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _check_tcp(host: str, port: int, timeout: float = 2.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, f"{host}:{port} UP"
    except Exception as exc:
        return False, f"{host}:{port} 不可达（{exc}）"


def _parse_host_port(url: str, default_port: int) -> tuple[str, int]:
    try:
        u = urlparse(url)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "https" else default_port)
        return host, int(port)
    except Exception:
        return "127.0.0.1", default_port


def _run_readonly_guard(script_path: str, timeout_sec: int = 90) -> tuple[bool, str]:
    sp = resolve_path(script_path)
    if not sp or not os.path.isfile(sp):
        return True, "未配置只读巡检脚本"
    try:
        proc = subprocess.run(
            ["/bin/bash", sp],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        tail = " | ".join(ln.strip() for ln in out.splitlines()[-4:] if ln.strip())[:240]
        if proc.returncode == 0:
            return True, tail or "只读巡检通过"
        return False, f"只读巡检异常(exit={proc.returncode})：{tail}"
    except subprocess.TimeoutExpired:
        return False, f"只读巡检脚本超时({timeout_sec}s)"
    except Exception as exc:
        return False, f"只读巡检执行失败：{exc}"


def run_ops_check(*, notify: bool = True, run_guard: bool = False) -> dict[str, Any]:
    """执行一次 0-Token 静默巡检；异常或恢复时按 4 小时冷却去重发送通知。"""
    cfg = load_config()
    ops_cfg = cfg.get("ops_sentinel") if isinstance(cfg.get("ops_sentinel"), dict) else {}
    mode = str(cfg.get("mode") or "local").lower()
    cooldown_sec = max(600, int(ops_cfg.get("alert_cooldown_sec", 14400)))
    disk_min_gb = float(ops_cfg.get("disk_min_gb", 20))

    checks: dict[str, tuple[bool, str]] = {}

    # 1. 磁盘空间检查（本地/云端通用）
    try:
        usage = shutil.disk_usage(get_data_dir())
        free_gb = round(usage.free / (1024 ** 3), 1)
        if free_gb < disk_min_gb:
            checks["disk_space"] = (False, f"磁盘可用空间仅剩 {free_gb} GB（低于阈值 {disk_min_gb} GB）")
        else:
            checks["disk_space"] = (True, f"磁盘余量 {free_gb} GB")
    except Exception as exc:
        checks["disk_space"] = (False, f"磁盘检查失败：{exc}")

    # 2. 本机服务探活（仅 local 模式）
    if mode != "cloud":
        wx_cfg = (cfg.get("connectors") or {}).get("wx_bot") or {}
        if wx_cfg.get("enabled"):
            h, p = _parse_host_port(str(wx_cfg.get("base_url") or "http://127.0.0.1:8096"), 8096)
            checks["wx_bot"] = _check_tcp(h, p)

        v_cfg = cfg.get("voice") or {}
        if str(v_cfg.get("stt_provider") or "").lower() == "shengwen" and v_cfg.get("shengwen_port"):
            checks["shengwen_stt"] = _check_tcp("127.0.0.1", int(v_cfg.get("shengwen_port", 8765)))

    # 3. 可选外部只读巡检脚本（每天在指定小时后自动跑一次，或手动强制跑）
    st = _load_state()
    today = now_local().strftime("%Y-%m-%d")
    guard_script = str(ops_cfg.get("guard_script") or "").strip()
    guard_hour = int(ops_cfg.get("guard_hour", 7))
    should_run_guard = bool(
        guard_script
        and mode != "cloud"
        and (run_guard or (st.get("last_guard_date") != today and now_local().hour >= guard_hour))
    )
    if should_run_guard:
        ok_g, msg_g = _run_readonly_guard(guard_script)
        checks["external_guard"] = (ok_g, msg_g)
        st["last_guard_date"] = today

    active: dict[str, dict[str, Any]] = dict(st.get("active_alerts") or {})
    now_ts = time.time()
    new_alerts: list[str] = []
    recovered: list[str] = []
    failing: list[str] = []

    for key, (ok_flag, detail) in checks.items():
        if ok_flag:
            if key in active:
                recovered.append(f"{key}（{detail}）")
                active.pop(key, None)
        else:
            failing.append(f"{key}：{detail}")
            prev = active.get(key) or {}
            last_sent = float(prev.get("last_sent_ts") or 0)
            if (now_ts - last_sent) >= cooldown_sec:
                new_alerts.append(f"- {key}：{detail}")
                active[key] = {"detail": detail, "last_sent_ts": now_ts}
            else:
                active[key] = {"detail": detail, "last_sent_ts": last_sent}

    st["active_alerts"] = active
    st["last_run_at"] = now_local().strftime("%Y-%m-%d %H:%M:%S")
    _save_state(st)

    if notify and (new_alerts or recovered):
        try:
            from open_jarvis.hub import notifier
            if new_alerts:
                notifier.notify_text(
                    "⚠️ 运维哨兵异常告警",
                    "检测到以下本机/运维异常：\n" + "\n".join(new_alerts),
                    event_kind="ops_alert",
                )
            if recovered:
                notifier.notify_text(
                    "✅ 运维哨兵恢复通知",
                    "以下项目已恢复正常：" + "；".join(recovered),
                    event_kind="ops_recovered",
                )
        except Exception:
            pass

    ok_all = len(failing) == 0
    lines = [f"- {k}: {'OK' if v[0] else 'FAIL'} · {v[1]}" for k, v in checks.items()]
    summary = "全部巡检项正常（0 告警）。" if ok_all else ("发现异常：" + "；".join(failing))
    return {
        "ok": ok_all,
        "summary": summary,
        "failing": failing,
        "recovered": recovered,
        "checks": {k: {"ok": v[0], "detail": v[1]} for k, v in checks.items()},
        "report": "\n".join(lines),
    }


def heal_local_service(target: str) -> str:
    """白名单安全自愈：仅允许重启本机 wx_bot 或重跑只读巡检脚本，禁止高危操作。"""
    t = (target or "").strip().lower()
    cfg = load_config()
    ops_cfg = cfg.get("ops_sentinel") if isinstance(cfg.get("ops_sentinel"), dict) else {}

    if cfg.get("mode") == "cloud":
        return "当前处于云端模式，无法直接执行本机服务自愈。"

    if t in ("wxbot", "wx_bot", "wechat"):
        label = str(ops_cfg.get("wxbot_launchd_label") or "").strip()
        if not label:
            return "未在 config.json 的 ops_sentinel.wxbot_launchd_label 中配置微信机器人服务标签。"
        try:
            uid = subprocess.run(["id", "-u"], capture_output=True, text=True, timeout=5).stdout.strip()
            proc = subprocess.run(
                ["/bin/launchctl", "kickstart", "-k", f"gui/{uid}/{label}"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                return f"已安全重启微信机器人服务（{label}）。"
            return f"重启 {label} 失败（exit={proc.returncode}）：{(proc.stderr or proc.stdout).strip()[:160]}"
        except Exception as exc:
            return f"重启微信机器人异常：{exc}"

    if t in ("guard", "dataguard", "guard_check"):
        script = str(ops_cfg.get("guard_script") or "").strip()
        if not script:
            return "未在 config.json 的 ops_sentinel.guard_script 中配置只读巡检脚本。"
        ok_g, msg_g = _run_readonly_guard(script)
        return f"只读巡检复核完成（{'正常' if ok_g else '异常'}）：{msg_g}"

    return f"安全拦截：不支持自愈目标「{target}」，白名单仅允许 wxbot 或 guard_check。"
