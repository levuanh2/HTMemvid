"""Per-request retriever composition (slice 6b part 2).

The query graph gets one retriever per request, chosen from the request's verified
state, never a process-wide corpus retriever:

- owner scope present (auth enforced): a fresh owner grant is read from the registry
  and must match the route's AuthorizedScope exactly; the result is an
  OwnerScopedRetriever bound to that grant (vector, BM25 and Memory Tree reads all go
  through it). A registry change between the route and retrieval fails closed.
- no owner scope, auth off, shared "public" cache scope and the benchmark-only
  QUERY_LEGACY_WHOLE_CORPUS=1: the legacy whole-corpus retriever (D3 benchmark mode).
- anything else: RequestScopeError, which the graph turns into an invalid-scope refusal.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from app.domains.auth import query_scope
from app.domains.retrieval.owner_retriever import OwnerScopedRetriever
from app.domains.vectorstore.allowlist import AllowlistError, owner_grant


class RequestScopeError(RuntimeError):
    """No retriever may serve this request."""


class _EmptyRetriever:
    """Owner has no ready sources: retrieval returns nothing, never the corpus."""
    owner_bound = True
    expected_grant = None

    def retrieve(self, query, **kwargs):
        return []

    retrieve_bm25_only = retrieve_faiss_only = retrieve


class RequestRetrieverFactory:
    def __init__(self, *, registry_path: Path, index_dir: Path, video_root: Path,
                 legacy_retriever: Any = None, decode_frame: Callable | None = None,
                 owner_retriever_cls=OwnerScopedRetriever):
        self.registry_path = Path(registry_path)
        self.index_dir = Path(index_dir)
        self.video_root = Path(video_root)
        self.legacy_retriever = legacy_retriever
        self.decode_frame = decode_frame
        self._owner_cls = owner_retriever_cls

    def for_state(self, state: Mapping[str, Any], *, auth_required: bool):
        raw = state.get("authorized_scope")
        if raw is None:
            scope, reason = query_scope.check_state_scope(state, auth_required=auth_required)
            if reason is None and scope is None and self.legacy_retriever is not None:
                return self.legacy_retriever
            raise RequestScopeError(reason or "no_retriever")
        scope, reason = query_scope.check_state_scope(state, auth_required=auth_required)
        if reason or scope is None:
            raise RequestScopeError(reason or "scope_invalid")
        if query_scope.scope_is_empty(scope):
            return _EmptyRetriever()
        picked = [s for s in (state.get("selected_sources") or [])
                  if s != query_scope.NO_OWNED_SOURCES_SENTINEL]
        route = state.get("authorized_grant")
        try:
            grant = owner_grant(self.registry_path, scope.user_id, picked)
        except AllowlistError as exc:
            raise RequestScopeError(str(exc)) from exc
        if set(grant.stems) != set(scope.source_stems):
            raise RequestScopeError("scope_grant_changed")
        if not isinstance(route, Mapping):
            # Personal Dot on d56c93f: no compatibility path. Only /query builds an
            # owner scope, and it always pins the grant with it.
            raise RequestScopeError("route_grant_missing")
        # Exact membership taken by the route at request start: same user and the
        # same (source_id, stem) documents. A source deleted, re-owned or replaced
        # under the same stem since then is a refusal, not a silent re-grant.
        want = tuple(tuple(d) for d in (route.get("documents") or []))
        if route.get("user_id") != scope.user_id or want != grant.documents:
            raise RequestScopeError("scope_grant_changed")
        r = self._owner_cls(registry_path=self.registry_path, index_dir=self.index_dir,
                            video_root=self.video_root, user_id=scope.user_id,
                            decode_frame=self.decode_frame, expected_grant=grant)
        r.owner_bound = True
        return r
