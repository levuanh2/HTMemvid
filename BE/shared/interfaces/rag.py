"""Small, JSON-safe RAG value contracts for the legacy graph boundary.

These types do not authorize a request by themselves. The route must verify ownership
before calling AuthorizedScope.from_authorized; from_json is for trusted traces only.
"""
from __future__ import annotations

import json
import math
from dataclasses import InitVar, dataclass, field, replace
from typing import Any, Mapping, Sequence
from uuid import UUID

from shared.source_id import canonical_source_stem


_TRUSTED = object()
_RERANK_STATUSES = frozenset({"applied", "skipped", "fallback", "failed"})
_ITEM_KEYS = frozenset({"chunk_id", "source_stem", "text", "retrieval_score", "rerank_score",
                        "legacy_embedding_id", "rank"})
_SET_KEYS = frozenset({"scope", "items", "stage", "rerank_status"})


def _check_index_version(value: Any) -> None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError("index_version must be a non-empty string or None")


@dataclass(frozen=True, slots=True)
class PublicRegistryScope:
    """SEC-04 S4: where an anonymous scope came from (the S2 public registry).

    `generation` None is the denied state (registry unreadable or inconsistent): no
    documents, nothing allowed. Otherwise the scope's documents are stable
    (document_id, visibility_revision) pairs from ONE snapshot at that generation; the
    legacy stem rides along only to address the legacy retriever. Generation 0 (no
    publication ever) has no documents. Build with `checked`; JSON via to_dict/from_dict.
    """

    generation: int | None
    documents: tuple[tuple[str, int, str], ...] = ()
    _token: InitVar[object] = field(default=None, repr=False, kw_only=True)

    def __post_init__(self, _token: object) -> None:
        if _token is not _TRUSTED:
            raise TypeError("use PublicRegistryScope.checked")

    @classmethod
    def checked(cls, generation: int | None,
                documents: Sequence[Sequence[Any]] = ()) -> PublicRegistryScope:
        if isinstance(documents, (str, bytes)) or not isinstance(documents, (tuple, list)):
            raise TypeError("documents must be a list or tuple")
        if generation is None:
            if documents:
                raise ValueError("a denied registry scope has no documents")
            return cls(None, (), _token=_TRUSTED)
        if type(generation) is not int or generation < 0:
            raise ValueError("generation must be a non-negative int or None")
        out: list[tuple[str, int, str]] = []
        ids: set[str] = set()
        stems: set[str] = set()
        for doc in documents:
            if isinstance(doc, (str, bytes)) or not isinstance(doc, (tuple, list)) or len(doc) != 3:
                raise TypeError("each document is (document_id, visibility_revision, legacy_stem)")
            doc_id, revision, stem = doc
            if not isinstance(doc_id, str) or str(UUID(doc_id)) != doc_id:
                raise ValueError("document_id must be a canonical lower-case UUID")
            if type(revision) is not int or revision < 0:
                raise ValueError("visibility_revision must be a non-negative int")
            if not isinstance(stem, str) or not stem or canonical_source_stem(stem) != stem:
                raise ValueError("legacy_stem must be a canonical, non-empty stem")
            if doc_id in ids or stem in stems:
                raise ValueError("documents repeat a document_id or a legacy stem")
            ids.add(doc_id)
            stems.add(stem)
            out.append((doc_id, revision, stem))
        if generation == 0 and out:
            raise ValueError("generation 0 has no public documents")
        if [d[0] for d in out] != sorted(ids):
            raise ValueError("documents must be sorted by document_id")
        return cls(generation, tuple(out), _token=_TRUSTED)

    @property
    def denied(self) -> bool:
        return self.generation is None

    @property
    def stems(self) -> tuple[str, ...]:
        return tuple(d[2] for d in self.documents)

    def to_dict(self) -> dict[str, Any]:
        if self.generation is None:
            return {"state": "denied"}
        return {"state": "snapshot", "generation": self.generation,
                "documents": [{"document_id": i, "visibility_revision": r, "legacy_stem": s}
                              for i, r, s in self.documents]}

    @classmethod
    def from_dict(cls, data: Any) -> PublicRegistryScope:
        if not isinstance(data, Mapping):
            raise ValueError("public_registry must be an object")
        if data.get("state") == "denied" and set(data) == {"state"}:
            return cls.checked(None)
        if data.get("state") != "snapshot" or set(data) != {"state", "generation", "documents"}:
            raise ValueError("public_registry has missing or unexpected fields")
        if type(data["generation"]) is not int:
            # A snapshot always has a generation; null is the denied state, spelt only
            # {"state": "denied"}, never reclassified from an inconsistent snapshot.
            raise ValueError("a snapshot public_registry needs an integer generation")
        docs = data["documents"]
        if not isinstance(docs, list):
            raise ValueError("public_registry documents must be a JSON list")
        keys = {"document_id", "visibility_revision", "legacy_stem"}
        if any(not isinstance(d, Mapping) or set(d) != keys for d in docs):
            raise ValueError("public_registry document has missing or unexpected fields")
        return cls.checked(data["generation"], [
            (d["document_id"], d["visibility_revision"], d["legacy_stem"]) for d in docs])


