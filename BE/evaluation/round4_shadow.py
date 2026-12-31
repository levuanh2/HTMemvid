"""Offline Round 4 routing experiment. This module is not used by serving."""
from __future__ import annotations

import argparse
import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from math import isfinite
from typing import TypeVar

ROUTER_VERSION = "r4-shadow-v0.3"

_PATTERNS = {
    key: re.compile(r"\b(?:" + phrase + r")\b")
    for key, phrase in {
        "summary": r"tom tat|tom luoc|tong quan|y chinh|noi dung chinh|diem chinh|gioi thieu khai quat|summari[sz]e|summary|overview",
        "definition": r"la gi|dinh nghia|khai niem|define|what (?:is|are)",
        "factoid": r"o dau|khi nao|nam nao|nguoi nao|which|who|where|when",
        "explanation": r"vi sao|tai sao|giai thich|nhu the nao|co che|^cac buoc|why|explain|how",
        "comparison": r"so sanh|khac nhau|khac biet|giong nhau|phan biet|compare|versus|vs|difference",
        "formula": r"^(?:(?:hay|vui long) )?(?:viet|lap|neu|cho biet|tim) (?:cong thuc|phuong trinh)|^(?:cong thuc|phuong trinh) (?:tinh |cua )?.+ (?:la gi|nhu the nao)$",
        "numerical": r"bao nhieu|may phan tram|ti le|ty le|so luong|how (?:many|much)|percentage",
        "followup": r"^(?:(?:the (?:thi|con|neu)|vay|con (?:ve|phan|chuong|muc|tai lieu|van ban|bao cao|file|tep|doi voi)|and|what about|how about)\b)|(?:no|dieu do|cai do|it|that) thi sao",
        "source": r"tai lieu|van ban|bai bao|bao cao|tep|file|document|paper|report|bai giang|nguon (?:nay|da chon)|phan|chuong(?! trinh\b)|muc|chapter|section|doan van|passage",
        "negated": r"khong (?:can|duoc|muon|phai|tom tat|tom luoc|giai thich|so sanh)|do not|don t|not (?:summari[sz]e|explain|compare)|without",
        "multiple_sources": r"ca hai tai lieu|hai tai lieu|nhieu tai lieu|cac tai lieu|tat ca tai lieu|nhieu nguon|cac nguon|both (?:files|documents|sources)|multiple (?:files|documents|sources)|all (?:files|documents|sources)",
        "explicit_ambiguity": r"khong ro|khong chac|nao do|something|not sure",
        "additional_request": r"dong thoi|sau do|ngoai ra|va cho biet|va phan tich|also|then|as well as|and tell me",
    }.items()
}
_INDEXED_REFERENCE = re.compile(
    r"\b(chuong|muc|phan|bai|tai lieu|nguon|file|tep|chapter|section|"
    r"document|source)\s+([0-9]+|[a-z])\b(?:\s+(?:va|voi|and|vs|versus)\s+([0-9]+|[a-z])\b)?"
)
_VIETNAMESE_WHO = re.compile(r"\b(?:ai|Ai)\b")
_REFERENCE_KINDS = {
    "chapter": "chuong", "section": "muc", "document": "tai lieu", "source": "nguon",
    "file": "tep",
}
_QUESTION_MARKS = re.compile(r"\?+")
_DOCUMENT_REFERENCE = (
    r"tai lieu|van ban|bai bao|bao cao|tep|file|bai giang|document|report|paper|nguon (?:nay|da chon)"
)
_DOCUMENT_TARGET = re.compile(r"\b(?:" + _DOCUMENT_REFERENCE + r")\b")
_SECTION_REFERENCE = (
    r"(?:chuong(?! trinh\b)|muc|phan|chapter|section) (?:[0-9]+(?: [0-9]+)*|[ivxlcdm]+|nay|da chon)"
)
_SECTION_TARGET = re.compile(r"\b" + _SECTION_REFERENCE + r"\b")
_DEICTIC_SOURCE = r"(?:tai lieu|van ban|bao cao|tep|file|bai giang|nguon) (?:nay|da chon)"
_EXPLICIT_SUMMARY_TARGET = r"(?:" + _DEICTIC_SOURCE + r"|" + _SECTION_REFERENCE + r")"
_SUMMARY_TOPIC_QUESTION = re.compile(
    _EXPLICIT_SUMMARY_TARGET + r" (?:noi ve (?:gi|dieu gi)|gom nhung (?:phan|muc|chuong) nao)"
)
_DURATION_SHAPE = re.compile(r"\b(?:bao lau|may (?:ngay|gio|phut|lan))\b")
_UNRESOLVED_REFERENCE = re.compile(r"(?:no|cai do|dieu do|it|that) (?:la gi|nhu the nao|o dau)")
_ACCENTED_FOLLOWUP = re.compile(r"^\W*còn\b")
_WRAPPER_FRAME = {
    "comparison": re.compile(r"(?:su |diem )?(?:khac biet|khac nhau|giong nhau) giua .+ la gi"),
    "explanation": re.compile(r"(?:co che|cac buoc) .+ la gi"),
    "formula": re.compile(r"(?:cong thuc|phuong trinh) .+ (?:la gi|nhu the nao)"),
}
_SUMMARY_DEFINITION_FRAME = re.compile(
    r"(?:(?:cac )?(?:y chinh|noi dung chinh|diem chinh) (?:cua |trong )?|tong quan (?:ve |cua )?)"
    + _EXPLICIT_SUMMARY_TARGET + r" la gi"
)
_ACCENTED_IMPERATIVE_NEGATION = re.compile(r"\bđừng\b")
_BARE_IMPERATIVE = re.compile(r"^\W*dung\b")
_COMPOUND_INTERROGATIVES = re.compile(
    r"\b(?:bao nhieu|bao lau|khi nao|o dau|la gi)\b.*?\b(?:va|con|and)\b"
    r".*?\b(?:bao nhieu|bao lau|khi nao|o dau|la gi|ra sao|nhu the nao)\b"
)
_UNACCENTED_IMPERATIVE_NEGATION = re.compile(
    r"^dung (?:co )?(?:tom tat|tom luoc|giai thich|so sanh|phan tich|viet|doc|liet ke)\b"
)


