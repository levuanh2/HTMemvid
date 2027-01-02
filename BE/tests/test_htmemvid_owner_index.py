"""Synthetic owner fixtures, real SQLite/FAISS and one actual QR video decode."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import faiss
import numpy as np
import pytest

from app.domains.auth.query_scope import (authorize_sources, build_query_scope, check_state_scope,
                                         recheck_scope_for_resume)
from app.domains.retrieval.owner_retriever import OwnerScopedRetriever
from app.domains.vectorstore.allowlist import AllowlistError, owner_grant
from app.domains.vectorstore.owner_index import read_owner_index, read_owned_texts, text_digest
from app.domains.vectorstore.rebuild import rebuild_owned_index
from app.domains.vectorstore.persistence import verify_manifest
from shared.interfaces.rag import AuthorizedScope


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def corpus(tmp_path):
    idx, videos = tmp_path / "index", tmp_path / "videos"
    idx.mkdir(); videos.mkdir()
    registry = idx / "source_registry.json"
    roster = {
        "id-a": {"source_stem": "doc_a", "user_id": "A", "status": "ready"},
        "id-b": {"source_stem": "doc_b", "user_id": "B", "status": "ready"},
        "id-unowned": {"source_stem": "unowned", "user_id": None, "status": "ready"},
        "id-pending": {"source_stem": "pending", "user_id": "A", "status": "processing"},
    }
    _write(registry, roster)
    rows = {"__meta__": {"vector_backend": "raw_faiss"},
            "101": {"source_stem": "doc_a", "source_id": "id-a", "text": "alpha owned"},
            "105": {"source_stem": "doc_a", "source_id": "id-a", "text": "alpha second"},
            "204": {"source_stem": "doc_b", "source_id": "id-b", "text": "foreign beta"},
            "205": {"source_stem": "doc_a", "source_id": "id-b", "text": "foreign misbound"},
            "206": {"source_stem": "doc_a", "text": "unbound legacy"},
            "302": {"source_stem": "unowned", "source_id": "id-unowned", "text": "anonymous"},
            "303": {"source_stem": "pending", "source_id": "id-pending", "text": "unfinished"}}
    _write(idx / "index.json", rows)
    index = faiss.IndexIDMap(faiss.IndexFlatL2(2))
    ids = [101, 105, 204, 205, 206, 302, 303]
    index.add_with_ids(np.array([[5,0],[6,0],[0,0],[0,0],[0,0],[0,0],[0,0]], dtype="float32"), np.array(ids, dtype="int64"))
    faiss.write_index(index, str(idx / "index.faiss"))
    return {"root": tmp_path, "idx": idx, "videos": videos, "registry": registry, "roster": roster, "rows": rows}


def _retr(c, user="A", **kw):
    return OwnerScopedRetriever(registry_path=c["registry"], index_dir=c["idx"],
        video_root=c["videos"], user_id=user, query_vector=kw.pop("query_vector", lambda q: [0,0]), **kw)


def _snapshot(c, user="A", sources=None):
    return read_owner_index(registry_path=c["registry"], index_dir=c["idx"],
            video_root=c["videos"], user_id=user, requested_sources=sources)


def test_owned_ranks_inside_scope_and_excludes_foreign_unbound_and_pending(corpus):
    r = _retr(corpus)
    assert [c.chunk_id for c in r.retrieve_faiss_only("alpha")] == [101,105]
    assert {c.chunk_id for c in r.retrieve_bm25_only("alpha")} == {101,105}
    assert {c.chunk_id for c in r.retrieve("alpha")} == {101,105}
    assert {c.chunk_id for c in _retr(corpus, "B").retrieve("beta")} == {204}


@pytest.mark.parametrize("user", [None, "", "public"])
def test_no_public_scope_and_no_embedding_call(corpus, user):
    calls=[]
    with pytest.raises(AllowlistError, match="authentication_required"):
        _retr(corpus,user,query_vector=lambda q: calls.append(q)).retrieve("alpha")
    assert calls == []


def test_empty_owned_scope_never_means_global(corpus):
    calls=[]
    assert _retr(corpus,"C",query_vector=lambda q: calls.append(q)).retrieve("alpha") == []
    assert calls == []


@pytest.mark.parametrize("sources", [["doc_b"], ["doc_a", "doc_b"], ["unowned"], ["pending"], [""]])
def test_forbidden_or_invalid_selection_fails_closed(corpus, sources):
    with pytest.raises(AllowlistError):
        _retr(corpus).retrieve("alpha", selected_sources=sources)


def test_canonical_collision_denied_even_if_owned_row_ready(corpus):
    corpus["roster"]["collision"] = {"source_stem": "doc_a", "user_id": "B", "status": "deleted"}
    _write(corpus["registry"], corpus["roster"])
    assert _retr(corpus).retrieve("alpha") == []
    with pytest.raises(AllowlistError, match="forbidden_source"):
        _retr(corpus).retrieve("alpha", selected_sources=["doc_a"])


def test_duplicate_json_key_is_not_last_write_wins(corpus):
    corpus["registry"].write_text('{"id-a": {}, "id-a": {}}')
    with pytest.raises(AllowlistError, match="duplicate_json_key"):
        _snapshot(corpus)


def test_scope_revocation_during_embedding_discards_all_results(corpus):
    def encode(q):
        corpus["roster"]["id-a"]["user_id"] = "B"
        _write(corpus["registry"], corpus["roster"])
        return [0,0]
    with pytest.raises(AllowlistError, match="scope_or_index_changed"):
        _retr(corpus, query_vector=encode).retrieve("alpha")


def test_sqlite_cache_requires_matching_digest_and_falls_back_inline(corpus):
    corpus["rows"]["101"]["text_sha256"] = text_digest("alpha owned")
    _write(corpus["idx"] / "index.json", corpus["rows"])
    with closing(sqlite3.connect(corpus["idx"] / "chunks.sqlite")) as db:
        db.execute("CREATE TABLE chunks (chunk_id INTEGER PRIMARY KEY, text TEXT)")
        db.executemany("INSERT INTO chunks VALUES(?,?)", [(101,"foreign stale"),(105,"foreign unbound")])
        db.commit()
    assert read_owned_texts(_snapshot(corpus)) == {101:"alpha owned",105:"alpha second"}


def test_qr_pointer_outside_root_refused_before_decode(corpus):
    outside = corpus["root"] / "doc_a_20261231_123456.mp4"
    outside.write_bytes(b"not video")
    corpus["rows"]["101"] = {"source_stem":"doc_a","source_id":"id-a","video":str(outside),"frame_index":0}
    _write(corpus["idx"] / "index.json", corpus["rows"])
    calls=[]
    with pytest.raises(AllowlistError, match="untrusted_qr_pointer"):
        read_owned_texts(_snapshot(corpus), decode_frame=lambda *a: calls.append(a))
    assert calls == []


def _qr_video(corpus, monkeypatch, text="alpha QR"):
    import qrcode
    from app.domains.ingest import video_utils
    monkeypatch.setattr(video_utils, "VIDEOS_DIR", str(corpus["videos"]))
    pix = np.asarray(qrcode.make(text).convert("RGB"))
    video = Path(video_utils.save_qr_frames_to_video([pix], prefix="doc_a"))
    assert video_utils.decode_frame(str(video),0) == text
    corpus["rows"]["101"] = {"source_stem":"doc_a","source_id":"id-a","video":str(video),"frame_index":0,
                              "text_sha256":text_digest(text)}
    _write(corpus["idx"] / "index.json", corpus["rows"])
    return video


def test_real_qr_recovery_even_if_derived_sqlite_stale(corpus, monkeypatch):
    _qr_video(corpus, monkeypatch)
    with closing(sqlite3.connect(corpus["idx"] / "chunks.sqlite")) as db:
        db.execute("CREATE TABLE chunks (chunk_id INTEGER PRIMARY KEY,text TEXT)")
        db.execute("INSERT INTO chunks VALUES(101,'foreign stale')"); db.commit()
    out = _retr(corpus).retrieve("alpha")
    assert {c.chunk_id:c.text for c in out}[101] == "alpha QR"


def test_rebuild_local_owner_snapshot_keeps_ids_videos_and_manifest(corpus, monkeypatch):
    video = _qr_video(corpus, monkeypatch)
    dest=corpus["root"] / "new-owner-snapshot"
    manifest = rebuild_owned_index(registry_path=corpus["registry"], index_dir=corpus["idx"],
        video_root=corpus["videos"], user_id="A", destination=dest,
        embed=lambda texts: [[2,0] for _ in texts], embedding_identity={
            "embedding_provider":"fixture","embedding_model_name":"synthetic-2d","embedding_strategy":"encode"})
    assert manifest["chunk_ids"] == [101,105]
    assert verify_manifest(dest, owner_id="A") == manifest
    assert (dest / "videos" / video.name).read_bytes() == video.read_bytes()
    data=json.loads((dest / "index.json").read_text())
    assert set(data)-{"__meta__"} == {"101","105"}
    assert "text" not in data["101"] and data["101"]["frame_index"] == 0
    # Restored, isolated research copy only; verified owner roster and same IDs.
    r=OwnerScopedRetriever(registry_path=dest / "source_registry.json",index_dir=dest,
         video_root=dest,user_id="A",query_vector=lambda q:[0,0],
         expected_embedding_identity=manifest["embedding_identity"])
    assert {c.chunk_id:c.text for c in r.retrieve("alpha")} == {101:"alpha QR",105:"alpha second"}
    with pytest.raises(AllowlistError,match="embedding_identity_mismatch"):
        OwnerScopedRetriever(registry_path=dest / "source_registry.json",index_dir=dest,
         video_root=dest,user_id="A",query_vector=lambda q:[0,0]).retrieve("alpha")
    with pytest.raises(AllowlistError): verify_manifest(dest, owner_id="B")
    with pytest.raises(AllowlistError, match="destination_must_be_fresh"):
        rebuild_owned_index(registry_path=corpus["registry"], index_dir=corpus["idx"],
            video_root=corpus["videos"], user_id="A", destination=dest, embed=lambda texts: [],
            embedding_identity={"embedding_provider":"fixture","embedding_model_name":"synthetic-2d","embedding_strategy":"encode"})
    (dest / "index.json").write_text("{}")
    with pytest.raises(AllowlistError, match="snapshot_manifest_mismatch"):
        verify_manifest(dest, owner_id="A")


def test_strict_route_contract_and_resume(corpus):
    scope, grant = authorize_sources(corpus["registry"], user_id="A", raw_sources=[])
    assert scope.source_stems == grant.stems == ("doc_a",)
    state={"authorized_scope":scope.to_dict(),"cache_scope":"A","selected_sources":["doc_a"]}
    assert check_state_scope(state,auth_required=True)[1] is None
    assert check_state_scope({**state,"selected_sources":[]},auth_required=True)[1] == "scope_expanded_to_corpus"
    public=AuthorizedScope.from_authorized(None,[],all_sources=True,auth_protected=False)
    assert check_state_scope({**state,"authorized_scope":public.to_dict()},auth_required=False)[1] == "scope_invalid"
    assert recheck_scope_for_resume(scope.to_dict(),user_id="A",owned=[],evidence_stems=[],auth_protected=True)=="scope_revoked"
    with pytest.raises(ValueError): build_query_scope(user_id=None,raw_sources=[],resolved_sources=[],auth_protected=False)


def test_read_only_override_preserves_qr_and_refuses_writes(corpus, monkeypatch):
    from app.domains.vectorstore import store, chunk_text_store
    _qr_video(corpus, monkeypatch)
    frozen=corpus["root"] / "frozen"; frozen.mkdir()
    (frozen / "index.json").write_text(json.dumps({"101":{"text":"frozen inline"}}))
    with store.read_only_index_override(frozen):
        assert chunk_text_store.get_text(101) == "frozen inline"
        assert not (frozen / "chunks.sqlite").exists()
        with pytest.raises(RuntimeError, match="read-only"):
            chunk_text_store.put_many([(101,"x")])
        with pytest.raises(RuntimeError, match="read-only"):
            chunk_text_store.rebuild_from_videos()
        with pytest.raises(RuntimeError, match="read-only"):
            store.append_to_index(["x"], embeddings=np.ones((1,2)))
        # Delete paths added with the QR review merge (delete-source, rebuild cleanup).
        with pytest.raises(RuntimeError, match="read-only"):
            chunk_text_store.delete_many([101])
        with pytest.raises(RuntimeError, match="read-only"):
            chunk_text_store.delete_except([])
    assert not (frozen / "chunks.sqlite").exists()


def test_lc_position_mapping_has_owner_source_id_guard(corpus):
    from langchain_core.embeddings import Embeddings
    from langchain_community.vectorstores import FAISS

    class Emb(Embeddings):
        def embed_query(self, text): return [0.,0.]
        def embed_documents(self, texts): return [[0.,0.] for _ in texts]

    # Closest document falsely claims owner's stem and chunk id. Only exact source
    # id/stem pairs with current allowed IDs may participate in the search.
    vs = FAISS.from_embeddings([("poison",[0.,0.]),("owned",[4.,0.]),("owned2",[5.,0.])], Emb(),
        metadatas=[{"chunk_id":101,"source_id":"id-b","source_stem":"doc_a"},
                   {"chunk_id":101,"source_id":"id-a","source_stem":"doc_a"},
                   {"chunk_id":105,"source_id":"id-a","source_stem":"doc_a"}])
    vs.save_local(str(corpus["idx"]))
    corpus["rows"]["__meta__"]["vector_backend"]="langchain_faiss"
    _write(corpus["idx"] / "index.json", corpus["rows"])
    result=_retr(corpus, lc_loader=lambda path:vs).retrieve_faiss_only("alpha",top_k=2)
    assert [c.chunk_id for c in result] == [101,105]
    assert [c.text for c in result] == ["alpha owned","alpha second"]  # never docstore text


def test_raw_backend_cannot_reinterpret_plain_positional_vectors(corpus):
    index=faiss.IndexFlatL2(2)
    index.add(np.zeros((2,2),dtype="float32"))
    faiss.write_index(index,str(corpus["idx"] / "index.faiss"))
    with pytest.raises(AllowlistError,match="unbound_vector_positions"):
        _retr(corpus).retrieve_faiss_only("alpha")


def test_mismatched_append_refuses_without_overwriting_existing_index(corpus, monkeypatch):
    from app.domains.vectorstore import store
    monkeypatch.setattr(store,"INDEX_DIR",corpus["idx"])
    monkeypatch.setattr(store,"META_PATH",str(corpus["idx"] / "index.json"))
    monkeypatch.setattr(store,"INDEX_PATH",str(corpus["idx"] / "index.faiss"))
    monkeypatch.setenv("USE_LC_VECTOR_STORE","0")
    before=Path(store.INDEX_PATH).read_bytes()
    with pytest.raises(store.IndexIdentityMismatch,match="dimension_mismatch"):
        store.append_to_index(["new"],embeddings=np.ones((1,3),dtype="float32"))
    assert Path(store.INDEX_PATH).read_bytes()==before


def test_read_only_overrides_thread_local_and_nonmutating(corpus):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.domains.vectorstore import store, chunk_text_store
    dirs=[corpus["root"] / name for name in ("snapshot-a","snapshot-b")]
    for p in dirs:
        p.mkdir(); _write(p / "index.json",{"101":{"text":p.name}})
    barrier=Barrier(2)
    def read(path):
        with store.read_only_index_override(path):
            barrier.wait(timeout=3)
            return [chunk_text_store.get_text(101) for _ in range(10)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(read,dirs))
    assert results == [[p.name]*10 for p in dirs]
    assert all(not (p / "chunks.sqlite").exists() for p in dirs)


def test_route_grant_cannot_be_replayed_after_same_stem_reassigned(corpus):
    scope, grant = authorize_sources(corpus["registry"], user_id="A", raw_sources=["doc_a"])
    del corpus["roster"]["id-a"]
    corpus["roster"]["id-new"] = {"source_stem":"doc_a","user_id":"A","status":"ready"}
    _write(corpus["registry"], corpus["roster"])
    with pytest.raises(AllowlistError, match="scope_grant_changed"):
        _retr(corpus,expected_grant=grant).retrieve("alpha",selected_sources=list(scope.source_stems))


def test_restored_video_row_recovers_without_derived_sqlite(corpus, monkeypatch):
    # Initial source has only the QR pointer/digest for this row; no inline text.
    video = _qr_video(corpus, monkeypatch, text="alpha QR independent recovery")
    dest = corpus["root"] / "restored"
    identity = {"embedding_provider":"fixture","embedding_model_name":"synthetic-2d",
                "embedding_strategy":"encode"}
    rebuild_owned_index(registry_path=corpus["registry"], index_dir=corpus["idx"],
        video_root=corpus["videos"], user_id="A", destination=dest,
        embed=lambda texts: [[2,0] for _ in texts], embedding_identity=identity)
    verify_manifest(dest, owner_id="A")
    # Deliberately damage only disposable derived cache, never the original snapshot.
    (dest / "chunks.sqlite").unlink()
    with pytest.raises(AllowlistError, match="snapshot_manifest_mismatch"):
        verify_manifest(dest, owner_id="A")
    snap = read_owner_index(registry_path=dest / "source_registry.json", index_dir=dest,
        video_root=dest, user_id="A")
    from app.domains.ingest import video_utils
    calls = []
    def actual_decode(path, frame):
        calls.append((Path(path), frame))
        return video_utils.decode_frame(path, frame)
    assert read_owned_texts(snap, decode_frame=actual_decode)[101] == "alpha QR independent recovery"
    assert calls == [(dest / "videos" / video.name, 0)]
    assert not (dest / "chunks.sqlite").exists()
    # Removing/corrupting video must not quietly fall back to any other source.
    (dest / "videos" / video.name).write_bytes(b"not a video")
    with pytest.raises(AllowlistError, match="owned_chunk_text_unavailable"):
        read_owned_texts(snap, decode_frame=actual_decode)


def test_lc_append_rebuild_preserves_owner_mapping_without_inventing_legacy_ids(tmp_path, monkeypatch):
    """Ordinary LC append -> rebuild must still return the same authorized chunk IDs."""
    from app.domains.vectorstore import store, chunk_text_store
    from langchain_core.embeddings.fake import FakeEmbeddings

    class DeterministicFixture(FakeEmbeddings):
        def embed_documents(self, texts):
            return [[float(i + 1)] + [0.] * 383 for i, _ in enumerate(texts)]

        def embed_query(self, text):
            return [1.] + [0.] * 383

    index_dir = tmp_path / "index"
    index_dir.mkdir()
    monkeypatch.setenv("USE_LC_VECTOR_STORE", "1")
    monkeypatch.setenv("SKIP_MODEL_LOAD", "1")
    monkeypatch.setenv("STORE_PREFIX_EMBEDDINGS", "0")
    monkeypatch.setattr(store, "INDEX_DIR", index_dir)
    monkeypatch.setattr(store, "INDEX_PATH", str(index_dir / "index.faiss"))
    monkeypatch.setattr(store, "META_PATH", str(index_dir / "index.json"))
    monkeypatch.setattr(store, "_skip_faiss_in_ci", lambda: False)
    fixture = DeterministicFixture(size=384)
    monkeypatch.setattr(store, "get_embeddings", lambda: fixture)
    chunk_text_store.reset_cache()

    rows = [
        {"source_id": "id-a", "source_stem": "doc_a"},
        {"source_id": "id-b", "source_stem": "doc_b"},
        {"source_stem": "doc_a"},  # no source ID; never infer it from the filename
        {"source_id": "id-b", "source_stem": "doc_a"},  # misbound
        {"source_id": "id-a"},  # no stem; never infer it from the registry
    ]
    texts = ["alpha owned", "beta foreign", "unbound stem", "misbound", "unbound id"]
    identity = store.embedding_identity()
    vectors = np.asarray(fixture.embed_documents(texts), dtype="float32")
    ids = store.append_to_index(texts, custom_metadata=rows, embeddings=vectors,
                                vector_identity=identity)
    assert ids == [0, 1, 2, 3, 4]
    roster = index_dir / "source_registry.json"
    _write(roster, {"id-a": {"source_stem": "doc_a", "user_id": "A", "status": "ready"},
                    "id-b": {"source_stem": "doc_b", "user_id": "B", "status": "ready"}})

    def assert_retrieval_contract():
        vs = store.load_vectorstore()
        assert vs is not None and vs.index.ntotal == len(ids)
        actual = {doc.metadata["chunk_id"]: doc.metadata for doc in vs.docstore._dict.values()}
        for cid, expected in enumerate(rows):
            assert {k: actual[cid][k] for k in ("source_id", "source_stem")
                    if k in actual[cid]} == expected
        for owner, stem, expected_id in (("A", "doc_a", 0), ("B", "doc_b", 1)):
            retriever = OwnerScopedRetriever(registry_path=roster, index_dir=index_dir,
                video_root=tmp_path, user_id=owner, query_vector=fixture.embed_query,
                expected_embedding_identity=identity, lc_loader=lambda path: vs)
            result = retriever.retrieve_faiss_only("alpha", selected_sources=[stem], top_k=5)
            assert [(c.chunk_id, c.text) for c in result] == [(expected_id, texts[expected_id])]
        assert store.index_identity() == identity

    assert_retrieval_contract()
    store.rebuild_lc_index_from_meta(store.load_meta())
    assert_retrieval_contract()
    # The public recompute wrapper must retain the same mapping too.
    store.rebuild_chunk_index()
    assert_retrieval_contract()


def _two_frame_video(corpus, monkeypatch):
    from app.domains.ingest import chunk_processor, video_utils
    monkeypatch.setattr(video_utils, "VIDEOS_DIR", str(corpus["videos"]))
    path, entries = chunk_processor.process_and_store_chunks(["alpha one", "alpha two"], "doc_a",
                                                             "2027-01-02T00:00:00")
    assert video_utils.decode_frame(path, 1) == "alpha two"
    return path, entries


def test_owner_adapter_refuses_another_chunks_frame_by_qr_checksum(corpus, monkeypatch):
    """QR-PD-010 port composition: a pointer that lands on another chunk's frame (re-encoded
    video) must not be accepted for a row with no text digest; its QR checksum decides."""
    path, entries = _two_frame_video(corpus, monkeypatch)
    corpus["rows"]["101"] = {"source_stem": "doc_a", "source_id": "id-a", "video": path,
                             "frame_index": 1, "qr_checksum": entries[0]["qr_checksum"]}
    _write(corpus["idx"] / "index.json", corpus["rows"])
    with pytest.raises(AllowlistError, match="owned_chunk_text_unavailable"):
        read_owned_texts(_snapshot(corpus))
    corpus["rows"]["101"]["frame_index"] = 0
    _write(corpus["idx"] / "index.json", corpus["rows"])
    assert read_owned_texts(_snapshot(corpus))[101] == "alpha one"


def test_owned_rebuild_keeps_the_qr_checksum(corpus, monkeypatch, tmp_path):
    path, entries = _two_frame_video(corpus, monkeypatch)
    corpus["rows"]["101"] = {"source_stem": "doc_a", "source_id": "id-a", "video": path,
                             "frame_index": 0, "qr_checksum": entries[0]["qr_checksum"]}
    _write(corpus["idx"] / "index.json", corpus["rows"])
    from app.domains.vectorstore.rebuild import rebuild_owned_index
    dest = tmp_path / "owned"
    identity = {"embedding_provider": "fixture", "embedding_model_name": "f", "embedding_strategy": "s"}
    rebuild_owned_index(registry_path=corpus["registry"], index_dir=corpus["idx"],
        video_root=corpus["videos"], user_id="A", destination=dest,
        embed=lambda texts: [[2, 0] for _ in texts], embedding_identity=identity)
    meta = json.loads((dest / "index.json").read_text(encoding="utf-8"))
    assert meta["101"]["qr_checksum"] == entries[0]["qr_checksum"]


def test_decode_cache_is_keyed_by_the_rows_checksum(corpus, monkeypatch):
    """Two rows pointing at one frame: the cached text of the first must not serve the
    second, whose checksum belongs to another chunk."""
    from app.domains.vectorstore import store, chunk_text_store as cts
    path, entries = _two_frame_video(corpus, monkeypatch)
    meta = {"1": {"video": path, "frame_index": 0, "qr_checksum": entries[0]["qr_checksum"]},
            "2": {"video": path, "frame_index": 0, "qr_checksum": entries[1]["qr_checksum"]}}
    monkeypatch.setattr(store, "load_meta", lambda: meta)
    cts._decode_cache.clear()
    try:
        assert cts._from_inline_or_video(1) == "alpha one"
        assert cts._from_inline_or_video(2) is None
    finally:
        cts._decode_cache.clear()


def test_owned_rebuild_keeps_headings_part_order_and_logical_frame(corpus, monkeypatch, tmp_path):
    """The private owner copy is a rebuild input too: without headings, part order and the
    logical frame, the mind map loses its sections and a later /rebuild-index renumbers ids."""
    path, entries = _two_frame_video(corpus, monkeypatch)
    structure = {"heading_path": "Chương 1 > 1.2", "parent_id": "3", "sub_order": 2,
                 "total_parts": 2, "is_subchunk": True, "qr_frame": 0}
    corpus["rows"]["101"] = {"source_stem": "doc_a", "source_id": "id-a", "video": path,
                             "frame_index": 0, "qr_checksum": entries[0]["qr_checksum"], **structure}
    corpus["rows"]["105"]["heading_path"] = "Chương 1 > 1.3"
    _write(corpus["idx"] / "index.json", corpus["rows"])
    from app.domains.vectorstore.rebuild import rebuild_owned_index
    dest = tmp_path / "owned"
    identity = {"embedding_provider": "fixture", "embedding_model_name": "f", "embedding_strategy": "s"}
    rebuild_owned_index(registry_path=corpus["registry"], index_dir=corpus["idx"],
        video_root=corpus["videos"], user_id="A", destination=dest,
        embed=lambda texts: [[2, 0] for _ in texts], embedding_identity=identity)
    meta = json.loads((dest / "index.json").read_text(encoding="utf-8"))
    assert {k: meta["101"][k] for k in structure} == structure
    assert meta["105"]["heading_path"] == "Chương 1 > 1.3" and "qr_frame" not in meta["105"]


def test_structure_values_of_another_shape_are_left_out(corpus):
    corpus["rows"]["101"].update(sub_order={"not": "scalar"}, heading_path="Mục 1")
    _write(corpus["idx"] / "index.json", corpus["rows"])
    row = next(r for r in _snapshot(corpus).chunks if r.chunk_id == 101)
    assert dict(row.structure) == {"heading_path": "Mục 1"}
