"""Adaptive E2/E3 in the real compiled query graph (stub providers, no network).

FAST must never call the reranker; QUALITY must call it on the same candidate pool.
A cache hit or a reranker failure is reported as such, never as a FAST decision.
With the flag off the graph is the legacy graph.
"""
from __future__ import annotations

import app.domains.retrieval.rerank as rk
from tests._qg_build import StubChunk, base_env, build, run, user_state

FAST_Q = "Định nghĩa đạo hàm là gì?"
QUALITY_Q = "So sánh BM25 và dense retrieval"
CHUNKS = [StubChunk(f"c{i}", stem="doc", cid=i) for i in range(5)]


def _texts(out):
    return [str(c).rsplit("\n", 1)[-1] for c in out["retrieved_chunks"]]


def _spy(monkeypatch, result=None, exc=None):
    calls = []

    def fake(q, texts, top_n=None, **k):
        calls.append(len(texts))
        if exc is not None:
            raise exc
        return result if result is not None else ([(4, 9.0), (2, 8.0)], "applied", "logit")
    monkeypatch.setattr(rk, "rerank_texts_with_status", fake)
    return calls


def _env(monkeypatch, **extra):
    extra.setdefault("RAG_EVIDENCE_GATE", "0")
    base_env(monkeypatch, RERANK_ENABLED="1", RERANK_TOP_N="2", RERANK_CANDIDATE_K="10",
             ADAPTIVE_RETRIEVAL_ENABLED="1", **extra)


def _nodes(g):
    graph = getattr(g, "graph", None) or getattr(g, "_graph", None) or g
    return set(graph.get_graph().nodes)


def test_flag_off_is_the_legacy_graph(monkeypatch):
    base_env(monkeypatch, RERANK_ENABLED="1", RERANK_TOP_N="2", RERANK_CANDIDATE_K="10",
             RAG_EVIDENCE_GATE="0")
    calls = _spy(monkeypatch)
    g, _ = build(retriever_chunks=CHUNKS)
    assert "SelectRetrievalProfile" not in _nodes(g)
    out = run(g, user_state(FAST_Q, "u1", "doc"))
    assert calls == [5]                       # legacy reranks every query
    assert "retrieval_trace" not in out and "retrieval_profile" not in out
    assert "retrieval_trace" not in out["payload"]


def test_adaptive_needs_rerank_stage(monkeypatch):
    base_env(monkeypatch, RERANK_ENABLED="0", ADAPTIVE_RETRIEVAL_ENABLED="1")
    g, _ = build(retriever_chunks=CHUNKS)
    assert "SelectRetrievalProfile" not in _nodes(g)


def test_fast_skips_reranker_on_same_pool(monkeypatch):
    _env(monkeypatch)
    calls = _spy(monkeypatch)
    g, _ = build(retriever_chunks=CHUNKS)
    out = run(g, user_state(FAST_Q, "u1", "doc"))
    assert calls == []                        # reranker never called
    assert _texts(out) == ["c0", "c1"]        # RRF order, same top_n as QUALITY
    t = out["retrieval_trace"]
    assert (t["selected_route"], t["decision_reason"]) == ("FAST", "single_source_lookup")
    assert (t["rerank_requested"], t["rerank_applied"], t["rerank_status"]) == (False, False, "skipped")
    assert t["fallback_reason"] is None and t["cache_hit"] is False and t["executed"] is True
    assert t["outcome"] == "retrieved"
    assert (t["candidate_count"], t["final_top_k"]) == (5, 2)
    assert out["payload"]["answer"] == "generated answer"


def test_quality_reranks_same_pool(monkeypatch):
    _env(monkeypatch)
    calls = _spy(monkeypatch)
    g, _ = build(retriever_chunks=CHUNKS)
    out = run(g, user_state(QUALITY_Q, "u1", "doc"))
    assert calls == [5]
    assert _texts(out) == ["c4", "c2"]
    t = out["retrieval_trace"]
    assert (t["selected_route"], t["decision_reason"]) == ("QUALITY", "comparison")
    assert (t["rerank_requested"], t["rerank_applied"], t["fallback_reason"]) == (True, True, None)


def test_reranker_error_is_quality_with_fallback_not_fast(monkeypatch):
    _env(monkeypatch)
    _spy(monkeypatch, exc=RuntimeError("down"))
    g, _ = build(retriever_chunks=CHUNKS)
    out = run(g, user_state(QUALITY_Q, "u1", "doc"))
    t = out["retrieval_trace"]
    assert t["selected_route"] == "QUALITY" and t["rerank_applied"] is False
    assert t["fallback_reason"] == "reranker_exception"
    assert out["payload"]["answer"] == "generated answer"


def test_reranker_timeout_fallback_is_reported(monkeypatch):
    _env(monkeypatch)
    _spy(monkeypatch, result=([(0, 0.0), (1, 0.0)], "fallback", "logit"))
    g, _ = build(retriever_chunks=CHUNKS)
    t = run(g, user_state(QUALITY_Q, "u1", "doc"))["retrieval_trace"]
    assert (t["selected_route"], t["fallback_reason"]) == ("QUALITY", "reranker_error_or_timeout")