class Intent(StrEnum):
    SUMMARY = "summary"
    DEFINITION = "definition"
    FACTOID = "factoid"
    FORMULA = "formula"
    EXPLANATION = "explanation"
    COMPARISON = "comparison"
    NUMERICAL = "numerical"
    UNKNOWN = "unknown"


class QueryStructure(StrEnum):
    DOCUMENT_OVERVIEW = "document_overview"
    CHAPTER_SUMMARY = "chapter_summary"
    SUMMARY_UNSPECIFIED = "summary_unspecified"
    DEFINITION = "definition"
    EXPLANATION = "explanation"
    NUMBER = "number"
    FORMULA = "formula"
    COMPARISON = "comparison"
    FACTOID = "factoid"
    FOLLOW_UP = "follow_up"
    MULTI_INTENT = "multi_intent"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"


class QueryComplexity(StrEnum):
    SIMPLE = "simple"
    COMPLEX = "complex"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"


class ShadowFallbackReason(StrEnum):
    INVALID_INPUT = "invalid_input"
    CLASSIFIER_ERROR = "classifier_error"


@dataclass(frozen=True, slots=True)
class AdmittedQueryMetadata:
    """Trusted offline orchestration context; never parsed from a query.

    The upstream admitting caller owns this absolute deadline and its monotonic
    clock domain. Routing only carries it; it does not start or replenish a budget.
    """

    deadline_monotonic_s: float

    def __post_init__(self) -> None:
        value = self.deadline_monotonic_s
        try:
            valid = type(value) in (int, float) and isfinite(value) and value >= 0
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("deadline must be a finite nonnegative monotonic timestamp")


class EvidenceState(StrEnum):
    """Compatibility metadata; terminal retrieval outcomes are not router inputs."""

    NOT_ASSESSED = "not_assessed"
    AVAILABLE = "available"


