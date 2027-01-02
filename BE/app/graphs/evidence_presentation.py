"""Canonical display evidence (`sources` + `chunks`) for a query payload.

S6B-PD-003: the answer cache stored the graph's raw payload and the route added the
display evidence afterwards, so a cache hit came back without `sources`/`chunks`. The
presentation is now built here, once, from the graph's aligned structured arrays, and
the same dict is cached and published. Additive only: answer/error never change.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Mapping

_log = logging.getLogger(__name__)

CITE_PREFIX_RE = re.compile(r"^\s*\[\s*Nguồn\s*:\s*(.+?)\s*,\s*đoạn\s*(\d+)\s*\]\s*", re.IGNORECASE)
MAX_CHUNKS = 12


def with_display_evidence(payload: Mapping[str, Any], state: Mapping[str, Any],
                          max_chunks: int = MAX_CHUNKS) -> dict:
    """Return a copy of ``payload`` with ``sources`` and ``chunks`` filled from ``state``.

    Existing ``sources``/``chunks`` (for example a cached entry) are kept as they are.
    Structured ``retrieved_chunk_ids``/``retrieved_stems`` decide when they are aligned
    with ``retrieved_chunks``; a text tag that disagrees publishes no chunk ID, and the tag
    decides only when structured IDs are missing or not aligned (S6B-PD-002).
    """
    out = dict(payload) if isinstance(payload, Mapping) else {}
    if not isinstance(state, Mapping):
        return out
    srcs = state.get("retrieved_sources")
    if isinstance(srcs, list) and srcs and not out.get("sources"):
        seen: list[str] = []
        for s in srcs:
            s = str(s).strip()
            if s and s not in seen:
                seen.append(s)
        if seen:
            out["sources"] = seen
    chunks = state.get("retrieved_chunks")
    stems = state.get("retrieved_stems")
    ids = state.get("retrieved_chunk_ids")
    aligned = (isinstance(chunks, list) and isinstance(ids, list) and isinstance(stems, list)
               and len(ids) == len(chunks) and len(stems) == len(chunks))
    if isinstance(chunks, list) and chunks and not out.get("chunks"):
        ev: list[dict] = []
        for i, c in enumerate(chunks[:max_chunks]):
            text = str(c) if c is not None else ""
            stem, chunk_id = "", ""
            m = CITE_PREFIX_RE.match(text)
            if m:
                text = text[m.end():]
            if aligned:
                stem = str(stems[i] or "").strip()
                chunk_id = str(ids[i]).strip() if ids[i] is not None else ""
                if m and (m.group(1).strip() != stem or m.group(2) != chunk_id):
                    _log.warning("evidence_id_mismatch index=%d", i)
                    chunk_id = ""
            elif m:
                stem, chunk_id = m.group(1).strip(), m.group(2)
            elif isinstance(stems, list) and i < len(stems) and stems[i]:
                stem = str(stems[i]).strip()
            snippet = text.strip().replace("\x00", "")
            if len(snippet) > 600:
                snippet = snippet[:600].rstrip() + "…"
            ev.append({"stem": stem, "chunk_id": chunk_id, "snippet": snippet})
        if ev:
            out["chunks"] = ev
    return out


def presentation_complete(payload: Any) -> bool:
    """True when every displayed chunk carries its source stem and chunk ID and the
    payload lists its sources: only such a payload may be cached or served from cache."""
    if not isinstance(payload, Mapping):
        return False
    chunks, sources = payload.get("chunks"), payload.get("sources")
    if not isinstance(chunks, list) or not chunks or not isinstance(sources, list) or not sources:
        return False
    for c in chunks:
        if not (isinstance(c, Mapping) and str(c.get("stem") or "").strip()
                and str(c.get("chunk_id") or "").strip()
                and str(c.get("stem")).strip() in sources):
            return False
    return True
