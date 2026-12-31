"""Allowlisted diagnostics for request, provider and graph observability.

Never emit exception messages or tracebacks through these helpers: SDK errors
can contain request bodies, raw document text, credentials, or signed URLs.
"""

import math
from typing import Any

# Labels are developer-controlled, not derived from exception class names or messages.
_ERROR_CLASSES = {
    "TimeoutError", "OperationalError", "ConnectionError", "PermissionError",
    "FileNotFoundError", "OSError", "RuntimeError", "ValueError", "TypeError",
    "KeyError", "ValidationError", "JSONDecodeError", "HTTPError", "HTTPStatusError",
    "AuthenticationError", "RateLimitError", "APIConnectionError",
    "APITimeoutError", "RedisError", "CancelledError", "GraphInterrupt",
    "EmbeddingProviderAuthFailed", "EmbeddingProviderUnavailable", "EmbeddingRequestFailed",
}

QUERY_FAILURE_MESSAGE = "Không thể xử lý câu hỏi lúc này. Vui lòng thử lại."


def exception_kind(exc: BaseException) -> str:
    return safe_error_class(type(exc).__name__)


def safe_error_class(label: Any) -> str:
    return label if type(label) is str and label in _ERROR_CLASSES else "Exception"


_NUMERIC = frozenset({
    "best_similarity", "candidates", "chars", "chunks", "conflicts", "dropped",
    "kept", "lc_docs", "llm_calls", "md_chars", "n", "retry", "rewrite_count",
    "score", "sections", "timeout_sec", "vecs",
})
_FLAGS = frozenset({"changed", "hit", "low_confidence", "md"})
_CODES = {
    "action": frozenset({"approve", "edit", "reject"}),
    "backend": frozenset({"cross_encoder", "cross-encoder", "cohere", "fpt", "llm", "none"}),
    "grade": frozenset({"correct", "ambiguous", "incorrect", "wrong"}),
    "phase": frozenset({"candidates"}),
    "query_type": frozenset({"locate", "overview", "main_points", "detail", "fact", "factoid",
                             "how", "compare", "unknown"}),
    "reason": frozenset({"scope_missing", "scope_invalid", "scope_not_protected",
                         "scope_source_outside", "scope_expanded_to_corpus", "scope_user_mismatch",
                         "scope_revoked", "scope_evidence_outside"}),
    "route": frozenset({"hybrid", "memory", "retrieval"}),
    "route_reason": frozenset({"no_memory_candidates", "legacy_policy", "calibrated_above_threshold",
                               "calibrated_below_threshold", "uncalibrated_summary_question",
                               "uncalibrated_conservative", "high_similarity"}),
    "score_kind": frozenset({"cosine", "relevance", "logit", "normalized", "none", "legacy", "probability", "scale_0_10"}),
    "status": frozenset({"invalid_scope", "empty_scope", "error_sources", "applied", "timeout",
                         "error", "failed", "fallback", "skipped", "not_run", "ok"}),
    "error_code": frozenset({"INDEX_INCOMPATIBLE", "INDEX_MISSING", "EMBEDDING_PROVIDER_AUTH_FAILED",
                             "EMBEDDING_PROVIDER_UNAVAILABLE", "EMBEDDING_REQUEST_FAILED"}),
}


def node_metadata(metadata: Any) -> dict:
    """Project known scalars only. Token shape alone never makes a string safe."""
    if not isinstance(metadata, dict):
        return {}
    out = {}
    for key, value in metadata.items():
        if key in _FLAGS and type(value) is bool:
            out[key] = value
        elif key in _NUMERIC and (type(value) is int or (type(value) is float and math.isfinite(value))):
            out[key] = value
        elif key == "error_class":
            out[key] = safe_error_class(value)
        elif key in _CODES and type(value) is str and value in _CODES[key]:
            out[key] = value
    return out
