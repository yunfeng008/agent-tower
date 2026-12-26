"""本地零数据库 Markdown 知识库引擎（BM25 + 中文 2-gram + YAML frontmatter + 多库热插拔）。"""

from __future__ import annotations

from collections import Counter
import math
import os
import re
import shutil
from typing import Any

from open_jarvis.config import get_data_dir, load_config, load_profile, now_local, resolve_path

_STOP_CHARS = set("的了是在我和你他她它也有就都不这那一个上中下啊呢吧呀嗯呃哦哈吗请问帮查一下")


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """轻量解析 Markdown 顶部 YAML frontmatter（纯标准库，不依赖 PyYAML）。"""
    if not raw.startswith("---"):
        return {}, raw
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", raw, re.DOTALL)
    if not m:
        return {}, raw
    head, body = m.group(1), raw[m.end() :]
    meta: dict[str, Any] = {}
    for ln in head.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or ":" not in s:
            continue
        k, v = s.split(":", 1)
        k = k.strip()
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            meta[k] = [x.strip().strip('"').strip("'") for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k] = v.strip('"').strip("'")
    return meta, body


def _tokenize(text: str) -> list[str]:
    s = (text or "").lower()
    tokens: list[str] = []
    tokens.extend(re.findall(r"[a-z0-9_\.\-]+", s))
    for seg in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(seg) == 1:
            if seg not in _STOP_CHARS:
                tokens.append(seg)
            continue
        for i in range(len(seg) - 1):
            tokens.append(seg[i : i + 2])
        for ch in seg:
            if ch not in _STOP_CHARS:
                tokens.append(ch)
    return tokens


def _kb_mirror_root() -> str:
    return os.path.join(get_data_dir(), "kb_mirror")


def list_knowledge_bases() -> list[dict[str, Any]]:
    """列出 profile.json 中登记的全部知识库及其可读状态。"""
    prof = load_profile()
    kbs = prof.get("knowledge_bases") or {}
    out: list[dict[str, Any]] = []
    for kb_id, spec in kbs.items():
        if not isinstance(spec, dict):
            continue
        orig = resolve_path(str(spec.get("path") or ""))
        custom_mirror = resolve_path(str(spec.get("mirror_path") or ""))
        mirror = custom_mirror if custom_mirror else os.path.join(_kb_mirror_root(), kb_id)
        active_dir = ""
        if orig and os.path.isdir(orig):
            try:
                os.listdir(orig)
                active_dir = orig
            except Exception:
                active_dir = ""
        if not active_dir and mirror and os.path.isdir(mirror):
            active_dir = mirror
        doc_count = 0
        latest_mtime = 0.0
        file_mtimes: list[tuple[float, str]] = []
        if active_dir:
            for _dp, dirnames, fnames in os.walk(active_dir):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in fnames:
                    if fn.endswith(".md") and not fn.startswith("."):
                        doc_count += 1
                        fp = os.path.join(_dp, fn)
                        try:
                            mt = os.path.getmtime(fp)
                            if mt > latest_mtime:
                                latest_mtime = mt
                            file_mtimes.append((mt, fn))
                        except Exception:
                            pass
        file_mtimes.sort(key=lambda x: x[0], reverse=True)
        latest_updated = ""
        if latest_mtime > 0:
            from datetime import datetime
            latest_updated = datetime.fromtimestamp(latest_mtime).strftime("%Y-%m-%d %H:%M")
        out.append({
            "id": kb_id,
            "title": str(spec.get("title") or kb_id),
            "description": str(spec.get("description") or ""),
            "orig_path": orig,
            "active_path": active_dir,
            "doc_count": doc_count,
            "latest_updated": latest_updated,
            "latest_files": [fn for _, fn in file_mtimes[:3]],
            "synonyms": list(spec.get("synonyms") or []),
        })
    return out


