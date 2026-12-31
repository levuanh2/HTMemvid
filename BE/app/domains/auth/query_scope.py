"""Owner-only port of the StudyMap query-scope contract (HTMemvid D3).

Route integration is a later slice. Use authorize_sources() with the authenticated
caller, not request-body ownership. No anonymous/public corpus is represented here.
"""
from __future__ import annotations

import os

from typing import Any, Iterable, Mapping, Optional, Sequence
from pathlib import Path

from app.domains.vectorstore.allowlist import owner_grant
from shared.interfaces.rag import AuthorizedScope
from shared.source_id import canonical_source_stem

NO_OWNED_SOURCES_SENTINEL = "\x00__no_owned_sources__"
SCOPE_MISSING = "scope_missing"
SCOPE_INVALID = "scope_invalid"
SCOPE_NOT_PROTECTED = "scope_not_protected"
SCOPE_SOURCE_OUTSIDE = "scope_source_outside"
SCOPE_EXPANDED_TO_CORPUS = "scope_expanded_to_corpus"
SCOPE_USER_MISMATCH = "scope_user_mismatch"
SCOPE_REVOKED = "scope_revoked"
SCOPE_EVIDENCE_OUTSIDE = "scope_evidence_outside"


def authorize_sources(registry_path: Path, *, user_id: str, raw_sources=None):
    """One fresh owner check; returns typed scope plus an exact ID-bound grant."""
    grant = owner_grant(registry_path, user_id, raw_sources)
    return (AuthorizedScope.from_authorized(user_id, list(grant.stems),
            all_sources=grant.all_sources, auth_protected=True), grant)


def build_query_scope(*, user_id: Optional[str], raw_sources: Sequence[Any] | None,
                      resolved_sources: Sequence[str], auth_protected: bool,
                      public_snapshot=None, public_selection=None):
    """Compatibility factory for already-verified route stems; prefer authorize_sources."""
    if auth_protected is not True or not user_id or public_snapshot is not None or public_selection is not None:
        raise ValueError("HTMemvid requires authenticated owner scope")
    if not isinstance(resolved_sources, (tuple, list)):
        raise ValueError("invalid resolved scope")
    if list(resolved_sources) == [NO_OWNED_SOURCES_SENTINEL]:
        return AuthorizedScope.from_authorized(user_id, [], all_sources=False, auth_protected=True)
    if not resolved_sources or NO_OWNED_SOURCES_SENTINEL in resolved_sources:
        raise ValueError("invalid resolved scope")
    return AuthorizedScope.from_authorized(user_id, resolved_sources,
                        all_sources=not raw_sources, auth_protected=True)


def scope_is_empty(scope):
    return not scope.source_stems


def scope_is_corpus(scope):
    return False


def _parse(raw):
    scope = AuthorizedScope.from_json(raw.to_dict() if isinstance(raw, AuthorizedScope) else raw)
    if not scope.auth_protected or scope.public_registry is not None or not scope.user_id:
        raise ValueError("not an owner scope")
    return scope


def legacy_whole_corpus_enabled() -> bool:
    """Benchmark-only switch for the baseline whole-corpus query path. Off by default."""
    return (os.getenv("QUERY_LEGACY_WHOLE_CORPUS", "0") or "").strip().lower() in ("1", "true", "yes", "on")


def check_state_scope(state: Mapping[str, Any], *, auth_required: bool,
                      public_scope_required: bool = False):
    if public_scope_required:
        return None, SCOPE_NOT_PROTECTED
    raw = state.get("authorized_scope")
    must = bool(auth_required) or (state.get("cache_scope") or "public") != "public"
    if raw is None:
        # D3 (Anh): with auth off, fail closed. The whole-corpus path of baseline
        # 9c157f68 exists only as an explicit, non-serving benchmark mode
        # (QUERY_LEGACY_WHOLE_CORPUS=1), for the paired legacy/modular comparison.
        # Anything keyed to a user, or any deployment that enforces auth, fails closed
        # whatever the flag says.
        if must or not legacy_whole_corpus_enabled():
            return None, SCOPE_MISSING
        return None, None
    try:
        scope = _parse(raw)
    except (ValueError, TypeError):
        return None, SCOPE_INVALID
    if state.get("cache_scope") != scope.user_id:
        return None, SCOPE_USER_MISMATCH
    picked = state.get("selected_sources")
    if not isinstance(picked, (list, tuple)):
        return None, SCOPE_INVALID
    if list(picked) == [NO_OWNED_SOURCES_SENTINEL]:
        return (scope, None) if scope_is_empty(scope) else (None, SCOPE_INVALID)
    if not picked:
        return (scope, None) if scope_is_empty(scope) else (None, SCOPE_EXPANDED_TO_CORPUS)
    if any(not isinstance(s, str) or not scope.allows(s) for s in picked):
        return None, SCOPE_SOURCE_OUTSIDE
    return scope, None


def evidence_scope_violations(state, stems: Iterable[Any], *, auth_required: bool,
                              public_scope_required: bool = False) -> int:
    stems = list(stems or [])
    if not stems:
        return 0
    scope, reason = check_state_scope(state, auth_required=auth_required,
                                     public_scope_required=public_scope_required)
    if reason:
        return len(stems)
    if scope is None:
        # Nothing is enforced: auth off and the shared "public" cache scope (see
        # check_state_scope). Same as StudyMap; every stem is in the whole corpus.
        return 0
    return sum(not isinstance(stem, str) or not scope.allows(stem) for stem in stems)


def memory_candidate_stems(candidate):
    if not isinstance(candidate, Mapping):
        return []
    return [node.get("source_stem") for name in ("top_nodes", "evidence_chunks")
            for node in (candidate.get(name) or []) if isinstance(node, Mapping)]


def recheck_scope_for_resume(scope_raw, *, user_id: Optional[str], owned: Iterable[str],
                             evidence_stems: Iterable[Any], auth_protected: bool,
                             runtime_path=None):
    if not auth_protected or not user_id:
        return SCOPE_NOT_PROTECTED
    if scope_raw is None:
        return SCOPE_MISSING
    try:
        scope = _parse(scope_raw)
    except (ValueError, TypeError):
        return SCOPE_INVALID
    if scope.user_id != user_id:
        return SCOPE_USER_MISMATCH
    owned_set = {canonical_source_stem(s) for s in owned if isinstance(s, str)}
    if not set(scope.source_stems) <= owned_set:
        return SCOPE_REVOKED
    if any(not isinstance(s, str) or not scope.allows(s) or
           canonical_source_stem(s) not in owned_set for s in evidence_stems or []):
        return SCOPE_REVOKED
    return None


# Compatibility with the StudyMap graph imports: never admit a public capability.
def public_evidence_refs(*args, **kwargs):
    return None


def public_state_evidence_valid(*args, **kwargs):
    return False
