"""Scoped FAISS search (Round 3, PR-R3-03, finding RET-01).

Before this module every FAISS path searched the whole index for a fixed number of
neighbours (10, ``2 * top_k`` or ``max(30, 5 * top_k)``) and dropped the hits outside
the user's sources afterwards. When a document outside the scope holds many chunks
closer to the query than the in-scope ones, those chunks fill the fixed window and
the in-scope chunks are never seen: the user asked about their own document and got
"not found", or a weaker answer.

Four strategies are implemented so they can be measured against each other
(``docs/research/modular-rag/round3/SCOPED-RETRIEVAL-BENCHMARK.md``):

* ``global``  (A) the old behaviour: one global search of ``fetch_k`` then post-filter.
* ``adaptive`` (B) global search, doubling ``fetch_k`` until ``k`` in-scope hits are
  found or ``max_fetch`` is reached, then falling back to ``subset``.
* ``subset``  (C) search restricted to the allowed ids with ``faiss.IDSelectorBatch``.
  For a flat index this is exact. This is the production default.
* ``exact``   (D) the oracle: reconstruct the allowed vectors and rank them with
  numpy. Used by tests and the benchmark, and as the fallback when an index type
  does not take a selector.

Every strategy returns ``(distance, id)`` pairs, ids from ``allowed`` only. Callers
still re-check each hit's source after mapping the id back to a chunk, so a mapping
that changed between the two steps can lose a hit but never leak one.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Iterable, Sequence

import faiss
import numpy as np

logger = logging.getLogger(__name__)

STRATEGIES = ("global", "adaptive", "subset", "exact")
DEFAULT_STRATEGY = "subset"


def strategy_from_env() -> str:
    raw = (os.getenv("RAG_SCOPED_FAISS_STRATEGY") or DEFAULT_STRATEGY).strip().lower()
    if raw not in STRATEGIES:
        logger.warning("RAG_SCOPED_FAISS_STRATEGY=%r is not one of %s; using %s",
                       raw, STRATEGIES, DEFAULT_STRATEGY)
        return DEFAULT_STRATEGY
    return raw


@dataclass
class ScopedSearchStats:
    """What one scoped search cost. ``candidates`` counts the vectors FAISS returned
    (A, B) or scored (C, D); ``fallback`` names the strategy that finally answered when
    it is not the one asked for."""
    strategy: str
    candidates: int = 0
    rounds: int = 0
    fallback: str | None = None
    allowed: int = 0
    notes: list[str] = field(default_factory=list)


def _as_query(qv) -> np.ndarray:
    q = np.asarray(qv, dtype="float32")
    if q.ndim == 1:
        q = q.reshape(1, -1)
    return np.ascontiguousarray(q[:1])


def _pairs(D: np.ndarray, I: np.ndarray) -> list[tuple[float, int]]:
    return [(float(d), int(i)) for d, i in zip(D[0].tolist(), I[0].tolist()) if int(i) != -1]


def _keep_allowed(pairs: Iterable[tuple[float, int]], allowed: set[int], k: int) -> list[tuple[float, int]]:
    out: list[tuple[float, int]] = []
    for d, i in pairs:
        if i in allowed:
            out.append((d, i))
            if len(out) >= k:
                break
    return out


def _metric_is_ip(index) -> bool:
    return getattr(index, "metric_type", faiss.METRIC_L2) == faiss.METRIC_INNER_PRODUCT


def search_global_postfilter(index, qv, k: int, allowed: set[int], *, fetch_k: int,
                             stats: ScopedSearchStats | None = None) -> list[tuple[float, int]]:
    """A: what the code did before Round 3."""
    q = _as_query(qv)
    n = min(int(fetch_k), int(index.ntotal))
    if n <= 0:
        return []
    D, I = index.search(q, n)
    if stats is not None:
        stats.candidates += n
        stats.rounds += 1
    return _keep_allowed(_pairs(D, I), allowed, k)


def search_exact(index, qv, k: int, allowed: set[int],
                 stats: ScopedSearchStats | None = None) -> list[tuple[float, int]]:
    """D: the oracle. Brute force over the allowed vectors only.

    For an ``IndexIDMap`` the allowed values are external ids; they are translated to
    the inner positions through ``id_map``. Raises when the index cannot reconstruct.
    """
    q = _as_query(qv)
    if not allowed:
        return []
    ids = np.fromiter(sorted(allowed), dtype="int64")
    inner = index
    positions = ids
    if hasattr(index, "id_map") and hasattr(index, "index"):
        id_map = faiss.vector_to_array(index.id_map)
        pos_of = {int(e): p for p, e in enumerate(id_map.tolist())}
        keep = [(int(e), pos_of[int(e)]) for e in ids.tolist() if int(e) in pos_of]
        if not keep:
            return []
        ids = np.array([e for e, _ in keep], dtype="int64")
        positions = np.array([p for _, p in keep], dtype="int64")
        inner = faiss.downcast_index(index.index)
    else:
        positions = ids[(ids >= 0) & (ids < index.ntotal)]
        ids = positions
        if positions.size == 0:
            return []
    vecs = inner.reconstruct_batch(positions)
    if _metric_is_ip(index):
        scores = vecs @ q[0]
        order = np.argsort(-scores, kind="stable")[:k]
        res = [(float(scores[j]), int(ids[j])) for j in order]
    else:
        diff = vecs - q[0]
        dist = np.einsum("ij,ij->i", diff, diff)
        order = np.argsort(dist, kind="stable")[:k]
        res = [(float(dist[j]), int(ids[j])) for j in order]
    if stats is not None:
        stats.candidates += int(positions.size)
        stats.rounds += 1
    return res


def search_subset(index, qv, k: int, allowed: set[int],
                  stats: ScopedSearchStats | None = None) -> list[tuple[float, int]]:
    """C: restrict the search to the allowed ids. Falls back to D if the index type
    does not accept a selector."""
    q = _as_query(qv)
    if not allowed:
        return []
    ids = np.fromiter(sorted(allowed), dtype="int64")
    n = min(int(k), int(ids.size))
    try:
        params = faiss.SearchParameters(sel=faiss.IDSelectorBatch(ids))
        D, I = index.search(q, n, params=params)
    except Exception as exc:  # index type without selector support
        logger.info("scoped_faiss: selector search unavailable (%s); exact fallback",
                    type(exc).__name__)
        if stats is not None:
            stats.fallback = "exact"
        return search_exact(index, qv, k, allowed, stats=stats)
    if stats is not None:
        stats.candidates += int(ids.size)
        stats.rounds += 1
    # The selector already restricts the ids; keep the filter as a second guard.
    return _keep_allowed(_pairs(D, I), allowed, k)


def search_adaptive(index, qv, k: int, allowed: set[int], *, start_fetch: int,
                    max_fetch: int | None = None,
                    stats: ScopedSearchStats | None = None) -> list[tuple[float, int]]:
    """B: overfetch, doubling until enough in-scope hits or the bound, then C."""
    q = _as_query(qv)
    total = int(index.ntotal)
    if total <= 0 or not allowed:
        return []
    want = min(int(k), len(allowed))
    bound = total if max_fetch is None else min(total, int(max_fetch))
    fetch = max(1, min(int(start_fetch), bound))
    got: list[tuple[float, int]] = []
    while True:
        D, I = index.search(q, fetch)
        if stats is not None:
            stats.candidates += fetch
            stats.rounds += 1
        got = _keep_allowed(_pairs(D, I), allowed, k)
        if len(got) >= want or fetch >= total:
            return got
        if fetch >= bound:
            break
        fetch = min(bound, fetch * 2)
    if stats is not None:
        stats.fallback = "subset"
    return search_subset(index, qv, k, allowed, stats=stats)


def scoped_search(index, qv, k: int, allowed: set[int] | Sequence[int], *,
                  strategy: str | None = None, fetch_k: int | None = None,
                  max_fetch: int | None = None,
                  stats: ScopedSearchStats | None = None) -> list[tuple[float, int]]:
    """Search ``index`` for the ``k`` nearest ids in ``allowed``.

    ``fetch_k`` is the window for A and the first window for B (default
    ``max(30, 5 * k)``, the old LangChain path). ``max_fetch`` bounds B before it falls
    back to C (default: the whole index).
    """
    allowed = set(int(a) for a in allowed)
    strat = (strategy or strategy_from_env()).lower()
    if stats is not None:
        stats.strategy = strat
        stats.allowed = len(allowed)
    if k <= 0 or not allowed or int(index.ntotal) <= 0:
        return []
    fk = int(fetch_k) if fetch_k else max(30, 5 * int(k))
    if strat == "global":
        return search_global_postfilter(index, qv, k, allowed, fetch_k=fk, stats=stats)
    if strat == "adaptive":
        return search_adaptive(index, qv, k, allowed, start_fetch=fk, max_fetch=max_fetch, stats=stats)
    if strat == "exact":
        return search_exact(index, qv, k, allowed, stats=stats)
    return search_subset(index, qv, k, allowed, stats=stats)


def lc_allowed_positions(vs, visible) -> dict[int, object]:
    """Positions of a LangChain FAISS store whose document metadata passes ``visible``.

    ``visible(source_stem)`` is the caller's alias-aware scope test. A document with
    no ``source_stem`` or no ``chunk_id`` is never allowed under a scope. Returns
    ``{position: document}`` read from one pass over the store, so the caller maps
    hits back with the same snapshot it filtered.
    """
    out: dict[int, object] = {}
    mapping = dict(getattr(vs, "index_to_docstore_id", {}) or {})
    store = getattr(vs, "docstore", None)
    if store is None:
        return out
    for pos, doc_id in mapping.items():
        try:
            doc = store.search(doc_id)
        except Exception:
            continue
        meta = getattr(doc, "metadata", None)
        if not isinstance(meta, dict):
            continue
        stem = meta.get("source_stem")
        if not stem or meta.get("chunk_id") is None:
            continue
        if visible(stem):
            out[int(pos)] = doc
    return out
