"""Round-trip thật qua OpenCV (bỏ qua nếu môi trường thiếu cv2/qrcode)."""
import pytest

pytest.importorskip("cv2")
pytest.importorskip("qrcode")

from research.qr_roundtrip.bench import BenchConfig, grid, run_grid, run_one  # noqa: E402

TEXT = ("MemVidX lưu tri thức dưới dạng video mã QR. Mỗi khung hình là một chunk văn bản "
        "kèm metadata và checksum để kiểm tra khi khôi phục. ") * 12


def test_invalid_config_is_reported_not_raised(tmp_path):
    r = run_one(TEXT, BenchConfig(ecc="H", chunk_bytes=2000), str(tmp_path))
    assert r.status == "invalid_config"


def test_lossless_codec_roundtrip_is_exact(tmp_path):
    r = run_one(TEXT, BenchConfig(codec="FFV1", ecc="M", frame_size=768, chunk_bytes=400,
                                   payload_format="fixed"), str(tmp_path))
    if r.status == "codec_unavailable":
        pytest.skip("OpenCV build này không có FFV1")
    assert r.status == "ok", r.detail
    assert r.metrics["frames"] >= 2
    assert r.metrics["exact_rate"] == 1.0
    assert r.metrics["silent_corrupt"] == 0
    assert r.video_bytes > 0 and r.px_per_module > 0


def test_grid_runs_every_config_and_rows_are_flat():
    cfgs = grid(["mp4v"], ["L"], [512], [400, 800])
    results = run_grid(TEXT, cfgs)
    assert len(results) == 2
    for r in results:
        row = r.row()
        assert row["codec"] == "mp4v" and "status" in row


def test_prod_format_never_recovers_exact_text_even_lossless(tmp_path):
    r = run_one(TEXT, BenchConfig(codec="FFV1", ecc="M", chunk_bytes=400, payload_format="prod"),
                str(tmp_path))
    if r.status == "codec_unavailable":
        pytest.skip("OpenCV build này không có FFV1")
    assert r.metrics["decode_rate"] == 1.0
    assert r.metrics["exact_rate"] == 0.0, "lỗi thiếu ']' làm text khôi phục dính metadata"


def test_unknown_decoder_is_invalid_config(tmp_path):
    r = run_one(TEXT, BenchConfig(decoder="zbar"), str(tmp_path))
    assert r.status == "invalid_config"


def test_aruco_decoder_runs_on_lossless_video(tmp_path):
    import cv2
    if not hasattr(cv2, "QRCodeDetectorAruco"):
        pytest.skip("OpenCV < 4.8")
    r = run_one(TEXT, BenchConfig(codec="FFV1", ecc="M", chunk_bytes=400, payload_format="fixed",
                                  decoder="aruco"), str(tmp_path))
    if r.status == "codec_unavailable":
        pytest.skip("OpenCV build này không có FFV1")
    assert r.status == "ok", r.detail
    assert r.metrics["silent_corrupt"] == 0
