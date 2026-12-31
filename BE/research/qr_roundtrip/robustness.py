"""Paired QR-video damage sweep, using only the frozen synthetic fixture."""
import argparse
import csv
import hashlib
import json
import platform
import subprocess
import tempfile
import zlib
from dataclasses import asdict, replace
from importlib.metadata import version
from pathlib import Path

import cv2
import numpy as np

from .bench import DECODERS, BenchConfig, make_detector, make_frame, write_video
from .payload import checksum16, chunk_text, levenshtein, make_payload, parse_payload

TEXT = "".join(f"QR {i:02d}  Tiếng Việt\tHà Nội. ASCII test {i*i}.\n" for i in range(20))
CFG = BenchConfig(frame_size=512, chunk_bytes=96, payload_format="fixed")
LEVELS = {"original": [0], "drop_pct": [10, 30, 50], "crf": [18, 23, 28, 35],
          "scale_pct": [75, 50, 25], "sigma": [10, 40, 80]}
FAILURES = (OSError, RuntimeError, subprocess.SubprocessError, cv2.error)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def describe(text):
    data = text.encode()
    return dict(bytes=len(data), sha256=sha(data), zlib_bytes=len(zlib.compress(data)))


def payload(i, chunk):
    return make_payload(chunk, i, "rq2.mp4", "bench", fmt="fixed")


def score(chunks, decoded, dropped=()):
    """Validate canonical wires against the external original index manifest."""
    n = len(chunks)
    expected = [i for i in range(n) if i not in dropped]
    recovered = {}
    seen = set()
    exact = duplicates = invalid = corrupt = checksum_fail = misplaced = 0
    raw = bounded = 0.0
    for pos, wire in enumerate(decoded):
        meta, body = parse_payload(wire or "")
        if pos < len(expected):
            ref = chunks[expected[pos]]
            distance = levenshtein(ref, body) / len(ref)
            raw += distance
            bounded += min(distance, 1)
        if not wire:
            continue
        try:
            i = int((meta or {}).get("parent", ""))
        except ValueError:
            i = -1
        if not 0 <= i < n:
            invalid += 1
            continue
        duplicates += i in seen
        seen.add(i)
        misplaced += pos >= len(expected) or expected[pos] != i
        if meta.get("checksum") != checksum16(body):
            checksum_fail += 1
        elif wire != payload(i, body):
            invalid += 1
        elif body != chunks[i]:
            corrupt += 1
        else:
            recovered[i] = body
            exact += pos < len(expected) and expected[pos] == i

    missing = max(0, len(expected) - len(decoded))
    absent = missing + len(dropped)
    joined = "\n".join(recovered[i] for i in sorted(recovered))
    restored = len(recovered) == n and joined == "\n".join(chunks)
    return dict(total=n, dropped=len(dropped), missing=missing, observed=len(decoded),
                extra=max(0, len(decoded) - len(expected)), empty_or_error=decoded.count(None),
                duplicate=duplicates, misplaced=misplaced, invalid=invalid,
                checksum_fail=checksum_fail, silent_corrupt=corrupt, exact=exact,
                exact_rate=exact/n, recovered=len(recovered), restored=restored,
                strict_roundtrip=restored and exact == n and len(decoded) == n,
                raw_cer=(raw + absent)/n, bounded_cer=(bounded + absent)/n)


def read(path):
    cap = cv2.VideoCapture(str(path))
    frames = []
    try:
        if not cap.isOpened():
            raise RuntimeError("video_open")
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            frames.append(frame)
    finally:
        cap.release()
    if not frames:
        raise RuntimeError("no_frames")
    return frames


def transcode(src, dest, crf):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(src), "-an",
                    "-c:v", "libx264", "-threads", "1", "-preset", "medium",
                    "-pix_fmt", "yuv420p", "-crf", str(crf), str(dest)],
                   check=True, capture_output=True, timeout=60)


def damage(frames, kind, level, seed):
    rng = np.random.Generator(np.random.PCG64(seed))
    dropped = []
    if kind == "drop_pct":
        k = int(len(frames) * level / 100 + 0.5)
        dropped = sorted(rng.permutation(len(frames))[:k].tolist())
        frames = [f for i, f in enumerate(frames) if i not in dropped]
    elif kind == "scale_pct":
        frames = [cv2.resize(f, None, fx=level/100, fy=level/100,
                             interpolation=cv2.INTER_AREA) for f in frames]
    elif kind == "sigma":
        frames = [np.clip(np.rint(f + rng.normal(0, level, f.shape)), 0, 255).astype("uint8")
                  for f in frames]
    return frames, dropped