@dataclass(frozen=True, slots=True)
class AuthorizedScope:
    """Scope already approved at the route; auth all_sources means listed owned stems.

    slots: no instance __dict__ to mutate. No subclasses. copy/pickle rebuild through
    from_json, so the factory checks run again (review agy P2-1). object.__setattr__ can
    still bypass any pure-Python guard; this type is a contract, not a sandbox.
    """

    user_id: str | None
    source_stems: tuple[str, ...]
    all_sources: bool
    auth_protected: bool
    cache_scope: str
    # SEC-04 S4: the registry origin of an anonymous scope enumerated from the S2 public
    # registry. None for every other scope (authenticated, legacy anonymous); absent
    # from JSON when None, so their wire shape is unchanged.
    public_registry: PublicRegistryScope | None = None
    _token: InitVar[object] = field(default=None, repr=False, kw_only=True)

    def __post_init__(self, _token: object) -> None:
        if _token is not _TRUSTED:
            raise ValueError("AuthorizedScope must be built by from_authorized")

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("AuthorizedScope cannot be subclassed")

    def __reduce__(self):
        return (AuthorizedScope.from_json, (self.to_dict(),))

    @classmethod
    def from_authorized(
        cls, user_id: str | None, stems: Sequence[str], *, all_sources: bool,
        auth_protected: bool, cache_scope: str | None = None,
        public_registry: PublicRegistryScope | None = None,
    ) -> AuthorizedScope:
        """Use only after the caller has verified ownership of every supplied stem."""
        if type(all_sources) is not bool or type(auth_protected) is not bool:
            raise TypeError("all_sources and auth_protected must be explicit bools")
        if user_id is not None and (not isinstance(user_id, str) or not user_id.strip()):
            raise ValueError("user_id must be a non-empty string or None")
        if auth_protected and user_id is None:
            raise ValueError("auth_protected scope requires user_id")
        if user_id is not None and user_id.strip().lower() == "public":
            # "public" is the anonymous cache scope; a user with that id would share it.
            raise ValueError("user_id 'public' collides with the public cache scope")
        if isinstance(stems, (str, bytes)) or not isinstance(stems, (tuple, list)):
            raise TypeError("stems must be a list or tuple of strings")
        normalized: list[str] = []
        for stem in stems:
            if not isinstance(stem, str):
                raise TypeError("each stem must be a string")
            canonical = canonical_source_stem(stem)
            if not canonical:
                raise ValueError("source_stems cannot contain an empty stem")
            if canonical not in normalized:
                normalized.append(canonical)
        expected_cache_scope = user_id if user_id is not None else "public"
        if cache_scope is not None and cache_scope != expected_cache_scope:
            raise ValueError("cache_scope must match the verified user scope")
        if public_registry is not None:
            # Only an enumerated anonymous scope comes from the public registry: never a
            # user scope and never the legacy public corpus shape. Its stems are exactly
            # the stems of its documents, so membership is the document set.
            if not isinstance(public_registry, PublicRegistryScope):
                raise TypeError("public_registry must be a PublicRegistryScope")
            if user_id is not None or auth_protected or all_sources:
                raise ValueError("public_registry is only for an enumerated anonymous scope")
            if tuple(sorted(normalized)) != tuple(sorted(public_registry.stems)):
                raise ValueError("source_stems must be exactly the registry documents' stems")
        return cls(user_id, tuple(normalized), all_sources, auth_protected,
                   expected_cache_scope, public_registry, _token=_TRUSTED)

    def allows(self, stem: str) -> bool:
        if not isinstance(stem, str):
            return False
        canonical = canonical_source_stem(stem)
        if not canonical:
            return False
        # Public all_sources covers the corpus. Protected all_sources is limited to
        # stems verified as owned by user_id and passed into the factory.
        return (self.all_sources and not self.auth_protected) or canonical in self.source_stems

    def to_dict(self) -> dict[str, Any]:
        out = {"user_id": self.user_id, "source_stems": list(self.source_stems),
               "all_sources": self.all_sources, "auth_protected": self.auth_protected,
               "cache_scope": self.cache_scope}
        if self.public_registry is not None:
            out["public_registry"] = self.public_registry.to_dict()
        return out

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_json(cls, value: str | Mapping[str, Any]) -> AuthorizedScope:
        """Revalidate a trace payload; never use deserialization to grant access."""
        data = json.loads(value) if isinstance(value, str) else value
        required = {"user_id", "source_stems", "all_sources", "auth_protected", "cache_scope"}
        if not isinstance(data, Mapping) or set(data) - {"public_registry"} != required:
            raise ValueError("scope JSON has missing or unexpected fields")
        registry = (PublicRegistryScope.from_dict(data["public_registry"])
                    if "public_registry" in data else None)
        stems = data["source_stems"]
        if not isinstance(stems, list):
            raise ValueError("source_stems must be a JSON list")
        return cls.from_authorized(data["user_id"], stems,
                                   all_sources=data["all_sources"],
                                   auth_protected=data["auth_protected"],
                                   cache_scope=data["cache_scope"],
                                   public_registry=registry)


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    chunk_id: str
    source_stem: str
    text: str
    retrieval_score: float | None
    rerank_score: float | None
    legacy_embedding_id: int | None
    rank: int
    # Vector index version the legacy_embedding_id was read from (PR-R3-05). A FAISS row
    # id is not durable across rebuilds, so it means nothing without this. None = unknown.
    index_version: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.chunk_id, str) or not self.chunk_id.strip():
            raise ValueError("chunk_id must be a non-empty string")
        if not isinstance(self.source_stem, str):
            raise TypeError("source_stem must be a string")
        canonical = canonical_source_stem(self.source_stem)
        if not canonical:
            raise ValueError("source_stem must be non-empty")
        object.__setattr__(self, "source_stem", canonical)
        if not isinstance(self.text, str):
            raise TypeError("text must be a string")
        for name in ("retrieval_score", "rerank_score"):
            value = getattr(self, name)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError(f"{name} must be finite")
                if name == "rerank_score" and not 0 <= value <= 1:
                    raise ValueError("rerank_score must be in [0,1]")
        if self.legacy_embedding_id is not None and (type(self.legacy_embedding_id) is not int or self.legacy_embedding_id < 0):
            raise ValueError("legacy_embedding_id must be a non-negative int or None")
        if type(self.rank) is not int or self.rank < 0:
            raise ValueError("rank must be a non-negative int")
        _check_index_version(self.index_version)

    def __reduce__(self):
        return (EvidenceItem, (self.chunk_id, self.source_stem, self.text, self.retrieval_score,
                               self.rerank_score, self.legacy_embedding_id, self.rank,
                               self.index_version))

    def to_dict(self) -> dict[str, str | float | int | None]:
        out: dict[str, str | float | int | None] = {
            "chunk_id": self.chunk_id, "source_stem": self.source_stem, "text": self.text,
            "retrieval_score": self.retrieval_score, "rerank_score": self.rerank_score,
            "legacy_embedding_id": self.legacy_embedding_id, "rank": self.rank}
        if self.index_version is not None:
            # Omitted when unknown, so dicts written before PR-R3-05 stay byte-identical.
            out["index_version"] = self.index_version
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceItem:
        if not isinstance(data, Mapping):
            raise TypeError("evidence item must be a mapping")
        keys = set(data)
        if not _ITEM_KEYS <= keys or keys - _ITEM_KEYS - {"index_version"}:
            raise ValueError("evidence item has missing or unexpected fields")
        return cls(data["chunk_id"], data["source_stem"], data["text"], data["retrieval_score"],
                   data["rerank_score"], data["legacy_embedding_id"], data["rank"],
                   data.get("index_version"))


