"""Round-trip THẬT (không giả lập cv2): chunk → QR → video mp4 → decode → so khớp từng ký tự.

Bắt các lỗi trước bản sửa: metadata thiếu "]" đóng (text dính metadata / bị cắt ở "]"
đầu tiên), checksum không được kiểm, QRCodeDetector đọc trượt QR version cao, và
rebuild_index_from_video bỏ mọi frame.
"""
import pytest

cv2 = pytest.importorskip("cv2")
pytest.importorskip("qrcode")

import app.domains.ingest.chunk_processor as cp  # noqa: E402
import app.domains.ingest.video_utils as vu  # noqa: E402

_VI = "Hệ thống MemVidX lưu trữ tri thức dưới dạng video mã QR. Đây là đoạn văn bản tiếng Việt có dấu đầy đủ. "

CASES = {
    "short_vi": _VI,
    "with_brackets": "Mảng a[0] = 5 và [ghi chú] trong ngoặc vuông. " * 3,
    "long_vi": (_VI * 30)[:900],
    "long_ascii_2000B": ("The quick brown fox jumps over the lazy dog. " * 60)[:2000],
    "edge_whitespace": "  có khoảng trắng đầu cuối  ",
    # > MAX_QR_CHARS → bị chia sub-chunk (đường mini-split / order dạng "i")
    "split_vi": ("Câu tiếng Việt số một có dấu. " * 120),
}


@pytest.fixture
def video_env(tmp_path, monkeypatch):
    vdir = tmp_path / "videos"
    vdir.mkdir()
    monkeypatch.setattr(vu, "VIDEOS_DIR", str(vdir))
    import app.domains.vectorstore.store as store
    monkeypatch.setattr(store, "_load_meta", lambda: {})
    return vdir


def _ingest(chunks, video_name="tai lieu, ban [1].pdf"):
    return cp.process_and_store_chunks(chunks, video_name=video_name, timestamp="2026-12-31T10:00:00")


def test_metadata_header_is_closed_and_parseable():
    chk = cp._compute_checksum("x")
    head = cp._make_metadata_string("7", 1, 1, "a,b]c.pdf", "2026-12-31T10:00:00", chk)
    assert head.endswith("]")
    meta, body = vu.parse_qr_payload(head + " x")
    assert body == "x"
    assert meta["parent"] == "7" and meta["total"] == "1" and meta["checksum"] == chk
    assert meta["video"] == "a_b_c.pdf", "ký tự phân cách trong tên video phải được thay"


def test_video_roundtrip_exact_text_and_checksum(video_env):
    chunks = list(CASES.values())
    video_path, entries = _ingest(chunks)
    assert video_path, "phải ghi được video"
    decoded = dict(vu.decode_video_qr(video_path))
    assert len(decoded) == len(entries), f"đọc được {len(decoded)}/{len(entries)} frame"
    for e in entries:
        assert decoded[e["frame_index"]] == e["text"], f"frame {e['frame_index']} không khớp"
    # ghép sub-chunk của chunk dài lại phải ra đủ nội dung (chỉ khác khoảng trắng giữa câu)
    split_parts = [e["text"] for e in entries if e["chunk_index"] == len(chunks) - 1]
    assert len(split_parts) > 1
    assert " ".join(split_parts).split() == CASES["split_vi"].split()


def test_decode_frame_random_access_matches(video_env):
    video_path, entries = _ingest(list(CASES.values())[:5])
    for e in entries:
        assert vu.decode_frame(video_path, e["frame_index"]) == e["text"]


def test_tampered_payload_rejected_on_real_frame(video_env):
    text = "nội dung đúng"
    bad = cp._make_metadata_string("1", 1, 1, "d", "t", cp._compute_checksum("nội dung khác")) + " " + text
    # _create_qr_frame đọc lại frame vừa tạo, nên từ chối luôn payload sai checksum.
    assert cp._create_qr_frame(bad) == (None, False)
    frame, _version = cp._render_qr(bad, None)
    path = vu.save_qr_frames_to_video([frame], prefix="tamper")
    assert vu.decode_video_qr(path) == []
    assert vu.decode_frame(path, 0) is None


def test_rebuild_from_video_reconstructs_chunks(video_env, tmp_path, monkeypatch):
    import app.scripts.rebuild_index_from_video as rb

    chunks = [CASES["short_vi"], CASES["with_brackets"], CASES["split_vi"]]
    _ingest(chunks, video_name="doc.pdf")
    monkeypatch.setenv("VIDEO_DIR", str(video_env))
    monkeypatch.setenv("INDEX_DIR", str(tmp_path / "index"))
    captured = {}

    def _fake_append(chunks, video_name, custom_metadata, batch_size, ids=None):
        captured["chunks"] = chunks
        captured["meta"] = custom_metadata

    monkeypatch.setattr(rb, "append_to_index", _fake_append)
    res = rb.rebuild_faiss_index_from_videos()
    assert res["status"] == "ok" and res["num_chunks"] == 3
    assert res["num_complete"] == 3 and res["num_incomplete"] == 0
    # fmt=2: the split is lossless, so the rebuild restores every chunk exactly.
    assert captured["chunks"] == chunks
