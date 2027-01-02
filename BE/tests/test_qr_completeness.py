"""QR-PD-004 / QR-PD-005 (Personal Dot on nckh/fix-qr-roundtrip).

004: rebuilding from video treated a parent with missing parts as complete.
005: a long line with no sentence break was silently dropped at encode.
Real QR frames and real MP4 encode/decode throughout; only append_to_index is stubbed.
"""
import pytest

cv2 = pytest.importorskip("cv2")
pytest.importorskip("qrcode")

import app.domains.ingest.chunk_processor as cp  # noqa: E402
import app.domains.ingest.video_utils as vu  # noqa: E402
import app.scripts.rebuild_index_from_video as rb  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    vdir = tmp_path / "videos"
    vdir.mkdir()
    monkeypatch.setattr(vu, "VIDEOS_DIR", str(vdir))
    import app.domains.vectorstore.store as store
    monkeypatch.setattr(store, "_load_meta", lambda: {})
    monkeypatch.setenv("VIDEO_DIR", str(vdir))
    monkeypatch.setenv("INDEX_DIR", str(tmp_path / "index"))
    captured = {}

    def _fake_append(chunks, video_name, custom_metadata, batch_size, ids=None):
        captured["chunks"] = list(chunks)
        captured["meta"] = list(custom_metadata)
    monkeypatch.setattr(rb, "append_to_index", _fake_append)
    return vdir, captured


# ---------------- QR-PD-005: encode never drops input ----------------

LONG_CASES = {
    "unbroken_ascii_4000": "x" * 4000,
    "unbroken_vi_3000": "đ" * 3000,                      # 2-byte chars, no spaces
    "mixed_line": ("MemVidX" + "ệ" * 900 + "/path/" * 200),  # no sentence end
    "long_word_in_text": "Mở đầu. " + "y" * 5000 + " kết thúc.",
}


@pytest.mark.parametrize("name", list(LONG_CASES))
def test_split_for_qr_is_lossless_and_bounded(name):
    text = LONG_CASES[name]
    parts = cp._split_for_qr(text, 1700)
    assert "".join(parts) == text
    assert all(len(p.encode("utf-8")) <= 1700 for p in parts)
    assert all(p for p in parts)


def test_long_unbroken_text_is_fully_encoded_and_decoded(env):
    chunks = ["Đoạn ngắn.", "x" * 4000, "đ" * 2500 + " và " + "z" * 3000]
    video_path, entries = cp.process_and_store_chunks(chunks, "doc.pdf", "2026-12-31", max_workers=1)
    assert video_path
    # Input oracle: every chunk accounted for, byte for byte.
    for ci, chunk in enumerate(chunks):
        assert "".join(e["text"] for e in entries if e["chunk_index"] == ci) == chunk
    decoded = dict(vu.decode_video_qr(video_path))
    assert len(decoded) == len(entries)
    for e in entries:
        assert decoded[e["frame_index"]] == e["text"]


def test_qr_frame_failure_fails_the_ingest(env, monkeypatch):
    real = cp._create_qr_frame
    calls = {"n": 0}

    def _flaky(text):
        calls["n"] += 1
        return (None, False) if calls["n"] == 2 else real(text)
    monkeypatch.setattr(cp, "_create_qr_frame", _flaky)
    with pytest.raises(ValueError, match="QR encode failed"):
        cp.process_and_store_chunks(["một.", "hai.", "ba."], "doc.pdf", "2026-12-31", max_workers=1)


# ---------------- QR-PD-004: rebuild never claims an incomplete set ----------------

def _video_from_parts(vdir, payloads, name="manual"):
    frames = []
    for p in payloads:
        frame, ok = cp._create_qr_frame(p)
        assert ok
        frames.append(frame)
    return vu.save_qr_frames_to_video(frames, prefix=name)


def _payload(pid, order, total, text, frame, frames):
    head = cp._make_metadata_string(pid, order, total, "doc.pdf", "2026-12-31",
                                    cp._compute_checksum(text), frame=frame, frames=frames,
                                    fmt=cp.QR_PAYLOAD_FORMAT)
    return head + " " + text


def test_missing_middle_part_refuses_rebuild(env):
    vdir, captured = env
    # Parent 1 declares 3 parts; part 2 is lost (frame 1 of 3 never written).
    _video_from_parts(vdir, [_payload("1", 1, 3, "Phần một. ", 0, 3),
                             _payload("1", 3, 3, "Phần ba.", 2, 3)])
    with pytest.raises(rb.IncompleteRebuildError) as ei:
        rb.rebuild_faiss_index_from_videos()
    rep = ei.value.report
    assert rep["num_incomplete"] == 1 and rep["incomplete"][0]["reason"].startswith("missing_parts")
    assert "chunks" not in captured, "nothing may be written on refusal"


def test_missing_final_frame_and_whole_parent_detected(env):
    vdir, captured = env
    # Parent 1 complete (1 part); parent 2 (frame 1 of 2) lost entirely.
    _video_from_parts(vdir, [_payload("1", 1, 1, "Còn nguyên.", 0, 2)])
    with pytest.raises(rb.IncompleteRebuildError) as ei:
        rb.rebuild_faiss_index_from_videos()
    assert ei.value.report["num_missing_frames"] == 1
    assert "chunks" not in captured


def test_allow_partial_rebuilds_only_complete_parents_and_says_so(env):
    vdir, captured = env
    _video_from_parts(vdir, [_payload("1", 1, 1, "Còn nguyên.", 0, 3),
                             _payload("2", 1, 2, "Mất nửa ", 1, 3)])
    res = rb.rebuild_faiss_index_from_videos(allow_partial=True)
    assert res["status"] == "partial"
    assert captured["chunks"] == ["Còn nguyên."]
    assert res["num_incomplete"] == 1 and res["num_missing_frames"] == 1


