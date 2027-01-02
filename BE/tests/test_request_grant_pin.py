"""Slice 6b part 3 (Personal Dot notes on e393d96 and ea84b57).

(a) the route's exact request-start grant is what retrieval must see again;
(b) owner-bound requests never read or fill the retrieval cache;
(c) the Memory Tree candidate's evidence text is re-read, verified, through the request
    grant before the pre-generation gate;
(d) the wired graph, gate ON, real QR-video text: one generation on the Memory path,
    no hybrid/legacy retrieval;
plus the delete-path cache fence.
"""
from __future__ import annotations

import functools
import json
from unittest.mock import Mock

import numpy as np
import pytest

from app.domains.auth.query_scope import authorize_sources
from app.domains.memory import tree
from app.domains.memory.evidence import memory_evidence_texts
from app.domains.retrieval.owner_retriever import OwnerScopedRetriever
from app.domains.retrieval.request_retriever import RequestRetrieverFactory, RequestScopeError
from app.domains.vectorstore.owner_index import text_digest
from tests import _qg_build as qb
from tests.test_mr_pr1c_memory_tree_safety import corpus  # noqa: F401  (fixture)
from tests.test_request_retriever import corpus as rcorpus  # noqa: F401  (fixture)


def _pinned_state(c, user, stems, **over):
    scope, grant = authorize_sources(c["registry"], user_id=user, raw_sources=list(stems))
    base = {"selected_sources": list(scope.source_stems), "cache_scope": user,
            "authorized_scope": scope.to_dict(),
            "authorized_grant": {"user_id": grant.user_id,
                                 "documents": [list(d) for d in grant.documents]}}
    base.update(over)
    return qb.init_state("Video QR lưu gì?", **base)


def _rfactory(c):
    cls = functools.partial(OwnerScopedRetriever, query_vector=lambda q: [1, 0])
    return RequestRetrieverFactory(registry_path=c["registry"], index_dir=c["idx"],
                                   video_root=c["videos"], owner_retriever_cls=cls)


# ---------- (a) request-start grant ----------

def test_same_stem_replaced_by_another_document_is_refused(rcorpus):
    state = _pinned_state(rcorpus, "A", ["doc_a"])
    reg = json.loads(rcorpus["registry"].read_text())
    # Same owner, same stem, but a different document now holds it (delete + re-upload
    # between the route and retrieval). A stem-only comparison would accept this.
    del reg["id-a"]  # an old row with the same stem would already make it ambiguous
    reg["id-a2"] = {"source_stem": "doc_a", "user_id": "A", "status": "ready"}
    rcorpus["registry"].write_text(json.dumps(reg))
    with pytest.raises(RequestScopeError, match="scope_grant_changed"):
        _rfactory(rcorpus).for_state(state, auth_required=True)


def test_route_grant_for_another_user_is_refused(rcorpus):
    state = _pinned_state(rcorpus, "A", ["doc_a"])
    state["authorized_grant"] = {**state["authorized_grant"], "user_id": "B"}
    with pytest.raises(RequestScopeError, match="scope_grant_changed"):
        _rfactory(rcorpus).for_state(state, auth_required=True)


def test_unchanged_route_grant_is_accepted(rcorpus):
    r = _rfactory(rcorpus).for_state(_pinned_state(rcorpus, "A", ["doc_a"]), auth_required=True)
    assert r.owner_bound and [c.chunk_id for c in r.retrieve("QR")] == [101]


# ---------- (b) retrieval cache ----------

def test_owner_bound_request_never_touches_retrieval_cache(rcorpus, monkeypatch):
    touched = []
    qb.base_env(monkeypatch)
    seen = []
    g, _ = qb.build(retriever=qb.StubRetriever([qb.StubChunk("legacy")]),
                    summarize=lambda q, chunks, **k: seen.append(list(chunks)) or "ok",
                    retriever_for_state=_rfactory(rcorpus).for_state, auth_required=True,
                    retrieval_cache_get=lambda *a, **k: touched.append("get"))
    out = qb.run(g, _pinned_state(rcorpus, "A", ["doc_a"]), thread_id="rc")
    assert not out.get("error"), out.get("error")
    assert touched == []
    assert seen and all("của A" in c for c in seen[0])


# ---------- (c) verified memory evidence ----------

