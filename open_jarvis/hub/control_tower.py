"""Open-Jarvis 统一多 Agent 施工控制塔。

核心能力：
1. 4 层严格项目防派错解析（支持语音同音纠错、模糊打分、歧义自动拦截、未命中拒盲猜）
2. 分项目并发执行（同项目写互斥，跨项目并行）
3. 改前源码 tar.gz 快照 + 改后自动校验门禁（py_compile / node --check / unittest）+ 0 改动防假成功 + 一键回滚
4. 普通文件重定向 + Popen.wait() 防后台常驻进程管道死锁
5. 可选外部队列桥接（如把 zcode 无缝对接到现有 task_queue/task_runner.sh 正门）与云端→Mac 远程桥接
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import subprocess
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from typing import Any

from open_jarvis.config import REPO_ROOT, get_data_dir, load_config, load_profile, now_local, resolve_path
from open_jarvis.hub import notifier, registry

_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="open-jarvis-hub")
_STORE_LOCK = threading.RLock()
_PROJ_LOCKS_GUARD = threading.Lock()
_PROJ_LOCKS: dict[str, threading.Lock] = {}
_BRIDGE_TK_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_BRIDGE_TK_TTL = 4.0

_SNAP_EXCLUDE_DIRS = {
    ".git", ".venv", ".tts-venv", ".aibot-venv", "node_modules", "__pycache__",
    "logs", "tts_audio", "briefings", "inbox_work", "agent_tickets", "snapshots",
    "task_queue", "materials_mirror", "dist", "build", ".pytest_cache", "local",
}
_SNAP_EXCLUDE_EXTS = {".mp3", ".wav", ".aiff", ".m4a", ".mp4", ".mov", ".tar", ".gz", ".zip", ".db", ".sqlite"}


def _tickets_dir() -> str:
    d = os.path.join(get_data_dir(), "agent_tickets")
    os.makedirs(d, exist_ok=True)
    return d


def _logs_dir() -> str:
    d = os.path.join(get_data_dir(), "logs", "agent_tickets")
    os.makedirs(d, exist_ok=True)
    return d


def _snap_dir() -> str:
    d = os.path.join(get_data_dir(), "snapshots")
    os.makedirs(d, exist_ok=True)
    return d


def _now_str() -> str:
    return now_local().strftime("%Y-%m-%d %H:%M:%S")


def _project_lock(key_dir: str) -> threading.Lock:
    key = os.path.abspath(key_dir)
    with _PROJ_LOCKS_GUARD:
        lk = _PROJ_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _PROJ_LOCKS[key] = lk
        return lk


def _ticket_path(tid: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", tid)
    return os.path.join(_tickets_dir(), f"{safe}.json")


def _ticket_events_path(tid: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", tid)
    return os.path.join(_tickets_dir(), f"{safe}.events.jsonl")


def _infer_event_node_type(kind: str) -> str:
    """将事件类型映射为 forkmap 风格节点类型（step / fork / dead_end / done）。"""
    k = (kind or "").strip().lower()
    if k in {"suspended_zero_token", "fork_requested", "need_approval", "oscillation_braked"}:
        return "fork"
    if k in {"failed", "rolled_back", "gate_blocked", "rejected", "research_failed", "research_error", "dead_end", "chain_broken"}:
        return "dead_end"
    if k in {"completed", "research_done"}:
        return "done"
    return "step"


def append_ticket_event(
    tid: str,
    kind: str,
    detail: str,
    data: dict[str, Any] | None = None,
    *,
    parent_id: str | None = None,
    node_type: str = "",
) -> dict[str, Any]:
    """向工单专属的只追加事件账本（JSONL）写入一条可追溯因果事件。"""
    with _STORE_LOCK:
        prev_events = read_ticket_events(tid)
        next_idx = len(prev_events) + 1
        eid = f"E{next_idx}"
        pid = (prev_events[-1].get("id") or "") if (parent_id is None and prev_events) else str(parent_id or "")
        entry: dict[str, Any] = {
            "id": eid,
            "parent_id": pid,
            "node_type": node_type or _infer_event_node_type(kind),
            "ts": _now_str(),
            "epoch": round(time.time(), 3),
            "kind": kind,
            "detail": detail,
        }
        if data:
            entry["data"] = data
        try:
            with open(_ticket_events_path(tid), "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
    return entry


def check_ticket_event_chain(events: list[dict[str, Any]]) -> dict[str, Any]:
    """校验事件账本是否存在断号或缺失父节点（forkmap 账本完整性检测）。"""
    warnings: list[str] = []
    seen_ids: set[str] = set()
    seq_nums: list[int] = []
    for idx, ev in enumerate(events or [], start=1):
        eid = str(ev.get("id") or "")
        pid = str(ev.get("parent_id") or "")
        if not eid:
            # 兼容历史无 id 记录，仅跳过序列号检测
            continue
        if eid in seen_ids:
            warnings.append(f"事件 ID 重复：{eid}")
        if pid and pid not in seen_ids:
            warnings.append(f"事件 {eid} 的父节点 {pid} 缺失（可能断链）")
        seen_ids.add(eid)
        m = re.match(r"^E(\d+)$", eid)
        if m:
            num = int(m.group(1))
            if seq_nums and num != seq_nums[-1] + 1:
                warnings.append(f"事件编号断号：{seq_nums[-1]} -> {num}（第 {idx} 条）")
            seq_nums.append(num)
    return {"ok": len(warnings) == 0, "warnings": warnings}


def _record_dead_end(ticket: dict[str, Any], summary: str, *, reason: str = "", agent: str = "", phase: str = "") -> None:
    """将失败、回滚、拦截或被拒方案追加进死路账本（只追加不删，防止后续重试重走）。"""
    s = (summary or "").strip()[:240]
    r = (reason or "").strip()[:200]
    if not s:
        return
    dead_ends = list(ticket.get("dead_ends") or [])
    dedup_key = f"{s}|{r}"
    if any(f"{d.get('summary', '')}|{d.get('reason', '')}" == dedup_key for d in dead_ends[-8:]):
        return
    dead_ends.append({
        "ts": _now_str(),
        "agent": agent or str(ticket.get("agent") or ""),
        "phase": phase or str(ticket.get("current_phase") or ""),
        "summary": s,
        "reason": r,
    })
    ticket["dead_ends"] = dead_ends[-20:]


def read_ticket_events(tid: str) -> list[dict[str, Any]]:
    """读取工单全部只追加审计事件。"""
    p = _ticket_events_path(tid)
    if not os.path.isfile(p):
        return []
    out: list[dict[str, Any]] = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    item = json.loads(ln)
                    if isinstance(item, dict):
                        out.append(item)
                except Exception:
                    continue
    except Exception:
        return []
    return out


def explain_ticket_why(ticket_id: str = "") -> dict[str, Any]:
    """生成可读的决策审计报告（回答：为什么派给该项目/Agent、卡在哪里、是否零 Token 挂起）。"""
    cfg = load_config()
    if cfg.get("mode") == "cloud":
        q = f"?id={urllib.parse.quote((ticket_id or '').strip())}" if (ticket_id or "").strip() else ""
        bridged = _call_cloud_bridge("/api/jarvis/tickets/why" + q, method="GET")
        if bridged is not None:
            return bridged

    tid = (ticket_id or "").strip()
    if not tid:
        items = list_tickets(limit=1)
        if not items:
            return {"ok": False, "message": "暂无任何工单记录。"}
        tid = str(items[0].get("id") or "")
    ticket = get_ticket(tid)
    if not ticket:
        return {"ok": False, "message": f"未找到工单 {tid}"}

    events = read_ticket_events(tid)
    chain = check_ticket_event_chain(events)
    dead_ends = list(ticket.get("dead_ends") or [])
    approval_options = list(ticket.get("approval_options") or [])
    status = str(ticket.get("status") or "")
    zero_token = status == "awaiting_approval"
    merged = list(ticket.get("merged_events") or [])
    lines = [
        f"工单审计报告：{tid}",
        f"- 触发来源：{ticket.get('source') or 'user'}" + (f"（命中规则：{ticket.get('rule_id')}）" if ticket.get("rule_id") else ""),
        f"- 目标项目：{ticket.get('project_name')} -> {ticket.get('project_dir')}",
        f"- 执行 Agent：{ticket.get('agent')}（路由理由：{ticket.get('route_reason') or '自动选择'}）",
        f"- 模式与当前状态：mode={ticket.get('mode')} | status={status} | phase={ticket.get('current_phase')}",
        f"- 挂起零消耗状态：{'是（子进程已退出，等审批期间 0 Token / 0 CPU）' if zero_token else '否'}",
        f"- 账本完整性：{'正常' if chain['ok'] else '异常 — ' + '；'.join(chain['warnings'])}",
    ]
    if ticket.get("codebaton_enabled"):
        lines.append(f"- 跨工具接力协议：codebaton 已激活（检测文件：{', '.join(ticket.get('codebaton_files') or [])}）")
    if ticket.get("image_paths"):
        lines.append(f"- 附带高清原图：{len(ticket['image_paths'])} 张（{', '.join(ticket['image_paths'])}）")
    if merged:
        lines.append(f"- 合并同类事件：共 {len(merged)} 条（最新：{merged[-1].get('summary', '')}）")
    if ticket.get("approval_prompt"):
        lines.append(f"- 当前等待拍板：{ticket.get('approval_prompt')}")
    if approval_options:
        opts_txt = " / ".join(f"{o.get('key', '')}: {o.get('label', '')}" for o in approval_options)
        lines.append(f"- 可选方向：{opts_txt}")
    if dead_ends:
        lines.append(f"- 已走死的路（{len(dead_ends)} 条，留痕防重走）：")
        for d in dead_ends[-8:]:
            lines.append(f"  ✕ [{d.get('agent', '')}/{d.get('phase', '')}] {d.get('summary', '')}" + (f" -> {d.get('reason')}" if d.get("reason") else ""))
    if ticket.get("gate_result"):
        lines.append(f"- 自动验证门禁：{ticket.get('gate_result')}")
    if ticket.get("result_summary"):
        lines.append(f"- 最新结论：{ticket.get('result_summary')}")
    if events:
        lines.append("- 完整决策时间线：")
        for ev in events[-20:]:
            prefix = f"{ev.get('id')} " if ev.get("id") else ""
            lines.append(f"  [{ev.get('ts', '')}] {prefix}{ev.get('kind', '')}: {ev.get('detail', '')}")

    return {
        "ok": True,
        "ticket": ticket,
        "events": events,
        "dead_ends": dead_ends,
        "approval_options": approval_options,
        "chain_ok": chain["ok"],
        "chain_warnings": chain["warnings"],
        "zero_token_suspended": zero_token,
        "report": "\n".join(lines),
    }


def _save_ticket(t: dict[str, Any]) -> None:
    t["updated_at"] = _now_str()
    t["updated_ts"] = time.time()
    p = _ticket_path(t["id"])
    tmp = p + ".tmp"
    with _STORE_LOCK:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)


def get_ticket(tid: str) -> dict[str, Any] | None:
    p = _ticket_path(tid)
    if not os.path.isfile(p):
        return None
    with _STORE_LOCK:
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None


def _list_local_tickets(status_filter: str = "all") -> list[dict[str, Any]]:
    tdir = _tickets_dir()
    items: list[dict[str, Any]] = []
    with _STORE_LOCK:
        for fn in os.listdir(tdir):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(tdir, fn), encoding="utf-8") as f:
                    it = json.load(f)
                if status_filter and status_filter != "all" and it.get("status") != status_filter:
                    continue
                items.append(it)
            except Exception:
                continue
    return items


def list_tickets(*, limit: int = 30, status_filter: str = "all") -> list[dict[str, Any]]:
    cfg = load_config()
    local_items = _list_local_tickets(status_filter)
    if cfg.get("mode") == "cloud" and (cfg.get("cloud_bridge") or {}).get("enabled"):
        sf = (status_filter or "all").strip()
        now = time.time()
        cached = _BRIDGE_TK_CACHE.get(sf)
        if cached and (now - cached[0]) < _BRIDGE_TK_TTL:
            remote_items = cached[1]
        else:
            bridged = _call_cloud_bridge(f"/api/jarvis/tickets?status={urllib.parse.quote(sf)}", method="GET")
            if isinstance(bridged, dict) and bridged.get("ok") and isinstance(bridged.get("items"), list):
                remote_items = bridged["items"]
                _BRIDGE_TK_CACHE[sf] = (now, remote_items)
            else:
                remote_items = []
        by_id: dict[str, dict[str, Any]] = {}
        local_research = [it for it in local_items if isinstance(it, dict) and it.get("mode") == "research"]
        for it in remote_items + local_research:
            if isinstance(it, dict) and it.get("id"):
                by_id[str(it["id"])] = it
        merged = list(by_id.values())
        merged.sort(key=lambda x: float(x.get("updated_ts") or x.get("created_ts") or 0), reverse=True)
        return merged[: max(1, min(limit, 80))]

    local_items.sort(key=lambda x: float(x.get("updated_ts") or x.get("created_ts") or 0), reverse=True)
    return local_items[: max(1, min(limit, 80))]


def get_ticket_report(ticket_id: str) -> dict[str, Any]:
    """读取深度调研工单的完整 Markdown 报告（云端未找到时自动尝试桥接 Mac）。"""
    from open_jarvis.hub import research_agent
    res = research_agent.read_report(ticket_id)
    if res.get("ok"):
        return res
    cfg = load_config()
    if cfg.get("mode") == "cloud" and (cfg.get("cloud_bridge") or {}).get("enabled"):
        bridged = _call_cloud_bridge(f"/api/jarvis/tickets/report?id={urllib.parse.quote((ticket_id or '').strip())}", method="GET")
        if isinstance(bridged, dict) and bridged.get("ok"):
            return bridged
    return res


# ----------------------------------------------------------------------
# 4 层严格项目防派错解析器（基于 local/projects.md 单一数据源）
# ----------------------------------------------------------------------

def _norm_proj_text(s: str) -> str:
    t = re.sub(r"\s+", "", (s or "").strip()).lower()
    homophones = (load_profile().get("homophones") or {})
    if isinstance(homophones, dict):
        for wrong, right in homophones.items():
            if wrong and right:
                t = t.replace(str(wrong).lower(), str(right).lower())
    return t


def load_registered_projects() -> list[dict[str, Any]]:
    cfg = load_config()
    md_path = resolve_path(str((cfg.get("paths") or {}).get("projects_md") or "local/projects.md"))
    ws = resolve_path(str((cfg.get("paths") or {}).get("workspace") or "~/Projects"))
    items: list[dict[str, Any]] = []
    if not os.path.isfile(md_path):
        return items
    with open(md_path, encoding="utf-8") as f:
        for line in f:
            if not line.strip().startswith("|"):
                continue
            cols = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cols) < 2 or cols[0] == "项目目录" or set(cols[0]) <= {"-", " "}:
                continue
            raw_dir = cols[0]
            alias_field = cols[1]
            desc = cols[2] if len(cols) > 2 else ""
            full = os.path.expanduser(raw_dir) if raw_dir.startswith(("~", "/")) else os.path.join(ws, raw_dir)
            if not os.path.isdir(full):
                continue
            ap = os.path.abspath(full)
            base_name = os.path.basename(ap.rstrip("/"))
            aliases = [a.strip() for a in [raw_dir, base_name] + re.split(r"[、,，/]", alias_field) if a.strip()]
            primary = re.split(r"[、,，/]", alias_field)[0].strip() if alias_field else base_name
            display = f"{base_name}（{primary}）" if primary and primary.lower() != base_name.lower() else base_name
            items.append({
                "dir": ap,
                "name": base_name,
                "display": display,
                "aliases": aliases,
                "norm_aliases": [_norm_proj_text(a) for a in aliases if _norm_proj_text(a)],
                "desc": desc,
                "norm_desc": _norm_proj_text(desc),
            })
    return items


def resolve_project_strict(project_hint: str, task: str = "") -> tuple[str, str, str, list[dict[str, Any]]]:
    """返回 (status, project_dir, project_name, candidates)，status 为 ok / ambiguous / not_found。"""
    cfg = load_config()
    ws = resolve_path(str((cfg.get("paths") or {}).get("workspace") or "~/Projects"))
    hint = (project_hint or "").strip()
    items = load_registered_projects()

    if hint:
        exp_h = os.path.expanduser(hint)
        if hint.startswith(("/", "~")) and os.path.isdir(exp_h):
            ap = os.path.abspath(exp_h)
            matched = [it for it in items if it["dir"] == ap]
            disp = matched[0]["display"] if matched else os.path.basename(ap)
            return "ok", ap, disp, (matched or [{"dir": ap, "display": disp}])
        cand_ws = os.path.join(ws, hint)
        if os.path.isdir(cand_ws) and hint not in (".", ".."):
            ap = os.path.abspath(cand_ws)
            matched = [it for it in items if it["dir"] == ap]
            disp = matched[0]["display"] if matched else os.path.basename(ap)
            return "ok", ap, disp, (matched or [{"dir": ap, "display": disp}])

    def _score(q_norm: str, *, allow_desc: bool) -> list[tuple[int, dict[str, Any]]]:
        if len(q_norm) < 2:
            return []
        scored: list[tuple[int, dict[str, Any]]] = []
        for it in items:
            best = 0
            for na in it["norm_aliases"]:
                if len(na) < 2:
                    continue
                if q_norm == na:
                    best = max(best, 1000 + len(na))
                elif na in q_norm:
                    best = max(best, 700 + len(na))
                elif q_norm in na:
                    best = max(best, 500 + len(q_norm))
            if best == 0 and allow_desc and q_norm in it["norm_desc"]:
                best = 300 + len(q_norm)
            if best > 0:
                scored.append((best, it))
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored

    nh = _norm_proj_text(hint)
    nt = _norm_proj_text(task)
    scored = _score(nh, allow_desc=True) if nh else []
    if not scored and nt:
        scored = _score(nt, allow_desc=False)
    if not scored:
        return "not_found", "", "", []

    top_sc = scored[0][0]
    winners = [it for sc, it in scored if sc == top_sc]
    if len(winners) == 1:
        w = winners[0]
        return "ok", w["dir"], w["display"], [w]
    return "ambiguous", "", "", winners[:5]


# ----------------------------------------------------------------------
# 快照、变更清单、校验门禁与一键回滚
# ----------------------------------------------------------------------

def _scan_dir_manifest(root: str) -> dict[str, int]:
    manifest: dict[str, int] = {}
    if not os.path.isdir(root):
        return manifest
    for dp, dirnames, fnames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SNAP_EXCLUDE_DIRS and not d.startswith(".git")]
        for fn in fnames:
            if os.path.splitext(fn)[1].lower() in _SNAP_EXCLUDE_EXTS or fn.endswith(".tmp"):
                continue
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, root)
            try:
                st = os.stat(full)
                if st.st_size <= 2 * 1024 * 1024:
                    manifest[rel] = st.st_mtime_ns
            except Exception:
                continue
    return manifest


def _diff_manifests(before: dict[str, int], after: dict[str, int]) -> tuple[list[str], list[str]]:
    changed = [rel for rel, mt in after.items() if before.get(rel) != mt]
    created = [rel for rel in after if rel not in before]
    return sorted(changed), sorted(created)


def _hash_file_sha1(path: str) -> str:
    """计算单个文件的 SHA-1 摘要（读失败返回空串）。"""
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


class FileOscillationBrake:
    """单轮执行期实时防震荡刹车（参考 vibebrake，纯标准库、跨 CLI 通用）。

    仅在文件 mtime 变化时重算 SHA-1，检测 A -> B -> A -> B 来回翻改（默认回到历史
    非当前旧版本 >= 2 次才触发，避免误杀正常的单次 git checkout 回退）。
    """

    def __init__(
        self,
        project_dir: str,
        initial_manifest: dict[str, int] | None = None,
        *,
        min_revisits: int = 2,
        prehash_max_files: int = 400,
    ) -> None:
        self.project_dir = os.path.abspath(project_dir)
        self.min_revisits = max(1, int(min_revisits))
        self._mtimes: dict[str, int] = dict(initial_manifest or {})
        self._last_hash: dict[str, str] = {}
        self._seen_hashes: dict[str, set[str]] = {}
        self._revisits: dict[str, int] = {}
        self._history_seq: dict[str, list[str]] = {}
        self.triggered: dict[str, Any] | None = None

        # 对中小型目录预哈希基线版本 A，确保首次 A -> B -> A -> B 即能精准捕获
        if self._mtimes and len(self._mtimes) <= prehash_max_files:
            for rel in self._mtimes:
                dg = _hash_file_sha1(os.path.join(self.project_dir, rel))
                if dg:
                    self._last_hash[rel] = dg
                    self._seen_hashes[rel] = {dg}
                    self._history_seq[rel] = [dg[:6]]

    def poll(self) -> dict[str, Any] | None:
        if self.triggered is not None:
            return self.triggered
        cur_manifest = _scan_dir_manifest(self.project_dir)
        for rel, mt in cur_manifest.items():
            if self._mtimes.get(rel) == mt and rel in self._last_hash:
                continue
            dg = _hash_file_sha1(os.path.join(self.project_dir, rel))
            self._mtimes[rel] = mt
            if not dg:
                continue
            last = self._last_hash.get(rel)
            if last is None:
                self._last_hash[rel] = dg
                self._seen_hashes[rel] = {dg}
                self._history_seq[rel] = [dg[:6]]
                continue
            if dg == last:
                # 仅 touch 时间戳或重复写入相同内容，不计为版本翻转
                continue
            seen = self._seen_hashes.setdefault(rel, set())
            seq = self._history_seq.setdefault(rel, [])
            is_revisit = dg in seen
            seen.add(dg)
            self._last_hash[rel] = dg
            seq.append(dg[:6])
            if len(seq) > 8:
                del seq[:-8]
            if is_revisit:
                cnt = self._revisits.get(rel, 0) + 1
                self._revisits[rel] = cnt
                if cnt >= self.min_revisits:
                    self.triggered = {
                        "file": rel,
                        "revisits": cnt,
                        "trace": " → ".join(seq[-6:]),
                    }
                    return self.triggered
        return None


def _terminate_process(proc: subprocess.Popen[Any]) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _wait_process_with_brake(
    proc: subprocess.Popen[Any],
    *,
    timeout_sec: float,
    brake: FileOscillationBrake | None = None,
    poll_sec: float = 4.0,
) -> tuple[int, bool, dict[str, Any] | None]:
    """等待子进程结束；若传入 brake 则按 poll_sec 周期检查文件震荡并在命中时立即中止。"""
    if brake is None:
        try:
            return proc.wait(timeout=timeout_sec), False, None
        except subprocess.TimeoutExpired:
            _terminate_process(proc)
            return -1, True, None

    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    step = max(0.05, float(poll_sec))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_process(proc)
            return -1, True, None
        try:
            rc = proc.wait(timeout=min(step, remaining))
            return rc, False, None
        except subprocess.TimeoutExpired:
            hit = brake.poll()
            if hit is not None:
                _terminate_process(proc)
                return -2, False, hit


def create_snapshot(tid: str, project_dir: str) -> tuple[str, dict[str, int]]:
    snap_path = os.path.join(_snap_dir(), f"{tid}.tar.gz")
    manifest = _scan_dir_manifest(project_dir)
    try:
        with tarfile.open(snap_path, "w:gz") as tf:
            for rel in sorted(manifest.keys()):
                full = os.path.join(project_dir, rel)
                if os.path.isfile(full):
                    tf.add(full, arcname=rel)
        return snap_path, manifest
    except Exception:
        return "", manifest


def restore_snapshot(snap_path: str, project_dir: str, created_files: list[str] | None = None) -> tuple[bool, str]:
    if not snap_path or not os.path.isfile(snap_path):
        return False, "未找到改前快照文件"
    try:
        abs_root = os.path.abspath(project_dir)
        with tarfile.open(snap_path, "r:gz") as tf:
            for member in tf.getmembers():
                target = os.path.abspath(os.path.join(abs_root, member.name))
                if not target.startswith(abs_root + os.sep) and target != abs_root:
                    continue
                tf.extract(member, abs_root)
        for rel in (created_files or []):
            target = os.path.abspath(os.path.join(abs_root, rel))
            if target.startswith(abs_root + os.sep) and os.path.isfile(target):
                try:
                    os.remove(target)
                except Exception:
                    pass
        return True, "已从改前快照完整回滚"
    except Exception as exc:
        return False, f"快照回滚异常：{exc}"


def _run_verification_gate(project_dir: str, changed_files: list[str]) -> tuple[bool, str]:
    abs_p = os.path.abspath(project_dir)
    checks: list[str] = []

    changed_py = [os.path.join(abs_p, f) for f in changed_files if f.endswith(".py") and os.path.isfile(os.path.join(abs_p, f))]
    if changed_py:
        p = subprocess.run(["/usr/bin/python3", "-m", "py_compile"] + changed_py, capture_output=True, text=True, timeout=25)
        if p.returncode != 0:
            return False, f"Python 语法校验失败：{(p.stderr or p.stdout)[:280]}"
        checks.append(f"py_compile({len(changed_py)}) OK")

    changed_js = [os.path.join(abs_p, f) for f in changed_files if f.endswith(".js") and os.path.isfile(os.path.join(abs_p, f))]
    node_bin = registry.find_bin("node")
    if changed_js and node_bin:
        for jf in changed_js[:6]:
            pj = subprocess.run([node_bin, "--check", jf], capture_output=True, text=True, timeout=15)
            if pj.returncode != 0:
                return False, f"JS 语法校验失败({os.path.basename(jf)})：{(pj.stderr or pj.stdout)[:240]}"
        checks.append(f"node --check({len(changed_js)}) OK")

    tests_dir = os.path.join(abs_p, "tests")
    if os.path.isdir(tests_dir) and changed_py:
        py_bin = os.path.join(abs_p, ".venv", "bin", "python")
        if not os.path.isfile(py_bin):
            py_bin = "/opt/homebrew/bin/python3" if os.path.isfile("/opt/homebrew/bin/python3") else "/usr/bin/python3"
        env = dict(os.environ)
        if os.path.isdir(os.path.join(abs_p, "src")):
            env["PYTHONPATH"] = os.path.join(abs_p, "src")
        else:
            env["PYTHONPATH"] = abs_p
        pt = subprocess.run([py_bin, "-m", "unittest", "discover", "-s", tests_dir], capture_output=True, text=True, timeout=45, env=env)
        if pt.returncode != 0:
            return False, f"单元测试未通过：{(pt.stderr or pt.stdout)[-280:]}"
        checks.append("unittest OK")

    return True, ("；".join(checks) if checks else "基础文件检查通过")


def _parse_fork_line(line_body: str) -> tuple[str, list[dict[str, str]]]:
    """解析 `问题 | A: 方案1 | B: 方案2` 形式的 NEED_FORK 分叉选项。"""
    parts = [p.strip() for p in re.split(r"[|｜]", line_body or "") if p.strip()]
    if not parts:
        return "", []
    question = parts[0]
    options: list[dict[str, str]] = []
    for idx, seg in enumerate(parts[1:6], start=0):
        m_opt = re.match(r"^([A-Za-z0-9])\s*[:：.、]\s*(.+)$", seg)
        if m_opt:
            options.append({"key": m_opt.group(1).upper(), "label": m_opt.group(2).strip()[:90]})
        else:
            key = chr(ord("A") + idx)
            options.append({"key": key, "label": seg[:90]})
    return question, options


def _extract_protocol_details(output: str) -> tuple[str, str, list[dict[str, str]], list[dict[str, str]]]:
    """从 Agent 输出中提取信号、摘要、分叉选项（NEED_FORK）与死路记录（DEAD_END）。"""
    fork_lines: list[tuple[str, list[dict[str, str]]]] = []
    need_lines: list[str] = []
    dead_lines: list[dict[str, str]] = []
    concl_lines: list[str] = []
    for raw_ln in (output or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        m_fork = re.match(r"^NEED_FORK\s*[:：]\s*(.+)$", ln)
        if m_fork:
            q, opts = _parse_fork_line(m_fork.group(1).strip())
            if q:
                fork_lines.append((q, opts))
            continue
        m_dead = re.match(r"^DEAD_END\s*[:：]\s*(.+)$", ln)
        if m_dead:
            body = m_dead.group(1).strip()
            parts = re.split(r"\s*(?:->|→)\s*", body, maxsplit=1)
            dead_lines.append({"summary": parts[0].strip()[:220], "reason": parts[1].strip()[:180] if len(parts) > 1 else ""})
            continue
        m_need = re.match(r"^(?:NEED_APPROVAL|NEED_CLARIFY)\s*[:：]\s*(.+)$", ln)
        if m_need:
            need_lines.append(m_need.group(1).strip())
        if "结论：" in ln or "结论:" in ln:
            concl_lines.append(ln[ln.find("结论") :].strip())
    if fork_lines:
        q, opts = fork_lines[-1]
        return "need_approval", q, opts, dead_lines
    if need_lines:
        return "need_approval", "\n".join(need_lines[-2:]), [], dead_lines
    if concl_lines:
        return "done", concl_lines[-1][:420], [], dead_lines
    non_empty = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    tail = "\n".join(non_empty[-6:])[:450] if non_empty else "执行完成（无详细输出）。"
    return "done", tail, [], dead_lines


def _extract_protocol_signal(output: str) -> tuple[str, str]:
    sig, summary, _opts, _deads = _extract_protocol_details(output)
    return sig, summary


def detect_codebaton_context(project_dir: str) -> dict[str, Any]:
    """检测目标项目是否启用了 codebaton 三件套（AGENTS.md / TASKS.md / HANDOFF.md），并提取交接上下文。"""
    root = os.path.abspath(project_dir or "")
    if not root or not os.path.isdir(root):
        return {"enabled": False, "files": [], "handoff_excerpt": "", "tasks_in_progress": "", "git_brief": ""}

    found: list[str] = []
    for fn in ("AGENTS.md", "TASKS.md", "HANDOFF.md"):
        if os.path.isfile(os.path.join(root, fn)):
            found.append(fn)
    if "AGENTS.md" not in found and "HANDOFF.md" not in found:
        return {"enabled": False, "files": found, "handoff_excerpt": "", "tasks_in_progress": "", "git_brief": ""}

    handoff_excerpt = ""
    hp = os.path.join(root, "HANDOFF.md")
    if os.path.isfile(hp):
        try:
            with open(hp, encoding="utf-8", errors="replace") as f:
                handoff_excerpt = f.read().strip()[:1000]
        except Exception:
            pass

    tasks_in_progress = ""
    tp = os.path.join(root, "TASKS.md")
    if os.path.isfile(tp):
        try:
            with open(tp, encoding="utf-8", errors="replace") as f:
                raw_tasks = f.read()
            m_ip = re.search(r"(?ms)^##\s+.*进行中.*?\n(.*?)(?:^##\s+|\Z)", raw_tasks)
            if m_ip:
                # 剔除模板 HTML 注释，只留真实进行中条目
                cleaned = re.sub(r"<!--[\s\S]*?-->", "", m_ip.group(1)).strip()
                tasks_in_progress = cleaned[:500]
        except Exception:
            pass

    git_brief = ""
    try:
        chk = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=root, capture_output=True, text=True, timeout=4)
        if chk.returncode == 0 and chk.stdout.strip() == "true":
            br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, capture_output=True, text=True, timeout=4).stdout.strip()
            st = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, timeout=4).stdout.strip()
            lg = subprocess.run(["git", "log", "--oneline", "-3"], cwd=root, capture_output=True, text=True, timeout=4).stdout.strip()
            dirty_cnt = len([ln for ln in st.splitlines() if ln.strip()]) if st else 0
            git_brief = f"分支={br or '?'}，未提交改动={dirty_cnt}个文件；最近提交：{lg.replace(chr(10), ' | ')[:220]}"
    except Exception:
        pass

    return {
        "enabled": True,
        "files": found,
        "handoff_excerpt": handoff_excerpt,
        "tasks_in_progress": tasks_in_progress,
        "git_brief": git_brief,
    }


def _build_agent_prompt(ticket: dict[str, Any], phase: str, user_feedback: str = "") -> str:
    prof = load_profile()
    readonly = phase in ("read", "plan")
    is_write = phase == "write" or ticket.get("mode") == "write"
    prior_ctx = ""
    relay_dig_ctx = ""
    if ticket.get("rounds"):
        prev = ticket["rounds"][-1]
        prev_agent = str(prev.get("agent") or "")
        cur_agent = str(ticket.get("agent") or "")
        prev_rc = prev.get("rc", 0)
        prior_ctx = (
            f"\n【上一轮产出（{prev_agent or '上一棒'} · phase={prev.get('phase', '')} · rc={prev_rc}）】\n"
            f"{str(prev.get('summary') or '')[:800]}\n"
            + (f"【补充要求】\n{user_feedback}\n" if user_feedback else "")
        )
        # 若跨 Agent 换棒或上一轮超时/失败，自动激活接棒考古指引（对应 codebaton dig 理念）
        if (prev_agent and cur_agent and prev_agent != cur_agent) or prev_rc != 0:
            relay_dig_ctx = (
                "\n【跨 Agent 接棒续作指引】\n"
                f"上一棒（{prev_agent or '未知'}）在阶段 {prev.get('phase', '')} 中断/结束（rc={prev_rc}）。"
                "请你先核对根目录 HANDOFF.md、TASKS.md 与 git status/diff（必要时运行 AGENTS.md 最小验证命令），"
                "避免重踩上一棒的死路，直接顺着最新状态接续推进。\n"
            )

    if is_write:
        wp = prof.get("writer_profile") or {}
        role_prompt = str(wp.get("role_prompt") or "你是专业写作助手，请基于素材与要求高质量完成文章并在末尾输出「结论：」说明产物路径。")
        return f"{role_prompt}\n{prior_ctx}\n【写作任务】\n{ticket['task']}\n"

    cb_block = ""
    cb = detect_codebaton_context(str(ticket.get("project_dir") or ""))
    if cb.get("enabled"):
        cb_lines = [
            f"\n【codebaton 跨工具接力协议已激活（检测到：{', '.join(cb['files'])}）】",
            "1. 开工前请先按 AGENTS.md 接手：读取根目录 AGENTS.md（构建/验证命令与红线）、TASKS.md 与 HANDOFF.md；文档与 git 状态矛盾时以 git 为准；",
        ]
        if not readonly:
            cb_lines.append("2. 谁收尾谁写交接：代码修改并验证通过后，请同步更新 HANDOFF.md（本轮做了什么/关键决定/踩坑/下一步）与 TASKS.md，确保下一棒零失忆；")
        if cb.get("git_brief"):
            cb_lines.append(f"- 当前 git 事实：{cb['git_brief']}")
        if cb.get("tasks_in_progress"):
            cb_lines.append(f"- TASKS.md 进行中摘录：\n{cb['tasks_in_progress']}")
        if cb.get("handoff_excerpt"):
            cb_lines.append(f"- HANDOFF.md 最新交接摘录：\n{cb['handoff_excerpt']}")
        cb_block = "\n".join(cb_lines) + "\n"

    # 自进化项目避坑经验：把本项目历史踩坑浓缩带给本次施工 Agent
    try:
        from open_jarvis.brain import evolution as _evo
        lessons_block = _evo.build_project_lessons_prompt(str(ticket.get("project_name") or ""))
        if lessons_block:
            cb_block += lessons_block
    except Exception:
        pass

    dead_ends = list(ticket.get("dead_ends") or [])
    if dead_ends:
        dead_lines = ["\n【已走死的路（留痕防重走，禁止重复尝试）】"]
        for d in dead_ends[-8:]:
            reason = f" -> 原因：{d.get('reason')}" if d.get("reason") else ""
            dead_lines.append(f"- ✕ [{d.get('agent', '')}/{d.get('phase', '')}] {d.get('summary', '')}{reason}")
        cb_block += "\n".join(dead_lines) + "\n"

    if readonly:
        rules = (
            "【当前阶段：只读排查与方案规划】\n"
            "1. 严禁修改任何文件、严禁执行破坏性命令；\n"
            "2. 必须直接读取相关源码与日志定位根因，严禁只输出排查计划就提前结束；\n"
            "3. 若遇多路线需人工拍板，优先输出一行 `NEED_FORK: <问题> | A: <方案1> | B: <方案2>` 后结束（单问题也可用 `NEED_APPROVAL: <问题>`）；\n"
            "4. 排查中确认走不通的路，可单独输出一行 `DEAD_END: <路径> -> <原因>` 留痕防重走；\n"
            "5. 否则最后一行务必输出 `结论：<根因、涉及文件与方案要点>`。"
        )
    else:
        rules = (
            "【当前阶段：批准后的安全修改】\n"
            "1. 严守最小改动原则，代码注释使用中文，绝不主动 git push；\n"
            "2. 严禁自己直接重启 Open-Jarvis / launchd 服务（控制塔会在通过全部校验门禁后自动安全重启）；\n"
            "3. 若遇高风险架构分歧，立刻停手并输出 `NEED_FORK: <问题> | A: <方案1> | B: <方案2>`（或 `NEED_APPROVAL: <问题>`）结束；\n"
            "4. 若某条修复路线实测失败，请输出 `DEAD_END: <尝试内容> -> <失败原因>` 留痕；\n"
            "5. 修改并自检完成后，最后一行务必输出 `结论：<修改了哪些文件、解决了什么问题>`。"
        )
    img_block = ""
    img_paths = [str(p) for p in (ticket.get("image_paths") or []) if str(p).strip()]
    if img_paths:
        img_lines = ["\n【主人附带了参考原图，请务必直接查看原图而非仅靠文字猜测布局/报错细节】"]
        for p in img_paths[:4]:
            img_lines.append(f"- 原图文件：{p}")
        img_block = "\n".join(img_lines) + "\n"

    prefix_card = ""
    try:
        from open_jarvis.hub import context_opt as _copt
        opt_cfg = _copt.get_opt_config()
        if opt_cfg.get("prefix_card_enabled", True):
            prefix_card = _copt.build_project_prefix_card(
                str(ticket.get("project_dir") or ""),
                max_chars=int(opt_cfg.get("prefix_card_max_chars", 3200)),
            )
    except Exception:
        prefix_card = ""
    prefix_block = f"{prefix_card}\n\n" if prefix_card else ""

    return f"{prefix_block}你是 Open-Jarvis 编码执行 Agent（工单号：{ticket['id']}，目标目录：{ticket['project_dir']}）。\n{rules}\n{cb_block}{img_block}{prior_ctx}{relay_dig_ctx}\n【任务要求】\n{ticket['task']}\n"


def _run_external_queue(
    ticket: dict[str, Any],
    qspec: dict[str, Any],
    *,
    phase: str,
    project_dir: str,
    user_feedback: str,
    timeout_sec: int,
) -> tuple[int, str, bool]:
    """可选外部文件队列桥接（如将 zcode 无缝接入现有 task_queue/task_runner.sh 正门）。"""
    q_root = resolve_path(str(qspec.get("queue_dir") or ""))
    if not q_root:
        return 1, "外部队列未配置 queue_dir", False
    pend_dir = os.path.join(q_root, "pending")
    done_dir = os.path.join(q_root, "done")
    fail_dir = os.path.join(q_root, "failed")
    os.makedirs(pend_dir, exist_ok=True)
    os.makedirs(done_dir, exist_ok=True)
    os.makedirs(fail_dir, exist_ok=True)

    r_idx = len(ticket.get("rounds") or []) + 1
    qname = ticket["id"] if r_idx == 1 else f"{ticket['id']}-r{r_idx}"
    body = str(ticket.get("task") or "").strip()
    if user_feedback.strip():
        body = f"{body}\n【补充要求】{user_feedback.strip()}"
    if phase in ("read", "plan") and not body.startswith(("问：", "问:", "问 ")):
        body = "问：" + body
    if phase == "write" and not body.startswith(("写一篇", "来一篇", "记一篇")):
        body = "写一篇 " + body

    with open(os.path.join(pend_dir, f"{qname}.txt"), "w", encoding="utf-8") as f:
        f.write(project_dir + "\n" + body + "\n")

    label = str(qspec.get("launchd_label") or "").strip()
    if label:
        try:
            uid = subprocess.run(["id", "-u"], capture_output=True, text=True, timeout=5).stdout.strip()
            if uid:
                subprocess.run(["/bin/launchctl", "kickstart", f"gui/{uid}/{label}"], capture_output=True, timeout=10)
        except Exception:
            pass

    done_txt = os.path.join(done_dir, f"{qname}.txt")
    fail_txt = os.path.join(fail_dir, f"{qname}.txt")
    deadline = time.time() + max(60, int(timeout_sec))
    while time.time() < deadline:
        if os.path.isfile(done_txt):
            ans = os.path.join(done_dir, f"{qname}.answer.txt")
            logp = os.path.join(done_dir, f"{qname}.log")
            src = ans if os.path.isfile(ans) else logp
            raw = ""
            if os.path.isfile(src):
                with open(src, encoding="utf-8", errors="replace") as rf:
                    raw = rf.read()
            lines = [ln for ln in raw.splitlines() if "ZCode Built-in" not in ln]
            return 0, "\n".join(lines).strip(), False
        if os.path.isfile(fail_txt):
            logp = os.path.join(fail_dir, f"{qname}.log")
            raw = ""
            if os.path.isfile(logp):
                with open(logp, encoding="utf-8", errors="replace") as rf:
                    raw = rf.read()
            return 1, raw.strip(), False
        time.sleep(2.0)
    return -1, f"等待外部队列({qname})超时({timeout_sec}s)", True


def _auto_close_linked_todos(ticket: dict[str, Any]) -> None:
    """工单进入 done/cancelled 终态时，自动销账长期记忆里引用该工单号的未完成 todo。"""
    try:
        from open_jarvis.brain import memory as _mem
        _mem.reconcile_todos_with_tickets([ticket], ticket_id=str(ticket.get("id") or ""))
    except Exception:
        pass


def _execute_ticket_phase(tid: str, phase: str, user_feedback: str = "") -> None:
    ticket = get_ticket(tid)
    if not ticket:
        return
    cfg = load_config()
    hub_cfg = cfg.get("hub") or {}
    project_dir = ticket["project_dir"]
    agent_id = ticket["agent"]
    readonly = phase in ("read", "plan")
    is_write = phase == "write"

    lock = _project_lock("__writer__") if is_write else (_project_lock(project_dir) if not readonly else None)
    if lock is not None:
        ticket["status"] = "queued"
        _save_ticket(ticket)
        lock.acquire()

    try:
        ticket = get_ticket(tid)
        if not ticket or ticket.get("status") == "cancelled":
            return
        ticket["status"] = "planning" if phase == "plan" else "running"
        ticket["current_phase"] = phase
        _save_ticket(ticket)

        ws_root = resolve_path(str((cfg.get("paths") or {}).get("workspace") or "~/Projects"))
        snap_path = ticket.get("snapshot_path") or ""
        before_manifest: dict[str, int] = {}
        if not readonly and not is_write and os.path.abspath(project_dir) != ws_root:
            snap_path, before_manifest = create_snapshot(tid, project_dir)
            ticket["snapshot_path"] = snap_path
            _save_ticket(ticket)

        timeout_sec = int(
            hub_cfg.get("write_timeout_sec", 5400) if is_write
            else (hub_cfg.get("read_timeout_sec", 240) if readonly else hub_cfg.get("edit_timeout_sec", 420))
        )
        t0 = time.time()
        ext_queues = hub_cfg.get("external_queues") or {}
        qspec = ext_queues.get(agent_id) if isinstance(ext_queues, dict) else None
        parsed_session_id = str(ticket.get("session_id") or "")

        from open_jarvis.hub import context_opt as _copt

        # ③ 轻量只读分流：低复杂度只读问题优先走低成本主模型 API，答不出返回 NEED_CLI: 再自动降级编码 CLI
        handled_by_api = False
        if (
            not (isinstance(qspec, dict) and qspec.get("enabled"))
            and _copt.is_light_readonly_candidate(
                str(ticket.get("task") or ""),
                phase=phase,
                mode=str(ticket.get("mode") or ""),
                has_images=bool(ticket.get("image_paths")),
            )
        ):
            ok_api, api_out = _copt.try_light_readonly_via_api(
                project_dir, str(ticket.get("project_name") or ""), str(ticket.get("task") or "")
            )
            if ok_api and api_out:
                rc, output, timed_out = 0, api_out, False
                handled_by_api = True
                append_ticket_event(tid, "light_api_fastpath", "轻量只读任务直走低成本 API 完成，节省 CLI 冷启动 Token")

        if handled_by_api:
            brake_hit = None
        elif isinstance(qspec, dict) and qspec.get("enabled"):
            brake_hit = None
            rc, output, timed_out = _run_external_queue(
                ticket, qspec, phase=phase, project_dir=project_dir, user_feedback=user_feedback, timeout_sec=timeout_sec
            )
        else:
            prompt = _build_agent_prompt(ticket, phase, user_feedback=user_feedback)
            warm_sid = parsed_session_id or _copt.get_warm_session(project_dir, agent_id, readonly)

            brake_hit: dict[str, Any] | None = None
            brake_enabled = bool(hub_cfg.get("oscillation_brake_enabled", True))
            brake_poll_sec = float(hub_cfg.get("oscillation_poll_sec", 4.0) or 4.0)
            brake_min_revisits = int(hub_cfg.get("oscillation_min_revisits", 2) or 2)

            def _invoke_cli(use_sid: str) -> tuple[int, str, bool, dict[str, Any] | None]:
                cmd, env = registry.build_agent_command(
                    agent_id,
                    prompt=prompt,
                    cwd=project_dir,
                    readonly=readonly,
                    session_id=use_sid,
                    image_paths=list(ticket.get("image_paths") or []),
                )
                run_out = os.path.join(_logs_dir(), f"{tid}.{phase}.tmp.log")
                _rc, _out, _to, _hit = -1, "", False, None
                brake = (
                    FileOscillationBrake(project_dir, before_manifest, min_revisits=brake_min_revisits)
                    if (brake_enabled and not readonly and not is_write and before_manifest is not None)
                    else None
                )
                try:
                    with open(run_out, "w", encoding="utf-8", errors="replace") as out_f:
                        proc = subprocess.Popen(
                            cmd, cwd=project_dir, env=env, stdin=subprocess.DEVNULL, stdout=out_f, stderr=subprocess.STDOUT
                        )
                        _rc, _to, _hit = _wait_process_with_brake(
                            proc,
                            timeout_sec=timeout_sec,
                            brake=brake,
                            poll_sec=brake_poll_sec,
                        )
                    if os.path.isfile(run_out):
                        with open(run_out, encoding="utf-8", errors="replace") as rf:
                            _out = rf.read().strip()
                        os.remove(run_out)
                except Exception as exc:
                    _out = f"执行异常：{exc}"
                return _rc, _out, _to, _hit

            try:
                rc, raw_output, timed_out, brake_hit = _invoke_cli(warm_sid)
                # 热会话复用失败时自动清空旧 session_id 并无历史重试一次，避免假失败（防震荡刹车命中时不自动重试）
                if warm_sid and not timed_out and not brake_hit and rc != 0:
                    _copt.clear_warm_session(project_dir, agent_id, readonly)
                    parsed_session_id = ""
                    append_ticket_event(tid, "warm_session_reset", f"热会话 {warm_sid[:12]} 失效，已自动清空并冷启动重试")
                    rc, raw_output, timed_out, brake_hit = _invoke_cli("")
            except Exception as exc:
                ticket["status"] = "failed"
                ticket["result_summary"] = str(exc)
                _save_ticket(ticket)
                return

            output, new_sid = _copt.parse_cli_json_output(agent_id, raw_output)
            if new_sid:
                parsed_session_id = new_sid
                if rc == 0 and not timed_out:
                    _copt.save_warm_session(project_dir, agent_id, readonly, new_sid)
            elif warm_sid and rc == 0 and not timed_out:
                parsed_session_id = warm_sid
                _copt.save_warm_session(project_dir, agent_id, readonly, warm_sid)

        elapsed = round(time.time() - t0, 1)
        log_path = os.path.join(_logs_dir(), f"{tid}.log")
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n=== [{_now_str()}] agent={agent_id} phase={phase} rc={rc} elapsed={elapsed}s ===\n{output}\n")

        ticket = get_ticket(tid) or ticket
        if parsed_session_id:
            ticket["session_id"] = parsed_session_id
        ticket["log_path"] = log_path
        ticket["elapsed_sec"] = elapsed

        if brake_hit:
            b_file = str(brake_hit.get("file") or "")
            b_trace = str(brake_hit.get("trace") or "")
            b_revisits = int(brake_hit.get("revisits") or 0)
            msg = (
                f"实时防震荡刹车已中止 {agent_id}（零 Token 等待拍板）："
                f"文件 `{b_file}` 在版本间反复翻转 {b_revisits} 次（{b_trace}）。"
            )
            rounds = list(ticket.get("rounds") or [])
            rounds.append({"phase": phase, "agent": agent_id, "rc": -2, "elapsed": elapsed, "summary": msg})
            ticket["rounds"] = rounds[-6:]
            ticket["status"] = "awaiting_approval"
            ticket["approval_kind"] = "oscillation_brake"
            ticket["approval_prompt"] = msg + "（回 1 继续当前改动，回 0 取消并保留快照，或回复「回滚」恢复改前状态）"
            ticket["approval_options"] = [
                {"key": "A", "label": "保持当前改动并继续排查修改"},
                {"key": "B", "label": "换其他思路从头审视（勿在原版本间反复切换）"},
            ]
            ticket["result_summary"] = msg
            _record_dead_end(
                ticket,
                f"文件 {b_file} 在旧版本间震荡（{b_trace}）",
                reason=f"触发实时刹车（revisits={b_revisits}），已中止子进程止损",
                agent=agent_id,
                phase=phase,
            )
            _save_ticket(ticket)
            append_ticket_event(tid, "oscillation_braked", msg, {"brake": brake_hit})
            notifier.notify_ticket_event(ticket, "awaiting_approval")
            return

        if timed_out:
            rounds = list(ticket.get("rounds") or [])
            rounds.append({"phase": phase, "agent": agent_id, "rc": -1, "elapsed": elapsed, "summary": f"执行超时({timeout_sec}s)，尾部输出：{output[-260:]}"})
            ticket["rounds"] = rounds[-6:]
            if not readonly and not is_write and snap_path:
                _, created = _diff_manifests(before_manifest, _scan_dir_manifest(project_dir))
                restore_snapshot(snap_path, project_dir, created)
                ticket["status"] = "rolled_back"
                ticket["result_summary"] = f"{agent_id} 执行超时({timeout_sec}s)，已自动回滚快照。"
                _record_dead_end(ticket, f"{agent_id} 在 {phase} 阶段超时", reason=f"超过 {timeout_sec}s，已自动回滚", agent=agent_id, phase=phase)
                append_ticket_event(tid, "rolled_back", ticket["result_summary"])
            else:
                ticket["status"] = "failed"
                ticket["result_summary"] = f"{agent_id} 执行超时({timeout_sec}s)，可一键换其他 Agent 重试。"
                _record_dead_end(ticket, f"{agent_id} 在 {phase} 阶段超时", reason=f"超过 {timeout_sec}s", agent=agent_id, phase=phase)
                append_ticket_event(tid, "failed", ticket["result_summary"])
            _save_ticket(ticket)
            notifier.notify_ticket_event(ticket, ticket["status"])
            return

        sig, summary, fork_options, found_deads = _extract_protocol_details(output)
        for fd in found_deads:
            _record_dead_end(ticket, fd.get("summary", ""), reason=fd.get("reason", ""), agent=agent_id, phase=phase)
            append_ticket_event(tid, "dead_end", f"死路留痕：{fd.get('summary', '')}" + (f" -> {fd.get('reason')}" if fd.get("reason") else ""))
        rounds = list(ticket.get("rounds") or [])
        rounds.append({"phase": phase, "agent": agent_id, "rc": rc, "elapsed": elapsed, "summary": summary})
        ticket["rounds"] = rounds[-6:]

        if sig == "need_approval":
            ticket["status"] = "awaiting_approval"
            ticket["approval_kind"] = "fork" if fork_options else "need_approval"
            ticket["approval_prompt"] = summary
            ticket["approval_options"] = fork_options
            ticket["result_summary"] = summary
            _save_ticket(ticket)
            append_ticket_event(
                tid,
                "fork_requested" if fork_options else "suspended_zero_token",
                f"Agent 请求拍板（{len(fork_options)} 个选项），子进程已退出（零 Token 消耗）：{summary[:160]}" if fork_options else f"Agent 请求拍板，子进程已退出（零 Token 消耗）：{summary[:160]}",
                {"options": fork_options} if fork_options else None,
            )
            notifier.notify_ticket_event(ticket, "awaiting_approval")
            return

        if rc != 0:
            if not readonly and not is_write and snap_path:
                changed, created = _diff_manifests(before_manifest, _scan_dir_manifest(project_dir))
                if changed:
                    restore_snapshot(snap_path, project_dir, created)
            ticket["status"] = "failed"
            ticket["result_summary"] = f"{agent_id} 运行失败(exit={rc})：{summary[:240]}"
            _record_dead_end(ticket, f"{agent_id} 执行退出码 {rc}", reason=summary[:160], agent=agent_id, phase=phase)
            _save_ticket(ticket)
            append_ticket_event(tid, "failed", ticket["result_summary"])
            notifier.notify_ticket_event(ticket, "failed")
            return

        if phase == "plan" and ticket.get("mode") == "plan_then_edit":
            ticket["status"] = "awaiting_approval"
            ticket["approval_kind"] = "plan"
            ticket["approval_prompt"] = summary
            ticket["approval_options"] = fork_options
            ticket["result_summary"] = summary
            _save_ticket(ticket)
            append_ticket_event(tid, "suspended_zero_token", f"方案已产出并退出子进程（等待审批期间零 Token 消耗）：{summary[:160]}")
            notifier.notify_ticket_event(ticket, "awaiting_approval")
            return

        if readonly or is_write:
            ticket["status"] = "done"
            ticket["result_summary"] = summary
            _save_ticket(ticket)
            _auto_close_linked_todos(ticket)
            append_ticket_event(tid, "completed", f"阶段 {phase} 完成（耗时 {elapsed}s）：{summary[:160]}")
            notifier.notify_ticket_event(ticket, "done")
            return

        ticket["status"] = "verifying"
        _save_ticket(ticket)
        changed, created = _diff_manifests(before_manifest, _scan_dir_manifest(project_dir))
        ticket["changed_files"] = changed[:40]
        ticket["created_files"] = created[:40]
        ticket["diff_summary"] = ("改动文件：" + "、".join(changed[:12])) if changed else "未检测到源码文件变更"

        task_low = str(ticket.get("task") or "").lower()
        is_ops_only = any(k in task_low for k in ("只做启动", "不要修改任何代码", "不改代码", "重启服务", "拉起来"))
        if not changed and not created and not is_ops_only and "无需修改" not in summary:
            ticket["status"] = "failed"
            ticket["gate_ok"] = False
            ticket["gate_result"] = "未检测到任何源码文件变更（防假成功拦截）"
            ticket["result_summary"] = f"⚠️ {agent_id} 未实际修改文件（输出：{summary[:180]}），建议换其他 Agent 重试。"
            _record_dead_end(ticket, f"{agent_id} 未产生文件改动", reason="防假成功拦截", agent=agent_id, phase=phase)
            _save_ticket(ticket)
            append_ticket_event(tid, "gate_blocked", ticket["gate_result"])
            notifier.notify_ticket_event(ticket, "failed")
            return

        gate_ok, gate_msg = _run_verification_gate(project_dir, changed)
        ticket["gate_ok"] = gate_ok
        ticket["gate_result"] = gate_msg
        if not gate_ok:
            rb_ok, rb_msg = restore_snapshot(snap_path, project_dir, created) if snap_path else (False, "无快照")
            ticket["status"] = "rolled_back"
            ticket["result_summary"] = f"门禁未通过（{gate_msg}），{'已自动回滚保护' if rb_ok else rb_msg}。"
            _record_dead_end(ticket, f"{agent_id} 修改未通过校验门禁", reason=gate_msg[:180], agent=agent_id, phase=phase)
            _save_ticket(ticket)
            append_ticket_event(tid, "rolled_back", ticket["result_summary"])
            notifier.notify_ticket_event(ticket, "rolled_back")
            return

        ticket["status"] = "done"
        # 将工单新建的可预览文档/图表/HTML 自动收入产物收件箱（上限 5 个，静默容错）
        try:
            from open_jarvis.hub import artifacts as _arts
            reg_ids = list(ticket.get("artifact_ids") or [])
            for rel in created[:12]:
                if len(reg_ids) >= 5 or not _arts.should_auto_register(rel):
                    continue
                fp_art = os.path.join(project_dir, rel)
                if os.path.isfile(fp_art):
                    ares = _arts.register_artifact(fp_art, title=os.path.basename(rel), source="ticket", source_id=tid)
                    if ares.get("ok") and ares.get("artifact", {}).get("id"):
                        reg_ids.append(ares["artifact"]["id"])
            if reg_ids:
                ticket["artifact_ids"] = reg_ids
        except Exception:
            pass
        restarted = _maybe_schedule_self_restart(project_dir, changed)
        ticket["self_restarted"] = restarted
        ticket["result_summary"] = summary + ("\n🔄 已通过全部校验门禁，2 秒后自动安全重启生效。" if restarted else "")
        _save_ticket(ticket)
        _auto_close_linked_todos(ticket)
        try:
            _copt.record_completion_to_context(
                project_dir,
                ticket_id=tid,
                agent=agent_id,
                summary=summary,
                changed_files=changed,
            )
        except Exception:
            pass
        append_ticket_event(
            tid,
            "completed",
            f"修改与门禁校验全部通过（改动 {len(changed)} 个文件，耗时 {elapsed}s）" + ("；已调度 2 秒后平滑自重启" if restarted else ""),
        )
        notifier.notify_ticket_event(ticket, "done")
        try:
            from open_jarvis.brain import evolution as _evo
            threading.Thread(target=_evo.learn_from_ticket, args=(dict(ticket),), daemon=True, name=f"oj-learn-{tid}").start()
        except Exception:
            pass
    finally:
        if lock is not None:
            lock.release()


def _should_self_restart(project_dir: str, changed_files: list[str] | None, *, force_on_self: bool = False) -> tuple[bool, str]:
    """判断是否修改了 Open-Jarvis 自身核心代码且配置了自重启 launchd label。"""
    cfg = load_config()
    label = str((cfg.get("hub") or {}).get("self_restart_launchd_label") or "").strip()
    if not label:
        return False, ""
    if os.path.abspath(project_dir or "") != os.path.abspath(REPO_ROOT):
        return False, ""
    if force_on_self:
        return True, label
    for rel in (changed_files or []):
        norm = str(rel).replace("\\", "/").lstrip("./")
        if norm.startswith("open_jarvis/") and norm.endswith((".py", ".html", ".js", ".css")):
            return True, label
    return False, ""


def _maybe_schedule_self_restart(project_dir: str, changed_files: list[str] | None = None, *, force_on_self: bool = False) -> bool:
    """当改了 Open-Jarvis 自身核心代码且校验门禁全过时，延迟 2 秒异步执行可选云端部署脚本并平滑自重启。"""
    ok, label = _should_self_restart(project_dir, changed_files, force_on_self=force_on_self)
    if not ok:
        return False
    cfg = load_config()
    deploy_raw = str((cfg.get("hub") or {}).get("self_deploy_script") or "").strip()
    deploy_script = resolve_path(deploy_raw) if deploy_raw else ""

    def _restart() -> None:
        time.sleep(2.0)
        if deploy_script and os.path.isfile(deploy_script):
            try:
                subprocess.run(["/bin/bash", deploy_script], cwd=REPO_ROOT, capture_output=True, timeout=90, check=False)
            except Exception:
                pass
        try:
            uid = str(os.getuid())
            subprocess.run(["/bin/launchctl", "kickstart", "-k", f"gui/{uid}/{label}"], capture_output=True, timeout=15, check=False)
        except Exception:
            pass

    threading.Thread(target=_restart, daemon=True, name="open-jarvis-self-restart").start()
    return True


def _call_cloud_bridge(path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """云端模式经 Tailscale 桥接家里 Mac 控制塔；若 Mac 休眠/离线返回 None。"""
    cfg = load_config()
    br = cfg.get("cloud_bridge") or {}
    if not br.get("enabled") or not br.get("mac_hub_url"):
        return None
    base = str(br["mac_hub_url"]).rstrip("/")
    headers = {"Content-Type": "application/json"}
    if br.get("bridge_token"):
        headers["Authorization"] = f"Bearer {br['bridge_token']}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        timeout = float(br.get("probe_timeout_sec") or 2) + (6 if method == "POST" else 2)
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return {"ok": False, "mac_offline": True, "message": "家里 Mac 当前处于休眠/离线状态，待电脑开盖后即可自动恢复远程派单。"}


def merge_event_into_ticket(
    *,
    subject_key: str,
    event_summary: str,
    source: str = "webhook",
    raw_detail: str = "",
) -> dict[str, Any] | None:
    """同主题事件合并（Coalescing）：若已有同 subject_key 的活动工单，则追加合并而不重复建单。"""
    key = (subject_key or "").strip()
    if not key:
        return None
    active_statuses = {"queued", "planning", "running", "awaiting_approval", "verifying"}
    with _STORE_LOCK:
        for t in list_tickets(limit=40):
            if str(t.get("subject_key") or "") == key and str(t.get("status") or "") in active_statuses:
                merged = list(t.get("merged_events") or [])
                merged.append({
                    "ts": _now_str(),
                    "source": source,
                    "summary": event_summary[:180],
                })
                t["merged_events"] = merged[-20:]
                if raw_detail:
                    t["task"] = str(t.get("task") or "") + f"\n【合并事件 {_now_str()}】{raw_detail[:240]}"
                _save_ticket(t)
                append_ticket_event(
                    t["id"],
                    "event_merged",
                    f"合并来自 {source} 的同主题事件（累计 {len(merged)} 条）：{event_summary[:140]}",
                    {"subject_key": key},
                )
                return t
    return None


def _execute_research_ticket(tid: str) -> None:
    """后台异步执行联网深度调研工单（云端/本地通用，不依赖本地代码仓库）。"""
    from open_jarvis.hub import research_agent
    ticket = get_ticket(tid)
    if not ticket:
        return
    t0 = time.time()
    ticket["status"] = "running"
    ticket["current_phase"] = "research"
    ticket["result_summary"] = "正在联网拆解问题、抓取网页并撰写深度报告…"
    _save_ticket(ticket)
    append_ticket_event(tid, "research_started", "启动后台深度调研与网页抓取")
    try:
        res = research_agent.run_deep_research(tid, str(ticket.get("task") or ""))
        elapsed = round(time.time() - t0, 1)
        ticket["elapsed_sec"] = elapsed
        if res.get("ok"):
            ticket["status"] = "done"
            ticket["report_path"] = str(res.get("report_path") or "")
            if res.get("artifact_id"):
                ticket["artifact_ids"] = [str(res["artifact_id"])]
            ticket["result_summary"] = str(res.get("summary") or "深度调研已完成，点击查看完整报告。")
            ticket["gate_result"] = f"已抓取 {int(res.get('pages_count') or 0)} 篇网页来源"
            _save_ticket(ticket)
            _auto_close_linked_todos(ticket)
            append_ticket_event(tid, "research_done", f"完成深度调研（耗时 {elapsed}s，抓取 {res.get('pages_count', 0)} 篇）")
            notifier.notify_ticket_event(ticket, "done")
        else:
            ticket["status"] = "failed"
            ticket["result_summary"] = str(res.get("summary") or "深度调研失败")
            _save_ticket(ticket)
            append_ticket_event(tid, "research_failed", ticket["result_summary"])
            notifier.notify_ticket_event(ticket, "failed")
    except Exception as exc:
        ticket["status"] = "failed"
        ticket["elapsed_sec"] = round(time.time() - t0, 1)
        ticket["result_summary"] = f"深度调研异常：{exc}"
        _save_ticket(ticket)
        append_ticket_event(tid, "research_error", str(exc)[:200])
        notifier.notify_ticket_event(ticket, "failed")


def submit_ticket(
    *,
    task: str,
    project_hint: str = "",
    mode: str = "read",
    agent: str = "auto",
    source: str = "user",
    subject_key: str = "",
    rule_id: str = "",
    auto_start: bool = True,
    image_paths: list[str] | None = None,
) -> dict[str, Any]:
    clean_imgs = [str(p).strip() for p in (image_paths or []) if str(p).strip()][:4]
    clean_task = (task or "").strip()
    if not clean_task:
        return {"ok": False, "message": "工单内容为空"}

    m_raw = (mode or "read").strip().lower()
    # 深度调研工单：云端与本地均可独立异步执行，不依赖 Mac 在线或代码项目路径
    if m_raw in ("research", "deep_research", "browse", "investigate_web"):
        tid = f"T{now_local().strftime('%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
        ticket: dict[str, Any] = {
            "id": tid,
            "title": clean_task[:44],
            "task": clean_task,
            "project_hint": project_hint or "联网深度调研",
            "project_dir": "",
            "project_name": "联网深度调研",
            "agent": "researcher",
            "route_reason": "内置多步联网深度调研 Agent（搜索+抓页+综合报告）",
            "mode": "research",
            "status": "queued",
            "current_phase": "research",
            "codebaton_enabled": False,
            "codebaton_files": [],
            "image_paths": [],
            "approval_kind": "",
            "approval_prompt": "",
            "result_summary": "已进入后台调研队列，完成后自动推送完整报告。",
            "report_path": "",
            "changed_files": [],
            "created_files": [],
            "diff_summary": "",
            "gate_ok": True,
            "gate_result": "",
            "snapshot_path": "",
            "session_id": "",
            "rounds": [],
            "source": source or "user",
            "subject_key": subject_key or "",
            "rule_id": rule_id or "",
            "merged_events": [],
            "created_at": _now_str(),
            "created_ts": time.time(),
        }
        _save_ticket(ticket)
        append_ticket_event(tid, "created", f"来源={ticket['source']}，模式=research（后台深度调研）")
        if auto_start:
            _EXECUTOR.submit(_execute_research_ticket, tid)
        return {
            "ok": True,
            "ticket": ticket,
            "message": f"已创建后台深度调研工单 {tid}，你可以直接去忙别的，跑完后会自动整理成结构化报告通知你。",
        }

    cfg = load_config()
    if cfg.get("mode") == "cloud":
        _BRIDGE_TK_CACHE.clear()
        bridged = _call_cloud_bridge(
            "/api/jarvis/tickets/create",
            method="POST",
            payload={
                "task": task,
                "project_hint": project_hint,
                "mode": mode,
                "agent": agent,
                "image_paths": clean_imgs,
            },
        )
        if bridged is not None:
            return bridged
        return {"ok": False, "message": "当前运行在云端模式且未开启 Mac 桥接，请待 Mac 在线时执行代码任务。"}

    m = m_raw
    if m in ("question", "readonly", "inspect"):
        m = "read"
    elif m in ("task", "fix"):
        m = "edit"
    elif m not in ("read", "plan_then_edit", "edit", "write"):
        m = "read"

    prof = load_profile()
    if m == "write":
        wp = prof.get("writer_profile") or {}
        project_dir = resolve_path(str(wp.get("workspace") or (cfg.get("paths") or {}).get("workspace") or "~/Projects"))
        project_name = str(wp.get("title") or "专栏写作")
        req_agent = str(wp.get("agent") or "zcode") if (not agent or agent.lower() == "auto") else agent
    else:
        st, pdir, pname, cands = resolve_project_strict(project_hint, task=clean_task)
        if st == "ambiguous":
            opts = "；".join(f"{c['display']}（{c['dir']}）" for c in cands)
            return {"ok": False, "message": f"项目名称有歧义，匹配到多个项目：{opts}。请明确指定具体哪一个。"}
        if st == "not_found" and (m in ("edit", "plan_then_edit") or project_hint.strip()):
            return {"ok": False, "message": f"未在项目清单中找到「{project_hint or '未指定项目'}」，已拒绝盲猜派单。"}
        project_dir = pdir or resolve_path(str((cfg.get("paths") or {}).get("workspace") or "~/Projects"))
        project_name = pname or os.path.basename(project_dir.rstrip("/"))
        req_agent = agent

    chosen, reason, avail, err = registry.select_agent(req_agent, project_dir=project_dir, task=clean_task, mode=m)
    if not avail:
        return {"ok": False, "message": err}

    # ④ 短时排队合单：同项目同模式在 180 秒窗口内已有 queued 工单时自动合并，避免重复冷启动
    try:
        from open_jarvis.hub import context_opt as _copt
        c_win = int(_copt.get_opt_config().get("coalesce_queued_window_sec", 180))
    except Exception:
        c_win = 180
    if auto_start and c_win > 0 and m != "write" and not subject_key:
        now_ts = time.time()
        for existing in _list_local_tickets(limit=10):
            if (
                existing.get("status") == "queued"
                and existing.get("project_dir") == project_dir
                and existing.get("mode") == m
                and (now_ts - float(existing.get("created_ts") or 0)) <= c_win
            ):
                merged_tk = merge_event_into_ticket(existing["id"], clean_task, source=source or "user")
                if merged_tk:
                    return {
                        "ok": True,
                        "coalesced": True,
                        "ticket": merged_tk,
                        "message": f"检测到同项目排队工单 {existing['id']}，已自动合单减少重复启动 Token。",
                    }
                break

    tid = f"T{now_local().strftime('%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    first_phase = "plan" if m == "plan_then_edit" else m
    cb_info = detect_codebaton_context(project_dir) if m != "write" else {"enabled": False, "files": []}
    ticket: dict[str, Any] = {
        "id": tid,
        "title": clean_task[:44],
        "task": clean_task,
        "project_hint": project_hint,
        "project_dir": project_dir,
        "project_name": project_name,
        "agent": chosen,
        "route_reason": reason,
        "mode": m,
        "status": "queued",
        "current_phase": first_phase,
        "codebaton_enabled": bool(cb_info.get("enabled")),
        "codebaton_files": list(cb_info.get("files") or []),
        "image_paths": [os.path.abspath(p) for p in clean_imgs if os.path.isfile(p)],
        "approval_kind": "",
        "approval_prompt": "",
        "approval_options": [],
        "dead_ends": [],
        "artifact_ids": [],
        "result_summary": "",
        "changed_files": [],
        "created_files": [],
        "diff_summary": "",
        "gate_ok": None,
        "gate_result": "",
        "snapshot_path": "",
        "session_id": "",
        "rounds": [],
        "source": source or "user",
        "subject_key": subject_key or "",
        "rule_id": rule_id or "",
        "merged_events": [],
        "created_at": _now_str(),
        "created_ts": time.time(),
    }
    _save_ticket(ticket)
    append_ticket_event(
        tid,
        "created",
        f"来源={ticket['source']}，项目={project_name}({project_dir})，路由={chosen}({reason})，模式={m}",
        {"project_dir": project_dir, "agent": chosen, "mode": m, "rule_id": rule_id},
    )
    if auto_start:
        _EXECUTOR.submit(_execute_ticket_phase, tid, first_phase, "")
    return {
        "ok": True,
        "ticket": ticket,
        "message": f"已派发工单 {tid} 给 {chosen}（{reason}，项目：{project_name}，路径：{project_dir}），完成后同步结果。",
    }


def _resolve_short_ticket_id(ticket_id: str, act: str) -> str:
    """将 4 位短编号（如 a1b2 / #a1b2）解析为完整工单 ID；优先匹配待审批工单。"""
    raw = (ticket_id or "").strip().lstrip("#")
    if not raw or raw.startswith("T") and "-" in raw:
        return (ticket_id or "").strip()
    if len(raw) not in (4, 5, 6):
        return (ticket_id or "").strip()
    sid = raw.lower()
    if act in ("approve", "reject", "reply"):
        for tk in list_tickets(limit=20, status_filter="awaiting_approval"):
            if notifier.short_ticket_id(str(tk.get("id") or "")) == sid:
                return str(tk["id"])
    for tk in list_tickets(limit=30):
        if notifier.short_ticket_id(str(tk.get("id") or "")) == sid:
            return str(tk["id"])
    return (ticket_id or "").strip()