@dataclass(frozen=True)
class QueryFeatures:
    intent: Intent
    token_count: int
    has_number: bool
    followup: bool
    rewrite_resolved: bool
    ambiguous: bool
    negated: bool
    multi_intent: bool
    entity_signal_count: int
    multiple_sources: bool
    source_reference: bool
    structure: QueryStructure = QueryStructure.UNKNOWN
    resolved_structure: QueryStructure | None = None


@dataclass(frozen=True)
class RouteDecision:
    pipeline_id: str
    pipeline_version: str
    route_reason: str
    intent: Intent
    required_evidence: str
    fallback_policy: str
    complexity: QueryComplexity = QueryComplexity.UNKNOWN
    deadline_monotonic_s: float | None = None
    router_version: str = ROUTER_VERSION


@dataclass(frozen=True)
class ShadowTrace:
    would_route: str
    actual_route: str
    route_reason: str
    router_version: str
    elapsed_ms: float | None
    intent: Intent
    complexity: QueryComplexity
    deadline_monotonic_s: float | None
    fallback_reason: ShadowFallbackReason | None


_T = TypeVar("_T")


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold()).replace("đ", "d")
    chars = (c for c in decomposed if not unicodedata.category(c).startswith("M"))
    return " ".join("".join(c if c.isalnum() else " " for c in chars).split())


def _matched(name: str, text: str) -> bool:
    return bool(_PATTERNS[name].search(text))


def _refs(text: str) -> int:
    # Conservative lower-bound signal, not general NER.
    references = set()
    for kind, first, second in _INDEXED_REFERENCE.findall(text):
        canonical_kind = _REFERENCE_KINDS.get(kind, kind)
        references.update((canonical_kind, value) for value in (first, second) if value)
    return len(references)


def _intent_signals(normalized: str, original: str) -> set[Intent]:
    signals = {intent for intent in Intent if intent != Intent.UNKNOWN and _matched(intent, normalized)}
    if _SUMMARY_TOPIC_QUESTION.fullmatch(normalized) or _SUMMARY_DEFINITION_FRAME.fullmatch(normalized):
        # A definition-shaped suffix in a direct summary question is not a second task.
        signals.add(Intent.SUMMARY)
        signals.discard(Intent.DEFINITION)
    if normalized.count(" la gi") <= 1:
        # A generic question suffix does not introduce a separate definition task.
        for wrapper_intent, frame in _WRAPPER_FRAME.items():
            if Intent(wrapper_intent) in signals and frame.fullmatch(normalized):
                signals.discard(Intent.DEFINITION)
                if wrapper_intent == "formula" and not re.search(r"\b(?:giai thich|vi sao|tai sao|explain|why)\b", normalized):
                    signals.discard(Intent.EXPLANATION)
    # Keep the uppercase acronym AI distinct from Vietnamese "ai" (who).
    if _VIETNAMESE_WHO.search(unicodedata.normalize("NFKC", original)):
        signals.add(Intent.FACTOID)
    return signals


def _query_signals(normalized: str, original: str) -> set[Intent]:
    signals = _intent_signals(normalized, original)
    # Inspect separated questions before folding their punctuation away. This catches
    # structural summary questions that otherwise look like one long comparison.
    clauses = [part.strip() for part in _QUESTION_MARKS.split(unicodedata.normalize("NFKC", original)) if part.strip()]
    if len(clauses) > 1:
        for part in clauses:
            signals.update(_intent_signals(_fold(part), part))
    return signals


def _negated(normalized: str, original: str) -> bool:
    # Accent folding alone conflates "đừng" with dùng, dụng, đúng and dung.
    original = unicodedata.normalize("NFC", original).casefold()
    return (
        _matched("negated", normalized)
        or bool(_ACCENTED_IMPERATIVE_NEGATION.search(original))
        or bool(_BARE_IMPERATIVE.match(original) and _UNACCENTED_IMPERATIVE_NEGATION.search(normalized))
    )


def _is_followup(normalized: str, original: str) -> bool:
    return bool(_ACCENTED_FOLLOWUP.search(unicodedata.normalize("NFC", original).casefold())) or _matched(
        "followup", normalized,
    )


