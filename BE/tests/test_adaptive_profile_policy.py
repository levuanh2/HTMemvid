"""Adaptive E2/E3 policy: deterministic FAST/QUALITY choice and a text-free trace."""
from __future__ import annotations

import pytest

from app.domains.retrieval import adaptive_profile as ap


@pytest.mark.parametrize("query", [
    "Định nghĩa đạo hàm là gì?",
    "Có bao nhiêu sinh viên tham gia khảo sát?",
    "Ai là tác giả của giáo trình này?",
])
def test_single_source_lookup_is_fast(query):
    d = ap.choose_profile(query, source_count=1)
    assert (d.profile, d.reason) == (ap.FAST, ap.Reason.SINGLE_SOURCE_LOOKUP.value)
    assert d.rerank_requested is False


@pytest.mark.parametrize("query, reason", [
    ("So sánh BM25 và dense retrieval", ap.Reason.COMPARISON),
    ("Tại sao mô hình bị overfitting?", ap.Reason.EXPLANATION),
    ("Tóm tắt chương 2", ap.Reason.SUMMARY),
    ("Còn phần đó thì sao?", ap.Reason.AMBIGUOUS),
    ("Giải thích và so sánh A với B", ap.Reason.COMPARISON),
])
def test_evidence_heavy_or_uncertain_queries_are_quality(query, reason):
    d = ap.choose_profile(query, source_count=1)
    assert (d.profile, d.reason) == (ap.QUALITY, reason.value)
    assert d.rerank_requested is True


def test_decision_depends_on_question_text_not_scope_size():
    q = "Định nghĩa đạo hàm là gì?"
    picks = {ap.choose_profile(q, source_count=n).profile for n in (None, 0, 1, 5)}
    assert picks == {ap.FAST}
    assert ap.choose_profile(q, source_count=5).source_count == 5   # trace only


def test_question_that_spans_documents_is_quality():
    d = ap.choose_profile("Các tài liệu nói gì về đạo hàm?", source_count=1)
    assert d.profile == ap.QUALITY


def test_invalid_source_count_is_rejected():
    for bad in (-1, 1.0, "1", True):
        with pytest.raises(ValueError):
            ap.choose_profile("Định nghĩa là gì?", source_count=bad)


def test_classifier_error_falls_back_to_quality(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(ap, "extract_features", boom)
    d = ap.choose_profile("bất kỳ", source_count=1)
    assert (d.profile, d.reason) == (ap.QUALITY, ap.Reason.CLASSIFIER_ERROR.value)


def test_same_input_same_decision():
    q = "Có bao nhiêu chương trong giáo trình?"
    assert len({ap.choose_profile(q, source_count=1) for _ in range(20)}) == 1


@pytest.mark.parametrize("path, rerank_ran, expected", [
    (None, True, ap.RETRIEVED),
    ("cache", False, ap.ANSWER_CACHE),
    ("retrieval_empty", False, ap.RETRIEVAL_EMPTY),   # timed retrieval, no rerank: not a run
    ("memory_tree", False, ap.MEMORY_TREE),
    (None, False, ap.NOT_RUN),
    ("invalid_scope", False, ap.NOT_RUN),
])
def test_outcome_only_counts_a_completed_rerank_stage(path, rerank_ran, expected):
    assert ap.outcome_of(runtime_path=path, rerank_stage_ran=rerank_ran) == expected


@pytest.mark.parametrize("requested, status, outcome, expected", [
    (False, "skipped", ap.RETRIEVED, None),
    (True, "applied", ap.RETRIEVED, None),
    (True, "fallback", ap.RETRIEVED, "reranker_error_or_timeout"),
    (True, "failed", ap.RETRIEVED, "reranker_exception"),
    (True, "skipped", ap.RETRIEVED, "reranker_unavailable"),
    (True, None, ap.ANSWER_CACHE, "answer_cache_hit"),
    (False, None, ap.ANSWER_CACHE, "answer_cache_hit"),
    (False, None, ap.RETRIEVAL_EMPTY, "retrieval_empty"),
    (True, None, ap.RETRIEVAL_EMPTY, "retrieval_empty"),
    (False, None, ap.MEMORY_TREE, "memory_tree_short_circuit"),
    (True, None, ap.NOT_RUN, "retrieval_not_run"),
])
def test_fallback_reason_never_turns_quality_into_fast(requested, status, outcome, expected):
    assert ap.fallback_reason(rerank_requested=requested, rerank_status=status,
                              outcome=outcome) == expected


def test_unknown_outcome_is_rejected():
    with pytest.raises(ValueError):
        ap.fallback_reason(rerank_requested=False, rerank_status=None, outcome="fast")


def test_trace_has_fixed_fields_and_no_text():
    question = "Định nghĩa đạo hàm là gì?"
    d = ap.choose_profile(question, source_count=1).to_dict()
    t = ap.build_trace(d, request_id="job-1", rerank_status="skipped", candidate_count=20,
                       final_top_k=6, outcome=ap.RETRIEVED,
                       stage_ms={"RetrieveFAISS": 12.345, "RerankDocuments": 0.1},
                       total_ms=40.0, rerank_backend="local", embedding_backend=None)
    assert tuple(t) == ap.TRACE_FIELDS
    assert t["selected_route"] == ap.FAST and t["rerank_applied"] is False
    assert (t["outcome"], t["executed"], t["fallback_reason"]) == (ap.RETRIEVED, True, None)
    assert t["retrieval_latency_ms"] == 12.35
    assert question not in repr(t) and "đạo hàm" not in repr(t)


def test_empty_pool_trace_is_not_a_completed_fast_run():
    d = ap.choose_profile("Định nghĩa đạo hàm là gì?", source_count=1).to_dict()
    t = ap.build_trace(d, request_id="j", rerank_status=None, candidate_count=0, final_top_k=None,
                       outcome=ap.RETRIEVAL_EMPTY, stage_ms={"RetrieveFAISS": 3.0}, total_ms=5.0,
                       rerank_backend="local", embedding_backend=None)
    assert t["selected_route"] == ap.FAST
    assert (t["executed"], t["fallback_reason"], t["final_top_k"]) == (False, "retrieval_empty", None)