def respond_ticket(*, ticket_id: str = "", decision: str = "approve", feedback: str = "", new_agent: str = "") -> dict[str, Any]:
    tid_in = (ticket_id or "").strip()
    local_tk = get_ticket(tid_in) if tid_in else None
    cfg = load_config()
    if cfg.get("mode") == "cloud" and not (local_tk and local_tk.get("mode") == "research"):
        _BRIDGE_TK_CACHE.clear()
        bridged = _call_cloud_bridge(
            "/api/jarvis/tickets/action",
            method="POST",
            payload={"ticket_id": ticket_id, "decision": decision, "feedback": feedback, "new_agent": new_agent},
        )
        if bridged is not None:
            return bridged

    tid = _resolve_short_ticket_id(ticket_id, (decision or "approve").strip().lower())
    act = (decision or "approve").strip().lower()
    if not tid:
        if act in ("approve", "reject", "reply"):
            cands = list_tickets(limit=5, status_filter="awaiting_approval")
        elif act == "rollback":
            cands = [t for t in list_tickets(limit=10) if t.get("snapshot_path") and t.get("status") == "done"]
        else:
            cands = list_tickets(limit=5)
        if not cands:
            return {"ok": False, "message": "当前没有匹配的工单可操作。"}
        tid = cands[0]["id"]

    ticket = get_ticket(tid)
    if not ticket:
        return {"ok": False, "message": f"未找到工单 {tid}"}

    if act == "reject":
        ticket["status"] = "cancelled"
        ticket["approval_options"] = []
        ticket["result_summary"] = f"已取消工单（{feedback or '无补充说明'}）。"
        _record_dead_end(ticket, "人工否决当前方案/方向", reason=(feedback or "无补充说明")[:180], agent=str(ticket.get("agent") or ""), phase=str(ticket.get("current_phase") or ""))
        _save_ticket(ticket)
        _auto_close_linked_todos(ticket)
        append_ticket_event(tid, "rejected", ticket["result_summary"])
        return {"ok": True, "ticket": ticket, "message": f"已关闭工单 {tid}。"}

    if act in ("approve", "reply"):
        if ticket.get("status") != "awaiting_approval":
            return {"ok": False, "message": f"工单 {tid} 当前状态为 {ticket.get('status')}，无需审批。"}
        next_phase = "write" if ticket.get("mode") == "write" else ("edit" if ticket.get("mode") in ("plan_then_edit", "edit") else "read")
        ticket["status"] = "queued"
        ticket["approval_prompt"] = ""
        ticket["approval_options"] = []
        _save_ticket(ticket)
        append_ticket_event(tid, "approved", f"人工拍板继续执行阶段 {next_phase}" + (f"（选择/补充：{feedback.strip()}）" if feedback.strip() else ""))
        _EXECUTOR.submit(_execute_ticket_phase, tid, next_phase, feedback.strip())
        return {"ok": True, "ticket": ticket, "message": f"已批准工单 {tid}，由 {ticket['agent']} 继续执行（阶段：{next_phase}）。"}

    if act in ("retry", "retry_with_agent"):
        if ticket.get("mode") == "research":
            ticket["status"] = "queued"
            ticket["elapsed_sec"] = 0
            ticket["result_summary"] = "已重新排队执行深度调研…"
            if feedback.strip():
                ticket["task"] = ticket["task"] + f"\n【补充调研要求】{feedback.strip()}"
            _save_ticket(ticket)
            append_ticket_event(tid, "research_retry", "重新执行后台深度调研")
            _EXECUTOR.submit(_execute_research_ticket, tid)
            return {"ok": True, "ticket": ticket, "message": f"已重新启动深度调研工单 {tid}。"}

        target_agent = new_agent.strip() or ticket.get("agent", "auto")
        chosen, reason, avail, err = registry.select_agent(
            target_agent, project_dir=ticket["project_dir"], task=ticket["task"], mode=ticket.get("mode", "edit")
        )
        if not avail:
            return {"ok": False, "message": err}
        prev_agent = str(ticket.get("agent") or "")
        ticket["agent"] = chosen
        ticket["route_reason"] = reason
        if chosen != prev_agent:
            ticket["session_id"] = ""
        ticket["status"] = "queued"
        ticket["approval_prompt"] = ""
        ticket["result_summary"] = f"已重新派给 {chosen} 排队执行中。"
        ticket["elapsed_sec"] = 0
        if feedback.strip():
            ticket["task"] = ticket["task"] + f"\n【补充要求】{feedback.strip()}"
        _save_ticket(ticket)
        append_ticket_event(
            tid,
            "handoff_retry",
            f"从 {prev_agent or '原Agent'} 接棒改派给 {chosen} 重试" + ("（已激活 codebaton 接力协议）" if ticket.get("codebaton_enabled") else ""),
        )
        next_phase = "plan" if ticket.get("mode") == "plan_then_edit" else ticket.get("mode", "edit")
        _EXECUTOR.submit(_execute_ticket_phase, tid, next_phase, feedback.strip())
        return {"ok": True, "ticket": ticket, "message": f"已将工单 {tid} 改派给 {chosen} 重新执行。"}

    if act == "rollback":
        snap = str(ticket.get("snapshot_path") or "")
        if not snap:
            return {"ok": False, "message": f"工单 {tid} 无改前快照。"}
        ok, msg = restore_snapshot(snap, ticket["project_dir"], list(ticket.get("created_files") or []))
        if not ok:
            return {"ok": False, "message": msg}
        restarted = _maybe_schedule_self_restart(ticket["project_dir"], list(ticket.get("changed_files") or []), force_on_self=True)
        ticket["status"] = "rolled_back"
        ticket["self_restarted"] = restarted
        ticket["result_summary"] = f"已一键回滚快照（{msg}）。" + ("2 秒后自动重启恢复服务。" if restarted else "")
        _save_ticket(ticket)
        append_ticket_event(tid, "rolled_back", ticket["result_summary"])
        return {"ok": True, "ticket": ticket, "message": f"工单 {tid} 已一键回滚还原" + ("，2 秒后自动重启恢复服务。" if restarted else "。")}

    return {"ok": False, "message": f"不支持的操作：{act}"}