def test_fast_never_reads_or_writes_answer_cache(monkeypatch):
    _env(monkeypatch)
    _spy(monkeypatch)
    g, cache = build(retriever_chunks=CHUNKS)
    run(g, user_state(FAST_Q, "u1", "doc"), thread_id="a")
    assert cache == {}
    out = run(g, user_state(FAST_Q, "u1", "doc"), thread_id="b")
    assert out["retrieval_trace"]["cache_hit"] is False


def test_quality_cache_hit_is_not_counted_as_fast(monkeypatch):
    _env(monkeypatch)
    calls = _spy(monkeypatch)
    g, cache = build(retriever_chunks=CHUNKS)
    run(g, user_state(QUALITY_Q, "u1", "doc"), thread_id="a")
    assert len(cache) == 1 and calls == [5]
    out = run(g, user_state(QUALITY_Q, "u1", "doc"), thread_id="b")
    assert calls == [5]                       # served from cache, no second rerank
    t = out["retrieval_trace"]
    assert t["selected_route"] == "QUALITY" and t["cache_hit"] is True
    assert t["fallback_reason"] == "answer_cache_hit" and t["executed"] is False
    assert t["outcome"] == "answer_cache"
    assert t["rerank_applied"] is False


def test_cached_payload_never_carries_trace(monkeypatch):
    _env(monkeypatch, ADAPTIVE_TRACE_PAYLOAD="1")
    _spy(monkeypatch)
    g, cache = build(retriever_chunks=CHUNKS)
    out = run(g, user_state(QUALITY_Q, "u1", "doc"))
    assert out["payload"]["retrieval_trace"]["selected_route"] == "QUALITY"
    (entry,) = cache.values()
    assert "retrieval_trace" not in entry["payload"]


def test_users_do_not_share_cache_across_profiles(monkeypatch):
    _env(monkeypatch)
    _spy(monkeypatch)
    g, cache = build(retriever_chunks=CHUNKS)
    run(g, user_state(QUALITY_Q, "u1", "doc"), thread_id="a")
    out = run(g, user_state(QUALITY_Q, "u2", "doc"), thread_id="b")
    assert out["retrieval_trace"]["cache_hit"] is False
    assert sorted(cache) == ["ck::u1::" + QUALITY_Q, "ck::u2::" + QUALITY_Q]


def test_whole_corpus_scope_keeps_text_decision(monkeypatch):
    from tests._qg_build import init_state
    _env(monkeypatch)
    calls = _spy(monkeypatch)
    g, _ = build(retriever_chunks=CHUNKS)
    out = run(g, init_state(FAST_Q))          # no scope, no selection: whole corpus
    assert calls == []
    t = out["retrieval_trace"]
    assert (t["selected_route"], t["source_count"]) == ("FAST", None)


def test_trace_carries_no_question_or_chunk_text(monkeypatch):
    _env(monkeypatch)
    _spy(monkeypatch)
    events = []
    g, _ = build(retriever_chunks=CHUNKS,
                 log_sink=lambda job, node, status, ms, meta=None, **k: events.append((node, meta)))
    out = run(g, user_state(FAST_Q, "u1", "doc"))
    blob = repr(out["retrieval_trace"]) + repr([m for n, m in events if n in
                                                ("SelectRetrievalProfile", "AdaptiveRoute")])
    assert FAST_Q not in blob and "đạo hàm" not in blob and "c0" not in blob


def test_routes_hold_with_evidence_gate_on(monkeypatch):
    """M1 pins RAG_EVIDENCE_GATE=1 (RG-11): profiles still decide per request there."""
    _env(monkeypatch, RAG_EVIDENCE_GATE="1")
    calls = _spy(monkeypatch)
    g, cache = build(retriever_chunks=CHUNKS)
    fast = run(g, user_state(FAST_Q, "u1", "doc"), thread_id="a")["retrieval_trace"]
    quality = run(g, user_state(QUALITY_Q, "u1", "doc"), thread_id="b")["retrieval_trace"]
    assert calls == [5]                       # only the QUALITY request reranked
    assert (fast["selected_route"], fast["rerank_status"]) == ("FAST", "skipped")
    assert (quality["selected_route"], quality["rerank_applied"]) == ("QUALITY", True)
    assert cache == {}                        # gate on: no legacy answer cache at all


def test_empty_pool_is_a_kept_no_match_in_both_profiles(monkeypatch):
    """ADP-PD-001: retrieval that finds nothing is timed but never a completed E2/E3 run.
    The request stays in the denominator with its own outcome, for FAST and QUALITY."""
    _env(monkeypatch)
    calls = _spy(monkeypatch)
    g, cache = build(retriever_chunks=[])
    for i, (q, route) in enumerate(((FAST_Q, "FAST"), (QUALITY_Q, "QUALITY"))):
        out = run(g, user_state(q, "u1", "doc"), thread_id=f"e{i}")
        t = out["retrieval_trace"]
        assert t["selected_route"] == route
        assert (t["outcome"], t["executed"], t["fallback_reason"]) == ("retrieval_empty", False, "retrieval_empty")
        assert (t["rerank_applied"], t["rerank_status"], t["final_top_k"]) == (False, None, None)
        assert t["retrieval_latency_ms"] is not None and t["rerank_latency_ms"] is None
        assert out["payload"]["answer"]          # the existing "not found" answer, unchanged
    assert calls == [] and cache == {}
