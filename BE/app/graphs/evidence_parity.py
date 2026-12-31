"""Shadow EvidenceSet consumers with parity checks (Round 3 PR-R3-05).

Gated by ``RAG_EVIDENCE_PARITY=1`` on top of ``RAG_EVIDENCE_SET=1`` (both default off) and
by a route-built ``authorized_scope``. Each consumer derives the stage's evidence from the
PREVIOUS ``EvidenceSet`` (not from the legacy lists) and compares the result with what
the legacy node produced. The legacy lists, context, payload and cache stay the source of
truth: nothing here is fed back into retrieval, rerank, NLI, grading or generation.

What is recorded:

* ``evidence_set``: the derived set (``None`` after a violation; it is never rebuilt from
  legacy lists later in the same pass, so a violation cannot be laundered);
* ``evidence_parity``: ``{stage: "ok" | code}`` with codes from ``CODES`` only, never text,
  question or document content. A violation is sticky: a later "ok" (CRAG second pass)
  never overwrites it;
* ``context_evidence_ids``: the chunk ids of the items the context was built from.

Log lines carry only the stage and the code.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import replace
from typing import Any, Mapping

from shared.interfaces.rag import EvidenceSet
from shared.source_id import canonical_source_stem

_log = logging.getLogger(__name__)

OK = "ok"
CODES = frozenset({
    OK,
    "projection_failed",        # construction: the legacy lists did not form a valid set
    "construction_mismatch",    # construction: to_legacy_lists(set) != legacy lists
    "no_prior_set",             # a consumer ran without a valid set from the stage before
    "added_item",               # rerank: an output item is not in the prior set
    "edited_item",              # rerank: an output item's text or stem changed
    "rerank_mismatch",          # rerank: derived set != legacy lists
    "filter_added_item",        # filter/grade: an output item is not in the prior set
    "filter_edited_item",       # filter/grade: an output item's text or stem changed
    "filter_reordered",         # filter/grade: kept items changed relative order
    "filter_mismatch",          # filter/grade: derived set != legacy lists
    "context_mismatch",         # context: rebuilt context != legacy context
    "citation_mismatch",        # citation: evidence-derived citations != payload
    "citation_outside_set",     # citation: a cited source/chunk is not in the set
    "roundtrip_loss",           # serialization: from_dict(to_dict) is not equal
    "roundtrip_invalid",        # serialization: the stored dict no longer validates
    "payload_source_outside_set",  # serialization: a payload source not in the set
    "stale_index_version",      # index version at Finalize differs from construction
    "index_version_unknown",    # no index version recorded or readable
    "parity_error",             # the shadow consumer itself raised (bug in this module)
})

# Same shape as main.py `_CITE_PREFIX_RE`, written independently on purpose: the citation
# parity check is only worth something if a drift in either copy shows up as a mismatch.
# The whitespace runs next to the stem and the stem itself are bounded: the unbounded
# "\s*(.+?)\s*," form was cubic on a failing match ("[Nguồn: " + 5000 spaces: ~50 s).
# Differs only for a stem over 256 characters (no file name is that long) or a
# whitespace run of more than 8 characters that includes a line break next to it.
_CITE_PREFIX_RE = re.compile(
    r"^\s*\[\s*Nguồn\s*:\s{0,8}([^\n]{1,256}?)\s{0,8},\s*đoạn\s*(\d+)\s*\]\s*", re.IGNORECASE)
CITATION_MAX_CHUNKS = 12  # main.py `_attach_evidence(max_chunks=12)`


def enabled() -> bool:
    return (os.getenv("RAG_EVIDENCE_SET", "0") == "1"
            and os.getenv("RAG_EVIDENCE_PARITY", "0") == "1")


def live_index_version() -> str | None:
    """The data version the answer cache keys on (`llm_cache.index_version`, a stat of
    index.json and the Memory Tree files). Cheap, no Redis. None when unreadable."""
    try:
        from app.domains.cache import llm_cache
        value = llm_cache.index_version()
    except Exception:
        return None
    return value if isinstance(value, str) and value.strip() else None


def _record(parity: Any, stage: str, code: str) -> dict:
    if code not in CODES:  # never let free text into state
        raise ValueError("unknown evidence parity code")
    out = dict(parity) if isinstance(parity, Mapping) else {}
    if out.get(stage, OK) == OK:
        out[stage] = code
    if code != OK:
        _log.warning("evidence_parity_violation stage=%s code=%s", stage, code)
    return out


def _load(value: Any) -> EvidenceSet | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return EvidenceSet.from_dict(value)
    except (ValueError, TypeError):
        return None


def _key(identifier: Any) -> str | None:
    if type(identifier) is int:
        return f"legacy:{identifier}"
    if isinstance(identifier, str) and identifier.strip():
        return identifier
    return None


def _canon_list(values: Any) -> list:
    return [canonical_source_stem(v) if isinstance(v, str) else v for v in values] \
        if isinstance(values, list) else []


def _legacy_view(state: Mapping[str, Any], *, with_scores: bool) -> dict:
    view = {
        "retrieved_chunks": list(state.get("retrieved_chunks") or []),
        "retrieved_chunk_ids": list(state.get("retrieved_chunk_ids") or []),
        "retrieved_stems": _canon_list(list(state.get("retrieved_stems") or [])),
        "retrieved_sources": list(dict.fromkeys(_canon_list(list(state.get("retrieved_sources") or [])))),
    }
    if with_scores:
        view["rerank_scores"] = list(state.get("rerank_scores") or [])
    return view


def _evidence_view(evidence: EvidenceSet, *, with_scores: bool) -> dict:
    legacy = evidence.to_legacy_lists()
    view = {key: legacy[key] for key in ("retrieved_chunks", "retrieved_chunk_ids",
                                         "retrieved_stems", "retrieved_sources")}
    if with_scores:
        view["rerank_scores"] = legacy["rerank_scores"]
    return view


def _with_index_version(evidence: EvidenceSet, version: str | None) -> EvidenceSet:
    if version is None:
        return evidence
    items = tuple(replace(item, index_version=version) if item.legacy_embedding_id is not None
                  else item for item in evidence.items)
    return EvidenceSet(evidence.scope, items, evidence.stage, evidence.rerank_status, version)


# --- 1. construction -----------------------------------------------------------

def construction(merged: Mapping[str, Any]) -> dict:
    """After RetrieveFAISS / a Memory Tree hit. `merged` is the node output with the PR-3
    projection patch applied. Rerank scores are not compared: a retrieval-stage set has
    none by definition, and the PR-3 projection already rejects legacy scores there."""
    parity = merged.get("evidence_parity")
    evidence = _load(merged.get("evidence_set"))
    if evidence is None:
        return {"evidence_set": None,
                "evidence_parity": _record(parity, "construction", "projection_failed")}
    evidence = _with_index_version(evidence, live_index_version())
    code = OK if _evidence_view(evidence, with_scores=False) == _legacy_view(merged, with_scores=False) \
        else "construction_mismatch"
    return {"evidence_set": evidence.to_dict() if code == OK else None,
            "evidence_parity": _record(parity, "construction", code)}


# --- 2./3. rerank and filtering --------------------------------------------------

def _match(prior: EvidenceSet, merged: Mapping[str, Any], codes: tuple[str, str, str]
           ) -> tuple[list[int] | None, str]:
    """Map each legacy output item back to its index in the prior set.
    `codes` = (added, edited, mismatch) for the calling stage."""
    added, edited, mismatch = codes
    by_id = {item.chunk_id: i for i, item in enumerate(prior.items)}
    chunks = list(merged.get("retrieved_chunks") or [])
    ids = list(merged.get("retrieved_chunk_ids") or [])
    stems = _canon_list(list(merged.get("retrieved_stems") or []))
    if len(ids) != len(chunks) or len(stems) != len(chunks):
        return None, mismatch
    idxs: list[int] = []
    for text, identifier, stem in zip(chunks, ids, stems):
        index = by_id.get(_key(identifier))
        if index is None or index in idxs:
            return None, added
        item = prior.items[index]
        if item.text != text or item.source_stem != stem:
            return None, edited
        idxs.append(index)
    return idxs, OK


_RERANK_CODES = ("added_item", "edited_item", "rerank_mismatch")
_FILTER_CODES = ("filter_added_item", "filter_edited_item", "filter_mismatch")


def rerank(prior_state: Mapping[str, Any], merged: Mapping[str, Any]) -> dict:
    """After RerankDocuments: the reranker may only reorder, cut or score."""
    parity = merged.get("evidence_parity")
    prior = _load(prior_state.get("evidence_set"))
    if prior is None:
        return {"evidence_set": None, "evidence_parity": _record(parity, "rerank", "no_prior_set")}
    idxs, code = _match(prior, merged, _RERANK_CODES)
    if idxs is None:
        return {"evidence_set": None, "evidence_parity": _record(parity, "rerank", code)}
    status = merged.get("rerank_status")
    scores = list(merged.get("rerank_scores") or [])
    try:
        if status is None:
            derived = replace(prior.reorder_by(idxs), stage="rerank", rerank_status=None)
        else:
            derived = prior.then_rerank(idxs, scores or None, status)
    except (ValueError, TypeError):
        return {"evidence_set": None,
                "evidence_parity": _record(parity, "rerank", "rerank_mismatch")}
    code = OK if _evidence_view(derived, with_scores=True) == _legacy_view(merged, with_scores=True) \
        else "rerank_mismatch"
    return {"evidence_set": derived.to_dict() if code == OK else None,
            "evidence_parity": _record(parity, "rerank", code)}


def filtering(prior_state: Mapping[str, Any], merged: Mapping[str, Any], stage: str) -> dict:
    """After VerifyContext (stage "filter") or GradeDocuments (stage "grade"): a filter
    may only drop items; the kept ones keep their order, text, stem and scores."""
    parity = merged.get("evidence_parity")
    prior = _load(prior_state.get("evidence_set"))
    if prior is None:
        return {"evidence_set": None, "evidence_parity": _record(parity, stage, "no_prior_set")}
    idxs, code = _match(prior, merged, _FILTER_CODES)
    if idxs is None:
        return {"evidence_set": None, "evidence_parity": _record(parity, stage, code)}
    if idxs != sorted(idxs):
        return {"evidence_set": None, "evidence_parity": _record(parity, stage, "filter_reordered")}
    derived = replace(prior.reorder_by(idxs), stage="filter")
    code = OK if _evidence_view(derived, with_scores=True) == _legacy_view(merged, with_scores=True) \
        else "filter_mismatch"
    return {"evidence_set": derived.to_dict() if code == OK else None,
            "evidence_parity": _record(parity, stage, code)}


# --- 4. context ------------------------------------------------------------------

def build_context(evidence: EvidenceSet) -> tuple[str, list[str]]:
    """Rebuild ContextBuilder's string from evidence items with its exact truncation."""
    max_chunks = int(os.getenv("CTX_MAX_CHUNKS", "18"))
    max_chars = int(os.getenv("MAX_CONTEXT_CHARS", os.getenv("CTX_MAX_CHARS", "5000")))
    parts: list[str] = []
    used: list[str] = []
    total = 0
    for item in evidence.items[:max_chunks]:
        text = (item.text or "").strip()
        if not text:
            continue
        if total + len(text) > max_chars:
            break
        parts.append(text)
        used.append(item.chunk_id)
        total += len(text)
    return "\n\n---\n\n".join(parts), used


