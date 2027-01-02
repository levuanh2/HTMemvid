"""Review 01/01/2027 (four high-severity QR/mind-map defects), real QR frames and real MP4.

1. mind map: covered in test_mindmap_input_collector.py (parts grouped by (stem, parent_id)).
2. rebuild from video dropped source_id/source_stem/heading_path/frame_index and renumbered ids.
3. a source deleted after a rebuild came back on the next rebuild (video kept), and deleting a
   source left its text in chunks.sqlite.
4. QR version 21 frames are often unreadable by OpenCV even uncompressed.
Only append_to_index is stubbed in the rebuild tests.
"""
import json
import random
from pathlib import Path

import pytest

cv2 = pytest.importorskip("cv2")
pytest.importorskip("qrcode")

import app.domains.ingest.chunk_processor as cp  # noqa: E402
import app.domains.ingest.video_utils as vu  # noqa: E402
import app.scripts.rebuild_index_from_video as rb  # noqa: E402

VI = ("Hệ thống MemVidX lưu tri thức dưới dạng video mã QR. Mỗi đoạn thành một khung hình. "
      "Khi khôi phục, hệ thống đọc lại từng khung và kiểm tra mã băm. ")


@pytest.fixture
def env(tmp_path, monkeypatch):
    import app.domains.vectorstore.chunk_text_store as cts
    import app.domains.vectorstore.store as store
    vdir, idir = tmp_path / "videos", tmp_path / "index"
    vdir.mkdir()
    idir.mkdir()
    monkeypatch.setattr(vu, "VIDEOS_DIR", str(vdir))
    monkeypatch.setattr(store, "_load_meta", lambda: {})
    monkeypatch.setattr(store, "INDEX_DIR", idir)
    # Other suites reassign store.META_PATH without monkeypatch; chunk_text_store.iter_all on the
    # port line also yields inline text from index.json, so pin it to this test's index.
    monkeypatch.setattr(store, "META_PATH", str(idir / "index.json"), raising=False)
    monkeypatch.setenv("VIDEO_DIR", str(vdir))
    monkeypatch.setenv("INDEX_DIR", str(idir))
    cts.reset_cache()
    captured = {}

    def _fake_append(chunks, video_name, custom_metadata, batch_size, ids=None):
        captured.update(chunks=list(chunks), meta=list(custom_metadata), ids=ids)
    monkeypatch.setattr(rb, "append_to_index", _fake_append)
    yield vdir, idir, captured
    cts.reset_cache()


def _ingest_like_rows(chunks, source_id="s1", filename="bai_giang.md", headings=None):
    """process_and_store_chunks + the metadata ingest_graph.embed_index_node writes."""
    video_name = filename.replace(".", "_")
    path, entries = cp.process_and_store_chunks(chunks, video_name, "2027-01-01T00:00:00")
    rows = {}
    for cid, e in enumerate(entries):
        rows[str(cid)] = {
            "parent_id": e["parent_id"], "sub_order": e["sub_order"], "total_parts": e["total_parts"],
            "is_subchunk": e["is_subchunk"], "source_stem": "bai_giang_md", "source_id": source_id,
            "video": path, "frame_index": e["frame_index"], "category": "general",
            "heading_path": (headings or {}).get(e["chunk_index"], f"H{e['chunk_index']}"),
        }
    return path, entries, rows


