"""Phần thuần Python của bộ đo NCKH QR round-trip (không cần cv2)."""
import pytest

from research.qr_roundtrip.payload import (
    FrameResult, cer, checksum16, chunk_text, levenshtein, make_payload,
    parse_payload, summarize,
)


def test_chunk_respects_utf8_byte_limit_vietnamese():
    text = "Trí nhớ thị giác lưu văn bản thành mã QR trong video. " * 80
    chunks = chunk_text(text, 300)
    assert len(chunks) > 1
    assert all(len(c.encode("utf-8")) <= 300 for c in chunks)
    assert " ".join(chunks) == " ".join(text.split()), "không được mất hay đổi từ"


def test_chunk_hard_splits_overlong_word_without_breaking_multibyte_chars():
    word = "ữ" * 200  # 3 byte/ký tự
    chunks = chunk_text(word, 100)
    assert all(len(c.encode("utf-8")) <= 100 for c in chunks)
    assert "".join(chunks) == word


def test_chunk_rejects_nonpositive_limit():
    with pytest.raises(ValueError):
        chunk_text("abc", 0)


def test_fixed_payload_roundtrip_and_checksum():
    body = "Câu hỏi về video QR"
    meta, text = parse_payload(make_payload(body, 7, "doc.mp4", "t", fmt="fixed"))
    assert text == body
    assert meta["parent"] == "7" and meta["checksum"] == checksum16(body)


def test_prod_payload_leaks_metadata_into_recovered_text():
    """Ghi nhận lỗi hiện tại: ingest không đóng "]" nên text khôi phục dính prefix."""
    body = "Câu hỏi về video QR"
    meta, text = parse_payload(make_payload(body, 7, "doc.mp4", "t", fmt="prod"))
    assert meta is None
    assert text != body and text.startswith("[METADATA:") and text.endswith(body)


def test_prod_payload_with_bracket_in_body_splits_at_wrong_place():
    body = "Mảng a[0] là phần tử đầu"
    meta, text = parse_payload(make_payload(body, 1, "d.mp4", "t", fmt="prod"))
    assert meta is not None and meta.get("checksum") != checksum16(text)
    assert text != body


def test_make_payload_rejects_unknown_format():
    with pytest.raises(ValueError):
        make_payload("x", 0, "v", "t", fmt="other")


def test_parse_payload_without_prefix_returns_stripped_text():
    assert parse_payload("  plain  ") == (None, "plain")


def test_cer_and_levenshtein():
    assert levenshtein("kitten", "sitting") == 3
    assert cer("abcd", "abcd") == 0.0
    assert cer("abcd", None) == 1.0
    assert cer("abcd", "abxd") == pytest.approx(0.25)


def test_summarize_rates():
    frames = [
        FrameResult(0, "a", "a", True),
        FrameResult(1, "b", None, False),
        FrameResult(2, "c", "x", False),
        FrameResult(3, "d", "d", True),
    ]
    m = summarize(frames)
    assert m["frames"] == 4
    assert m["decode_rate"] == 0.75
    assert m["checksum_ok_rate"] == 0.5
    assert m["exact_rate"] == 0.5
    assert m["mean_cer"] == pytest.approx(0.5)


def test_payload_format_matches_production_ingest():
    """Payload đo phải đúng định dạng ingest thật, nếu không kết quả không áp dụng được."""
    cp = pytest.importorskip("app.domains.ingest.chunk_processor")
    body = "nội dung"
    prod = cp._make_metadata_string("3", 1, 1, "v.mp4", "ts", cp._compute_checksum(body)) + " " + body
    assert make_payload(body, 3, "v.mp4", "ts") == prod