def context(merged: Mapping[str, Any]) -> dict:
    parity = merged.get("evidence_parity")
    evidence = _load(merged.get("evidence_set"))
    if evidence is None:
        return {"context_evidence_ids": None,
                "evidence_parity": _record(parity, "context", "no_prior_set")}
    rebuilt, used = build_context(evidence)
    code = OK if rebuilt == (merged.get("context") or "") else "context_mismatch"
    return {"context_evidence_ids": used if code == OK else None,
            "evidence_parity": _record(parity, "context", code)}


# --- 5. citation (called from main.py after `_attach_evidence`) --------------------

def citations_from_evidence(evidence: EvidenceSet, max_chunks: int = CITATION_MAX_CHUNKS) -> dict:
    """What `_attach_evidence` would attach, computed from evidence items only."""
    sources = list(dict.fromkeys(item.source_stem for item in evidence.items))
    chunks: list[dict] = []
    for item in evidence.items[:max_chunks]:
        text = item.text
        chunk_id = (str(item.legacy_embedding_id) if item.legacy_embedding_id is not None
                    else item.chunk_id).strip()
        stem = item.source_stem
        m = _CITE_PREFIX_RE.match(text)
        if m:
            stem = canonical_source_stem(m.group(1).strip())
            text = text[m.end():]
        snippet = text.strip().replace("\x00", "")
        if len(snippet) > 600:
            snippet = snippet[:600].rstrip() + "…"
        chunks.append({"stem": stem, "chunk_id": chunk_id, "snippet": snippet})
    return {"sources": sources, "chunks": chunks}


