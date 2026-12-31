"""Offline parity and checkpoint checks for flagged legacy evidence projection."""
from __future__ import annotations

import json
import logging

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.graphs import query_graph as qg
from app.graphs.rag_adapters import HybridRetrieverAdapter
from app.graphs.sqlite_checkpointer import sqlite_saver_from_path
from shared.interfaces.rag import AuthorizedScope, EvidenceItem, EvidenceSet
from tests._qg_build import StubChunk, base_env, build, init_state, run


def _scope(*stems):
    return AuthorizedScope.from_authorized("user-1", list(stems), all_sources=False,
                                           auth_protected=True).to_dict()


def _scoped(q, *stems, **over):
    """A state shaped like the /query route builds it (PR-R3-02): the scope, the same
    resolved stems as selected_sources, and the user's cache scope."""
    return init_state(q, authorized_scope=_scope(*stems), selected_sources=list(stems),
                      cache_scope="user-1", **over)


def _roundtrip(data):
    scope = AuthorizedScope.from_json(data["scope"])
    items = tuple(EvidenceItem(**item) for item in data["items"])
    return EvidenceSet(scope, items, data["stage"], data["rerank_status"])


def _assert_parity(out, stage):
    ev = out["evidence_set"]
    assert ev["stage"] == stage
    projected = _roundtrip(json.loads(json.dumps(ev))).to_legacy_lists()
    for key, value in projected.items():
        assert value == out.get(key, None if key == "rerank_status" else []), key


def _chunks():
    return [StubChunk("alpha", "doc_alpha", 1), StubChunk("beta", "doc_beta", 2)]


def _run_scoped(monkeypatch, **flags):
    base_env(monkeypatch, RAG_EVIDENCE_SET="1", **flags)
    g, _ = build(retriever_chunks=_chunks())
    return run(g, _scoped("q", "doc_alpha", "doc_beta"))


def test_retrieval_parity_and_flag_absence(monkeypatch):
    base_env(monkeypatch, RAG_EVIDENCE_SET="0")
    g, _ = build(retriever_chunks=_chunks())
    baseline = run(g, init_state("q"))
    assert "evidence_set" not in baseline
    base_env(monkeypatch, RAG_EVIDENCE_SET="1")
    g, _ = build(retriever_chunks=_chunks())
    without_scope = run(g, init_state("q"))
    assert "evidence_set" not in without_scope
    assert json.dumps(without_scope, sort_keys=True) == json.dumps(baseline, sort_keys=True)
    out = _run_scoped(monkeypatch)
    _assert_parity(out, "retrieval")


@pytest.mark.parametrize("status,scores", [("applied", [0.8, 0.2]),
                                          ("fallback", []), ("failed", [])])
def test_rerank_adapter_parity(monkeypatch, status, scores):
    from app.graphs.rag_adapters import LegacyRerankerAdapter
    state = {"authorized_scope": _scope("doc_alpha", "doc_beta"),
             "retrieved_chunks": ["beta", "alpha"], "retrieved_chunk_ids": [2, 1],
             "retrieved_stems": ["doc_beta", "doc_alpha"],
             "retrieved_sources": ["doc_beta", "doc_alpha"],
             "rerank_scores": scores, "rerank_status": status}
    monkeypatch.setenv("RAG_EVIDENCE_SET", "1")
    out = {**state, **LegacyRerankerAdapter.project(state)}
    _assert_parity(out, "rerank")
    assert [item["rerank_score"] for item in out["evidence_set"]["items"]] == (scores or [None, None])


def test_nli_reorder_parity(monkeypatch):
    from app.graphs.rag_adapters import LegacyRerankerAdapter
    monkeypatch.setenv("RAG_EVIDENCE_SET", "1")
    state = {"authorized_scope": _scope("doc_alpha"), "retrieved_chunks": ["alpha"],
             "retrieved_chunk_ids": [1], "retrieved_stems": ["doc_alpha"],
             "retrieved_sources": ["doc_alpha"], "rerank_scores": [0.9],
             "rerank_status": "applied", "nli_status": "applied"}
    _assert_parity({**state, **LegacyRerankerAdapter.project(state)}, "rerank")


