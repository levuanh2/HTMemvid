"""Verified Memory Tree evidence texts for the pre-generation evidence gate (6b part 3).

Phase one of the two-phase Memory Tree returns chunk IDs and stems but no text, so the
gate had nothing to verify and always fell back. This reads exactly the candidate's
evidence chunks through the request's owner-bound retriever: same grant, same index
revision as the candidate, QR text verified by the owner-index reader. Anything that
does not match returns None and the graph takes the hybrid path.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Optional

from app.domains.vectorstore.allowlist import AllowlistError


def memory_evidence_texts(cand: Dict[str, Any], retriever: Any) -> Optional[List[Dict[str, str]]]:
    from app.domains.memory.tree import _memory_snapshot
    from app.domains.vectorstore.owner_index import read_owned_texts
    if not isinstance(cand, dict):
        return None
    ids = [str(i) for i in (cand.get("evidence_chunk_ids") or [])]
    if not ids:
        return None
    try:
        snapshot = _memory_snapshot(retriever, None)
        if not snapshot or snapshot.metadata_sha256 != cand.get("index_revision"):
            return None
        rows = {str(r.chunk_id): r for r in snapshot.chunks}
        if any(i not in rows for i in ids):
            return None
        selected = tuple(rows[i] for i in ids)
        texts = read_owned_texts(replace(snapshot, chunks=selected),
                                 decode_frame=getattr(retriever, "decode_frame", None))
        snapshot.assert_current()
    except (AllowlistError, OSError, KeyError):
        return None
    out = []
    for r in selected:
        text = texts.get(r.chunk_id)
        if not isinstance(text, str) or not text.strip():
            return None
        out.append({"chunk_id": str(r.chunk_id), "source_stem": r.source_stem, "text": text})
    return out