def _canon_chunks(chunks: Any) -> list:
    if not isinstance(chunks, list):
        return []
    return [{"stem": canonical_source_stem(c.get("stem") or "") if isinstance(c.get("stem"), str) else c.get("stem"),
             "chunk_id": c.get("chunk_id"), "snippet": c.get("snippet")}
            if isinstance(c, dict) else c for c in chunks]


def citation(payload: Mapping[str, Any], out: Mapping[str, Any], *,
             had_sources: bool, had_chunks: bool) -> dict | None:
    """Compare the final /query payload with citations derived from the evidence set.
    None when parity is off or the graph produced no evidence_set key."""
    if not enabled() or "evidence_set" not in out:
        return None
    parity = out.get("evidence_parity")
    evidence = _load(out.get("evidence_set"))
    if evidence is None:
        return _record(parity, "citation", "no_prior_set")
    stems = {item.source_stem for item in evidence.items}
    ids = {(str(item.legacy_embedding_id) if item.legacy_embedding_id is not None
            else item.chunk_id).strip() for item in evidence.items}
    sources = payload.get("sources") or []
    chunks = payload.get("chunks") or []
    if any(not isinstance(s, str) or canonical_source_stem(s) not in stems for s in sources):
        return _record(parity, "citation", "citation_outside_set")
    if any(not isinstance(c, dict) or str(c.get("chunk_id") or "") not in ids
           or (isinstance(c.get("stem"), str) and c.get("stem")
               and canonical_source_stem(c["stem"]) not in stems) for c in chunks):
        return _record(parity, "citation", "citation_outside_set")
    expected = citations_from_evidence(evidence)
    code = OK
    if not had_sources and list(dict.fromkeys(_canon_list(list(sources)))) != expected["sources"]:
        code = "citation_mismatch"
    if not had_chunks and _canon_chunks(list(chunks)) != expected["chunks"]:
        code = "citation_mismatch"
    return _record(parity, "citation", code)