def inspect(chunks, frames, decoder, dropped, failure):
    decoded = []
    errors = 0
    if not failure:
        try:
            detector = make_detector(decoder)
        except FAILURES:
            failure = "detector_unavailable"
        else:
            for frame in frames:
                try:
                    decoded.append(detector.detectAndDecode(frame.copy())[0] or None)
                except (cv2.error, UnicodeError, RuntimeError):
                    errors += 1
                    decoded.append(None)
    return dict(decoder=decoder, status=failure or ("decode_errors" if errors else "ok"),
                errors=errors, unavailable=len(chunks)-len(dropped) if failure else 0,
                **score(chunks, decoded, dropped))


def sweep(root, chunks, seed):
    src = root / "rq2.mp4"
    base_error = ""
    try:
        clean = [make_frame(payload(i, c), CFG)[0] for i, c in enumerate(chunks)]
        if not write_video(clean, str(src), CFG):
            raise RuntimeError("mp4v")
        base = read(src)
        if len(base) != len(chunks):
            base_error = "source_count"
    except FAILURES:
        base_error = "mp4v_unavailable"

    for kind, levels in LEVELS.items():
        for level in levels:
            codec = {"original": "mp4v", "crf": "libx264"}.get(kind, "FFV1")
            failure = base_error
            dropped, frames = [], []
            digest, size = None, 0
            if not failure:
                try:
                    path = src
                    if kind == "crf":
                        path = root / f"{level}.mp4"
                        transcode(src, path, level)
                    elif kind != "original":
                        path = root / f"{kind}_{level}.mkv"
                        changed, dropped = damage(base, kind, level, seed)
                        if not write_video(changed, str(path), replace(CFG, codec=codec)):
                            raise RuntimeError("FFV1")
                    data = path.read_bytes()
                    digest, size = sha(data), len(data)
                    frames = base if kind == "original" else read(path)
                    if codec == "FFV1" and len(changed) == len(frames):
                        if any(not np.array_equal(a, b) for a, b in zip(changed, frames)):
                            raise RuntimeError("pixel_mismatch")
                except FAILURES as exc:
                    failure = f"{codec}_unavailable_{exc if isinstance(exc, RuntimeError) else type(exc).__name__}"
            for decoder in DECODERS:
                yield dict(kind=kind, level=level, seed=seed, codec=codec,
                           dropped_ids=" ".join(map(str, dropped)), video_sha256=digest,
                           video_bytes=size, **inspect(chunks, frames, decoder, dropped, failure))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    if not 0 <= args.seed < 2**32:
        parser.error("seed must be uint32")
    args.out.mkdir(parents=True, exist_ok=False)
    chunks = chunk_text(TEXT, CFG.chunk_bytes)
    cv2.setNumThreads(1)
    with tempfile.TemporaryDirectory() as folder:
        rows = list(sweep(Path(folder), chunks, args.seed))
    table = args.out / "results.csv"
    with table.open("w", newline="", encoding="utf8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    try:
        ffmpeg = subprocess.check_output(["ffmpeg", "-version"], timeout=10).decode().splitlines()[0]
    except FAILURES:
        ffmpeg = None
    cfg = asdict(CFG)
    cfg.pop("decoder")
    manifest = dict(original=describe(TEXT), normalized=describe("\n".join(chunks)),
                    chunks=[describe(c) for c in chunks], config=cfg, levels=LEVELS,
                    seed=args.seed, rng="PCG64", detectors=DECODERS, ffmpeg=ffmpeg,
                    python=platform.python_version(), opencv=cv2.__version__,
                    packages={p: version(p) for p in ("numpy", "qrcode", "pillow")},
                    ffmpeg_args="libx264 medium threads=1 yuv420p",
                    source_sha256=sha(Path(__file__).read_bytes()),
                    csv_sha256=sha(table.read_bytes()))
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8")
    for row in rows:
        print(*(row[k] for k in ("kind", "level", "decoder", "status", "exact", "total", "restored")))
    return int(any(r["status"] != "ok" or r["silent_corrupt"] or r["extra"] or r["missing"]
                   for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