def test_graph_rerank_and_nli_hooks(monkeypatch):
    from app.domains.retrieval import nli, rerank
    base_env(monkeypatch, RAG_EVIDENCE_SET="1", RERANK_ENABLED="1", NLI_ENABLED="1",
             RERANK_TOP_N="2")
    monkeypatch.setattr(rerank, "warmup", lambda: None)
    monkeypatch.setattr(rerank, "rerank_texts_with_status",
                        lambda *a, **k: ([(1, 0.9), (0, 0.2)], "applied", rerank.SCORE_PROBABILITY))
    monkeypatch.setattr(nli, "warmup", lambda: None)
    monkeypatch.setattr(nli, "detect_conflicts", lambda *a, **k: [(0, 1, 0.99)])
    monkeypatch.setattr(nli, "resolve_conflicts", lambda *a, **k: [0])
    g, _ = build(retriever_chunks=_chunks())
    out = run(g, _scoped("q", "doc_alpha", "doc_beta"))
    assert out["retrieved_chunk_ids"] == [2]
    _assert_parity(out, "rerank")
    assert out["evidence_set"]["items"][0]["rerank_score"] == pytest.approx(0.9)


def test_memory_hit_parity(monkeypatch):
    base_env(monkeypatch, RAG_EVIDENCE_SET="1")
    answer = {"answer": "tree answer", "evidence_chunk_ids": ["7"],
              "evidence": [{"chunk_id": "7", "stem": "doc_alpha", "text": "memory text"}]}
    g, _ = build(query_with_memory_tree=lambda *a, **k: answer)
    out = run(g, _scoped("q", "doc_alpha", use_memory_tree=True))
    assert out["runtime_path"] == "memory_tree"
    _assert_parity(out, "memory")


def test_out_of_scope_is_non_fatal_and_redacted(monkeypatch, caplog):
    # The projection itself stays non-fatal and redacted: it reports, it does not raise.
    monkeypatch.setenv("RAG_EVIDENCE_SET", "1")
    state = {"authorized_scope": _scope("doc_alpha"), "retrieved_chunks": ["private chunk text"],
             "retrieved_chunk_ids": [2], "retrieved_stems": ["doc_beta"],
             "retrieved_sources": ["doc_beta"], "rerank_scores": []}
    with caplog.at_level(logging.WARNING):
        assert HybridRetrieverAdapter.project(state) == {"evidence_set": None}
    assert "evidence_scope_violation stage=retrieval count=1" in caplog.text
    assert "private chunk text" not in caplog.text
    # EVIDENCE-CONSUMER-01 (XFAIL-CLOSURE.md) replaced the graph-level contract: the legacy
    # lists used to carry the out-of-scope chunk on to generation. Retrieval now fails
    # closed before any consumer, with or without the projection.
    caplog.clear()
    base_env(monkeypatch, RAG_EVIDENCE_SET="1")
    g, _ = build(retriever_chunks=[StubChunk("private chunk text", "doc_beta", 2)])
    with caplog.at_level(logging.WARNING):
        out = run(g, _scoped("q", "doc_alpha"))
    assert out["payload"]["scope_status"] == "INVALID_SCOPE" and out["status_code"] == 403
    assert out["retrieved_chunks"] == [] and out["retrieved_stems"] == []
    assert "query_scope_rejected reason=scope_evidence_outside" in caplog.text
    assert "private chunk text" not in caplog.text and "doc_beta" not in caplog.text


def test_negative_control_without_graph_hook(monkeypatch):
    base_env(monkeypatch, RAG_EVIDENCE_SET="1")
    monkeypatch.setattr(HybridRetrieverAdapter, "project", staticmethod(lambda state: None))
    g, _ = build(retriever_chunks=_chunks())
    out = run(g, _scoped("q", "doc_alpha", "doc_beta"))
    with pytest.raises(KeyError, match="evidence_set"):
        _assert_parity(out, "retrieval")
    g, _ = build(retriever_chunks=[StubChunk("private chunk text", "doc_beta", 2)])
    out = run(g, _scoped("q", "doc_alpha"), thread_id="negative-scope")
    with pytest.raises(KeyError, match="evidence_set"):
        assert out["evidence_set"] is None


def test_length_mismatch_does_not_change_legacy(monkeypatch, caplog):
    monkeypatch.setenv("RAG_EVIDENCE_SET", "1")
    state = {"authorized_scope": _scope("doc_alpha"), "retrieved_chunks": ["a", "b"],
             "retrieved_chunk_ids": [1], "retrieved_stems": ["doc_alpha", "doc_alpha"],
             "retrieved_sources": ["doc_alpha"], "rerank_scores": []}
    with caplog.at_level(logging.WARNING):
        patch = HybridRetrieverAdapter.project(state)
    assert patch == {"evidence_set": None}
    assert state["retrieved_chunks"] == ["a", "b"]
    assert "evidence_projection_failed stage=retrieval exception=ValueError" in caplog.text


