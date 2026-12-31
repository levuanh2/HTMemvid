"""Round 3 PR-R3-03 — scoped FAISS retrieval (RET-01).

The required case: Doc A has one valid chunk, Doc B has 40 chunks closer to the
query and is out of scope. A scoped retrieval must return A and never B.
"""
from __future__ import annotations

import json
import threading

import faiss
import numpy as np
import pytest

from app.domains.retrieval import hybrid
from app.domains.retrieval import scoped_faiss as sf
from app.domains.retrieval.hybrid import HybridRetriever

DIM = 8


def _unit(i: int) -> np.ndarray:
    v = np.zeros(DIM, dtype="float32")
    v[i] = 1.0
    return v


def _corpus():
    """Query = e0. Doc B: 40 chunks close to e0. Doc A: 1 chunk farther away.
    Doc C: 5 chunks far away. Returns (vectors, stems)."""
    rng = np.random.default_rng(7)
    vecs, stems = [], []
    for j in range(40):
        v = _unit(0) + 0.02 * (j + 1) * _unit(1) + 0.001 * rng.standard_normal(DIM).astype("float32")
        vecs.append(v.astype("float32"))
        stems.append("doc_b_pdf")
    vecs.append((_unit(0) + 1.0 * _unit(2)).astype("float32"))
    stems.append("doc_a_pdf")
    for j in range(5):
        vecs.append((_unit(3) + 0.1 * j * _unit(4)).astype("float32"))
        stems.append("doc_c_pdf")
    return np.stack(vecs), stems


A_ID = 40
QUERY = _unit(0).reshape(1, -1)


def _flat(vecs):
    idx = faiss.IndexFlatL2(DIM)
    idx.add(vecs)
    return idx


def _idmap(vecs, offset=1000):
    idx = faiss.IndexIDMap(faiss.IndexFlatL2(DIM))
    idx.add_with_ids(vecs, np.arange(offset, offset + len(vecs)).astype("int64"))
    return idx


# ---- strategy level -----------------------------------------------------------

def test_global_postfilter_misses_doc_a():
    """A reproduces RET-01: a 30-wide window is filled by Doc B."""
    vecs, stems = _corpus()
    hits = sf.scoped_search(_flat(vecs), QUERY, 6, {A_ID}, strategy="global", fetch_k=30)
    assert hits == []


@pytest.mark.parametrize("strategy", ["adaptive", "subset", "exact"])
def test_scoped_strategies_return_doc_a_not_doc_b(strategy):
    vecs, stems = _corpus()
    allowed = {i for i, s in enumerate(stems) if s == "doc_a_pdf"}
    hits = sf.scoped_search(_flat(vecs), QUERY, 6, allowed, strategy=strategy, fetch_k=30)
    assert [i for _, i in hits] == [A_ID]


@pytest.mark.parametrize("strategy", ["adaptive", "subset", "exact"])
def test_scoped_matches_oracle_multi_source(strategy):
    vecs, stems = _corpus()
    allowed = {i for i, s in enumerate(stems) if s in ("doc_a_pdf", "doc_c_pdf")}
    idx = _flat(vecs)
    oracle = sf.scoped_search(idx, QUERY, 4, allowed, strategy="exact")
    got = sf.scoped_search(idx, QUERY, 4, allowed, strategy=strategy, fetch_k=10)
    assert [i for _, i in got] == [i for _, i in oracle]
    assert all(i in allowed for _, i in got)


@pytest.mark.parametrize("strategy", sf.STRATEGIES)
def test_empty_scope_returns_nothing(strategy):
    vecs, _ = _corpus()
    assert sf.scoped_search(_flat(vecs), QUERY, 6, set(), strategy=strategy) == []


@pytest.mark.parametrize("strategy", ["adaptive", "subset", "exact"])
def test_idmap_external_ids(strategy):
    vecs, stems = _corpus()
    idx = _idmap(vecs)
    allowed = {1000 + A_ID}
    hits = sf.scoped_search(idx, QUERY, 6, allowed, strategy=strategy, fetch_k=30)
    assert [i for _, i in hits] == [1000 + A_ID]