def _qr_corpus(corpus, monkeypatch, text="QR video giữ nguyên đoạn trích"):  # noqa: F811
    import qrcode
    from app.domains.ingest import video_utils
    monkeypatch.setattr(video_utils, "VIDEOS_DIR", str(corpus.video_root))
    pixels = np.asarray(qrcode.make(text).convert("RGB"))
    video = video_utils.save_qr_frames_to_video([pixels], prefix="alpha")
    (corpus.index_dir / "index.json").write_text(json.dumps({
        "0": dict(source_id="a", source_stem="alpha", video=str(video), frame_index=0,
                  text_sha256=text_digest(text))}))
    return text


def test_memory_evidence_is_read_through_the_grant(corpus, monkeypatch):  # noqa: F811
    text = _qr_corpus(corpus, monkeypatch)
    cand = tree.find_memory_candidates("Tóm tắt", retriever=corpus)
    assert cand and cand["evidence_chunks"]
    got = memory_evidence_texts(cand, corpus)
    assert got == [{"chunk_id": "0", "source_stem": "alpha", "text": text}]
    tree.ask_ai.assert_not_called()


@pytest.mark.parametrize("damage", ["revision", "unknown_id", "revoked"])
def test_memory_evidence_refuses_changed_candidate(corpus, monkeypatch, damage):  # noqa: F811
    _qr_corpus(corpus, monkeypatch)
    cand = tree.find_memory_candidates("Tóm tắt", retriever=corpus)
    if damage == "revision":
        cand = {**cand, "index_revision": "0" * 64}
    elif damage == "unknown_id":
        cand = {**cand, "evidence_chunk_ids": ["999"]}
    else:
        corpus.registry_path.write_text("{}")
    assert memory_evidence_texts(cand, corpus) is None


# ---------- (d) wired graph, gate ON, real QR text ----------

def test_gate_on_memory_path_publishes_one_generation(corpus, monkeypatch):  # noqa: F811
    text = _qr_corpus(corpus, monkeypatch)
    qb.base_env(monkeypatch, RAG_EVIDENCE_GATE="1")
    monkeypatch.delenv("QUERY_LEGACY_WHOLE_CORPUS", raising=False)
    from app.domains.auth.query_scope import authorize_sources as _auth
    scope, grant = _auth(corpus.registry_path, user_id="alice", raw_sources=[])
    factory = RequestRetrieverFactory(registry_path=corpus.registry_path,
                                      index_dir=corpus.index_dir, video_root=corpus.video_root)
    hybrid = Mock(side_effect=AssertionError("hybrid/legacy retrieval must not run"))
    legacy = qb.StubRetriever([])
    legacy.retrieve = hybrid
    tree.ask_ai.return_value = "Theo tài liệu: " + text
    g, _ = qb.build(retriever=legacy,
                    summarize=lambda *a, **k: pytest.fail("hybrid generation ran"),
                    retriever_for_state=factory.for_state,
                    find_memory_candidates=tree.find_memory_candidates,
                    answer_from_memory=tree.answer_from_memory_candidates,
                    memory_evidence_texts=memory_evidence_texts,
                    auth_required=True)
    state = qb.init_state("Tóm tắt", selected_sources=list(scope.source_stems),
                          cache_scope="alice", use_memory_tree=True,
                          authorized_scope=scope.to_dict(),
                          authorized_grant={"user_id": "alice",
                                            "documents": [list(d) for d in grant.documents]})
    out = qb.run(g, state, thread_id="e2e")
    assert tree.ask_ai.call_count == 1
    assert hybrid.call_count == 0
    assert out.get("runtime_path") == "memory_tree", (out.get("runtime_path"), out.get("evidence_gate"))
    assert (out.get("evidence_gate") or {}).get("status") == "VERIFIED_PROVENANCE"
    assert text in ((out.get("payload") or {}).get("answer") or out.get("answer") or ""), sorted(out)


def test_gate_on_memory_cancel_has_no_generation_and_no_fallback(corpus, monkeypatch):  # noqa: F811
    _qr_corpus(corpus, monkeypatch)
    qb.base_env(monkeypatch, RAG_EVIDENCE_GATE="1")
    monkeypatch.delenv("QUERY_LEGACY_WHOLE_CORPUS", raising=False)
    scope, grant = authorize_sources(corpus.registry_path, user_id="alice", raw_sources=[])
    factory = RequestRetrieverFactory(registry_path=corpus.registry_path,
                                      index_dir=corpus.index_dir, video_root=corpus.video_root)
    legacy = qb.StubRetriever([])
    legacy.retrieve = Mock(side_effect=AssertionError("legacy ran"))
    g, _ = qb.build(retriever=legacy, summarize=lambda *a, **k: pytest.fail("generation ran"),
                    retriever_for_state=factory.for_state,
                    find_memory_candidates=tree.find_memory_candidates,
                    answer_from_memory=tree.answer_from_memory_candidates,
                    memory_evidence_texts=memory_evidence_texts,
                    da_huy=lambda job_id: True, auth_required=True)
    state = qb.init_state("Tóm tắt", selected_sources=list(scope.source_stems),
                          cache_scope="alice", use_memory_tree=True,
                          authorized_scope=scope.to_dict(),
                          authorized_grant={"user_id": "alice",
                                            "documents": [list(d) for d in grant.documents]})
    out = qb.run(g, state, thread_id="cancel")
    tree.ask_ai.assert_not_called()
    assert legacy.retrieve.call_count == 0
    assert not (out.get("answer") or "").strip()


