"""对话会话管理：主聊天 + 旁聊多话题隔离、每日日记自动归档、流式语音播报管道与拍照识图。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import threading
import time
import urllib.request
import uuid
from typing import Any

from open_jarvis.brain import memory, tools
from open_jarvis.config import get_api_key, get_data_dir, load_config, now_local
from open_jarvis.hub import control_tower, notifier
from open_jarvis.vision import ocr
from open_jarvis.voice import engine as voice_engine

_SIRI_STOP_PHRASES = {"退出", "结束", "再见", "拜拜", "退下", "退下吧", "好了", "先这样", "先这样吧", "没事了", "不用了", "晚安"}
_THREAD_LOCK = threading.RLock()
_DEFAULT_SIDE_TITLE = "新旁聊"
_DEFAULT_CONTEXT_BUDGET_CHARS = 9000
_MIN_RECENT_MSGS = 4
_MAX_WINDOW_MSGS = 16


def _get_context_budget_chars() -> int:
    try:
        cfg = load_config()
        val = int((cfg.get("ai") or {}).get("context_budget_chars") or _DEFAULT_CONTEXT_BUDGET_CHARS)
        return max(2400, min(val, 40000))
    except Exception:
        return _DEFAULT_CONTEXT_BUDGET_CHARS


def _compact_middle_text(text: str, *, max_chars: int = 800) -> str:
    """对历史中段超长消息保留首尾要点、折叠中段冗余，避免大模型「迷失在中间」。"""
    s = str(text or "")
    if len(s) <= max_chars or max_chars < 120:
        return s
    head = int(max_chars * 0.62)
    tail = max(80, max_chars - head - 28)
    omitted = len(s) - head - tail
    return f"{s[:head]}\n…[中段已折叠省略 {omitted} 字]…\n{s[-tail:]}"


def pack_history_for_context(
    history: list[dict[str, str]],
    *,
    char_budget: int | None = None,
    keep_recent_raw: int = _MIN_RECENT_MSGS,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """按有效字符预算打包活窗历史：优先保全最新几条原文，压缩中段超长消息并丢弃溢出头部。"""
    budget = char_budget if (char_budget is not None and char_budget > 0) else _get_context_budget_chars()
    total = len(history)
    if total == 0:
        return [], {"input_msgs": 0, "kept_msgs": 0, "dropped_msgs": 0, "folded_msgs": 0, "packed_chars": 0, "budget_chars": budget}

    folded_msgs = 0
    prepared: list[dict[str, str]] = []
    recent_cut = max(0, total - max(1, keep_recent_raw))
    for idx, m in enumerate(history):
        role = str(m.get("role") or "user")
        raw_c = str(m.get("content") or "")
        cap = 2400 if idx >= recent_cut else 760
        c = _compact_middle_text(raw_c, max_chars=cap)
        if len(c) < len(raw_c):
            folded_msgs += 1
        prepared.append({"role": role, "content": c})

    # 从最新消息倒推累加预算，至少保留最近 min(keep_recent_raw, total) 条
    kept_rev: list[dict[str, str]] = []
    used = 0
    min_keep = min(max(1, keep_recent_raw), total)
    for idx in range(total - 1, -1, -1):
        item = prepared[idx]
        item_len = len(item["content"]) + 16
        if len(kept_rev) >= min_keep and used + item_len > budget:
            break
        kept_rev.append(item)
        used += item_len
    kept = list(reversed(kept_rev))
    stats = {
        "input_msgs": total,
        "kept_msgs": len(kept),
        "dropped_msgs": total - len(kept),
        "folded_msgs": folded_msgs,
        "packed_chars": used,
        "budget_chars": budget,
    }
    return kept, stats


def _threads_dir() -> str:
    d = os.path.join(get_data_dir(), "threads")
    os.makedirs(d, exist_ok=True)
    return d


def _threads_index_path() -> str:
    return os.path.join(_threads_dir(), "index.json")


def _legacy_dialog_path() -> str:
    return os.path.join(get_data_dir(), "dialog.json")


def _sanitize_thread_id(thread_id: str | None) -> str:
    raw = (thread_id or "").strip()
    if not raw or raw == "main":
        return "main"
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", raw)[:40]
    return safe or "main"


def _thread_file(thread_id: str) -> str:
    return os.path.join(_threads_dir(), f"{_sanitize_thread_id(thread_id)}.json")


def _thread_summary_file(thread_id: str) -> str:
    return os.path.join(_threads_dir(), f"{_sanitize_thread_id(thread_id)}.summary.json")


def load_thread_summary(thread_id: str = "main") -> dict[str, Any]:
    p = _thread_summary_file(thread_id)
    if not os.path.isfile(p):
        return {"summary": "", "summarized_count": 0, "pinned_cutoff": 0, "updated_at": ""}
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {
                "summary": str(d.get("summary") or ""),
                "summarized_count": int(d.get("summarized_count") or 0),
                "pinned_cutoff": int(d.get("pinned_cutoff") or 0),
                "updated_at": str(d.get("updated_at") or ""),
            }
    except Exception:
        pass
    return {"summary": "", "summarized_count": 0, "pinned_cutoff": 0, "updated_at": ""}


def _clear_thread_summary(thread_id: str) -> None:
    p = _thread_summary_file(thread_id)
    if os.path.isfile(p):
        try:
            os.remove(p)
        except Exception:
            pass


def _fallback_merge_summary(old_summary: str, dropped_msgs: list[dict[str, str]], *, max_chars: int = 360) -> str:
    """零延迟规则兜底：将滑出短期窗口的旧对话压缩并入滚动摘要（自动脱敏，保留关键主语与结论）。"""
    parts: list[str] = []
    if old_summary.strip():
        parts.append(old_summary.strip())
    for m in dropped_msgs:
        role = "主人" if m.get("role") == "user" else "管家"
        txt = re.sub(r"\s+", " ", memory.redact_secrets(str(m.get("content") or ""))).strip()
        if txt:
            parts.append(f"{role}：{txt[:64]}")
    merged = "；".join(parts)
    if len(merged) > max_chars:
        merged = "…" + merged[-(max_chars - 1):]
    return merged


def _summarize_with_llm(old_summary: str, dropped_msgs: list[dict[str, str]]) -> str:
    cfg = load_config()
    key = get_api_key(cfg)
    if not key:
        return ""
    ai = cfg.get("ai") or {}
    api_base = str(ai.get("api_base") or "https://open.bigmodel.cn/api/coding/paas/v4").rstrip("/")
    model = str(ai.get("model") or "glm-5.4")
    convo_txt = "\n".join(
        f"{'主人' if m.get('role') == 'user' else '管家'}：{memory.redact_secrets(str(m.get('content') or ''))[:300]}"
        for m in dropped_msgs
    )
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是对话滚动摘要压缩器。把“已有摘要”和“刚滑出窗口的旧对话”合并压缩为 220 字以内的中文摘要。"
                    "必须明确保留关键主语、项目名、人名、已达成的决定，以及“那个/它/之前说的”等代词对应的真实指代；"
                    "严禁写入任何密码、密钥、验证码或无关寒暄。"
                ),
            },
            {"role": "user", "content": f"【已有摘要】\n{old_summary or '（无）'}\n\n【新滑出对话】\n{convo_txt}"},
        ],
    }
    if "bigmodel.cn" in api_base.lower():
        payload["thinking"] = {"type": "disabled"}
    req = urllib.request.Request(
        api_base + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.build_opener().open(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        out = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        return memory.redact_secrets(out)[:360]
    except Exception:
        return ""


def update_rolling_summary_if_needed(
    thread_id: str,
    full_hist: list[dict[str, str]],
    *,
    window_size: int = _MAX_WINDOW_MSGS,
    char_budget: int | None = None,
    async_llm: bool = True,
    force_keep_recent: int | None = None,
) -> dict[str, Any]:
    """当话题消息超过短期滑窗（默认 16 条）或超出有效字符预算时，将较早轮次压缩进 L0 滚动摘要，防迷失在中间与指代断链。"""
    tid = _sanitize_thread_id(thread_id)
    budget = char_budget if (char_budget is not None and char_budget > 0) else _get_context_budget_chars()
    total = len(full_hist)

    if force_keep_recent is not None:
        keep_n = max(2, min(int(force_keep_recent), total))
        overflow_end = max(0, total - keep_n)
    else:
        overflow_end = max(0, total - window_size)
        # 若条数未超 window_size，但最近对话字符总长已超有效预算，按预算动态收缩活窗（至少保底 4 条）
        tail = full_hist[overflow_end:]
        if len(tail) > _MIN_RECENT_MSGS:
            tail_chars = sum(len(str(m.get("content") or "")) for m in tail)
            if tail_chars > budget:
                acc = 0
                keep_cnt = 0
                for idx in range(len(tail) - 1, -1, -1):
                    mlen = min(len(str(tail[idx].get("content") or "")), 2400) + 16
                    if keep_cnt >= _MIN_RECENT_MSGS and acc + mlen > budget:
                        break
                    acc += mlen
                    keep_cnt += 1
                overflow_end = max(overflow_end, total - keep_cnt)

    if overflow_end <= 0:
        return load_thread_summary(tid)

    with _THREAD_LOCK:
        cur = load_thread_summary(tid)
        prev_cnt = cur["summarized_count"]
        if prev_cnt > overflow_end:
            prev_cnt = 0
        if force_keep_recent is None and overflow_end - prev_cnt < 2:
            return cur
        if overflow_end - prev_cnt <= 0:
            return cur
        dropped = full_hist[prev_cnt:overflow_end]
        old_sum = cur["summary"]
        # 1. 先立即落盘零延迟规则摘要，保证下轮对话马上可用
        quick_sum = _fallback_merge_summary(old_sum, dropped, max_chars=480)
        new_state = {
            "summary": quick_sum,
            "summarized_count": overflow_end,
            "pinned_cutoff": overflow_end if force_keep_recent is not None else max(int(cur.get("pinned_cutoff") or 0), overflow_end if total - overflow_end < window_size else 0),
            "updated_at": _now_str(),
        }
        _atomic_json_write(_thread_summary_file(tid), new_state)

    # 2. 若配置了 API Key，后台异步用模型精炼摘要（不阻塞主对话）
    def _refine() -> None:
        refined = _summarize_with_llm(old_sum, dropped)
        if not refined:
            return
        with _THREAD_LOCK:
            latest = load_thread_summary(tid)
            if latest["summarized_count"] == overflow_end:
                latest["summary"] = refined
                latest["updated_at"] = _now_str()
                _atomic_json_write(_thread_summary_file(tid), latest)

    if async_llm:
        threading.Thread(target=_refine, daemon=True, name=f"oj-rollsum-{tid}").start()
    else:
        _refine()
        new_state = load_thread_summary(tid)
    return new_state


def compact_thread_context(thread_id: str = "main", *, keep_recent: int = _MIN_RECENT_MSGS, async_llm: bool = False) -> dict[str, Any]:
    """手动/自动触发单会话深度上下文压缩：将较早轮次压入滚动摘要，仅保留最近若干条活窗原文（不删前端展示记录）。"""
    tid = _sanitize_thread_id(thread_id)
    full_hist = load_dialog(80, thread_id=tid)
    if len(full_hist) <= keep_recent:
        return {
            "ok": True,
            "compacted": False,
            "thread_id": tid,
            "total_msgs": len(full_hist),
            "message": f"当前话题仅 {len(full_hist)} 条消息，无需压缩。",
        }
    st = update_rolling_summary_if_needed(
        tid,
        full_hist,
        async_llm=async_llm,
        force_keep_recent=keep_recent,
    )
    return {
        "ok": True,
        "compacted": True,
        "thread_id": tid,
        "summarized_count": int(st.get("summarized_count") or 0),
        "kept_recent": max(0, len(full_hist) - int(st.get("summarized_count") or 0)),
        "summary": str(st.get("summary") or ""),
        "message": f"已将前 {int(st.get('summarized_count') or 0)} 条历史对话压缩进滚动摘要，当前活窗保留最近 {max(0, len(full_hist) - int(st.get('summarized_count') or 0))} 条原文。",
    }


def _atomic_json_write(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _now_str() -> str:
    return now_local().strftime("%Y-%m-%d %H:%M")


def _ensure_threads_initialized() -> list[dict[str, Any]]:
    """确保主聊天存在，并在首次升级时无缝迁移历史 dialog.json。"""
    idx_path = _threads_index_path()
    main_file = _thread_file("main")
    legacy = _legacy_dialog_path()

    items: list[dict[str, Any]] = []
    if os.path.isfile(idx_path):
        try:
            with open(idx_path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                items = [x for x in loaded if isinstance(x, dict) and x.get("id")]
        except Exception:
            items = []

    # 无缝迁移旧 dialog.json -> threads/main.json
    if not os.path.isfile(main_file) and os.path.isfile(legacy):
        try:
            with open(legacy, encoding="utf-8") as f:
                old_msgs = json.load(f)
            if isinstance(old_msgs, list):
                _atomic_json_write(main_file, old_msgs[-80:])
        except Exception:
            pass

    if not any(x.get("id") == "main" for x in items):
        preview = ""
        cnt = 0
        if os.path.isfile(main_file):
            try:
                with open(main_file, encoding="utf-8") as f:
                    ms = json.load(f)
                if isinstance(ms, list):
                    cnt = len(ms)
                    if ms:
                        preview = str(ms[-1].get("content") or "")[:40]
            except Exception:
                pass
        items.insert(0, {
            "id": "main",
            "title": "主聊天",
            "is_main": True,
            "created_at": _now_str(),
            "updated_at": _now_str(),
            "updated_ts": time.time(),
            "message_count": cnt,
            "preview": preview,
        })
        _atomic_json_write(idx_path, items)
    return items


def _save_threads_index(items: list[dict[str, Any]]) -> None:
    _atomic_json_write(_threads_index_path(), items)


def list_threads(query: str = "") -> list[dict[str, Any]]:
    """列出主聊天（固定首位）与按最近活跃排序的旁聊列表。"""
    q = (query or "").strip().lower()
    with _THREAD_LOCK:
        items = _ensure_threads_initialized()
    mains = [x for x in items if x.get("id") == "main"]
    sides = [x for x in items if x.get("id") != "main"]
    sides.sort(key=lambda x: (1 if x.get("pinned") else 0, float(x.get("updated_ts") or 0)), reverse=True)
    ordered = mains + sides
    if not q:
        return ordered
    return [
        x for x in ordered
        if x.get("id") == "main"
        or q in str(x.get("title") or "").lower()
        or q in str(x.get("preview") or "").lower()
    ]


def get_thread_meta(thread_id: str) -> dict[str, Any]:
    tid = _sanitize_thread_id(thread_id)
    with _THREAD_LOCK:
        items = _ensure_threads_initialized()
        for it in items:
            if it.get("id") == tid:
                return dict(it)
    return {"id": "main", "title": "主聊天", "is_main": True}


def create_thread(title: str = "") -> dict[str, Any]:
    """创建一个新的独立旁聊话题（上下文隔离，共享长期记忆与知识库）。"""
    clean_title = (title or "").strip()[:40] or _DEFAULT_SIDE_TITLE
    tid = f"side-{uuid.uuid4().hex[:8]}"
    now_s = _now_str()
    meta = {
        "id": tid,
        "title": clean_title,
        "is_main": False,
        "created_at": now_s,
        "updated_at": now_s,
        "updated_ts": time.time(),
        "message_count": 0,
        "preview": "",
    }
    with _THREAD_LOCK:
        items = _ensure_threads_initialized()
        items.append(meta)
        _save_threads_index(items)
        _atomic_json_write(_thread_file(tid), [])
    return {"ok": True, "thread": meta}


def rename_thread(thread_id: str, title: str) -> dict[str, Any]:
    tid = _sanitize_thread_id(thread_id)
    clean_title = (title or "").strip()[:40]
    if not clean_title:
        return {"ok": False, "message": "标题不能为空"}
    if tid == "main":
        return {"ok": False, "message": "主聊天名称固定，不支持重命名"}
    with _THREAD_LOCK:
        items = _ensure_threads_initialized()
        for it in items:
            if it.get("id") == tid:
                it["title"] = clean_title
                it["updated_at"] = _now_str()
                it["updated_ts"] = time.time()
                _save_threads_index(items)
                return {"ok": True, "thread": dict(it)}
    return {"ok": False, "message": f"未找到旁聊：{tid}"}


def pin_thread(thread_id: str, pinned: bool | None = None) -> dict[str, Any]:
    """置顶或取消置顶指定旁聊（pinned 为 None 时自动翻转）。"""
    tid = _sanitize_thread_id(thread_id)
    if tid == "main":
        return {"ok": False, "message": "主聊天固定在顶部，无需置顶"}
    with _THREAD_LOCK:
        items = _ensure_threads_initialized()
        for it in items:
            if it.get("id") == tid:
                new_val = (not bool(it.get("pinned"))) if pinned is None else bool(pinned)
                it["pinned"] = new_val
                _save_threads_index(items)
                return {"ok": True, "pinned": new_val, "thread": dict(it)}
    return {"ok": False, "message": f"未找到旁聊：{tid}"}


def delete_thread(thread_id: str) -> dict[str, Any]:
    """删除指定旁聊；对主聊天仅清空当前短期上下文。"""
    tid = _sanitize_thread_id(thread_id)
    with _THREAD_LOCK:
        items = _ensure_threads_initialized()
        if tid == "main":
            _atomic_json_write(_thread_file("main"), [])
            _clear_thread_summary("main")
            for it in items:
                if it.get("id") == "main":
                    it["message_count"] = 0
                    it["preview"] = ""
                    it["updated_at"] = _now_str()
                    it["updated_ts"] = time.time()
            _save_threads_index(items)
            return {"ok": True, "cleared_main": True, "message": "已清空主聊天当前上下文。"}
        kept = [x for x in items if x.get("id") != tid]
        if len(kept) == len(items):
            return {"ok": False, "message": f"未找到旁聊：{tid}"}
        _save_threads_index(kept)
        _clear_thread_summary(tid)
        fp = _thread_file(tid)
        if os.path.isfile(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
    return {"ok": True, "message": "已删除旁聊。"}


def load_dialog(limit: int = 30, thread_id: str = "main") -> list[dict[str, str]]:
    tid = _sanitize_thread_id(thread_id)
    with _THREAD_LOCK:
        _ensure_threads_initialized()
        p = _thread_file(tid)
        if not os.path.isfile(p):
            return []
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            return d[-limit:] if isinstance(d, list) else []
        except Exception:
            return []


def _make_search_snippet(text: str, terms: list[str], *, max_len: int = 84) -> str:
    """围绕首个命中关键词截取简洁上下文片段，便于侧边栏单卡预览。"""
    flat = re.sub(r"\s+", " ", (text or "")).strip()
    if len(flat) <= max_len:
        return flat
    low = flat.lower()
    pos = -1
    for t in terms:
        idx = low.find(t)
        if idx >= 0 and (pos < 0 or idx < pos):
            pos = idx
    if pos < 0:
        return flat[:max_len] + "…"
    start = max(0, pos - 22)
    end = min(len(flat), start + max_len)
    if end - start < max_len and start > 0:
        start = max(0, end - max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return prefix + flat[start:end].strip() + suffix


def _split_search_terms(query: str) -> list[str]:
    q = (query or "").strip().lower()
    if not q:
        return []
    parts = [p for p in re.split(r"\s+", q) if p]
    return parts[:6]


def _text_matches_all(text: str, terms: list[str]) -> bool:
    if not text or not terms:
        return False
    low = text.lower()
    return all(t in low for t in terms)


def search_messages(query: str, *, limit: int = 40) -> list[dict[str, Any]]:
    """检索主聊天、全部旁聊以及历史每日日记中的聊天消息，支持点击直达。"""
    terms = _split_search_terms(query)
    if not terms:
        return []
    cap = max(1, min(int(limit or 40), 100))
    results: list[dict[str, Any]] = []
    seen_fingerprints: set[str] = set()

    # 1. 检索所有活跃线程（主聊天 + 全部旁聊，按线程活跃时间倒序，线程内按最新消息倒序）
    threads = list_threads()
    threads_sorted = sorted(
        threads,
        key=lambda x: float(x.get("updated_ts") or 0),
        reverse=True,
    )
    for meta in threads_sorted:
        tid = str(meta.get("id") or "main")
        title = "主聊天" if tid == "main" else str(meta.get("title") or "旁聊")
        updated_at = str(meta.get("updated_at") or "")
        msgs = load_dialog(80, thread_id=tid)
        total = len(msgs)
        for idx in range(total - 1, -1, -1):
            m = msgs[idx]
            if not isinstance(m, dict):
                continue
            content = str(m.get("content") or "").strip()
            if not content:
                continue
            if not _text_matches_all(content, terms):
                continue
            fp = re.sub(r"\s+", "", content)[:48].lower()
            if fp:
                seen_fingerprints.add(fp)
            role = "user" if m.get("role") == "user" else "assistant"
            results.append({
                "kind": "thread",
                "thread_id": tid,
                "thread_title": title,
                "msg_index": idx,
                "total_msgs": total,
                "role": role,
                "snippet": _make_search_snippet(content, terms),
                "full_text": content[:2000],
                "updated_at": updated_at,
                "terms": terms,
            })
            if len(results) >= cap:
                return results

    # 2. 补充检索历史每日轨迹（daily/YYYY-MM-DD.md，覆盖滑出 80 条短期窗口的更早对话）
    ddir = memory.daily_dir()
    if os.path.isdir(ddir):
        day_files = sorted(
            [fn for fn in os.listdir(ddir) if fn.endswith(".md") and len(fn) >= 13],
            reverse=True,
        )[:90]
        for fn in day_files:
            day_str = fn[:-3]
            fp_path = os.path.join(ddir, fn)
            try:
                with open(fp_path, encoding="utf-8") as f:
                    raw = f.read()
            except Exception:
                continue
            if not _text_matches_all(raw, terms):
                continue
            # 按 "## HH:MM:SS · 来源" 切分每一轮记录
            sections = re.split(r"\n(?=##\s+)", raw)
            for sec in reversed(sections):
                sec_s = sec.strip()
                if not sec_s.startswith("## "):
                    continue
                if not _text_matches_all(sec_s, terms):
                    continue
                lines = sec_s.splitlines()
                header = lines[0][3:].strip()
                body = "\n".join(lines[1:]).strip()
                if not body:
                    continue
                if "记忆变更" in header:
                    continue
                # 提取时间与来源话题标题
                time_part = ""
                src_title = "历史日记"
                m_hdr = re.match(r"^(\d{2}:\d{2})(?::\d{2})?\s*[·\-]\s*(.+)$", header)
                if m_hdr:
                    time_part = m_hdr.group(1)
                    src_title = re.sub(r"\s*\([^)]*\)\s*$", "", m_hdr.group(2)).strip() or "历史日记"
                # 判断角色与去重（避免和上方活跃线程结果重复）
                u_m = re.search(r"-\s*\*\*主人\*\*[：:]\s*(.+)", body)
                a_m = re.search(r"-\s*\*\*管家\*\*[：:]\s*([\s\S]+)", body)
                u_txt = (u_m.group(1).strip() if u_m else "")
                a_txt = (a_m.group(1).strip() if a_m else "")
                u_fp = re.sub(r"\s+", "", u_txt)[:48].lower() if u_txt else ""
                a_fp = re.sub(r"\s+", "", a_txt)[:48].lower() if a_txt else ""
                if (u_fp and u_fp in seen_fingerprints) or (a_fp and a_fp in seen_fingerprints):
                    continue
                if u_txt and _text_matches_all(u_txt, terms):
                    role = "user"
                    preview_src = u_txt
                elif a_txt and _text_matches_all(a_txt, terms):
                    role = "assistant"
                    preview_src = a_txt
                else:
                    role = "both"
                    preview_src = body.replace("**主人**", "我").replace("**管家**", "回复")
                results.append({
                    "kind": "daily",
                    "file": f"daily/{fn}",
                    "date": day_str,
                    "time": time_part,
                    "thread_title": src_title,
                    "role": role,
                    "snippet": _make_search_snippet(preview_src, terms),
                    "full_text": body[:3000],
                    "updated_at": f"{day_str} {time_part}".strip(),
                    "terms": terms,
                })
                if len(results) >= cap:
                    return results

    return results


def save_dialog(items: list[dict[str, str]], thread_id: str = "main", *, auto_title_from: str = "") -> dict[str, Any]:
    tid = _sanitize_thread_id(thread_id)
    dropped_head = max(0, len(items) - 80)
    trimmed = items[-80:]
    preview = str(trimmed[-1].get("content") or "").strip()[:48] if trimmed else ""
    with _THREAD_LOCK:
        idx_items = _ensure_threads_initialized()
        _atomic_json_write(_thread_file(tid), trimmed)
        # 若超过 80 条上限裁掉头部，同步回移滚动摘要游标，避免后续长对话重复摘要或错位
        if dropped_head > 0:
            cur_sum = load_thread_summary(tid)
            if cur_sum.get("summarized_count", 0) > 0 or cur_sum.get("pinned_cutoff", 0) > 0:
                cur_sum["summarized_count"] = max(0, int(cur_sum.get("summarized_count") or 0) - dropped_head)
                cur_sum["pinned_cutoff"] = max(0, int(cur_sum.get("pinned_cutoff") or 0) - dropped_head)
                _atomic_json_write(_thread_summary_file(tid), cur_sum)
        found = None
        for it in idx_items:
            if it.get("id") == tid:
                found = it
                break
        if found is None:
            found = {
                "id": tid,
                "title": _DEFAULT_SIDE_TITLE if tid != "main" else "主聊天",
                "is_main": tid == "main",
                "created_at": _now_str(),
            }
            idx_items.append(found)
        if tid != "main" and found.get("title") in ("", _DEFAULT_SIDE_TITLE) and auto_title_from.strip():
            # 取用户首句自动生成简洁旁聊标题
            cleaned = re.sub(r"\s+", " ", auto_title_from).strip().lstrip("🎙📷 ")
            if cleaned:
                found["title"] = cleaned[:18] + ("…" if len(cleaned) > 18 else "")
        found["message_count"] = len(trimmed)
        found["preview"] = preview
        found["updated_at"] = _now_str()
        found["updated_ts"] = time.time()
        _save_threads_index(idx_items)
        return dict(found)


def _record_completed_turn(thread_id: str, q: str, reply: str, *, async_summary: bool = True) -> dict[str, Any]:
    """保存当前话题短期历史、更新 L0 滚动摘要，并将本轮对话统一追加到每日完整轨迹 daily/YYYY-MM-DD.md。"""
    tid = _sanitize_thread_id(thread_id)
    full_hist = load_dialog(80, thread_id=tid)
    full_hist.append({"role": "user", "content": q})
    full_hist.append({"role": "assistant", "content": reply})
    meta = save_dialog(full_hist, thread_id=tid, auto_title_from=q)
    try:
        update_rolling_summary_if_needed(tid, full_hist[-80:], window_size=_MAX_WINDOW_MSGS, async_llm=async_summary)
    except Exception:
        pass
    try:
        memory.append_daily_trace(q, reply, thread_id=tid, thread_title=str(meta.get("title") or "主聊天"))
    except Exception:
        pass
    return meta


def _build_turn_messages(tid: str, q: str) -> list[dict[str, str]]:
    """组装 L1 长期精简记忆 + L0 滚动摘要 + 按有效字符预算打包的当前话题活窗原文。"""
    tools.set_current_thread_id(tid)
    meta = get_thread_meta(tid)
    all_hist = load_dialog(80, thread_id=tid)
    sum_info = load_thread_summary(tid)
    roll = sum_info.get("summary", "").strip()
    pinned = int(sum_info.get("pinned_cutoff") or 0)
    if pinned > 0 and pinned < len(all_hist):
        raw_window = all_hist[pinned:][-_MAX_WINDOW_MSGS:]
    else:
        raw_window = all_hist[-_MAX_WINDOW_MSGS:]
    history, _pack_stats = pack_history_for_context(raw_window)
    sys_prompt = tools.build_system_prompt(thread_title=str(meta.get("title") or "主聊天"), is_side=(tid != "main"), thread_id=tid)
    if roll:
        sys_prompt += f"\n\n【本话题更早对话滚动摘要（保留主语与指代，勿丢前文上下文）】\n{roll}"
    return [{"role": "system", "content": sys_prompt}] + history + [{"role": "user", "content": q}]


def ask_text_only(question: str, *, thread_id: str = "main", fast_voice: bool = False) -> dict[str, Any]:
    """纯文字极速接口（供 Siri 快捷指令、Webhook 或企微调用，默认走主聊天）。"""
    tid = _sanitize_thread_id(thread_id)
    q = (question or "").strip()
    if not q:
        return {"ok": True, "reply": "好的，有需要随时叫我。", "should_stop": True, "thread_id": tid}
    if q.rstrip("。！？!? ") in _SIRI_STOP_PHRASES:
        return {"ok": True, "reply": "好的，随时叫我。", "should_stop": True, "thread_id": tid}
    if q in ("清空对话", "重置对话", "clear", "reset"):
        save_dialog([], thread_id=tid)
        _clear_thread_summary(tid)
        return {"ok": True, "reply": "当前对话上下文已清空，长期记忆仍完整保留，我们重新开始。", "should_stop": False, "thread_id": tid}
    if q in ("压缩上下文", "整理上下文", "/compact", "compact"):
        cr = compact_thread_context(tid, keep_recent=_MIN_RECENT_MSGS, async_llm=False)
        return {"ok": True, "reply": str(cr.get("message") or "已完成上下文压缩。"), "should_stop": False, "thread_id": tid}

    # 若显式带工单号/短编号（如“同意 T1206-175001-a1b2” / “同意 a1b2”），或处于待审时回复数字（“1” / “2” / “0” / “a1b2 1”），零 Token 秒批唤醒
    parsed = notifier.parse_text_decision(q)
    if not parsed and notifier.looks_like_numeric_decision(q):
        awaiting = control_tower.list_tickets(limit=10, status_filter="awaiting_approval")
        parsed = notifier.resolve_numeric_decision(q, awaiting)
    if parsed and parsed.get("ticket_id"):
        res = control_tower.respond_ticket(
            ticket_id=parsed["ticket_id"],
            decision=parsed["decision"],
            feedback=parsed["feedback"],
            new_agent=parsed["new_agent"],
        )
        return {"ok": bool(res.get("ok")), "reply": str(res.get("message") or "已处理。"), "should_stop": False, "thread_id": tid}

    msgs = _build_turn_messages(tid, q)
    if fast_voice and msgs and msgs[0].get("role") == "system":
        msgs[0] = {
            "role": "system",
            "content": str(msgs[0].get("content") or "") + "\n\n【Siri 语音极速要求】当前通过 Siri 语音实时播报，请直击重点，严格控制在 35~80 字以内，不要寒暄和长篇铺垫。",
        }
    ok, reply = tools.run_chat_with_tools(msgs)
    if ok and reply:
        _record_completed_turn(tid, q, reply)
    clean = re.sub(r"[#*`_~>\u200b]+", "", reply).strip()
    return {"ok": ok, "reply": clean or "收到。", "should_stop": False, "thread_id": tid}


def ask_stream(question: str, *, with_tts: bool = True, thread_id: str = "main"):
    """流式多轮对话 + 并发分句 TTS 抢跑生成器（按 thread_id 隔离上下文）。"""
    tid = _sanitize_thread_id(thread_id)
    q = (question or "").strip()
    if not q:
        yield {"type": "done", "ok": True, "reply": "我在，请说。", "audio_urls": [], "thread_id": tid}
        return
    if q in ("清空对话", "重置对话", "clear", "reset"):
        save_dialog([], thread_id=tid)
        _clear_thread_summary(tid)
        msg = "好的，当前对话上下文已清空，长期记忆仍然保留。"
        yield {"type": "delta", "text": msg}
        urls: list[str] = []
        if with_tts:
            fn, eng = voice_engine.synthesize_tts(msg)
            if fn:
                u = f"/api/jarvis/audio/{fn}"
                urls.append(u)
                yield {"type": "audio", "index": 0, "audio_url": u, "engine": eng}
        yield {"type": "done", "ok": True, "reply": msg, "audio_urls": urls, "thread_id": tid}
        return
    if q in ("压缩上下文", "整理上下文", "/compact", "compact"):
        cr = compact_thread_context(tid, keep_recent=_MIN_RECENT_MSGS, async_llm=False)
        msg = str(cr.get("message") or "已完成当前会话上下文压缩。")
        yield {"type": "delta", "text": msg}
        yield {"type": "done", "ok": True, "reply": msg, "audio_urls": [], "thread_id": tid}
        return

    meta = get_thread_meta(tid)
    msgs = _build_turn_messages(tid, q)

    buf = ""
    chunk_idx = 0
    full_reply = ""
    audio_urls: list[str] = []
    last_engine = ""
    pending_futs: list[tuple[int, Any]] = []

    def _drain(block: bool):
        nonlocal last_engine
        while pending_futs:
            idx, fut = pending_futs[0]
            if not block and not fut.done():
                break
            pending_futs.pop(0)
            try:
                fn, eng = fut.result()
                if eng:
                    last_engine = eng
                if fn:
                    u = f"/api/jarvis/audio/{fn}"
                    audio_urls.append(u)
                    yield {"type": "audio", "index": idx, "audio_url": u, "engine": eng}
            except Exception:
                pass

    with ThreadPoolExecutor(max_workers=3) as pool:
        for ev_type, ev_val in tools.stream_chat_with_tools(msgs):
            if ev_type == "tool":
                yield {"type": "tool", "label": ev_val}
            elif ev_type == "delta":
                yield {"type": "delta", "text": ev_val}
                buf += ev_val
                if with_tts:
                    while True:
                        sent, rest = voice_engine.pop_ready_sentence(buf, is_first=(chunk_idx == 0))
                        if not sent:
                            break
                        buf = rest
                        pending_futs.append((chunk_idx, pool.submit(voice_engine.synthesize_tts, sent)))
                        chunk_idx += 1
                    yield from _drain(block=False)
            elif ev_type == "error":
                full_reply = f"抱歉，调用大脑出错：{ev_val[:100]}"
                yield {"type": "delta", "text": full_reply}
                buf = full_reply
            elif ev_type == "done":
                full_reply = ev_val

        tail = buf.strip()
        if with_tts and tail:
            pending_futs.append((chunk_idx, pool.submit(voice_engine.synthesize_tts, tail)))
        yield from _drain(block=True)

    updated_meta = meta
    if full_reply and not full_reply.startswith("抱歉，调用大脑出错"):
        updated_meta = _record_completed_turn(tid, q, full_reply)

    yield {
        "type": "done",
        "ok": True,
        "reply": full_reply,
        "audio_urls": audio_urls,
        "engine": last_engine,
        "thread_id": tid,
        "thread_title": updated_meta.get("title", "主聊天"),
    }


def ask_image_stream(
    image_b64: str = "",
    mime: str = "image/jpeg",
    prompt: str = "",
    *,
    thread_id: str = "main",
    image_id: str = "",
    skip_ocr: bool = False,
):
    """图片对话与原图直传流：支持两步上传的 image_id（彻底防 iOS Safari 断流）与原图同步 Mac 直交给本地 Agent。"""
    tid = _sanitize_thread_id(thread_id)
    tools.set_current_thread_id(tid)
    meta: dict[str, Any] | None = None
    b64_data = image_b64
    img_mime = mime

    if image_id.strip():
        b64_data, img_mime, meta = ocr.load_uploaded_image_b64(image_id.strip())
        if not meta:
            yield {"type": "done", "ok": False, "error": f"未找到已上传图片（{image_id}），请重新选择图片。"}
            return
    elif (image_b64 or "").strip():
        saved = ocr.save_uploaded_image(image_b64, mime=mime, thread_id=tid, sync_to_mac=True)
        if not saved.get("ok"):
            yield {"type": "done", "ok": False, "error": str(saved.get("message") or "保存图片失败")}
            return
        meta = saved

    if not meta:
        yield {"type": "done", "ok": False, "error": "图片数据为空。"}
        return

    mac_path = str(meta.get("mac_path") or "")
    synced = bool(meta.get("synced_to_mac"))
    fn = str(meta.get("filename") or meta.get("image_id") or "image.jpg")
    attach_line = (
        f"【附件原图已就绪】文件：{fn}；已同步至家里 Mac 原图路径：{mac_path}（若需派给本地 Agent 排查/修改，直接调用 dispatch_coding_task 即可自动把高清原图传给本地 Agent）。"
        if synced and mac_path
        else f"【附件原图已落盘云端】文件：{fn}（暂未同步至 Mac：{meta.get('sync_note') or 'Mac 休眠/离线'}）。"
    )

    user_req = (prompt or "").strip()
    if skip_ocr:
        combined = (
            f"{attach_line}\n\n"
            f"【主人指示（已跳过云端识图，请直接把原图交给本地 Agent 处理）】\n"
            f"{user_req or '请把这张原图派给本地 Agent 查看并按图排查/处理。'}"
        )
        yield from ask_stream(combined, with_tts=True, thread_id=tid)
        return

    yield {"type": "tool", "label": "识别图片内容"}
    ok, ocr_text = ocr.extract_image_context(b64_data, mime=img_mime, prompt=user_req)
    if not ok:
        # 即使云端视觉模型偶发失败，只要原图已安全同步到 Mac，仍不丢图，交由大脑直接提示或派给本地 Agent 看原图
        if synced and mac_path:
            combined = (
                f"{attach_line}\n"
                f"【云端预识图未成功】{ocr_text}\n\n"
                f"【主人对图片的要求】{user_req or '请帮我处理这张图（若涉及代码/UI 改造，可直接派单把高清原图交给本地 Agent 查看）。'}"
            )
            yield from ask_stream(combined, with_tts=True, thread_id=tid)
            return
        yield {"type": "done", "ok": False, "error": ocr_text}
        return

    combined = (
        f"{attach_line}\n\n{ocr_text}\n\n"
        f"【主人对图片的要求】{user_req or '请帮我总结这张图的关键内容；若有日程或待办请提示或写入；若涉及代码或页面修改请按规程派给本地 Agent。'}"
    )
    yield from ask_stream(combined, with_tts=True, thread_id=tid)