def test_conflicting_duplicate_part_is_incomplete(env):
    vdir, _ = env
    _video_from_parts(vdir, [_payload("1", 1, 2, "A ", 0, 3),
                             _payload("1", 1, 2, "B ", 1, 3),
                             _payload("1", 2, 2, "C", 2, 3)])
    with pytest.raises(rb.IncompleteRebuildError) as ei:
        rb.rebuild_faiss_index_from_videos()
    assert ei.value.report["incomplete"][0]["reason"] == "conflicting_duplicate"


def _legacy(pid, order, total, text):
    return cp._make_metadata_string(pid, order, total, "doc.pdf", "2026-12-31",
                                    cp._compute_checksum(text)) + " " + text


def test_legacy_integer_total_missing_middle_refuses_rebuild(env):
    """Personal Dot's original QR-PD-004 fixture, unchanged: legacy headers, parts 1/3 + 3/3."""
    vdir, captured = env
    _video_from_parts(vdir, [_legacy("1", 1, 3, "Phần một."), _legacy("1", 3, 3, "Phần ba.")])
    with pytest.raises(rb.IncompleteRebuildError) as ei:
        rb.rebuild_faiss_index_from_videos()
    assert ei.value.report["incomplete"][0]["reason"] == "missing_parts:1"
    assert "chunks" not in captured


def test_legacy_integer_total_complete_is_complete_but_not_exact(env):
    vdir, captured = env
    _video_from_parts(vdir, [_legacy("9", 1, 2, "Cũ một."), _legacy("9", 2, 2, "Cũ hai.")])
    res = rb.rebuild_faiss_index_from_videos()
    assert res["status"] == "ok" and res["num_complete"] == 1
    assert captured["meta"][0]["rebuild_completeness"] == "complete"
    assert captured["meta"][0]["rebuild_exact"] is False


def test_legacy_dotted_total_is_unverified_and_needs_opt_in(env):
    vdir, captured = env
    _video_from_parts(vdir, [_legacy("4", "1.1", "1.2", "Nửa đầu."), _legacy("4", "1.2", "1.2", "Nửa sau.")])
    with pytest.raises(rb.IncompleteRebuildError) as ei:
        rb.rebuild_faiss_index_from_videos()
    assert ei.value.report["num_unverified"] == 1
    assert "chunks" not in captured
    res = rb.rebuild_faiss_index_from_videos(allow_partial=True)
    assert res["status"] == "partial" and res["num_unverified"] == 1
    assert captured["meta"][0]["rebuild_completeness"] == "unverified"


def test_repeated_legacy_frame_does_not_repeat_content(env):
    """QR-PD-006: a frame repeated by transcoding must not change restored content."""
    vdir, captured = env
    healthy = [_legacy("5", 1, 2, "Phần một."), _legacy("5", 2, 2, "Phần hai.")]
    _video_from_parts(vdir, healthy, name="healthy")
    rb.rebuild_faiss_index_from_videos()
    want = captured["chunks"]
    for f in vdir.glob("*.mp4"):
        f.unlink()
    _video_from_parts(vdir, [healthy[0], healthy[0], healthy[1]], name="repeated")
    res = rb.rebuild_faiss_index_from_videos()
    assert res["status"] == "ok" and res["num_complete"] == 1
    assert captured["chunks"] == want == ["Phần một.\n\nPhần hai."]


def _status_after_job(client, env, payloads, *, fallback, monkeypatch, jid):
    import app.main as main
    from app.domains.jobs import jobs_store as js
    vdir, _ = env
    _video_from_parts(vdir, payloads, name=jid)
    monkeypatch.setattr(main, "_auth_protect_enabled", lambda: False)
    monkeypatch.setattr(main, "REBUILD_LOCK_PATH", env[0].parent / f"{jid}.lock", raising=False)
    with main.jobs_lock:
        main.jobs[jid] = {"status": "pending", "progress": 0}
    js.create_job(jid, job_type="rebuild", status="pending")
    main.run_rebuild_index_job(jid)
    if fallback:
        monkeypatch.setattr(main, "_jobs_get_job", None)
    r = client.get(f"/rebuild-status/{jid}")
    assert r.status_code == 200
    return r.get_json()


@pytest.mark.parametrize("fallback", [False, True], ids=["store", "in_memory"])
def test_rebuild_status_returns_refusal_counts(client, env, monkeypatch, fallback):
    """QR-PD-007: actual GET /rebuild-status, persisted store and in-memory fallback."""
    body = _status_after_job(client, env, [_legacy("1", 1, 3, "Phần một."), _legacy("1", 3, 3, "Phần ba.")],
                             fallback=fallback, monkeypatch=monkeypatch, jid=f"miss-{fallback}")
    assert body["status"] == "error" and "incomplete video rebuild" in (body["error"] or "")
    assert body["num_videos"] == 1
    assert body["rebuild"] == {"status": "refused", "num_complete": 0, "num_unverified": 0,
                               "num_incomplete": 1, "num_missing_frames": 0, "num_missing_sources": 0}


@pytest.mark.parametrize("fallback", [False, True], ids=["store", "in_memory"])
def test_rebuild_status_returns_counts_for_healthy_rebuild(client, env, monkeypatch, fallback):
    body = _status_after_job(client, env, [_legacy("2", 1, 2, "Một."), _legacy("2", 2, 2, "Hai.")],
                             fallback=fallback, monkeypatch=monkeypatch, jid=f"ok-{fallback}")
    assert body["status"] == "done" and body["num_videos"] == 1 and body["num_chunks"] == 1
    assert body["rebuild"]["status"] == "ok" and body["rebuild"]["num_complete"] == 1
    assert body["rebuild"]["num_incomplete"] == 0
