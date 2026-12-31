"""Encode → ghi video → đọc lại → decode, đo dung lượng, độ đúng và thời gian.

Cần opencv-python-headless, qrcode[pil], numpy (đã có trong BE/requirements.txt).
"""
from __future__ import annotations

import itertools
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field

import cv2
import numpy as np
import qrcode
from qrcode import constants

from research.qr_roundtrip.payload import (
    PAYLOAD_FORMATS, QR_V40_BYTE_CAPACITY, FrameResult, checksum16, chunk_text, gzip_bytes,
    make_payload, parse_payload, summarize,
)

ECC = {"L": constants.ERROR_CORRECT_L, "M": constants.ERROR_CORRECT_M,
       "Q": constants.ERROR_CORRECT_Q, "H": constants.ERROR_CORRECT_H}

# codec → đuôi container. mp4v là codec ingest hiện tại; FFV1 là đối chứng không mất dữ liệu.
CODECS = {"mp4v": ".mp4", "avc1": ".mp4", "MJPG": ".avi", "FFV1": ".mkv"}

DECODERS = ("opencv", "aruco")

# Đệm cho metadata prefix (~110 byte với tên video ngắn) để chunk + prefix vừa QR.
PREFIX_RESERVE = 160


@dataclass(frozen=True)
class BenchConfig:
    codec: str = "mp4v"
    ecc: str = "L"
    frame_size: int = 768
    chunk_bytes: int = 1700
    fps: int = 1
    border: int = 4
    payload_format: str = "prod"   # prod = như ingest hiện tại; fixed = có "]" đóng metadata
    decoder: str = "opencv"        # opencv = cv2.QRCodeDetector như ingest; aruco = QRCodeDetectorAruco

    def validate(self) -> None:
        if self.codec not in CODECS:
            raise ValueError(f"codec không hỗ trợ: {self.codec}")
        if self.payload_format not in PAYLOAD_FORMATS:
            raise ValueError(f"payload_format phải là một trong {PAYLOAD_FORMATS}")
        if self.decoder not in DECODERS:
            raise ValueError(f"decoder phải là một trong {DECODERS}")
        if self.ecc not in ECC:
            raise ValueError(f"ecc phải là một trong {list(ECC)}")
        cap = QR_V40_BYTE_CAPACITY[self.ecc] - PREFIX_RESERVE
        if self.chunk_bytes > cap:
            raise ValueError(
                f"chunk_bytes={self.chunk_bytes} vượt dung lượng QR v40 mức {self.ecc} "
                f"(tối đa ~{cap} byte sau khi trừ metadata)")


@dataclass
class BenchResult:
    config: BenchConfig
    status: str = "ok"                 # ok | codec_unavailable | invalid_config | error
    detail: str = ""
    text_bytes: int = 0
    gzip_bytes: int = 0
    video_bytes: int = 0
    qr_version_max: int = 0
    px_per_module: float = 0.0
    encode_sec: float = 0.0
    decode_sec: float = 0.0
    metrics: dict = field(default_factory=dict)

    def row(self) -> dict:
        r = {**asdict(self.config), "status": self.status, "detail": self.detail,
             "text_bytes": self.text_bytes, "gzip_bytes": self.gzip_bytes,
             "video_bytes": self.video_bytes,
             "expansion_vs_text": round(self.video_bytes / self.text_bytes, 3) if self.text_bytes else 0,
             "qr_version_max": self.qr_version_max,
             "px_per_module": round(self.px_per_module, 2),
             "encode_sec": round(self.encode_sec, 3), "decode_sec": round(self.decode_sec, 3)}
        r.update({k: (round(v, 4) if isinstance(v, float) else v) for k, v in self.metrics.items()})
        return r


def make_frame(payload: str, cfg: BenchConfig) -> tuple[np.ndarray, int]:
    qr = qrcode.QRCode(version=None, error_correction=ECC[cfg.ecc], box_size=10, border=cfg.border)
    qr.add_data(payload)
    qr.make(fit=True)
    # Resize ảnh 1-bit TRƯỚC khi convert, giống _create_qr_frame của ingest thật
    # (PIL dùng NEAREST cho mode "1" → cạnh module sắc, không nội suy xám).
    img = qr.make_image(fill_color="black", back_color="white")
    img = img.resize((cfg.frame_size, cfg.frame_size)).convert("RGB")
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR), int(qr.version)