@dataclass(frozen=True, slots=True)
class EvidenceSet:
    scope: AuthorizedScope
    items: tuple[EvidenceItem, ...]
    stage: str
    rerank_status: str | None
    # Live vector index version when the set was built (PR-R3-05); None = unknown/old.
    index_version: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.scope, AuthorizedScope):
            raise TypeError("scope must be AuthorizedScope")
        if not isinstance(self.items, tuple) or not all(isinstance(x, EvidenceItem) for x in self.items):
            raise TypeError("items must be a tuple of EvidenceItem")
        if not isinstance(self.stage, str) or not self.stage.strip():
            raise ValueError("stage must be non-empty")
        if self.rerank_status is not None and self.rerank_status not in _RERANK_STATUSES:
            raise ValueError("unknown rerank_status")
        _check_index_version(self.index_version)
        ids: set[str] = set()
        legacy_ids: set[int] = set()
        scored_count = 0
        for item in self.items:
            if not self.scope.allows(item.source_stem):
                raise ValueError(f"out-of-scope evidence: {item.source_stem}")
            if item.chunk_id in ids:
                raise ValueError("duplicate evidence chunk_id")
            ids.add(item.chunk_id)
            if item.legacy_embedding_id is not None:
                if item.legacy_embedding_id in legacy_ids:
                    raise ValueError("duplicate legacy_embedding_id")
                legacy_ids.add(item.legacy_embedding_id)
            if item.rerank_score is not None and self.rerank_status != "applied":
                raise ValueError("rerank scores require applied status")
            scored_count += item.rerank_score is not None
            if (item.index_version is not None and self.index_version is not None
                    and item.index_version != self.index_version):
                raise ValueError("evidence items come from a different index version")
        if 0 < scored_count < len(self.items):
            raise ValueError("rerank scores must cover all items or none")
        if self.rerank_status == "applied" and self.items and scored_count == 0:
            # An applied rerank always yields scores; "applied" without them would project
            # rerank_scores=[] under status applied (review agy P2-3a).
            raise ValueError("applied rerank requires scores on every item")

    def __reduce__(self):
        return (EvidenceSet, (self.scope, self.items, self.stage, self.rerank_status,
                              self.index_version))

    def _indices(self, new_order: Sequence[int]) -> None:
        if not isinstance(new_order, (list, tuple)):
            raise TypeError("new_order must be a sequence of indices")
        if any(type(index) is not int for index in new_order):
            raise TypeError("rerank indices must be integers, not items")
        if len(set(new_order)) != len(new_order):
            raise ValueError("rerank indices must be unique")
        if any(index < 0 or index >= len(self.items) for index in new_order):
            raise ValueError("rerank index out of range")

    def reorder_by(self, new_order: Sequence[int]) -> EvidenceSet:
        """Reorder or cut only; preserve the score/status of existing items."""
        self._indices(new_order)
        items = tuple(replace(self.items[index], rank=rank)
                      for rank, index in enumerate(new_order, 1))
        return EvidenceSet(self.scope, items, self.stage, self.rerank_status, self.index_version)

    def then_rerank(self, new_order: Sequence[int], scores: Sequence[float] | None,
                    status: str) -> EvidenceSet:
        """Rerank by old indices; no item can be added, duplicated, or edited."""
        self._indices(new_order)
        if status not in _RERANK_STATUSES:
            raise ValueError("unknown rerank status")
        if scores is not None and not isinstance(scores, (list, tuple)):
            raise TypeError("scores must be a list or tuple")
        if scores is not None and len(scores) > 0 and status != "applied":
            raise ValueError("scores are allowed only when rerank was applied")
        if scores is not None and len(scores) != len(new_order):
            raise ValueError("scores and selected items must have equal length")
        items = tuple(replace(self.items[index], rank=rank,
                              rerank_score=scores[rank - 1] if scores is not None else None)
                      for rank, index in enumerate(new_order, 1))
        return EvidenceSet(self.scope, items, "rerank", status, self.index_version)

    def to_dict(self) -> dict[str, Any]:
        out = {"scope": self.scope.to_dict(), "items": [x.to_dict() for x in self.items],
               "stage": self.stage, "rerank_status": self.rerank_status}
        if self.index_version is not None:
            # Omitted when unknown, so dicts written before PR-R3-05 stay byte-identical.
            out["index_version"] = self.index_version
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceSet:
        """Strict inverse of to_dict for trusted traces and checkpoints. The scope is
        revalidated by AuthorizedScope.from_json; this never grants access. A dict without
        index_version (written before PR-R3-05) loads with index_version=None."""
        if not isinstance(data, Mapping):
            raise TypeError("evidence set must be a mapping")
        keys = set(data)
        if not _SET_KEYS <= keys or keys - _SET_KEYS - {"index_version"}:
            raise ValueError("evidence set has missing or unexpected fields")
        if not isinstance(data["items"], list):
            raise ValueError("evidence items must be a JSON list")
        scope = AuthorizedScope.from_json(data["scope"])
        items = tuple(EvidenceItem.from_dict(item) for item in data["items"])
        return cls(scope, items, data["stage"], data["rerank_status"], data.get("index_version"))

    def to_legacy_lists(self) -> dict[str, Any]:
        """Project into the graph's existing keys; sources are unique first appearances."""
        stems = [x.source_stem for x in self.items]
        sources = list(dict.fromkeys(stems))
        scores = [x.rerank_score for x in self.items] if self.rerank_status == "applied" and all(
            x.rerank_score is not None for x in self.items) else []
        return {"retrieved_chunks": [x.text for x in self.items],
                "retrieved_chunk_ids": [x.legacy_embedding_id if x.legacy_embedding_id is not None else x.chunk_id
                                        for x in self.items],
                "retrieved_stems": stems, "rerank_scores": scores,
                "retrieved_sources": sources, "rerank_status": self.rerank_status}

    @classmethod
    def from_legacy_lists(cls, scope: AuthorizedScope, state_dict: Mapping[str, Any]) -> EvidenceSet:
        """Strict inverse of the legacy projection; never zip truncated lists."""
        keys = ("retrieved_chunks", "retrieved_chunk_ids", "retrieved_stems",
                "rerank_scores", "retrieved_sources")
        if any(key not in state_dict or not isinstance(state_dict[key], list) for key in keys):
            raise ValueError("legacy evidence requires all five list keys")
        chunks, ids, stems, scores, sources = (state_dict[key] for key in keys)
        if len(chunks) != len(ids) or len(chunks) != len(stems):
            raise ValueError("legacy chunk, ID, and stem lists differ in length")
        if scores and len(scores) != len(chunks):
            raise ValueError("legacy rerank scores differ in length")
        canonical_stems = [canonical_source_stem(stem) for stem in stems]
        if sources != list(dict.fromkeys(canonical_stems)):
            raise ValueError("retrieved_sources must match first appearance of stems")
        status = state_dict.get("rerank_status")
        if scores and status != "applied":
            raise ValueError("legacy scores require applied rerank_status")
        items = []
        for rank, (text, identifier, stem) in enumerate(zip(chunks, ids, canonical_stems), 1):
            if type(identifier) is int:
                chunk_id, legacy_id = f"legacy:{identifier}", identifier
            elif isinstance(identifier, str) and identifier.strip():
                chunk_id, legacy_id = identifier, None
            else:
                raise ValueError("legacy chunk ID must be a non-negative int or non-empty string")
            items.append(EvidenceItem(chunk_id, stem, text, None,
                                      scores[rank - 1] if scores else None, legacy_id, rank))
        return cls(scope, tuple(items), "rerank" if status else "retrieval", status)