def sync_kb_mirrors(kb_id: str = "") -> str:
    """将主知识库目录镜像到 local/data/kb_mirror（规避 macOS TCC 权限或用于云端只读镜像）。"""
    synced: list[str] = []
    for kb in list_knowledge_bases():
        if kb_id and kb["id"] != kb_id:
            continue
        orig = kb["orig_path"]
        if not orig or not os.path.isdir(orig):
            continue
        dst = os.path.join(_kb_mirror_root(), kb["id"])
        cnt = 0
        for dp, dirnames, fnames in os.walk(orig):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            rel_dir = os.path.relpath(dp, orig)
            target_dir = dst if rel_dir == "." else os.path.join(dst, rel_dir)
            os.makedirs(target_dir, exist_ok=True)
            for fn in fnames:
                if fn.endswith(".md") and not fn.startswith("."):
                    shutil.copy2(os.path.join(dp, fn), os.path.join(target_dir, fn))
                    cnt += 1
        synced.append(f"{kb['title']}({cnt}篇)")
    return "知识库镜像同步完成：" + ("、".join(synced) if synced else "暂无可读源目录")


def _load_chunks(kb_hint: str = "") -> tuple[list[dict[str, Any]], list[list[str]]]:
    kbs = list_knowledge_bases()
    h = re.sub(r"\s+", "", (kb_hint or "").lower())
    chosen = []
    for kb in kbs:
        if not kb["active_path"]:
            continue
        if h:
            hay = (kb["id"] + kb["title"] + kb["description"]).lower()
            if h not in hay and kb["id"].lower() not in h and kb["title"].lower() not in h:
                continue
        chosen.append(kb)
    if not chosen:
        chosen = [kb for kb in kbs if kb["active_path"]]

    chunks: list[dict[str, Any]] = []
    syn_groups: list[list[str]] = []
    for kb in chosen:
        for grp in kb.get("synonyms") or []:
            if isinstance(grp, list) and grp:
                syn_groups.append([str(x) for x in grp])
        root = kb["active_path"]
        for dp, dirnames, fnames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in sorted(fnames):
                if not fn.endswith(".md") or fn.startswith(".") or fn == "_processed.md":
                    continue
                fp = os.path.join(dp, fn)
                rel = os.path.relpath(fp, root)
                try:
                    with open(fp, encoding="utf-8", errors="replace") as rf:
                        raw = rf.read()
                except Exception:
                    continue
                meta, body = parse_frontmatter(raw)
                doc_title = str(meta.get("topic") or meta.get("title") or fn[:-3])
                m_h1 = re.search(r"(?m)^#\s+(.+)$", body)
                if m_h1:
                    doc_title = m_h1.group(1).strip()
                tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []

                # 按二级/三级标题切分检索块
                parts = re.split(r"(?m)^(#{2,3}\s+.+)$", body)
                if len(parts) <= 1:
                    txt = body.strip()
                    if txt:
                        chunks.append({
                            "kb": kb["title"], "file": rel, "doc_title": doc_title,
                            "section": doc_title, "tags": tags, "text": txt[:1400],
                        })
                else:
                    intro = parts[0].strip()
                    if len(intro) > 40:
                        chunks.append({
                            "kb": kb["title"], "file": rel, "doc_title": doc_title,
                            "section": "概览", "tags": tags, "text": intro[:1200],
                        })
                    for i in range(1, len(parts), 2):
                        sec = parts[i].lstrip("#").strip()
                        sec_body = (parts[i + 1] if i + 1 < len(parts) else "").strip()
                        if sec_body:
                            chunks.append({
                                "kb": kb["title"], "file": rel, "doc_title": doc_title,
                                "section": sec, "tags": tags, "text": sec_body[:1400],
                            })
    return chunks, syn_groups