def write_video(frames: list[np.ndarray], path: str, cfg: BenchConfig) -> bool:
    h, w = frames[0].shape[:2]
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*cfg.codec), cfg.fps, (w, h), isColor=True)
    if not writer.isOpened():
        writer.release()
        return False
    for f in frames:
        writer.write(f)
    writer.release()
    return os.path.exists(path) and os.path.getsize(path) > 0


def make_detector(name: str):
    if name == "aruco":
        if not hasattr(cv2, "QRCodeDetectorAruco"):
            raise RuntimeError("OpenCV build này không có QRCodeDetectorAruco (cần >= 4.8)")
        return cv2.QRCodeDetectorAruco()
    return cv2.QRCodeDetector()


def read_and_decode(path: str, decoder: str = "opencv") -> list[str | None]:
    cap = cv2.VideoCapture(path)
    det = make_detector(decoder)
    out: list[str | None] = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        text, _pts, _ = det.detectAndDecode(frame)
        out.append(text or None)
    cap.release()
    return out


def run_one(text: str, cfg: BenchConfig, workdir: str) -> BenchResult:
    res = BenchResult(config=cfg)
    try:
        cfg.validate()
    except ValueError as e:
        res.status, res.detail = "invalid_config", str(e)
        return res

    chunks = chunk_text(text, cfg.chunk_bytes)
    res.text_bytes = sum(len(c.encode("utf-8")) for c in chunks)
    res.gzip_bytes = gzip_bytes("\n".join(chunks))
    name = (f"bench_{cfg.payload_format}_{cfg.codec}_{cfg.ecc}_{cfg.frame_size}_"
            f"{cfg.chunk_bytes}_{cfg.decoder}{CODECS[cfg.codec]}")
    path = os.path.join(workdir, name)

    t0 = time.perf_counter()
    frames, versions = [], []
    for i, c in enumerate(chunks):
        f, v = make_frame(make_payload(c, i, name, "bench", fmt=cfg.payload_format), cfg)
        frames.append(f)
        versions.append(v)
    if not write_video(frames, path, cfg):
        res.status, res.detail = "codec_unavailable", f"OpenCV không ghi được {cfg.codec}"
        return res
    res.encode_sec = time.perf_counter() - t0
    res.video_bytes = os.path.getsize(path)
    res.qr_version_max = max(versions)
    modules = 4 * res.qr_version_max + 17 + 2 * cfg.border
    res.px_per_module = cfg.frame_size / modules

    t0 = time.perf_counter()
    decoded = read_and_decode(path, cfg.decoder)
    res.decode_sec = time.perf_counter() - t0

    results: list[FrameResult] = []
    for i, ref in enumerate(chunks):
        raw = decoded[i] if i < len(decoded) else None
        if raw is None:
            results.append(FrameResult(i, ref, None, False))
            continue
        meta, body = parse_payload(raw)
        ok = bool(meta) and meta.get("checksum") == checksum16(body)
        results.append(FrameResult(i, ref, body, ok))
    m = summarize(results)
    m["frames_read"] = len(decoded)
    # Hỏng mà checksum không bắt được = nguy hiểm nhất cho RAG (đưa text sai vào index).
    m["silent_corrupt"] = sum(1 for r in results if r.checksum_ok and not r.exact)
    res.metrics = m
    return res


def grid(codecs, eccs, frame_sizes, chunk_sizes, formats=("prod",),
         decoders=("opencv",)) -> list[BenchConfig]:
    return [BenchConfig(codec=c, ecc=e, frame_size=s, chunk_bytes=b, payload_format=f, decoder=d)
            for f, d, c, e, s, b in itertools.product(formats, decoders, codecs, eccs,
                                                      frame_sizes, chunk_sizes)]


def run_grid(text: str, configs: list[BenchConfig], keep_dir: str | None = None) -> list[BenchResult]:
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        wd = keep_dir or tmp
        os.makedirs(wd, exist_ok=True)
        for cfg in configs:
            try:
                out.append(run_one(text, cfg, wd))
            except Exception as e:  # một cấu hình hỏng không được dừng cả lưới đo
                r = BenchResult(config=cfg, status="error", detail=f"{type(e).__name__}: {e}")
                out.append(r)
    return out
