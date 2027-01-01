"""Slice 6b part 2: each /query request retrieves only through its own verified scope.

Real registry, real IndexIDMap FAISS and real OwnerScopedRetriever; only the query
vector is fixed (no embedding model).
"""
from __future__ import annotations

import functools
import json

import faiss
import numpy as np
import pytest

from app.domains.auth.query_scope import SCOPE_MISSING, authorize_sources
from app.domains.retrieval.owner_retriever import OwnerScopedRetriever
from app.domains.retrieval.request_retriever import RequestRetrieverFactory, RequestScopeError
from tests import _qg_build as qb


@pytest.fixture
def corpus(tmp_path):
    idx, videos = tmp_path / "index", tmp_path / "videos"
    idx.mkdir(); videos.mkdir()
    registry = idx / "source_registry.json"
    registry.write_text(json.dumps({
        "id-a": {"source_stem": "doc_a", "user_id": "A", "status": "ready"},
        "id-b": {"source_stem": "doc_b", "user_id": "B", "status": "ready"},
    }), encoding="utf-8")
    (idx / "index.json").write_text(json.dumps({
        "__meta__": {"vector_backend": "raw_faiss"},
        "101": {"source_stem": "doc_a", "source_id": "id-a", "text": "video QR lưu chunk của A"},
        "204": {"source_stem": "doc_b", "source_id": "id-b", "text": "video QR lưu chunk của B"},
    }), encoding="utf-8")
    index = faiss.IndexIDMap(faiss.IndexFlatL2(2))
    index.add_with_ids(np.array([[1, 0], [0, 1]], dtype="float32"), np.array([101, 204], dtype="int64"))
    faiss.write_index(index, str(idx / "index.faiss"))
    return {"idx": idx, "videos": videos, "registry": registry}


class _Legacy:
    owner_bound = False

    def __init__(self):
        self.calls = 0

    def retrieve(self, q, **kw):
        self.calls += 1
        return [qb.StubChunk("legacy corpus text", stem="doc_b")]


def _factory(c, legacy=None):
    cls = functools.partial(OwnerScopedRetriever, query_vector=lambda q: [1, 0])
    return RequestRetrieverFactory(registry_path=c["registry"], index_dir=c["idx"],
                                   video_root=c["videos"], legacy_retriever=legacy,
                                   owner_retriever_cls=cls)


def _owner_state(c, user, stems, **over):
    scope, grant = authorize_sources(c["registry"], user_id=user, raw_sources=list(stems))
    base = {"selected_sources": list(scope.source_stems), "cache_scope": user,
            "authorized_scope": scope.to_dict(),
            "authorized_grant": {"user_id": grant.user_id,
                                 "documents": [list(d) for d in grant.documents]}}
    base.update(over)
    return qb.init_state("Video QR lưu gì?", **base)


# ---------- factory ----------

def test_owner_scope_gets_owner_bound_retriever(corpus):
    r = _factory(corpus).for_state(_owner_state(corpus, "A", ["doc_a"]), auth_required=True)
    assert getattr(r, "owner_bound", False) and r.expected_grant.stems == ("doc_a",)
    assert [c.chunk_id for c in r.retrieve("QR")] == [101]


def test_registry_change_after_route_fails_closed(corpus):
    state = _owner_state(corpus, "A", ["doc_a"])
    reg = json.loads(corpus["registry"].read_text())
    reg["id-a"]["user_id"] = "B"  # ownership moved between route and retrieval
    corpus["registry"].write_text(json.dumps(reg))
    with pytest.raises(RequestScopeError):
        _factory(corpus).for_state(state, auth_required=True)


def test_no_scope_without_benchmark_flag_is_refused(corpus, monkeypatch):
    monkeypatch.delenv("QUERY_LEGACY_WHOLE_CORPUS", raising=False)
    with pytest.raises(RequestScopeError, match=SCOPE_MISSING):
        _factory(corpus, legacy=_Legacy()).for_state(qb.init_state("q"), auth_required=False)


def test_benchmark_flag_gives_legacy_only_for_public_auth_off(corpus, monkeypatch):
    monkeypatch.setenv("QUERY_LEGACY_WHOLE_CORPUS", "1")
    legacy = _Legacy()
    f = _factory(corpus, legacy=legacy)
    assert f.for_state(qb.init_state("q"), auth_required=False) is legacy
    with pytest.raises(RequestScopeError):
        f.for_state(qb.init_state("q"), auth_required=True)
    with pytest.raises(RequestScopeError):
        f.for_state(qb.init_state("q", cache_scope="A"), auth_required=False)


# ---------- graph ----------

def _graph(monkeypatch, factory, calls, **flags):
    qb.base_env(monkeypatch, **flags)
    global_retriever = _Legacy()
    g, _ = qb.build(retriever=global_retriever,
                    summarize=lambda q, chunks, **k: calls.append(list(chunks)) or "ok",
                    retriever_for_state=factory.for_state,
                    auth_required=True)
    return g, global_retriever


def test_graph_retrieves_only_through_request_retriever(corpus, monkeypatch):
    calls = []
    g, global_r = _graph(monkeypatch, _factory(corpus), calls, USE_LC_ENSEMBLE="1")
    out = qb.run(g, _owner_state(corpus, "A", ["doc_a"]), thread_id="own")
    assert not out.get("error"), out.get("error")
    assert global_r.calls == 0, "the process-wide retriever must not serve an owner request"
    assert calls and all("của A" in c for c in calls[0]) and not any("của B" in c for c in calls[0])


def test_graph_refuses_when_grant_changed_before_retrieval(corpus, monkeypatch):
    calls = []
    g, global_r = _graph(monkeypatch, _factory(corpus), calls)
    state = _owner_state(corpus, "A", ["doc_a"])
    reg = json.loads(corpus["registry"].read_text())
    reg["id-a"]["status"] = "deleted"
    corpus["registry"].write_text(json.dumps(reg))
    out = qb.run(g, state, thread_id="gone")
    assert calls == [] and global_r.calls == 0
    assert out.get("status_code") == 403 or out.get("error")


def test_two_phase_memory_gets_owner_retriever_and_cancel(corpus, monkeypatch):
    seen = {}

    def find(q, selected_sources=None, **kw):
        seen["find"] = kw
        return None
    qb.base_env(monkeypatch)
    g, _ = qb.build(retriever=_Legacy(), retriever_for_state=_factory(corpus).for_state,
                    find_memory_candidates=find, answer_from_memory=lambda *a, **k: None,
                    auth_required=True)
    qb.run(g, _owner_state(corpus, "A", ["doc_a"], use_memory_tree=True), thread_id="mem")
    assert getattr(seen["find"].get("retriever"), "owner_bound", False)
    assert seen["find"]["retriever"].expected_grant.stems == ("doc_a",)
    assert callable(seen["find"].get("cancel_cb"))
