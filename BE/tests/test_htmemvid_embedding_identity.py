"""Actual FAISS write contracts; tiny fixtures only, no pretrained model calls."""
import json
from pathlib import Path

import faiss
import numpy as np
import pytest


@pytest.fixture
def setup_store(tmp_path, monkeypatch):
    from app.domains.vectorstore import store, chunk_text_store
    monkeypatch.setenv("SKIP_MODEL_LOAD", "1")
    monkeypatch.setenv("STORE_PREFIX_EMBEDDINGS", "0")
    monkeypatch.setattr(store, "INDEX_DIR", tmp_path)
    monkeypatch.setattr(store, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(store, "META_PATH", str(tmp_path / "index.json"))
    chunk_text_store.reset_cache()
    return store


def _files(root):
    return {p.name: p.read_bytes() for p in Path(root).iterdir() if p.is_file()}


@pytest.mark.parametrize("lc", [False, True])
def test_known_same_identity_preserved_mismatch_no_write(setup_store, monkeypatch, lc):
    store = setup_store
    monkeypatch.setenv("USE_LC_VECTOR_STORE", "1" if lc else "0")
    identity = store.embedding_identity()
    vectors = np.ones((1, 384), dtype="float32")
    store.append_to_index(["first"], embeddings=vectors, vector_identity=identity)
    assert store.index_identity() == identity
    store.append_to_index(["second"], embeddings=vectors, vector_identity=identity)
    assert store.index_identity() == identity
    assert faiss.read_index(store.INDEX_PATH).ntotal == 2
    before = _files(store.INDEX_DIR)
    for incompatible in (None, {**identity, "embedding_model_name":"same-dim-other"},
                         {**identity, "embedding_strategy":"same-dim-other"},
                         {"embedding_provider":"fixture"}):
        with pytest.raises(store.IndexIdentityMismatch):
            store.append_to_index(["reject"], embeddings=vectors, vector_identity=incompatible)
        assert _files(store.INDEX_DIR) == before


@pytest.mark.parametrize("lc", [False, True])
def test_historical_unknown_not_relabeled(setup_store, monkeypatch, lc):
    store = setup_store
    monkeypatch.setenv("USE_LC_VECTOR_STORE", "1" if lc else "0")
    vectors = np.ones((1, 384), dtype="float32")
    store.append_to_index(["legacy"], embeddings=vectors)
    meta = store.load_meta()
    meta["__meta__"]["embedding_model_name"] = "historical-name"
    Path(store.META_PATH).write_text(json.dumps(meta))
    before = store.index_identity()
    store.append_to_index(["new"], embeddings=vectors, vector_identity=store.embedding_identity())
    assert store.index_identity() == before
    assert not store.index_identity()["embedding_provider"]
    assert faiss.read_index(store.INDEX_PATH).ntotal == 2


@pytest.mark.parametrize("lc", [False, True])
def test_encoded_and_recomputed_vectors_record_actual_identity(setup_store, monkeypatch, lc):
    from app.domains.ingest.late_chunk import LateChunkEncoder
    from app.clients.llm_factory import LateChunkEmbeddings
    store = setup_store
    monkeypatch.setenv("USE_LC_VECTOR_STORE", "1" if lc else "0")
    monkeypatch.setenv("SKIP_MODEL_LOAD", "0")
    monkeypatch.setenv("LATE_CHUNKING", "1")
    monkeypatch.setenv("EMBEDDING_MODEL_NAME", "fixture-actual-model")
    # Real adapter class with deterministic synthetic encoder outputs; actual FAISS.
    encoder = LateChunkEncoder(model_name="fixture-actual-model")
    monkeypatch.setattr(encoder, "encode", lambda texts, **kw: np.ones((len(texts), 2), dtype="float32"))
    monkeypatch.setattr(encoder, "embed_query", lambda text: np.ones((1, 2), dtype="float32"))
    monkeypatch.setattr(store, "_require_embedding_model", lambda: encoder)
    monkeypatch.setattr(store, "get_embeddings", lambda: LateChunkEmbeddings(encoder))
    store.append_to_index(["new"])
    expected = {"embedding_provider":"local","embedding_model_name":"fixture-actual-model",
                "embedding_strategy":"mean_late"}
    assert store.index_identity() == expected
    store.append_to_index(["again"])
    assert store.index_identity() == expected
    # A true full rebuild recomputes all vectors; never preserve old guessed identity.
    meta = store.load_meta()
    meta["__meta__"] = {"embedding_model_name":"historical-name"}
    Path(store.META_PATH).write_text(json.dumps(meta))
    store.rebuild_chunk_index()
    assert store.index_identity() == expected
    assert faiss.read_index(store.INDEX_PATH).ntotal == 2

def test_known_lc_metadata_mismatch_not_hidden_by_warm_cache(setup_store, monkeypatch):
    store = setup_store
    monkeypatch.setenv("USE_LC_VECTOR_STORE", "1")
    identity = store.embedding_identity()
    store.append_to_index(["warm"], embeddings=np.ones((1, 384), dtype="float32"),
                          vector_identity=identity)
    monkeypatch.setattr(store, "_skip_faiss_in_ci", lambda: False)
    assert store.load_vectorstore(use_cache=True) is not None
    meta = store.load_meta()
    meta["__meta__"]["embedding_model_name"] = "different-same-dimensional-model"
    Path(store.META_PATH).write_text(json.dumps(meta))
    assert store.load_vectorstore(use_cache=True) is None