def decide_ticket_by_text(text: str) -> dict[str, Any]:
    """用自然语言或数字短指令快捷批复工单（供企微/微信/Siri/CLI 一行触发）。"""
    parsed = notifier.parse_text_decision(text)
    if not parsed and notifier.looks_like_numeric_decision(text):
        awaiting = list_tickets(limit=10, status_filter="awaiting_approval")
        parsed = notifier.resolve_numeric_decision(text, awaiting)
    if not parsed:
        return {"ok": False, "matched": False, "message": "未识别到审批指令（示例：1 / 2 / 0 / 同意 a1b2 / 拒绝 Txxxx / 回滚 Txxxx）。"}
    res = respond_ticket(
        ticket_id=parsed["ticket_id"],
        decision=parsed["decision"],
        feedback=parsed["feedback"],
        new_agent=parsed["new_agent"],
    )
    res["matched"] = True
    res["parsed"] = parsed
    return res


_BRIEF_CACHE_TS = 0.0
_BRIEF_CACHE_VAL = ""
_BRIEF_TTL_SEC = 20.0


def _invalidate_tickets_brief_cache() -> None:
    global _BRIEF_CACHE_TS
    _BRIEF_CACHE_TS = 0.0


def build_tickets_prompt_brief(*, force: bool = False) -> str:
    global _BRIEF_CACHE_TS, _BRIEF_CACHE_VAL
    now = time.time()
    if not force and _BRIEF_CACHE_TS and (now - _BRIEF_CACHE_TS) < _BRIEF_TTL_SEC:
        return _BRIEF_CACHE_VAL
    # 合并为单次 list_tickets 查询（云端模式下避免 2 次串行 Tailscale 往返）
    all_recent = list_tickets(limit=12)
    lines: list[str] = []
    waiting = [t for t in all_recent if t.get("status") == "awaiting_approval"][:5]
    if waiting:
        lines.append("【当前有待拍板审批的工单】")
        for t in waiting:
            lines.append(f"- {t['id']}（{t['project_name']}/{t['agent']}）：{str(t.get('approval_prompt') or t.get('title'))[:140]}")
    recent = [
        t for t in all_recent
        if t.get("status") in ("running", "planning", "done", "failed", "rolled_back")
        and (now - float(t.get("updated_ts") or 0)) < 1800
    ]
    if recent:
        lines.append("【近 30 分钟工单动态】")
        for t in recent[:4]:
            lines.append(f"- {t['id']} [{t['status']}] ({t['project_name']}/{t['agent']} · {t.get('updated_at', '')}): {str(t.get('result_summary') or t.get('title'))[:120]}")
    val = "\n".join(lines)
    _BRIEF_CACHE_TS = now
    _BRIEF_CACHE_VAL = val
    return val
