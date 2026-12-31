"""Offline Round 4 shadow execution; predictions are never executable routes."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cache
from math import isfinite
from time import perf_counter_ns
from typing import Literal, TypeVar

from evaluation import round4_shadow as router


T = TypeVar("T")


class ShadowRoute(StrEnum):
    LEGACY = "A"
    FACTUAL = "B"
    HIERARCHICAL = "D"


class ShadowReason(StrEnum):
    AMBIGUOUS_OR_UNSUPPORTED = "ambiguous_or_unsupported_context"
    COMPLEX = "complex_request"
    LEGACY_DEFAULT = "legacy_default"
    SINGLE_SOURCE_FACTUAL = "single_source_factual"
    SINGLE_SOURCE_SUMMARY = "single_source_summary"
    INVALID_INPUT = "invalid_shadow_input"
    CLASSIFIER_ERROR = "shadow_classifier_error"


_ROUTE_FOR_REASON = {
    ShadowReason.AMBIGUOUS_OR_UNSUPPORTED: ShadowRoute.LEGACY,
    ShadowReason.COMPLEX: ShadowRoute.LEGACY,
    ShadowReason.LEGACY_DEFAULT: ShadowRoute.LEGACY,
    ShadowReason.SINGLE_SOURCE_FACTUAL: ShadowRoute.FACTUAL,
    ShadowReason.SINGLE_SOURCE_SUMMARY: ShadowRoute.HIERARCHICAL,
}


@dataclass(frozen=True, slots=True)
class ShadowObservation:
    would_route: ShadowRoute
    actual_route: Literal[ShadowRoute.LEGACY]
    route_reason: ShadowReason
    router_version: str
    elapsed_ms: float | None
    intent: router.Intent
    complexity: router.QueryComplexity
    deadline_monotonic_s: float | None
    fallback_reason: router.ShadowFallbackReason | None


def _fallback(reason: ShadowReason, code: router.ShadowFallbackReason) -> ShadowObservation:
    return ShadowObservation(
        would_route=ShadowRoute.LEGACY,
        actual_route=ShadowRoute.LEGACY,
        route_reason=reason,
        router_version=router.ROUTER_VERSION,
        elapsed_ms=None,
        intent=router.Intent.UNKNOWN,
        complexity=router.QueryComplexity.UNKNOWN,
        deadline_monotonic_s=None,
        fallback_reason=code,
    )


def _recommend(
    query: str,
    selected_source_count: int,
    rewritten_query: str | None,
    evidence_state: router.EvidenceState,
    admitted: router.AdmittedQueryMetadata | None,
) -> ShadowObservation:
    try:
        decision = router.choose_route(
            router.extract_features(query, rewritten_query=rewritten_query),
            selected_source_count=selected_source_count,
            evidence_state=evidence_state,
            admitted=admitted,
        )
    except (TypeError, ValueError, AttributeError):
        return _fallback(ShadowReason.INVALID_INPUT, router.ShadowFallbackReason.INVALID_INPUT)
    except Exception:
        return _fallback(ShadowReason.CLASSIFIER_ERROR, router.ShadowFallbackReason.CLASSIFIER_ERROR)

    # No arbitrary classifier output (including errors and text) becomes metadata.
    try:
        route = ShadowRoute(decision.pipeline_id)
        reason = ShadowReason(decision.route_reason)
        expected_deadline = admitted.deadline_monotonic_s if admitted is not None else None
        if (
            _ROUTE_FOR_REASON.get(reason) == route
            and isinstance(decision.intent, router.Intent)
            and isinstance(decision.complexity, router.QueryComplexity)
            and decision.deadline_monotonic_s == expected_deadline
            and decision.router_version == router.ROUTER_VERSION
        ):
            return ShadowObservation(
                would_route=route,
                actual_route=ShadowRoute.LEGACY,
                route_reason=reason,
                router_version=router.ROUTER_VERSION,
                elapsed_ms=None,
                intent=decision.intent,
                complexity=decision.complexity,
                deadline_monotonic_s=expected_deadline,
                fallback_reason=None,
            )
    except Exception:
        pass
    return _fallback(ShadowReason.CLASSIFIER_ERROR, router.ShadowFallbackReason.CLASSIFIER_ERROR)


def _tick() -> int | None:
    try:
        value = perf_counter_ns()
        return value if type(value) is int and value >= 0 else None
    except Exception:
        return None


def _elapsed_ms(start: int | None, end: int | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    try:
        value = (end - start) / 1_000_000
        return value if isfinite(value) else None
    except OverflowError:
        return None


def prepare_legacy_shadow(
    legacy: Callable[[], T],
    *,
    query: str,
    selected_source_count: int,
    rewritten_query: str | None = None,
    evidence_state: router.EvidenceState = router.EvidenceState.NOT_ASSESSED,
    admitted: router.AdmittedQueryMetadata | None = None,
) -> tuple[T, Callable[[], ShadowObservation]]:
    """Return the legacy result before timing or classification in a serial offline caller.

    The caller can publish the result to its fixture sink before it observes, or
    discard the observation. No worker, network, or serving integration is created.
    """
    result = legacy()

    @cache
    def observe() -> ShadowObservation:
        started = _tick()
        observation = _recommend(query, selected_source_count, rewritten_query, evidence_state, admitted)
        return replace(observation, elapsed_ms=_elapsed_ms(started, _tick()))

    return result, observe


def run_legacy_with_shadow(
    legacy: Callable[[], T],
    *,
    query: str,
    selected_source_count: int,
    rewritten_query: str | None = None,
    evidence_state: router.EvidenceState = router.EvidenceState.NOT_ASSESSED,
    admitted: router.AdmittedQueryMetadata | None = None,
) -> tuple[T, ShadowObservation]:
    """Compatibility entry point for callers that collect the observation immediately."""
    result, observe = prepare_legacy_shadow(
        legacy, query=query, selected_source_count=selected_source_count,
        rewritten_query=rewritten_query, evidence_state=evidence_state, admitted=admitted,
    )
    return result, observe()