# ---------- S6B-PD-002: structured citation IDs in the payload ----------

def test_missing_route_grant_is_refused(rcorpus):
    state = _pinned_state(rcorpus, "A", ["doc_a"])
    state.pop("authorized_grant")
    with pytest.raises(RequestScopeError, match="route_grant_missing"):
        _rfactory(rcorpus).for_state(state, auth_required=True)


def test_payload_chunks_keep_structured_ids_for_untagged_memory_excerpts():
    import app.main as main
    payload = {"answer": "a"}
    main._attach_evidence(payload, {
        "retrieved_chunks": ["QR video lưu nội dung học tập.", "đoạn thứ hai"],
        "retrieved_stems": ["alpha", "alpha"], "retrieved_sources": ["alpha", "alpha"],
        "retrieved_chunk_ids": ["17", "18"]})
    assert payload["chunks"] == [
        {"stem": "alpha", "chunk_id": "17", "snippet": "QR video lưu nội dung học tập."},
        {"stem": "alpha", "chunk_id": "18", "snippet": "đoạn thứ hai"}]


def test_payload_chunks_drop_id_when_tag_and_record_disagree():
    import app.main as main
    payload = {"answer": "a"}
    main._attach_evidence(payload, {
        "retrieved_chunks": ["[Nguồn: alpha, đoạn 99] text", "[Nguồn: alpha, đoạn 18] two"],
        "retrieved_stems": ["alpha", "alpha"], "retrieved_chunk_ids": ["17", "18"]})
    assert [(c["stem"], c["chunk_id"], c["snippet"]) for c in payload["chunks"]] == [
        ("alpha", "", "text"), ("alpha", "18", "two")]


def test_payload_chunks_fall_back_to_tag_when_ids_not_aligned():
    import app.main as main
    payload = {"answer": "a"}
    main._attach_evidence(payload, {
        "retrieved_chunks": ["[Nguồn: beta, đoạn 5] x", "y"],
        "retrieved_stems": ["beta"], "retrieved_chunk_ids": ["5"]})
    assert [(c["stem"], c["chunk_id"]) for c in payload["chunks"]] == [("beta", "5"), ("", "")]


def test_gate_on_memory_answer_payload_carries_chunk_id(corpus, monkeypatch):  # noqa: F811
    _qr_corpus(corpus, monkeypatch)
    qb.base_env(monkeypatch, RAG_EVIDENCE_GATE="1")
    monkeypatch.delenv("QUERY_LEGACY_WHOLE_CORPUS", raising=False)
    scope, grant = authorize_sources(corpus.registry_path, user_id="alice", raw_sources=[])
    factory = RequestRetrieverFactory(registry_path=corpus.registry_path,
                                      index_dir=corpus.index_dir, video_root=corpus.video_root)
    tree.ask_ai.return_value = "Theo tài liệu: QR video giữ nguyên đoạn trích"
    g, _ = qb.build(retriever=qb.StubRetriever([]), retriever_for_state=factory.for_state,
                    find_memory_candidates=tree.find_memory_candidates,
                    answer_from_memory=tree.answer_from_memory_candidates,
                    memory_evidence_texts=memory_evidence_texts, auth_required=True)
    out = qb.run(g, qb.init_state(
        "Tóm tắt", selected_sources=list(scope.source_stems), cache_scope="alice",
        use_memory_tree=True, authorized_scope=scope.to_dict(),
        authorized_grant={"user_id": "alice", "documents": [list(d) for d in grant.documents]}),
        thread_id="cite")
    import app.main as main
    payload = dict(out.get("payload") or {})
    main._attach_evidence(payload, out)
    assert [(c["stem"], c["chunk_id"]) for c in payload["chunks"]] == [("alpha", "0")]


# ---------- S6B-PD-003: cache-hit citation parity ----------

