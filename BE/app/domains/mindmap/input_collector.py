"""Gom input mindmap TẠI MONOLITH — worker/service không tự đọc đĩa (spec §4.1)."""
from __future__ import annotations

import json
from pathlib import Path

from shared.source_id import canonical_source_stem


def _load_tree_sections(stems: set[str]) -> list[dict]:
    """Section node từ memory tree của các source (fallback skeleton)."""
    try:
        from app.domains.memory.tree import _load_memory_trees
        out: list[dict] = []
        for tree in _load_memory_trees() or []:
            if canonical_source_stem(tree.get("source_stem") or "") not in stems:
                continue
            for n in tree.get("nodes") or []:
                if n.get("type") == "section" and (n.get("title") or "").strip():
                    out.append({"title": n["title"].strip(),
                                "chunk_refs": [str(r) for r in (n.get("chunk_refs") or [])]})
        return out
    except Exception:
        return []


def _title_for(source_names: list[str]) -> str:
    stems = [Path(s).stem for s in source_names if Path(s).stem]
    if not stems:
        return "Mind Map tổng hợp"
    if len(source_names) == 1:
        return stems[0]
    preview = ", ".join(stems[:3])
    if len(stems) > 3:
        preview += f" + {len(stems) - 3} nguồn"
    return f"Tổng hợp: {preview}"


def _sub_order(v) -> tuple:
    """"2" → (2, 0); "2.3" (định dạng cũ) → (2, 3); thiếu → cuối."""
    try:
        a, _, b = str(v).partition(".")
        return (int(a), int(b) if b else 0)
    except (TypeError, ValueError):
        return (10 ** 9, 0)


def _join_parts(texts: list[str]) -> str:
    """Ghép các phần của một chunk. Bản fmt=2 cắt không mất dữ liệu (khoảng trắng nằm trong
    phần) nên ghép thẳng; bản cũ đã strip từng câu nên cần một dấu cách giữa hai câu."""
    out = ""
    for t in texts:
        if out and not out[-1].isspace() and not t[:1].isspace() and out[-1] in ".!?…":
            out += " "
        out += t
    return out.strip()


def _chunk_entry(key: str, m: dict, stem: str, text: str) -> dict:
    c = {"key": str(key), "text": text,
         "heading_path": (m.get("heading_path") or "").strip(),
         "chunk_keys": [str(key)]}
    # Pointer metadata (Summary v3 Phase 2): ADDITIVE — chỉ gắn khi có, mindmap
    # bỏ qua field lạ (skeleton chỉ đọc heading_path/chunk_keys/text). Không đổi
    # key cũ, không bắt buộc page/source. `stem` đã canonical hoá.
    if stem:
        c["source_stem"] = stem
    if m.get("source_id"):
        c["source_id"] = str(m["source_id"])
    if m.get("page") is not None:
        c["page"] = m.get("page")
    if m.get("chunk_index") is not None:
        c["chunk_index"] = m.get("chunk_index")
    return c


def collect_mindmap_input(index_meta_path: Path, source_names: list[str]) -> dict:
    from app.domains.vectorstore import chunk_text_store

    wanted = {canonical_source_stem(s) for s in (source_names or []) if (s or "").strip()}
    wanted.discard("")
    with open(index_meta_path, encoding="utf-8") as f:
        meta = json.load(f)

    def _text(key: str, m: dict) -> str:
        try:
            t = (chunk_text_store.get_text(int(key)) or "").strip()
        except Exception:
            t = ""
        return t or (m.get("text") or "").strip()

    def _raw(key: str, m: dict) -> str:
        # Phần của chunk: KHÔNG strip — bản fmt=2 giữ khoảng trắng ở ranh giới phần.
        try:
            t = chunk_text_store.get_text(int(key))
        except Exception:
            t = None
        return t if (t or "").strip() else (m.get("text") or "")

    # Mỗi entry là MỘT chunk logic, giữ đúng thứ tự tài liệu. Các phần của một chunk bị
    # chunk_processor tách ra để vừa QR đều mang is_subchunk=True và CÙNG parent_id. parent_id
    # là SỐ THỨ TỰ QR (không phải khoá chunk trong index), nên phải gom theo (nguồn, parent_id),
    # đặt ở vị trí phần đầu tiên và lấy heading của phần đó. Tra parent_id như một khoá chunk
    # từng làm mất hẳn một mục: parent_id "5" trùng khoá của một chunk khác → nội dung bị gộp
    # nhầm sang mục đó (xem .playbook/known-issues.md).
    entries: list[dict] = []
    groups: dict[tuple[str, str], dict] = {}

    def _key_int(k: str) -> int:
        try:
            return int(k)
        except (TypeError, ValueError):
            return 10 ** 18

    for key, m in sorted((meta or {}).items(), key=lambda kv: _key_int(kv[0])):
        if not isinstance(m, dict):
            continue
        stem = canonical_source_stem(m.get("source_stem") or m.get("video") or "")
        if not stem or stem not in wanted:
            continue
        if m.get("is_subchunk") and m.get("parent_id") not in (None, ""):
            gk = (stem, str(m["parent_id"]).strip())
            g = groups.get(gk)
            if g is None:
                g = {"entry": _chunk_entry(key, m, stem, ""), "parts": []}
                groups[gk] = g
                entries.append(g["entry"])
            g["parts"].append((_sub_order(m.get("sub_order")), _key_int(key), str(key), _raw(key, m), m))
        else:
            entries.append(_chunk_entry(key, m, stem, _text(key, m)))

    for g in groups.values():
        parts = sorted(g["parts"], key=lambda p: (p[0], p[1]))
        c = g["entry"]
        first = next((p for p in parts if (p[3] or "").strip()), parts[0])
        c.update(_chunk_entry(first[2], first[4], c.get("source_stem") or "", ""))
        texts = [p[3] for p in parts if (p[3] or "").strip()]
        c["text"] = _join_parts(texts)
        c["chunk_keys"] = [p[2] for p in parts if (p[3] or "").strip()]

    chunks = [c for c in entries if (c.get("text") or "").strip()]
    return {"title": _title_for(source_names), "sources": sorted(wanted),
            "chunks": chunks, "tree_sections": _load_tree_sections(wanted)}