# --- 6. serialization and index version (Finalize) ---------------------------------

def finalize(merged: Mapping[str, Any]) -> dict:
    parity = merged.get("evidence_parity")
    raw = merged.get("evidence_set")
    evidence = _load(raw)
    if evidence is None:
        code = "no_prior_set" if raw is None else "roundtrip_invalid"
        return {"evidence_parity": _record(parity, "serialization", code)}
    try:
        reloaded = EvidenceSet.from_dict(json.loads(json.dumps(raw, ensure_ascii=False)))
        code = OK if reloaded.to_dict() == raw and reloaded == evidence else "roundtrip_loss"
    except (ValueError, TypeError):
        code = "roundtrip_invalid"
    payload = merged.get("payload")
    sources = payload.get("sources") if isinstance(payload, Mapping) else None
    stems = {item.source_stem for item in evidence.items}
    if code == OK and isinstance(sources, list) and any(
            not isinstance(s, str) or canonical_source_stem(s) not in stems for s in sources):
        code = "payload_source_outside_set"
    parity = _record(parity, "serialization", code)
    live = live_index_version()
    if evidence.index_version is None or live is None:
        version_code = "index_version_unknown"
    else:
        version_code = OK if evidence.index_version == live else "stale_index_version"
    return {"evidence_parity": _record(parity, "index_version", version_code)}


# --- graph entry point -------------------------------------------------------------

_SET_STAGES = frozenset({"construction", "rerank", "filter", "grade"})


def run_stage(stage: str, prior: Mapping[str, Any], merged: Mapping[str, Any]) -> dict:
    """Graph hook for one stage: the patch of shadow keys to merge into the node output.

    `prior` is the state the node received (it holds the previous stage's set), `merged`
    the node output on top of it. A shadow consumer must never fail the answer: any
    exception is recorded as ``parity_error`` (type name logged, never the message)."""
    try:
        if stage == "construction":
            return construction(merged)
        if stage == "rerank":
            return rerank(prior, merged)
        if stage in ("filter", "grade"):
            return filtering(prior, merged, stage)
        if stage == "context":
            return context(merged)
        if stage == "serialization":
            return finalize(merged)
        raise ValueError("unknown parity stage")
    except Exception as exc:
        _log.warning("evidence_parity_failed stage=%s exception=%s", stage, type(exc).__name__)
        patch: dict = {"evidence_parity": _record(merged.get("evidence_parity"), stage, "parity_error")}
        if stage in _SET_STAGES:
            patch["evidence_set"] = None
        elif stage == "context":
            patch["context_evidence_ids"] = None
        return patch
