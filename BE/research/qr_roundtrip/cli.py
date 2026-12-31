"""CLI: python -m research.qr_roundtrip.cli --input a.txt b.md --out results.csv

Chạy từ thư mục BE. Mặc định đo lưới nhỏ quanh cấu hình ingest hiện tại
(mp4v, ECC L, 768px, chunk 1700 byte) cùng đối chứng không mất dữ liệu FFV1.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path


def _csv_list(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Đo round-trip văn bản ↔ video QR")
    ap.add_argument("--input", nargs="+", required=True, help="file .txt/.md làm corpus")
    ap.add_argument("--codecs", default="mp4v,FFV1")
    ap.add_argument("--ecc", default="L,M")
    ap.add_argument("--frame-sizes", default="512,768,1024")
    ap.add_argument("--chunk-bytes", default="800,1700")
    ap.add_argument("--formats", default="prod,fixed", help="prod = như ingest hiện tại")
    ap.add_argument("--decoders", default="opencv,aruco", help="opencv = như ingest hiện tại")
    ap.add_argument("--out", default="qr_roundtrip_results.csv")
    ap.add_argument("--keep-videos", default=None, help="thư mục giữ lại video đã ghi")
    a = ap.parse_args(argv)

    from research.qr_roundtrip.bench import grid, run_grid

    text = "\n\n".join(Path(p).read_text(encoding="utf-8") for p in a.input)
    configs = grid(_csv_list(a.codecs), _csv_list(a.ecc),
                   [int(x) for x in _csv_list(a.frame_sizes)],
                   [int(x) for x in _csv_list(a.chunk_bytes)],
                   formats=_csv_list(a.formats), decoders=_csv_list(a.decoders))
    results = run_grid(text, configs, keep_dir=a.keep_videos)
    rows = [r.row() for r in results]
    keys: list[str] = []
    for r in rows:
        keys += [k for k in r if k not in keys]
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    print(f"[qr_roundtrip] {len(rows)} cấu hình → {a.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