def test_rebuild_keeps_chunk_ids_and_metadata_from_existing_index(env):
    vdir, idir, captured = env
    chunks = ["Đoạn ngắn một.", VI * 30, "Đoạn ngắn cuối."]  # middle chunk splits into parts
    path, entries, rows = _ingest_like_rows(chunks)
    # Ids from an index that has seen earlier deletions (not 0..n-1).
    rows = {str(int(k) + 40): v for k, v in rows.items()}
    (idir / "index.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    out = rb.rebuild_faiss_index_from_videos()

    assert out["status"] == "ok" and out["num_restored_ids"] == len(entries)
    assert captured["ids"] == [int(k) for k in rows]
    assert captured["chunks"] == [e["text"] for e in entries]
    for md, (k, row) in zip(captured["meta"], rows.items()):
        for field in ("source_id", "source_stem", "heading_path", "frame_index", "parent_id", "category"):
            assert md[field] == row[field], field
        assert Path(md["video"]).name == Path(path).name and Path(md["video"]).is_file()


def test_rebuild_without_index_points_to_real_video_and_registry_identity(env):
    vdir, idir, captured = env
    path, _entries, _rows = _ingest_like_rows(["Một đoạn.", "Hai đoạn."])
    (idir / "source_registry.json").write_text(json.dumps(
        {"s1": {"source_stem": "bai_giang_md", "filename": "bai_giang.md", "user_id": "u"}}))

    rb.rebuild_faiss_index_from_videos()

    for md in captured["meta"]:
        assert md["video"] == str(vdir / Path(path).name)
        assert md["source_id"] == "s1" and md["source_stem"] == "bai_giang_md"
        assert "frame_index" not in md  # merged rows keep their text inline


def test_rebuild_drops_stale_chunk_texts(env):
    import app.domains.vectorstore.chunk_text_store as cts
    vdir, idir, captured = env
    _path, entries, rows = _ingest_like_rows(["Một.", "Hai."])
    (idir / "index.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    cts.put_many([(0, "Một."), (1, "Hai."), (7, "văn bản của tài liệu đã xoá")])

    rb.rebuild_faiss_index_from_videos()

    assert dict(cts.iter_all()) == {0: "Một.", 1: "Hai."}


def test_delete_chunks_by_source_removes_chunk_texts(tmp_path, monkeypatch):
    import app.domains.vectorstore.chunk_text_store as cts
    import app.domains.vectorstore.store as store
    monkeypatch.setenv("SKIP_MODEL_LOAD", "1")
    monkeypatch.setattr(store, "INDEX_DIR", tmp_path)
    monkeypatch.setattr(store, "META_PATH", str(tmp_path / "index.json"))
    monkeypatch.setattr(store, "INDEX_PATH", str(tmp_path / "index.faiss"))
    cts.reset_cache()
    (tmp_path / "index.json").write_text(json.dumps({
        "0": {"video": "a_md_20270101_000000.mp4", "frame_index": 0},
        "1": {"video": "b_md_20270101_000000.mp4", "frame_index": 0},
    }))
    cts.put_many([(0, "bí mật của a"), (1, "nội dung b")])
    try:
        assert store.delete_chunks_by_source("a_md") == 1
        assert dict(cts.iter_all()) == {1: "nội dung b"}
    finally:
        cts.reset_cache()


def test_delete_source_after_legacy_rebuild_removes_the_video(client, tmp_path, monkeypatch):
    import app.main as be_main
    vdir = tmp_path / "videos"
    vdir.mkdir()
    (vdir / "bai_md_20270101_000000.mp4").write_bytes(b"x" * 2048)
    (vdir / "bai2_md_20270101_000000.mp4").write_bytes(b"x" * 2048)
    meta_path = tmp_path / "index.json"
    # Row shape written by the old rebuild: `video` is the document name, not the mp4 path.
    meta_path.write_text(json.dumps({"0": {"video": "bai_md", "text": "t", "parent_id": "0"}}))
    monkeypatch.setattr(be_main, "INDEX_META_JSON_PATH", meta_path)
    monkeypatch.setattr(be_main, "VIDEOS_DIR", str(vdir))
    monkeypatch.setattr(be_main, "delete_source_from_index", lambda name: None)

    r = client.post("/delete-source", json={"video": "bai.md"})

    assert r.status_code == 200
    assert sorted(p.name for p in vdir.iterdir()) == ["bai2_md_20270101_000000.mp4"]


def _payload_for_version(version):
    import qrcode
    rnd = random.Random(version)
    words = VI.split()
    for n in range(700, 1000, 3):
        s = ""
        while len(s.encode()) < n:
            s += rnd.choice(words) + " "
        text = s.encode()[:n].decode("utf-8", "ignore")
        payload = cp._make_metadata_string("1", 1, 1, "doc", "ts", vu.qr_checksum(text)) + " " + text
        q = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=10, border=4)
        q.add_data(payload)
        q.make(fit=True)
        if q.version == version:
            return payload, text
    raise AssertionError("no payload for version")


def test_qr_frame_never_uses_version_21_and_reads_back():
    payload, text = _payload_for_version(21)
    frame, ok = cp._create_qr_frame(payload)
    assert ok
    _meta, body = vu._decode_frame_payload(frame, vu._detectors())
    assert body == text


def test_paragraphs_in_the_version_21_range_survive_mp4(env):
    vdir, _idir, _captured = env
    rnd = random.Random(21)
    words = VI.split()
    chunks = []
    for _ in range(24):  # text sizes whose payload lands in QR version 21
        n = rnd.randint(690, 760)
        s = ""
        while len(s.encode()) < n:
            s += rnd.choice(words) + " "
        chunks.append(s.encode()[:n].decode("utf-8", "ignore"))
    path, entries = cp.process_and_store_chunks(chunks, "v21", "2027-01-01T00:00:00")
    decoded = vu.decode_video_qr_payloads(path)
    assert [b for _i, _m, b in decoded] == [e["text"] for e in entries]


# ---------------- QR-PD-008: pointers must address the PHYSICAL frame ----------------

def _fmt2(pid, text, frame, frames):
    head = cp._make_metadata_string(pid, 1, 1, "doc_md", "2027-01-01", cp._compute_checksum(text),
                                    frame=frame, frames=frames, fmt=cp.QR_PAYLOAD_FORMAT)
    return head + " " + text


def _legacy_payload(pid, order, total, text):
    return cp._make_metadata_string(pid, order, total, "doc_md", "2027-01-01",
                                    cp._compute_checksum(text)) + " " + text


def _video(payloads, name="dup"):
    frames = []
    for p in payloads:
        f, ok = cp._create_qr_frame(p)
        assert ok
        frames.append(f)
    return vu.save_qr_frames_to_video(frames, prefix=name)


def _old_index(idir, path, rows):
    (idir / "index.json").write_text(json.dumps({
        str(cid): {"video": path, "frame_index": fi, "source_id": "s1", "source_stem": "doc_md",
                   "heading_path": f"H{fi}"} for cid, fi in rows}, ensure_ascii=False), encoding="utf-8")


def test_repeated_frame_pointers_decode_their_own_chunk(env):
    # Personal Dot's fixture: physical frames [first, first, second], old ids 40/41 -> logical 0/1.
    vdir, idir, captured = env
    first, second = _fmt2("1", "Phần một.", 0, 2), _fmt2("2", "Phần hai.", 1, 2)
    path = _video([first, first, second])
    _old_index(idir, path, [(40, 0), (41, 1)])

    out = rb.rebuild_faiss_index_from_videos()

    assert out["status"] == "ok" and captured["ids"] == [40, 41]
    assert captured["chunks"] == ["Phần một.", "Phần hai."]
    for md, text in zip(captured["meta"], captured["chunks"]):
        assert vu.decode_frame(md["video"], md["frame_index"]) == text
        assert md["rebuild_exact"] is True


def test_pointer_not_published_when_readback_fails(env, monkeypatch):
    vdir, idir, captured = env
    path = _video([_fmt2("1", "Một.", 0, 1)], name="rb")
    _old_index(idir, path, [(7, 0)])
    monkeypatch.setattr(rb, "decode_frame", lambda *_a: "đoạn khác")

    out = rb.rebuild_faiss_index_from_videos()

    assert captured["ids"] == [7] and "frame_index" not in captured["meta"][0]
    assert out["num_pointers_refused"] == 1


def test_legacy_parts_restored_from_old_index_are_not_exact(env):
    vdir, idir, captured = env
    path = _video([_legacy_payload("9", 1, 2, "Cũ một."), _legacy_payload("9", 2, 2, "Cũ hai.")], name="leg")
    _old_index(idir, path, [(3, 0), (4, 1)])

    rb.rebuild_faiss_index_from_videos()

    assert captured["ids"] == [3, 4]
    assert [md["rebuild_exact"] for md in captured["meta"]] == [False, False]


# ---------------- medium: random access, same-second names, missing QR copy ----------------

def test_decode_frame_refuses_a_frame_of_another_chunk(env, monkeypatch):
    import app.domains.vectorstore.chunk_text_store as cts
    import app.domains.vectorstore.store as store
    vdir, idir, _captured = env
    a, b = _fmt2("1", "Đoạn A.", 0, 2), _fmt2("2", "Đoạn B.", 1, 2)
    path = _video([a, a, b], name="shift")  # physical frame 1 holds A again (transcode shift)
    ck_b = vu.qr_checksum("Đoạn B.")
    assert vu.decode_frame(path, 1, ck_b) is None
    assert vu.decode_frame(path, 1, vu.qr_checksum("Đoạn A.")) == "Đoạn A."
    entry = {"video": path, "frame_index": 1, "qr_checksum": ck_b}
    monkeypatch.setattr(store, "load_meta", lambda: {"5": entry})
    assert cts.get_text(5) is None  # never A's text for B's row


def test_ingest_entries_carry_their_qr_checksum(env):
    _path, entries = cp.process_and_store_chunks(["Một.", VI * 30], "ck", "2027-01-01T00:00:00")
    assert all(e["qr_checksum"] == vu.qr_checksum(e["text"]) for e in entries)


def test_same_name_twice_in_one_second_keeps_both_videos(env):
    p1, _e1 = cp.process_and_store_chunks(["Bản 1: nội dung cũ."], "bai_giang_md", None)
    p2, _e2 = cp.process_and_store_chunks(["Bản 2: nội dung mới."], "bai_giang_md", None)
    assert p1 != p2
    assert vu.decode_frame(p1, 0) == "Bản 1: nội dung cũ."
    from shared.source_id import canonical_source_stem
    assert canonical_source_stem(p1) == canonical_source_stem(p2) == "bai_giang_md"


def test_source_without_qr_video_is_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("SKIP_MODEL_LOAD", "1")
    monkeypatch.setenv("USE_MARKDOWN_INGEST", "0")
    import shared.config as cfg
    cfg.reload()
    calls = []

    def fake_process(chunks, video_name, timestamp):
        return "", [{"text": c, "parent_id": None, "sub_order": None, "total_parts": None,
                     "is_subchunk": False, "chunk_index": i, "frame_index": i} for i, c in enumerate(chunks)]

    from app.graphs.ingest_graph import build_ingest_graph
    g = build_ingest_graph(
        update_source_status=lambda *a, **k: calls.append(k), data_dir=tmp_path,
        extract_text=lambda p: "Nội dung đủ dài cho một chunk.", split_text=lambda t: [t],
        process_and_store_chunks=fake_process,
        append_to_index=lambda *a, **k: None, build_memory_tree_for_sources=lambda s: None,
        jobs_update=None)
    f = tmp_path / "doc.txt"
    f.write_text("x", encoding="utf-8")
    g.invoke({"job_id": "j", "source_id": "s", "file_path": str(f), "filename": "doc.txt",
              "progress": 0, "current_node": "", "artifacts": {}, "error": None},
             config={"configurable": {"thread_id": "jq"}})
    caps = [c["capabilities"] for c in calls if c.get("capabilities")]
    assert caps and all(c["qr_recovery"] is False for c in caps)


def test_chunks_do_not_start_with_the_previous_sentence_period():
    from app.domains.ingest.chunking import chunk_markdown_spans
    para = ("Một quan hệ là một bảng gồm các bộ và thuộc tính. "
            "Khoá chính xác định duy nhất mỗi bộ trong quan hệ. ") * 40
    doc, pieces = chunk_markdown_spans("# Chương 1\n\n## 1.2 Mô hình\n\n" + para, chunk_size=400, chunk_overlap=60)
    assert len(pieces) > 2
    assert not [p["text"][:12] for p in pieces if p["text"].lstrip().startswith(".")]
    assert all(p["start"] == -1 or doc[p["start"]:p["end"]] == p["text"] for p in pieces)


# ---------------- QR-PD-009: identity survives repeated rebuilds ----------------

def _publish(idir, captured):
    """Write what append_to_index would publish, so the next rebuild reads it as the old index."""
    rows = {}
    for cid, md, text in zip(captured["ids"], captured["meta"], captured["chunks"]):
        row = dict(md)
        if row.get("frame_index") is None:
            row["text"] = text
        rows[str(cid)] = row
    (idir / "index.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


def test_repeated_rebuilds_keep_ids_headings_and_pointers(env):
    vdir, idir, captured = env
    first, second = _fmt2("1", "Phần một.", 0, 2), _fmt2("2", "Phần hai.", 1, 2)
    path = _video([first, first, second], name="rep")
    _old_index(idir, path, [(40, 0), (41, 1)])
    for _round in range(3):
        rb.rebuild_faiss_index_from_videos()
        assert captured["ids"] == [40, 41]
        assert [md["heading_path"] for md in captured["meta"]] == ["H0", "H1"]
        assert captured["chunks"] == ["Phần một.", "Phần hai."]
        for md, text in zip(captured["meta"], captured["chunks"]):
            assert vu.decode_frame(md["video"], md["frame_index"], md["qr_checksum"]) == text
        _publish(idir, captured)


def test_refused_pointer_keeps_identity_for_the_next_rebuild(env, monkeypatch):
    vdir, idir, captured = env
    path = _video([_fmt2("1", "Một.", 0, 2), _fmt2("2", "Hai.", 1, 2)], name="ref")
    _old_index(idir, path, [(8, 0), (9, 1)])
    real = rb.decode_frame
    monkeypatch.setattr(rb, "decode_frame", lambda *_a: None)  # round 1: no pointer verified
    rb.rebuild_faiss_index_from_videos()
    assert captured["ids"] == [8, 9] and all("frame_index" not in md for md in captured["meta"])
    _publish(idir, captured)
    monkeypatch.setattr(rb, "decode_frame", real)
    rb.rebuild_faiss_index_from_videos()
    assert captured["ids"] == [8, 9]
    assert [md["heading_path"] for md in captured["meta"]] == ["H0", "H1"]
    assert [md.get("frame_index") for md in captured["meta"]] == [0, 1]


def test_repeated_rebuilds_with_real_index_and_sqlite_publication(tmp_path, monkeypatch):
    """No append stub: real raw-FAISS append, index.json and chunks.sqlite, three rebuilds."""
    import numpy as np
    import app.domains.vectorstore.chunk_text_store as cts
    import app.domains.vectorstore.store as store
    vdir, idir = tmp_path / "videos", tmp_path / "index"
    vdir.mkdir()
    idir.mkdir()
    monkeypatch.delenv("SKIP_MODEL_LOAD", raising=False)
    monkeypatch.setenv("USE_LC_VECTOR_STORE", "0")
    monkeypatch.setattr(vu, "VIDEOS_DIR", str(vdir))
    monkeypatch.setenv("VIDEO_DIR", str(vdir))
    monkeypatch.setenv("INDEX_DIR", str(idir))
    monkeypatch.setattr(store, "INDEX_DIR", idir)
    monkeypatch.setattr(store, "INDEX_PATH", str(idir / "index.faiss"))
    monkeypatch.setattr(store, "META_PATH", str(idir / "index.json"))

    class _Enc:
        def encode(self, texts, **_kw):
            return np.array([[float(len(t)), 1.0] for t in texts], dtype="float32")
    monkeypatch.setattr(store, "_require_embedding_model", lambda: _Enc())
    cts.reset_cache()
    try:
        path = _video([_fmt2("1", "Phần một.", 0, 2), _fmt2("1", "Phần một.", 0, 2),
                       _fmt2("2", "Phần hai.", 1, 2)], name="real")
        store.append_to_index(["Phần một.", "Phần hai."], custom_metadata=[
            {"video": path, "frame_index": i, "qr_frame": i, "source_id": "s1",
             "source_stem": "real", "heading_path": f"H{i}"} for i in range(2)], ids=[40, 41])
        for _round in range(3):
            assert rb.rebuild_faiss_index_from_videos()["status"] == "ok"
            meta = {k: v for k, v in store._load_meta().items() if k.isdigit()}
            assert sorted(meta) == ["40", "41"]
            assert [meta[k]["heading_path"] for k in ("40", "41")] == ["H0", "H1"]
            assert dict(cts.iter_all()) == {40: "Phần một.", 41: "Phần hai."}
            for k, text in (("40", "Phần một."), ("41", "Phần hai.")):
                row = meta[k]
                assert vu.decode_frame(row["video"], row["frame_index"], row["qr_checksum"]) == text
    finally:
        cts.reset_cache()


def test_rebuild_clears_and_restores_the_langchain_docstore(env, monkeypatch):
    """Merge of the QR review line into the port line: the app default USE_LC_VECTOR_STORE=1
    keeps index.pkl beside index.faiss. Rebuild removed index.faiss only, so the port's strict
    LC append refused every rebuild with existing_lc_index_unreadable."""
    vdir, idir, captured = env
    _path, entries, rows = _ingest_like_rows(["Một.", "Hai."])
    (idir / "index.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    (idir / "index.faiss").write_bytes(b"old-faiss")
    (idir / "index.pkl").write_bytes(b"old-docstore")
    seen = {}

    def _append(chunks, video_name, custom_metadata, batch_size, ids=None):
        seen["faiss"], seen["pkl"] = (idir / "index.faiss").exists(), (idir / "index.pkl").exists()
        raise RuntimeError("append failed")
    monkeypatch.setattr(rb, "append_to_index", _append)
    with pytest.raises(RuntimeError, match="append failed"):
        rb.rebuild_faiss_index_from_videos()
    assert seen == {"faiss": False, "pkl": False}
    # A failed rebuild puts the old LC store back as a pair, never half of it.
    assert (idir / "index.faiss").read_bytes() == b"old-faiss"
    assert (idir / "index.pkl").read_bytes() == b"old-docstore"

# QR-PD-010: a queryable source with no QR copy must not vanish on the default rebuild.
def _two_sources(idir, status):
    """doc1 has a real QR video (row 40); doc2 was accepted without a QR copy (row 41, inline)."""
    _path, entries, rows = _ingest_like_rows(["Tài liệu một."])
    rows = {"40": rows["0"]}
    rows["41"] = {"source_id": "s2", "source_stem": "tai_lieu_hai_md", "text": "Tài liệu hai.",
                  "parent_id": "0", "sub_order": None, "total_parts": None, "is_subchunk": False,
                  "category": "general", "heading_path": "H2"}
    (idir / "index.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    (idir / "source_registry.json").write_text(json.dumps({
        "s1": {"filename": "bai_giang.md", "source_stem": "bai_giang_md", "status": "ready",
               "capabilities": {"chunk_query": True, "qr_recovery": True}},
        "s2": {"filename": "tai_lieu_hai.md", "source_stem": "tai_lieu_hai_md", "status": status,
               "capabilities": {"chunk_query": True, "qr_recovery": False}},
    }), encoding="utf-8")
    return rows


@pytest.mark.parametrize("status", ["ready", "index_ready"])
def test_default_rebuild_refuses_to_drop_a_source_without_qr_copy(env, status):
    import app.domains.vectorstore.chunk_text_store as cts
    vdir, idir, captured = env
    _two_sources(idir, status)
    (idir / "index.faiss").write_bytes(b"current-faiss")
    (idir / "index_backup.faiss").write_bytes(b"older-backup")
    cts.put_many([(40, "Tài liệu một."), (41, "Tài liệu hai.")])
    before = {p.name: p.read_bytes() for p in idir.iterdir() if p.is_file() and p.suffix != ".sqlite"
              and not p.name.startswith("chunks.sqlite")}
    with pytest.raises(rb.IncompleteRebuildError) as ei:
        rb.rebuild_faiss_index_from_videos()
    rep = ei.value.report
    assert rep["num_missing_sources"] == 1 and "1 source(s) with no QR copy" in str(ei.value)
    assert rep["missing_sources"][0]["source_id"] == "s2" and rep["missing_sources"][0]["rows"] == 1
    assert rep["missing_sources"][0]["status"] == status
    assert "ids" not in captured  # refused before any store write
    # Current index, registry and texts stay exactly as they were; no older backup is copied over.
    assert (idir / "index.faiss").read_bytes() == b"current-faiss"
    assert json.loads((idir / "index.json").read_text(encoding="utf-8")).keys() == {"40", "41"}
    assert dict(cts.iter_all()) == {40: "Tài liệu một.", 41: "Tài liệu hai."}
    for name in ("index.json", "source_registry.json"):
        assert (idir / name).read_bytes() == before[name]


def test_allow_partial_alone_does_not_drop_a_whole_source(env):
    vdir, idir, captured = env
    _two_sources(idir, "ready")
    with pytest.raises(rb.IncompleteRebuildError):
        rb.rebuild_faiss_index_from_videos(allow_partial=True)
    assert "ids" not in captured


def test_dropping_a_source_needs_its_own_opt_in_and_is_reported(env):
    vdir, idir, captured = env
    _two_sources(idir, "ready")
    out = rb.rebuild_faiss_index_from_videos(allow_missing_sources=True)
    assert out["status"] == "partial" and out["num_missing_sources"] == 1
    assert [m["source_id"] for m in out["missing_sources"]] == ["s2"]
    assert captured["ids"] == [40] and captured["chunks"] == ["Tài liệu một."]


def test_registry_only_source_without_video_is_accounted_for(env):
    """Index lost, registry still says the source is queryable: still refuse by default."""
    vdir, idir, captured = env
    _two_sources(idir, "ready")
    (idir / "index.json").unlink()
    with pytest.raises(rb.IncompleteRebuildError) as ei:
        rb.rebuild_faiss_index_from_videos()
    assert [m["source_id"] for m in ei.value.report["missing_sources"]] == ["s2"]
    assert ei.value.report["missing_sources"][0]["rows"] == 0


def test_source_without_qr_copy_survives_default_rebuild_with_real_publication(tmp_path, monkeypatch):
    """QR-PD-010 with no stubs: real raw-FAISS append, index.json, chunks.sqlite, registry."""
    import numpy as np
    import faiss
    import app.domains.vectorstore.chunk_text_store as cts
    import app.domains.vectorstore.store as store
    vdir, idir = tmp_path / "videos", tmp_path / "index"
    vdir.mkdir()
    idir.mkdir()
    monkeypatch.delenv("SKIP_MODEL_LOAD", raising=False)
    monkeypatch.setenv("USE_LC_VECTOR_STORE", "0")
    monkeypatch.setattr(vu, "VIDEOS_DIR", str(vdir))
    monkeypatch.setenv("VIDEO_DIR", str(vdir))
    monkeypatch.setenv("INDEX_DIR", str(idir))
    monkeypatch.setattr(store, "INDEX_DIR", idir)
    monkeypatch.setattr(store, "INDEX_PATH", str(idir / "index.faiss"))
    monkeypatch.setattr(store, "META_PATH", str(idir / "index.json"))

    class _Enc:
        def encode(self, texts, **_kw):
            return np.array([[float(len(t)), 1.0] for t in texts], dtype="float32")
    monkeypatch.setattr(store, "_require_embedding_model", lambda: _Enc())
    cts.reset_cache()
    try:
        path = _video([_fmt2("1", "Tài liệu một.", 0, 1)], name="real")
        store.append_to_index(["Tài liệu một."], custom_metadata=[
            {"video": path, "frame_index": 0, "qr_frame": 0, "source_id": "s1", "source_stem": "real"}],
            ids=[40])
        store.append_to_index(["Tài liệu hai."], custom_metadata=[
            {"source_id": "s2", "source_stem": "hai"}], ids=[41])
        (idir / "source_registry.json").write_text(json.dumps({
            "s1": {"source_stem": "real", "status": "ready", "capabilities": {"qr_recovery": True}},
            "s2": {"source_stem": "hai", "status": "ready", "capabilities": {"qr_recovery": False}},
        }), encoding="utf-8")
        before = {n: (idir / n).read_bytes() for n in ("index.faiss", "index.json")}
        with pytest.raises(rb.IncompleteRebuildError):
            rb.rebuild_faiss_index_from_videos()
        assert {n: (idir / n).read_bytes() for n in before} == before
        assert faiss.read_index(str(idir / "index.faiss")).ntotal == 2
        assert sorted(k for k in store._load_meta() if k.isdigit()) == ["40", "41"]
        assert cts.get_text(40) == "Tài liệu một." and cts.get_text(41) == "Tài liệu hai."
    finally:
        cts.reset_cache()
