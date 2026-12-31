"""Adaptive retrieval profile: FAST (E2) or QUALITY (E3), chosen per request.

FAST    = BM25 + dense + RRF on the shared candidate pool, reranker not called.
QUALITY = the same pool, then the configured reranker (cross-encoder / FPT / local).

The profile only decides whether the existing RerankDocuments stage calls the
reranker. It never builds, widens or narrows scope, never changes the candidate
pool size, the final top-k, the cache namespace rules, quotas or deadlines, and it
is never an authorization signal. Query understanding is reused from the Round 4
prototype (#313, ``evaluation.round4_shadow.extract_features``); this module adds a
deterministic profile policy on top of those features.

The decision is a function of the question text only (plus an already available
rewrite for follow-ups). The size of the authorized scope is recorded in the trace
but does not change the decision: most users ask over all their documents, and a
lookup question over five documents is still a lookup. A question that itself asks
across documents ("so sánh tài liệu A và B", "các tài liệu") goes to QUALITY by its
own signals. Gold labels, benchmark answers and retrieval outcomes are never inputs.
The same text always gives the same decision, so a benchmark can replay it offline.

Stdlib-only on purpose: the offline benchmark runner pins and imports this file
without importing providers, indexes or Flask.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from evaluation.round4_shadow import Intent, extract_features

POLICY_VERSION = "adaptive-e2e3-v1"

FAST = "FAST"
QUALITY = "QUALITY"


class Reason(StrEnum):
    """Fixed reason codes. Never carry query or document text in a trace."""

    SINGLE_SOURCE_LOOKUP = "single_source_lookup"        # FAST
    COMPARISON = "comparison"
    MULTI_INTENT = "multi_intent"
    MULTI_DOCUMENT = "multi_document"
    MULTI_ENTITY = "multi_entity"
    EXPLANATION = "explanation"
    SUMMARY = "summary"
    AMBIGUOUS = "ambiguous"
    FOLLOW_UP = "follow_up"
    UNCERTAIN_INTENT = "uncertain_intent"
    CLASSIFIER_ERROR = "classifier_error"


# Intents that look up one fact, number, definition or formula in one document.
_LOOKUP_INTENTS = frozenset({Intent.DEFINITION, Intent.FACTOID, Intent.NUMERICAL, Intent.FORMULA})


@dataclass(frozen=True, slots=True)
class ProfileDecision:
    profile: str
    reason: str
    intent: str
    source_count: int | None
    policy_version: str = POLICY_VERSION

    @property
    def rerank_requested(self) -> bool:
        return self.profile == QUALITY

    def to_dict(self) -> dict:
        return {
            "selected_route": self.profile,
            "decision_reason": self.reason,
            "intent": self.intent,
            "source_count": self.source_count,
            "policy_version": self.policy_version,
            "rerank_requested": self.rerank_requested,
        }


def choose_profile(
    query: str,
    *,
    source_count: int | None,
    rewritten_query: str | None = None,
) -> ProfileDecision:
    """Pick FAST or QUALITY. Anything uncertain goes to QUALITY (the current default).

    ``source_count`` is the number of sources in the authorized scope, or ``None``
    for the whole corpus/unknown. It is only copied into the trace.
    """
    if source_count is not None and (type(source_count) is not int or source_count < 0):
        raise ValueError("source_count must be a non-negative int or None")
    try:
        f = extract_features(query, rewritten_query=rewritten_query)
    except Exception:
        return ProfileDecision(QUALITY, Reason.CLASSIFIER_ERROR, Intent.UNKNOWN.value, source_count)

    def q(reason: Reason) -> ProfileDecision:
        return ProfileDecision(QUALITY, reason.value, f.intent.value, source_count)

    # Order matters: the first matching rule names the reason in the trace.
    if f.ambiguous or f.negated:
        return q(Reason.AMBIGUOUS)
    if f.followup and not f.rewrite_resolved:
        return q(Reason.FOLLOW_UP)
    if f.intent == Intent.COMPARISON:
        return q(Reason.COMPARISON)
    if f.multi_intent:
        return q(Reason.MULTI_INTENT)
    if f.multiple_sources:
        return q(Reason.MULTI_DOCUMENT)
    if f.entity_signal_count > 1:
        return q(Reason.MULTI_ENTITY)
    if f.intent == Intent.EXPLANATION:
        return q(Reason.EXPLANATION)
    if f.intent == Intent.SUMMARY:
        return q(Reason.SUMMARY)
    if f.intent in _LOOKUP_INTENTS:
        return ProfileDecision(FAST, Reason.SINGLE_SOURCE_LOOKUP.value, f.intent.value, source_count)
    return q(Reason.UNCERTAIN_INTENT)


# --- safe per-request trace -------------------------------------------------------

TRACE_FIELDS = (
    "request_id", "selected_route", "decision_reason", "policy_version", "intent",
    "source_count", "outcome", "rerank_requested", "rerank_applied", "rerank_status",
    "fallback_reason", "candidate_count", "final_top_k", "cache_hit",
    "retrieval_latency_ms", "rerank_latency_ms", "total_latency_ms",
    "rerank_backend", "embedding_backend", "executed",
)

# What actually happened to the request, separate from the route that was chosen.
# Only RETRIEVED means the chosen E2/E3 path ran to the end of the rerank stage.
RETRIEVED = "retrieved"              # pool built and passed through RerankDocuments
RETRIEVAL_EMPTY = "retrieval_empty"  # retrieval ran and matched nothing (legitimate no-match)
ANSWER_CACHE = "answer_cache"        # answered from the answer cache, no retrieval
MEMORY_TREE = "memory_tree"          # Memory Tree short-circuit, hybrid pool not used
NOT_RUN = "not_run"                  # stopped before retrieval (error, cancel, scope stop)
OUTCOMES = (RETRIEVED, RETRIEVAL_EMPTY, ANSWER_CACHE, MEMORY_TREE, NOT_RUN)


def outcome_of(*, runtime_path: str | None, rerank_stage_ran: bool) -> str:
    """Classify the request from graph facts. A cache hit, an empty pool or a Memory
    Tree answer is never counted as a completed FAST or QUALITY retrieval."""
    if runtime_path == "cache":
        return ANSWER_CACHE
    if runtime_path == "retrieval_empty":
        return RETRIEVAL_EMPTY
    if runtime_path == "memory_tree":
        return MEMORY_TREE
    if rerank_stage_ran:
        return RETRIEVED
    return NOT_RUN


def fallback_reason(*, rerank_requested: bool, rerank_status: str | None, outcome: str) -> str | None:
    """Why the requested profile did not run as asked. None when it did.

    A cache hit or a reranker failure is never reported as a FAST decision: the
    decision stays as chosen and this field says what happened instead.
    """
    if outcome not in OUTCOMES:
        raise ValueError("unknown outcome")
    if outcome != RETRIEVED:
        return {ANSWER_CACHE: "answer_cache_hit", RETRIEVAL_EMPTY: "retrieval_empty",
                MEMORY_TREE: "memory_tree_short_circuit"}.get(outcome, "retrieval_not_run")
    if not rerank_requested:
        return None
    if rerank_status == "applied":
        return None
    return {
        "fallback": "reranker_error_or_timeout",
        "failed": "reranker_exception",
        "skipped": "reranker_unavailable",
    }.get(rerank_status or "", "reranker_not_run")


def build_trace(decision: dict | None, *, request_id: str | None, rerank_status: str | None,
                candidate_count: int | None, final_top_k: int | None, outcome: str,
                stage_ms: dict | None, total_ms: float | None,
                rerank_backend: str | None, embedding_backend: str | None) -> dict:
    """Return only the fixed fields above. No text, ids of chunks or user data."""
    d = decision or {}
    requested = bool(d.get("rerank_requested"))
    stage_ms = stage_ms or {}
    executed = outcome == RETRIEVED
    status = rerank_status if executed else None

    def ms(key: str) -> float | None:
        v = stage_ms.get(key)
        return round(float(v), 2) if isinstance(v, (int, float)) else None

    trace = {
        "request_id": request_id,
        "selected_route": d.get("selected_route"),
        "decision_reason": d.get("decision_reason"),
        "policy_version": d.get("policy_version"),
        "intent": d.get("intent"),
        "source_count": d.get("source_count"),
        "outcome": outcome,
        "rerank_requested": requested,
        "rerank_applied": status == "applied",
        "rerank_status": status,
        "fallback_reason": fallback_reason(rerank_requested=requested, rerank_status=status,
                                           outcome=outcome),
        "candidate_count": candidate_count,
        "final_top_k": final_top_k if executed else None,
        "cache_hit": outcome == ANSWER_CACHE,
        "retrieval_latency_ms": ms("RetrieveFAISS"),
        "rerank_latency_ms": ms("RerankDocuments"),
        "total_latency_ms": round(float(total_ms), 2) if isinstance(total_ms, (int, float)) else None,
        "rerank_backend": rerank_backend,
        "embedding_backend": embedding_backend,
        "executed": executed,
    }
    assert tuple(trace) == TRACE_FIELDS
    return trace