def test_retrieval_projection_clears_stale_rerank_status(monkeypatch):
    monkeypatch.setenv("RAG_EVIDENCE_SET", "1")
    state = {"authorized_scope": _scope("doc_alpha"), "retrieved_chunks": ["fresh"],
             "retrieved_chunk_ids": [3], "retrieved_stems": ["doc_alpha"],
             "retrieved_sources": ["doc_alpha"], "rerank_scores": [],
             "rerank_status": "applied"}  # left by an earlier CRAG pass
    patch = HybridRetrieverAdapter.project(state)
    assert patch["evidence_set"]["rerank_status"] is None
    assert state["rerank_status"] == "applied"  # legacy state is untouched


@pytest.mark.parametrize("memory", [True, False])
def test_checkpoint_persists_evidence(monkeypatch, tmp_path, memory):
    base_env(monkeypatch, RAG_EVIDENCE_SET="1")
    saver = MemorySaver() if memory else sqlite_saver_from_path(tmp_path / "pr3.sqlite")
    monkeypatch.setattr(qg, "sqlite_saver_from_path", lambda path: saver)
    g, _ = build(retriever_chunks=_chunks())
    state = _scoped("q", "doc_alpha", "doc_beta")
    cfg = {"configurable": {"thread_id": f"pr3-{memory}"}}
    out = g.invoke(state, config=cfg)
    saved = g.get_state(cfg).values
    assert saved["evidence_set"] == out["evidence_set"]
    assert saved["authorized_scope"] == state["authorized_scope"]
    _assert_parity(saved, "retrieval")
    monkeypatch.setattr(qg, "sqlite_saver_from_path", lambda path: (_ for _ in ()).throw(OSError("offline")))
    plain, _ = build(retriever_chunks=_chunks())
    assert run(plain, state, thread_id=f"plain-{memory}")["evidence_set"] == saved["evidence_set"]


def test_hitl_resume_matches_off(monkeypatch):
    state = _scoped("q", "doc_alpha", "doc_beta")
    base_env(monkeypatch, RAG_EVIDENCE_SET="1", HITL_ENABLED="0")
    off, _ = build(retriever_chunks=_chunks())
    expected = run(off, state)
    base_env(monkeypatch, RAG_EVIDENCE_SET="1", HITL_ENABLED="1")
    on, _ = build(retriever_chunks=_chunks())
    cfg = {"configurable": {"thread_id": "pr3-hitl"}}
    on.invoke(state, config=cfg)
    assert on.get_state(cfg).next
    actual = on.invoke(Command(resume={"action": "approve"}), config=cfg)
    for key in ("retrieved_chunks", "retrieved_chunk_ids", "retrieved_stems",
                "retrieved_sources", "rerank_scores", "evidence_set"):
        assert actual.get(key, []) == expected.get(key, [])


def test_old_checkpoint_resumes_without_new_keys(monkeypatch, tmp_path):
    base_env(monkeypatch, RAG_EVIDENCE_SET="0", HITL_ENABLED="1")
    saver = sqlite_saver_from_path(tmp_path / "old.sqlite")
    monkeypatch.setattr(qg, "sqlite_saver_from_path", lambda path: saver)
    old, _ = build(retriever_chunks=_chunks())
    cfg = {"configurable": {"thread_id": "pr3-old"}}
    old.invoke(init_state("q"), config=cfg)
    assert "evidence_set" not in old.get_state(cfg).values
    base_env(monkeypatch, RAG_EVIDENCE_SET="1", HITL_ENABLED="1")
    resumed, _ = build(retriever_chunks=_chunks())
    out = resumed.invoke(Command(resume={"action": "approve"}), config=cfg)
    assert "evidence_set" not in out
    assert out["payload"]["answer"] == "generated answer"


def test_non_canonical_stems_still_project(monkeypatch):
    """Review agy P2-1: raw stems like "Doc Alpha.pdf" must not fail the sources check."""
    from shared.source_id import canonical_source_stem
    base_env(monkeypatch, RAG_EVIDENCE_SET="1")
    g, _ = build(retriever_chunks=[StubChunk("alpha", "Doc Alpha.pdf", 1),
                                   StubChunk("beta", "Doc Alpha.pdf", 2)])
    out = run(g, _scoped("q", "Doc Alpha.pdf"))
    ev = out["evidence_set"]
    assert ev is not None and ev["stage"] == "retrieval"
    assert [i["source_stem"] for i in ev["items"]] == [canonical_source_stem(s) for s in out["retrieved_stems"]]
    assert out["retrieved_stems"] == ["Doc Alpha.pdf", "Doc Alpha.pdf"]  # legacy keys untouched
