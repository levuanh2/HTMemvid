"""Flagged, read-only projections of legacy query evidence into PR-2 contracts."""
from __future__ import annotations

import logging
import os
from dataclasses import replace
from typing import Any, Mapping

from shared.interfaces.rag import AuthorizedScope, EvidenceSet
from shared.source_id import canonical_source_stem

_log = logging.getLogger(__name__)
_LIST_KEYS = ("retrieved_chunks", "retrieved_chunk_ids", "retrieved_stems",
              "rerank_scores", "retrieved_sources")


def _scope_violation_count(scope: AuthorizedScope, state: Mapping[str, Any]) -> int:
    stems = state.get("retrieved_stems")
    return sum(not isinstance(stem, str) or not scope.allows(stem)
               for stem in stems) if isinstance(stems, list) else 0


def project_evidence(state_after_update: Mapping[str, Any], stage: str) -> dict | None:
    """Return a graph-state patch; None means projection is disabled or lacks route scope."""
    if os.getenv("RAG_EVIDENCE_SET", "0") != "1" or state_after_update.get("authorized_scope") is None:
        return None
    try:
        scope = AuthorizedScope.from_json(state_after_update["authorized_scope"])
        count = _scope_violation_count(scope, state_after_update)
        if count:
            _log.warning("evidence_scope_violation stage=%s count=%d", stage, count)
            return {"evidence_set": None}
        legacy = {key: state_after_update.get(key, []) for key in _LIST_KEYS}
        # Graph nodes store raw stems ("Doc Alpha.pdf"); the contract canonicalizes stems
        # and requires sources == first appearances of the canonical stems. Compare like
        # with like, or every non-canonical stem fails projection (review agy P2-1).
        if isinstance(legacy["retrieved_sources"], list):
            legacy["retrieved_sources"] = list(dict.fromkeys(
                canonical_source_stem(s) if isinstance(s, str) else s
                for s in legacy["retrieved_sources"]))
        legacy["rerank_status"] = state_after_update.get("rerank_status") if stage == "rerank" else None
        evidence = EvidenceSet.from_legacy_lists(scope, legacy)
        evidence = replace(evidence, stage=stage)
        return {"evidence_set": evidence.to_dict()}
    except (ValueError, TypeError) as exc:
        _log.warning("evidence_projection_failed stage=%s exception=%s", stage, type(exc).__name__)
        return {"evidence_set": None}


class HybridRetrieverAdapter:
    @staticmethod
    def project(state_after_update: Mapping[str, Any]) -> dict | None:
        return project_evidence(state_after_update, "retrieval")


class LegacyRerankerAdapter:
    @staticmethod
    def project(state_after_update: Mapping[str, Any]) -> dict | None:
        return project_evidence(state_after_update, "rerank")


class LegacyMemoryAnswer:
    @staticmethod
    def project(state_after_update: Mapping[str, Any]) -> dict | None:
        if state_after_update.get("runtime_path") != "memory_tree" or not state_after_update.get("done"):
            return None
        return project_evidence(state_after_update, "memory")