def _structure(intent: Intent, text: str, *, ambiguous: bool, composite: bool) -> QueryStructure:
    if composite:
        return QueryStructure.MULTI_INTENT
    if ambiguous:
        return QueryStructure.AMBIGUOUS
    if intent == Intent.SUMMARY:
        if _SECTION_TARGET.search(text):
            return QueryStructure.CHAPTER_SUMMARY
        if _DOCUMENT_TARGET.search(text):
            return QueryStructure.DOCUMENT_OVERVIEW
        return QueryStructure.SUMMARY_UNSPECIFIED
    if intent == Intent.NUMERICAL or (intent == Intent.UNKNOWN and _DURATION_SHAPE.search(text)):
        return QueryStructure.NUMBER
    return QueryStructure(intent.value)


def extract_features(query: str, *, rewritten_query: str | None = None) -> QueryFeatures:
    """Use an existing rewrite only for follow-ups; never call a rewriting model."""
    original = _fold(query)
    followup = _is_followup(original, query)
    raw_rewrite = rewritten_query or ""
    rewrite = _fold(raw_rewrite)
    resolved = followup and bool(rewrite and rewrite != original and not _is_followup(rewrite, raw_rewrite))
    effective = rewrite if resolved else original
    effective_query = raw_rewrite if resolved else query
    signals = _query_signals(effective, effective_query)
    if resolved:
        signals.update(_query_signals(original, query))
    # Numerical phrases are more specific than a co-occurring generic factoid.
    if Intent.NUMERICAL in signals:
        signals.discard(Intent.FACTOID)
        # "How many/much" is numerical rather than explanatory.
        if not re.search(r"\b(why|explain|vi sao|tai sao|giai thich|nhu the nao|co che)\b", effective) and not effective.startswith("cac buoc "):
            signals.discard(Intent.EXPLANATION)
    ordering = (
        Intent.COMPARISON, Intent.SUMMARY, Intent.FORMULA, Intent.DEFINITION,
        Intent.NUMERICAL, Intent.EXPLANATION, Intent.FACTOID,
    )
    intent = next((value for value in ordering if value in signals), Intent.UNKNOWN)
    token_count = len(effective.split())
    composite = len(signals) > 1 or any(
        _matched("additional_request", text) or _COMPOUND_INTERROGATIVES.search(text)
        for text in (original, effective)
    ) or len(_QUESTION_MARKS.findall(unicodedata.normalize("NFKC", query))) > 1
    ambiguous = (
        token_count < 2
        or _matched("explicit_ambiguity", original)
        or _matched("explicit_ambiguity", effective)
        or bool(_UNRESOLVED_REFERENCE.fullmatch(effective))
        or (followup and not resolved)
    )
    shape = _structure(intent, effective, ambiguous=ambiguous, composite=composite)
    return QueryFeatures(
        intent=intent,
        token_count=token_count,
        has_number=any(c.isdecimal() for c in effective),
        followup=followup,
        rewrite_resolved=resolved,
        ambiguous=ambiguous,
        negated=_negated(original, query) or _negated(effective, effective_query),
        multi_intent=composite,
        entity_signal_count=max(_refs(original), _refs(effective)),
        multiple_sources=any(_matched("multiple_sources", text) for text in (original, effective)),
        source_reference=_matched("source", effective),
        structure=QueryStructure.FOLLOW_UP if followup else shape,
        resolved_structure=shape if resolved else None,
    )


def _decision(
    pipeline: str, reason: str, intent: Intent, complexity: QueryComplexity, deadline: float | None,
) -> RouteDecision:
    evidence, fallback = {
        "A": ("legacy_contract", "legacy_unchanged"),
        "B": ("scoped_text_passages", "legacy_on_unassessed_or_error"),
        "D": ("scoped_hierarchy_with_linked_passages", "fast_factual_on_hierarchy_miss"),
    }[pipeline]
    return RouteDecision(pipeline, "v0", reason, intent, evidence, fallback, complexity, deadline)


def _query_complexity(features: QueryFeatures, selected_source_count: int) -> QueryComplexity:
    if features.ambiguous or features.negated:
        return QueryComplexity.AMBIGUOUS
    if (
        features.intent == Intent.COMPARISON or features.multi_intent or features.multiple_sources
        or features.entity_signal_count > 1 or selected_source_count > 1
    ):
        return QueryComplexity.COMPLEX
    if features.intent == Intent.UNKNOWN and features.structure == QueryStructure.UNKNOWN:
        return QueryComplexity.UNKNOWN
    return QueryComplexity.SIMPLE