def test_subset_falls_back_to_exact_when_selector_unsupported(monkeypatch):
    vecs, _ = _corpus()
    idx = _flat(vecs)

    class NoSelector:
        ntotal = idx.ntotal
        metric_type = idx.metric_type

        def search(self, q, k, params=None):
            if params is not None:
                raise RuntimeError("selector not supported")
            return idx.search(q, k)

        def reconstruct_batch(self, ids):
            return idx.reconstruct_batch(ids)

    stats = sf.ScopedSearchStats(strategy="subset")
    hits = sf.scoped_search(NoSelector(), QUERY, 6, {A_ID}, strategy="subset", stats=stats)
    assert [i for _, i in hits] == [A_ID]
    assert stats.fallback == "exact"


def test_adaptive_bound_then_subset_fallback():
    vecs, _ = _corpus()
    stats = sf.ScopedSearchStats(strategy="adaptive")
    hits = sf.scoped_search(_flat(vecs), QUERY, 1, {A_ID}, strategy="adaptive",
                            fetch_k=4, max_fetch=16, stats=stats)
    assert [i for _, i in hits] == [A_ID]
    assert stats.fallback == "subset"


def test_unknown_strategy_env_uses_default(monkeypatch):
    monkeypatch.setenv("RAG_SCOPED_FAISS_STRATEGY", "bogus")
    assert sf.strategy_from_env() == sf.DEFAULT_STRATEGY


def test_large_synthetic_corpus_recall_vs_oracle():
    rng = np.random.default_rng(1)
    n, d = 20000, 64
    vecs = rng.standard_normal((n, d)).astype("float32")
    idx = faiss.IndexFlatL2(d)
    idx.add(vecs)
    allowed = set(rng.choice(n, size=200, replace=False).tolist())
    q = rng.standard_normal((1, d)).astype("float32")
    oracle = [i for _, i in sf.scoped_search(idx, q, 10, allowed, strategy="exact")]
    for strat in ("adaptive", "subset"):
        got = [i for _, i in sf.scoped_search(idx, q, 10, allowed, strategy=strat)]
        assert got == oracle
    glob = [i for _, i in sf.scoped_search(idx, q, 10, allowed, strategy="global", fetch_k=50)]
    assert set(glob) <= allowed and len(glob) < 10  # A loses recall at a 1 % scope


# ---- HybridRetriever, LangChain store (production path) ----------------------

from langchain_core.embeddings import Embeddings


class _LookupEmbeddings(Embeddings):
    def __init__(self, table):
        self.table = table

    def embed_documents(self, texts):
        return [self.table[t].tolist() for t in texts]

    def embed_query(self, text):
        return self.table[text].tolist()


def _meta_file(tmp_path, stems, drop_meta_for=()):
    meta = {}
    for i, s in enumerate(stems):
        meta[str(i)] = {"text": f"chunk {i} of {s}", "source_stem": s}
    meta["__meta__"] = {"version": "1.1", "num_chunks": len(stems)}
    p = tmp_path / "index.json"
    p.write_text(json.dumps(meta), encoding="utf-8")
    return p


def _lc_store(vecs, stems, *, missing_meta=()):
    from langchain_community.vectorstores import FAISS

    table = {f"chunk {i} of {s}": vecs[i] for i, s in enumerate(stems)}
    table["the query"] = QUERY[0]
    emb = _LookupEmbeddings(table)
    pairs = [(f"chunk {i} of {s}", vecs[i].tolist()) for i, s in enumerate(stems)]
    metas = []
    for i, s in enumerate(stems):
        metas.append({"chunk_id": i} if i in missing_meta else {"chunk_id": i, "source_stem": s})
    return FAISS.from_embeddings(pairs, emb, metadatas=metas)


@pytest.fixture()
def lc_env(monkeypatch, tmp_path):
    monkeypatch.delenv("SKIP_MODEL_LOAD", raising=False)
    monkeypatch.setattr(hybrid, "_use_lc_vector_store", lambda: True)

    def make(vecs, stems, **kw):
        vs = _lc_store(vecs, stems, **kw)
        import app.domains.vectorstore.store as store
        monkeypatch.setattr(store, "load_vectorstore", lambda use_cache=True: vs)
        r = HybridRetriever(index_path=tmp_path / "index.faiss", meta_path=_meta_file(tmp_path, stems))
        return r, vs

    return make