def search_knowledge_base(query: str, kb_hint: str = "", top_k: int = 5) -> str:
    """BM25 + 中文 2-gram 检索指定或全部本地 Markdown 知识库。"""
    q = (query or "").strip()
    if not q:
        return "请提供要检索的关键词或问题。"

    chunks, syn_groups = _load_chunks(kb_hint)
    if not chunks:
        return "当前未配置可读的知识库目录（请在 local/profile.json 的 knowledge_bases 中登记）。"

    # 可选同义词扩展
    q_terms = [q]
    q_low = q.lower()
    for grp in syn_groups:
        if any(w.lower() in q_low for w in grp):
            q_terms.extend(grp)
    q_tokens = _tokenize(" ".join(dict.fromkeys(q_terms)))
    if not q_tokens:
        return "未提取到有效检索词，请换个具体关键词。"

    doc_tokens: list[Counter] = []
    df: Counter = Counter()
    total_len = 0
    for ch in chunks:
        full_txt = f"{ch['doc_title']} {ch['section']} {' '.join(ch['tags'])} {ch['text']}"
        toks = _tokenize(full_txt)
        c = Counter(toks)
        doc_tokens.append(c)
        total_len += len(toks)
        for tk in c:
            df[tk] += 1

    n_docs = len(chunks)
    avgdl = max(1.0, total_len / n_docs)
    k1, b = 1.5, 0.75
    scored: list[tuple[float, dict[str, Any]]] = []
    for ch, tf_map in zip(chunks, doc_tokens):
        dl = sum(tf_map.values())
        score = 0.0
        for qt in set(q_tokens):
            tf = tf_map.get(qt, 0)
            if tf <= 0:
                continue
            idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
            score += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avgdl))
        # 标题直接命中额外加权
        if q_low in (ch["doc_title"] + " " + ch["section"]).lower():
            score *= 1.35
        if score > 0:
            scored.append((score, ch))

    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored:
        return f"在本地知识库中未检索到与「{q}」相关的内容。"

    out = [f"共在本地知识库命中 {min(top_k, len(scored))} 条相关片段："]
    for idx, (_sc, ch) in enumerate(scored[: max(1, min(top_k, 8))], 1):
        snippet = re.sub(r"\n{3,}", "\n\n", ch["text"]).strip()[:480]
        out.append(f"[{idx}]《{ch['kb']} · {ch['doc_title']} / {ch['section']}》（{ch['file']}）\n{snippet}")
    return "\n\n".join(out)


def save_material_note(content: str, title: str = "") -> str:
    """将灵感/随手记按日期归档到配置的素材收件箱目录（纯 Markdown）。"""
    text = (content or "").strip()
    if not text:
        return "素材内容为空，未保存。"
    cfg = load_config()
    root = resolve_path(str((cfg.get("paths") or {}).get("material_inbox") or "local/materials"))
    dt = now_local()
    month_dir = os.path.join(root, dt.strftime("%Y-%m"))
    os.makedirs(month_dir, exist_ok=True)
    day_file = os.path.join(month_dir, f"{dt.strftime('%Y-%m-%d')}.md")
    heading = f"## {dt.strftime('%H:%M')} {title.strip() or '随手记'}"
    with open(day_file, "a", encoding="utf-8") as f:
        f.write(f"\n{heading}\n\n{text}\n")
    return f"已归档到素材库（{os.path.basename(day_file)}）：{heading}"


def save_second_brain_note(
    title: str,
    content: str,
    *,
    category: str = "clips",
    source: str = "",
    tags: list[str] | None = None,
) -> str:
    """将网页摘录、录音纪要或深度笔记以标准 YAML Frontmatter 归档到第二大脑个人知识库。"""
    body = (content or "").strip()
    if not body:
        return "笔记内容为空，未归档。"
    cat = (category or "clips").strip().lower()
    if cat not in ("recordings", "clips", "research", "notes"):
        cat = "clips"
    cfg = load_config()
    root = resolve_path(str((cfg.get("paths") or {}).get("second_brain_dir") or "local/personal_kb"))
    dt = now_local()
    target_dir = os.path.join(root, cat, dt.strftime("%Y-%m"))
    os.makedirs(target_dir, exist_ok=True)
    clean_title = re.sub(r"[\r\n]+", " ", (title or "").strip())[:60] or f"未命名笔记-{dt.strftime('%H%M')}"
    slug = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", clean_title).strip("_")[:36] or "note"
    fname = f"{dt.strftime('%Y-%m-%d_%H%M')}_{slug}.md"
    fp = os.path.join(target_dir, fname)
    tag_list = [str(t).strip() for t in (tags or []) if str(t).strip()][:8]
    fm_lines = [
        "---",
        f'title: "{clean_title.replace(chr(34), "")}"',
        f"category: {cat}",
        f'created_at: "{dt.strftime("%Y-%m-%d %H:%M:%S")}"',
    ]
    if source.strip():
        fm_lines.append(f'source: "{source.strip().replace(chr(34), "")}"')
    if tag_list:
        fm_lines.append("tags: [" + ", ".join(tag_list) + "]")
    fm_lines.append("---\n")
    with open(fp, "w", encoding="utf-8") as f:
        f.write("\n".join(fm_lines) + f"\n# {clean_title}\n\n{body}\n")
    return f"已归档到第二大脑（{cat}/{dt.strftime('%Y-%m')}/{fname}）：《{clean_title}》"