def choose_route(
    features: QueryFeatures,
    *,
    selected_source_count: int,
    evidence_state: EvidenceState = EvidenceState.NOT_ASSESSED,
    admitted: AdmittedQueryMetadata | None = None,
) -> RouteDecision:
    """Decide with existing scope cardinality, without creating or changing scope."""
    if type(selected_source_count) is not int or selected_source_count < 0:
        raise ValueError("selected_source_count must be a non-negative integer")
    if not isinstance(evidence_state, EvidenceState):
        raise TypeError("evidence_state must be a trusted EvidenceState")
    if admitted is not None and type(admitted) is not AdmittedQueryMetadata:
        raise TypeError("admitted metadata must come from the trusted offline caller")
    complexity = _query_complexity(features, selected_source_count)
    deadline = admitted.deadline_monotonic_s if admitted is not None else None

    def decision(pipeline: str, reason: str) -> RouteDecision:
        return _decision(pipeline, reason, features.intent, complexity, deadline)

    intent = features.intent
    if features.negated or features.ambiguous or not selected_source_count:
        return decision("A", "ambiguous_or_unsupported_context")
    if intent == Intent.COMPARISON or features.multi_intent or features.multiple_sources or features.entity_signal_count > 1:
        return decision("A", "complex_request")
    summary_shape = features.resolved_structure if features.followup else features.structure
    if (
        intent == Intent.SUMMARY
        and selected_source_count == 1
        and summary_shape in {QueryStructure.DOCUMENT_OVERVIEW, QueryStructure.CHAPTER_SUMMARY}
    ):
        return decision("D", "single_source_summary")
    if intent in {Intent.DEFINITION, Intent.FACTOID, Intent.NUMERICAL} and selected_source_count == 1:
        return decision("B", "single_source_factual")
    return decision("A", "legacy_default")


def run_shadow(
    legacy: Callable[[], _T],
    *,
    query: str,
    selected_source_count: int,
    rewritten_query: str | None = None,
    evidence_state: EvidenceState = EvidenceState.NOT_ASSESSED,
    admitted: AdmittedQueryMetadata | None = None,
) -> tuple[_T, ShadowTrace]:
    """Compatibility entry point built on the one-callback shadow executor."""
    from evaluation.round4_shadow_execution import run_legacy_with_shadow

    result, observation = run_legacy_with_shadow(
        legacy,
        query=query,
        selected_source_count=selected_source_count,
        rewritten_query=rewritten_query,
        evidence_state=evidence_state,
        admitted=admitted,
    )
    return result, ShadowTrace(
        would_route=observation.would_route.value,
        actual_route=observation.actual_route.value,
        route_reason=observation.route_reason.value,
        router_version=observation.router_version,
        elapsed_ms=observation.elapsed_ms,
        intent=observation.intent,
        complexity=observation.complexity,
        deadline_monotonic_s=observation.deadline_monotonic_s,
        fallback_reason=observation.fallback_reason,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline fixture-only shadow router (no provider calls).")
    parser.add_argument("query")
    parser.add_argument("--rewritten-query")
    parser.add_argument("--source-count", type=int, required=True)
    parser.add_argument("--synthetic-evidence", choices=list(EvidenceState), default=EvidenceState.NOT_ASSESSED)
    args = parser.parse_args()
    if args.source_count < 0:
        parser.error("--source-count must be non-negative")
    _, trace = run_shadow(
        lambda: None,
        query=args.query,
        rewritten_query=args.rewritten_query,
        selected_source_count=args.source_count,
        evidence_state=EvidenceState(args.synthetic_evidence),
    )
    print(json.dumps(asdict(trace)))


if __name__ == "__main__":
    # The executor imports the canonical module; keep the CLI's typed enums and
    # admitted metadata identical to its classes when running with python -m.
    from evaluation.round4_shadow import main as cli_main

    cli_main()