def test_lc_doc_a_returned_doc_b_excluded(lc_env):
    vecs, stems = _corpus()
    r, _ = lc_env(vecs, stems)
    out = r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6)
    assert [c.chunk_id for c in out] == [A_ID]
    assert {c.video_stem for c in out} == {"doc_a_pdf"}


def test_lc_old_strategy_reproduces_ret01(lc_env, monkeypatch):
    monkeypatch.setenv("RAG_SCOPED_FAISS_STRATEGY", "global")
    vecs, stems = _corpus()
    r, _ = lc_env(vecs, stems)
    assert r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6) == []


def test_lc_multi_source_and_alias(lc_env):
    vecs, stems = _corpus()
    stems = [("doc_a_pdf_20240101_120000" if s == "doc_a_pdf" else s) for s in stems]
    r, _ = lc_env(vecs, stems)
    out = r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf", "doc_c.pdf"], top_k=6)
    got = {c.video_stem for c in out}
    assert "doc_b_pdf" not in got
    assert A_ID in [c.chunk_id for c in out]
    assert len(out) == 6


def test_lc_missing_metadata_is_not_in_scope(lc_env):
    vecs, stems = _corpus()
    r, _ = lc_env(vecs, stems, missing_meta={A_ID})
    assert r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6) == []


def test_lc_deleted_source_returns_nothing(lc_env):
    vecs, stems = _corpus()
    r, vs = lc_env(vecs, stems)
    vs.delete([vs.index_to_docstore_id[A_ID]])
    assert r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6) == []


def test_lc_unscoped_corpus_path_unchanged(lc_env):
    vecs, stems = _corpus()
    r, _ = lc_env(vecs, stems)
    out = r.retrieve_faiss_only("the query", selected_sources=None, top_k=6)
    assert {c.video_stem for c in out} == {"doc_b_pdf"}


def test_lc_snapshot_change_between_filter_and_map(lc_env, monkeypatch):
    """A store mutated after the allowed set was read must lose hits, never leak."""
    vecs, stems = _corpus()
    r, vs = lc_env(vecs, stems)
    real = sf.scoped_search

    def swap_then_search(index, qv, k, allowed, **kw):
        hits = real(index, qv, k, allowed, **kw)
        # Another writer re-points position A_ID at a Doc B document.
        b_doc_id = vs.index_to_docstore_id[0]
        vs.index_to_docstore_id[A_ID] = b_doc_id
        return hits

    monkeypatch.setattr(sf, "scoped_search", swap_then_search)
    out = r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6)
    assert all(c.video_stem == "doc_a_pdf" for c in out)
    assert out == []


def test_lc_concurrent_store_replacement_never_leaks(lc_env, monkeypatch):
    vecs, stems = _corpus()
    r, vs1 = lc_env(vecs, stems)
    stems2 = ["doc_b_pdf" if s == "doc_a_pdf" else s for s in stems]  # A removed in v2
    vs2 = _lc_store(vecs, stems2)
    import app.domains.vectorstore.store as store
    flip = {"n": 0}

    def load(use_cache=True):
        flip["n"] += 1
        return vs1 if flip["n"] % 2 else vs2

    monkeypatch.setattr(store, "load_vectorstore", load)
    bad = []

    def worker():
        for _ in range(25):
            for c in r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6):
                if c.video_stem != "doc_a_pdf":
                    bad.append(c.chunk_id)

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert bad == []


# ---- HybridRetriever, legacy IndexIDMap path ----------------------------------

