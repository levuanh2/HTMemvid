# RQ2 · Độ bền video QR / Paired robustness pilot

Dữ liệu giả lập, một seed, 10 khung. Khôi phục toàn văn chỉ xét văn bản
đã chuẩn hóa. Không suy rộng sang tài liệu thật, RAG hay đánh giá 252 cấu hình.

From BE on Python 3.11.18 with system FFmpeg 7.1.6 including libx264,
use a fresh virtual environment and a new output folder.

```sh
python -m pip install opencv-python-headless==5.1.0.95 numpy==2.4.6 pillow==13.0.0 qrcode==8.3.1 pytest==9.2.0
python -m pytest -q tests/test_qr_roundtrip_bench.py tests/test_qr_robustness.py
python -m research.qr_roundtrip.robustness --out evidence --seed 42 > sweep.log
sha256sum evidence/manifest.json evidence/results.csv sweep.log
```

The isolated run staged the benchmark and targeted tests only, without the
application test environment. Base 800dc655a79da74eeb3f41e1ba5498a3a0d1a48f.
The original benchmark CLI is unchanged. This module uses the bench fixed
wire format with zero-based parent, constant order=1, video and timestamp.
The external reference supplies total count and expected identity. No FEC.

## Protocol

* Frozen Vietnamese and ASCII fixture in robustness.py. Original 966 UTF-8
  bytes, normalized 945 after chunk_text and newline join. The manifest gives
  separate SHA-256 and zlib lengths over each exact byte stream.
* Each arm starts from the same mp4v source. CRF uses FFmpeg libx264 medium
  with one thread and yuv420p. Other arms use decoded BGR frames and FFV1
  in MKV with a pixel equality check. Drop the first round-half-up(N*p/100)
  IDs in a PCG64 permutation. Scale both axes by percent with INTER_AREA.
  Noise adds independent Gaussian samples per channel with sigma in 8-bit
  units, rounds and clips. Reset seed for each arm to pair levels.
* One file hash and one video read per treatment. Both detectors receive
  copies of the same pixels. MKV container hashes varied across runs.
  Compare hashes within pairs and compare metrics across repeats.
* exact counts canonical checksummed wires at expected retained positions.
  All rates and mean errors use the original 10 slots. missing counts absent
  retained frames, including unavailable slots. errors is a subset of
  empty_or_error. Extra observations are counted separately. Detector errors,
  unavailable media, unexpected count or silent corruption cause nonzero exit.
* raw_cer averages Unicode Levenshtein distance divided by reference chunk
  length over positions, using parsed bodies before integrity checks.
  bounded_cer caps each contribution at one. Dropped, absent, unreadable
  and blank slots cost one. silent_corrupt counts canonical checksum-valid
  wrong bodies, which are rejected. restored requires all distinct validated
  IDs reassembled in original order and normalized equality. strict_roundtrip
  also requires exact physical sequence and count.

## Observed exact frames out of ten

| Treatment | OpenCV | ArUco |
|---|---:|---:|
| Original and CRF 18, 23, 28, 35 each | 8 | 10 |
| Drop 10%, 30%, 50% | 7, 6, 5 | 9, 7, 5 |
| Scale 75%, 50%, 25% | 8, 8, 4 | 10, 10, 4 |
| Sigma 10, 40, 80 | 8, 8, 0 | 10, 10, 3 |

All 28 rows ran. No silent corruption observed. Full normalized recovery
occurred in 0/14 OpenCV and 9/14 ArUco arms. These correlated observations
measure one small fixture. No inference about decoder superiority.

SHA-256 of archived files

```
21c9fa010aa07bfb6071419dd24031b578613dfc90ebdfb86b083ab45a5c2153  manifest.json
643a303bbda3cd26bfd81c90d32ad605b2bf7a1de236254db30597dfa890d79a  results.csv
223cdb80945ff0ca656951621b1e0163c54b8f26d16b47d20cc868d63410e667  sweep.txt
```