def _cache_graph(monkeypatch, c, calls):
    qb.base_env(monkeypatch)
    return qb.build(retriever=qb.StubRetriever([]),
                    summarize=lambda q, chunks, **k: calls.append(1) or "câu trả lời",
                    retriever_for_state=_rfactory(c).for_state, auth_required=True)


def test_cache_hit_returns_the_same_display_evidence(rcorpus, monkeypatch):
    import app.main as main
    calls = []
    g, cache = _cache_graph(monkeypatch, rcorpus, calls)
    first = qb.run(g, _pinned_state(rcorpus, "A", ["doc_a"]), thread_id="c1")
    second = qb.run(g, _pinned_state(rcorpus, "A", ["doc_a"], job_id="j2"), thread_id="c2")
    assert second["runtime_path"] == "cache" and len(calls) == 1
    fresh, hit = dict(first["payload"]), dict(second["payload"])
    main._attach_evidence(fresh, first)
    main._attach_evidence(hit, second)
    assert hit["chunks"] == fresh["chunks"] == [
        {"stem": "doc_a", "chunk_id": "101", "snippet": "video QR lưu chunk của A"}]
    assert hit["sources"] == fresh["sources"] == ["doc_a"]


def test_cached_entry_without_display_evidence_is_not_served(rcorpus, monkeypatch):
    calls = []
    g, cache = _cache_graph(monkeypatch, rcorpus, calls)
    first = qb.run(g, _pinned_state(rcorpus, "A", ["doc_a"]), thread_id="o1")
    key = first["cache_key"]
    old = cache[key]
    cache[key] = {**old, "payload": {"answer": old["payload"]["answer"]}}  # pre-fix shape
    second = qb.run(g, _pinned_state(rcorpus, "A", ["doc_a"], job_id="j2"), thread_id="o2")
    assert second.get("runtime_path") != "cache" and len(calls) == 2
    assert cache[key]["payload"]["chunks"][0]["chunk_id"] == "101"


def test_incomplete_presentation_is_not_cached(rcorpus, monkeypatch):
    from app.graphs import evidence_presentation as ep
    assert not ep.presentation_complete({"answer": "a", "sources": ["s"],
                                         "chunks": [{"stem": "s", "chunk_id": "", "snippet": "x"}]})
    assert not ep.presentation_complete({"answer": "a", "sources": ["t"],
                                         "chunks": [{"stem": "s", "chunk_id": "1", "snippet": "x"}]})
    assert ep.presentation_complete({"answer": "a", "sources": ["s"],
                                     "chunks": [{"stem": "s", "chunk_id": "1", "snippet": "x"}]})


def test_http_fresh_then_l1_cache_hit_have_same_citations(rcorpus, monkeypatch, client):
    """Personal Dot's S6B-PD-003 route: POST /query twice -> /query-status, real L1."""
    import time
    import app.main as be
    calls = []
    qb.base_env(monkeypatch)
    monkeypatch.setattr(be, "_auth_protect_enabled", lambda: True)
    monkeypatch.setattr(be, "_current_user_id", lambda: "A")
    monkeypatch.setattr(be, "SOURCE_REGISTRY_PATH", rcorpus["registry"])
    monkeypatch.setattr(be, "_load_source_registry",
                        lambda: json.loads(rcorpus["registry"].read_text()))
    be._query_cache.clear()
    g, _ = qb.build(retriever=qb.StubRetriever([]),
                    summarize=lambda q, chunks, **k: calls.append(1) or "câu trả lời",
                    retriever_for_state=_rfactory(rcorpus).for_state, auth_required=True,
                    make_cache_key=be._make_query_cache_key, get_cached=be._get_cached_query,
                    set_cached=be._set_cached_query)
    monkeypatch.setattr(be, "QUERY_GRAPH", g)

    def ask():
        jid = client.post("/query", json={"q": "Video QR lưu gì?", "sources": ["doc_a"]}).get_json()["job_id"]
        for _ in range(200):
            body = client.get(f"/query-status/{jid}").get_json() or {}
            if body.get("status") == "done":
                return body
            time.sleep(0.02)
        raise AssertionError(body)

    try:
        fresh, hit = ask(), ask()
    finally:
        be._query_cache.clear()
    assert len(calls) == 1, "second request must be an answer-cache hit"
    pf, ph = fresh["result"]["payload"], hit["result"]["payload"]
    assert ph["chunks"] == pf["chunks"] == [
        {"stem": "doc_a", "chunk_id": "101", "snippet": "video QR lưu chunk của A"}]
    assert ph["sources"] == pf["sources"] == ["doc_a"]