def test_legacy_idmap_doc_a_returned(monkeypatch, tmp_path):
    monkeypatch.delenv("SKIP_MODEL_LOAD", raising=False)
    monkeypatch.setattr(hybrid, "_use_lc_vector_store", lambda: False)
    vecs, stems = _corpus()
    idx = faiss.IndexIDMap(faiss.IndexFlatL2(DIM))
    idx.add_with_ids(vecs, np.arange(len(vecs)).astype("int64"))
    faiss.write_index(idx, str(tmp_path / "index.faiss"))
    monkeypatch.setattr(hybrid, "encode_query_cached", lambda q, m: QUERY.copy())
    r = HybridRetriever(index_path=tmp_path / "index.faiss", meta_path=_meta_file(tmp_path, stems))
    out = r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6)
    assert [c.chunk_id for c in out] == [A_ID]
    scored = r.retrieve_scored("chunk", selected_sources=["doc_a.pdf"], top_k=6)
    assert {c.video_stem for c, _ in scored} == {"doc_a_pdf"}


# ---- independent review fixes (#300) -------------------------------------------

def _full_scan_oracle(vecs, ids, q, k, allowed, ip=False):
    """Ground truth that does not use scoped_faiss: score every vector, filter, sort."""
    if ip:
        s = vecs @ q[0]
        order = np.argsort(-s, kind="stable")
    else:
        s = ((vecs - q[0]) ** 2).sum(1)
        order = np.argsort(s, kind="stable")
    return [int(ids[j]) for j in order if int(ids[j]) in allowed][:k]


@pytest.mark.parametrize("kind", ["flat_l2", "flat_ip", "idmap_sparse"])
def test_strategies_match_independent_full_scan(kind):
    rng = np.random.default_rng(11)
    for _ in range(15):
        n, d = int(rng.integers(50, 400)), 16
        vecs = rng.standard_normal((n, d)).astype("float32")
        if kind == "flat_ip":
            idx = faiss.IndexFlatIP(d)
            idx.add(vecs)
            ids = np.arange(n)
        elif kind == "idmap_sparse":
            ids = (7 + 3 * np.arange(n) + rng.integers(0, 2, n).cumsum()).astype("int64")
            idx = faiss.IndexIDMap(faiss.IndexFlatL2(d))
            idx.add_with_ids(vecs, ids)
        else:
            idx = faiss.IndexFlatL2(d)
            idx.add(vecs)
            ids = np.arange(n)
        allowed = set(int(x) for x in rng.choice(ids, size=int(rng.integers(1, n)), replace=False))
        q = rng.standard_normal((1, d)).astype("float32")
        truth = _full_scan_oracle(vecs, ids, q, 8, allowed, ip=(kind == "flat_ip"))
        for strat in ("adaptive", "subset", "exact"):
            got = [i for _, i in sf.scoped_search(idx, q, 8, allowed, strategy=strat, fetch_k=10)]
            assert got == truth, (kind, strat)


def test_lc_stale_index_json_source_is_rechecked(lc_env, tmp_path):
    """Docstore says Doc A, index.json says Doc B for the same chunk id: not emitted."""
    vecs, stems = _corpus()
    r, _ = lc_env(vecs, stems)
    meta = json.loads(r.meta_path.read_text(encoding="utf-8"))
    meta[str(A_ID)]["source_stem"] = "doc_b_pdf"
    r.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    assert r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6) == []


def test_legacy_idmap_non_positional_chunk_ids(monkeypatch, tmp_path):
    monkeypatch.delenv("SKIP_MODEL_LOAD", raising=False)
    monkeypatch.setattr(hybrid, "_use_lc_vector_store", lambda: False)
    vecs, stems = _corpus()
    ids = (100 + 3 * np.arange(len(vecs))).astype("int64")
    idx = faiss.IndexIDMap(faiss.IndexFlatL2(DIM))
    idx.add_with_ids(vecs, ids)
    faiss.write_index(idx, str(tmp_path / "index.faiss"))
    meta = {str(int(ids[i])): {"text": f"chunk {i} of {s}", "source_stem": s} for i, s in enumerate(stems)}
    meta["__meta__"] = {"version": "1.1", "num_chunks": len(stems)}
    (tmp_path / "index.json").write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(hybrid, "encode_query_cached", lambda q, m: QUERY.copy())
    r = HybridRetriever(index_path=tmp_path / "index.faiss", meta_path=tmp_path / "index.json")
    out = r.retrieve_faiss_only("the query", selected_sources=["doc_a.pdf"], top_k=6)
    assert [c.chunk_id for c in out] == [int(ids[A_ID])]
