"""RQ2 scoring, pairing and failure paths without depending on installed codecs."""
import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")
pytest.importorskip("qrcode")
from research.qr_roundtrip import robustness as r  # noqa: E402

CHUNKS = ["a", "Việt"]
A, B = [r.payload(i, c) for i, c in enumerate(CHUNKS)]


def test_order_duplicates_and_loss():
    assert r.score(CHUNKS, [A, B])["strict_roundtrip"]
    swapped = r.score(CHUNKS, [B, A])
    assert swapped["restored"] and swapped["exact"] == 0
    assert swapped["misplaced"] == 2 and not swapped["strict_roundtrip"]
    extra = r.score(CHUNKS, [A, B, B])
    assert extra["duplicate"] == extra["extra"] == 1
    assert not extra["strict_roundtrip"]
    assert not r.score(CHUNKS, [A, A])["restored"]
    loss = r.score(CHUNKS, [B], [0])
    assert loss["exact_rate"] == loss["raw_cer"] == 0.5
    assert not loss["restored"]
    assert r.score(CHUNKS, [A])["missing"] == 1


def test_integrity_and_unbounded_cer():
    assert r.score(CHUNKS, [A[:-1] + "b", B])["checksum_fail"] == 1
    assert r.score(CHUNKS, [A.replace("order=1", "order=2"), B])["invalid"] == 1
    row = r.score(["a"], [r.payload(0, "abcd")])
    assert row["raw_cer"] == 3 and row["bounded_cer"] == 1
    assert row["silent_corrupt"] == 1 and not row["restored"]


@pytest.mark.parametrize("kind,level", [("sigma", 40), ("drop_pct", 50), ("scale_pct", 50)])
def test_repeatable(kind, level):
    frames = [np.full((8, 8, 3), i, np.uint8) for i in range(10)]
    a, ids = r.damage(frames, kind, level, 42)
    b, again = r.damage(frames, kind, level, 42)
    assert ids == again and np.array_equal(a, b)
    noop = 100 if kind == "scale_pct" else 0
    unchanged, dropped = r.damage(frames, kind, noop, 42)
    assert not dropped and np.array_equal(unchanged, frames)


def test_paired_input_and_missing_encoder(tmp_path, monkeypatch):
    frames = [np.zeros((8, 8, 3), np.uint8)] * 2
    seen = []

    class Detector:
        def detectAndDecode(self, frame):
            seen.append(frame.sum())
            frame[:] = 1
            return "", None, None

    def write(frames, path, cfg):
        r.Path(path).write_bytes(b"paired")
        return True

    def unavailable(*args):
        raise FileNotFoundError

    monkeypatch.setattr(r, "make_frame", lambda *_: (frames[0], 1))
    monkeypatch.setattr(r, "make_detector", lambda _: Detector())
    monkeypatch.setattr(r, "write_video", write)
    monkeypatch.setattr(r, "read", lambda _: frames)
    monkeypatch.setattr(r, "transcode", unavailable)
    monkeypatch.setattr(r, "LEVELS", {"original": [0], "crf": [18]})
    a, b, c, d = list(r.sweep(tmp_path, CHUNKS, 42))
    assert a["video_sha256"] == b["video_sha256"] == r.sha(b"paired")
    assert seen == [0] * 4
    for row in (c, d):
        assert row["status"].startswith("libx264_unavailable")
        assert row["unavailable"] == row["total"] == 2
        assert row["video_sha256"] is None and row["exact"] == 0
