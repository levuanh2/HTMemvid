"""Phần thuần Python (không cần cv2/qrcode): chunk, payload, checksum, chỉ số.

Hai định dạng payload:
- "prod": GIỐNG HỆT ingest thật (chunk_processor._make_metadata_string, commit 9c157f6):
      [METADATA:parent=<id>,order=<n>,video=<name>,ts=<ts>,checksum=<sha256[:16]> <text>
  Lưu ý: ingest thật KHÔNG ghi dấu "]" đóng metadata, nên decoder (tìm "]") không tách
  được metadata → text khôi phục dính cả prefix, và checksum không bao giờ được kiểm.
- "fixed": thêm "]" đóng metadata, decoder tách đúng và kiểm được checksum.
"""
from __future__ import annotations

import hashlib
import zlib
from dataclasses import dataclass

PREFIX = "[METADATA:"
SUFFIX = "]"

# Dung lượng byte-mode của QR version 40 theo mức sửa lỗi (ISO/IEC 18004, bảng 7).
QR_V40_BYTE_CAPACITY = {"L": 2953, "M": 2331, "Q": 1663, "H": 1273}


def checksum16(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


PAYLOAD_FORMATS = ("prod", "fixed")


def make_payload(text: str, parent_id: int, video_name: str, timestamp: str,
                 fmt: str = "prod") -> str:
    if fmt not in PAYLOAD_FORMATS:
        raise ValueError(f"fmt phải là một trong {PAYLOAD_FORMATS}")
    meta = (f"{PREFIX}parent={parent_id},order=1,video={video_name},"
            f"ts={timestamp},checksum={checksum16(text)}")
    if fmt == "fixed":
        meta += SUFFIX
    return meta + " " + text


def parse_payload(decoded: str) -> tuple[dict[str, str] | None, str]:
    """Tách metadata và text đúng như video_utils.decode_video_qr (text bị strip)."""
    if not decoded.startswith(PREFIX):
        return None, decoded.strip()
    end = decoded.find(SUFFIX)
    if end == -1:
        return None, decoded.strip()
    meta: dict[str, str] = {}
    for part in decoded[len(PREFIX):end].split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            meta[k.strip()] = v.strip()
    return meta, decoded[end + 1:].strip()


def chunk_text(text: str, max_bytes: int) -> list[str]:
    """Cắt văn bản thành chunk ≤ max_bytes (UTF-8), ưu tiên ranh giới khoảng trắng.

    Không cắt giữa một ký tự nhiều byte (tiếng Việt có dấu chiếm 2-3 byte).
    Chunk được strip để checksum khớp với decoder (decoder strip text).
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes phải > 0")
    words = text.split()
    chunks: list[str] = []
    cur: list[str] = []
    cur_bytes = 0
    for w in words:
        wb = len(w.encode("utf-8"))
        if wb > max_bytes:  # từ quá dài: cắt cứng theo ký tự
            if cur:
                chunks.append(" ".join(cur))
                cur, cur_bytes = [], 0
            piece = ""
            for ch in w:
                if len((piece + ch).encode("utf-8")) > max_bytes:
                    chunks.append(piece)
                    piece = ch
                else:
                    piece += ch
            if piece:
                cur, cur_bytes = [piece], len(piece.encode("utf-8"))
            continue
        add = wb + (1 if cur else 0)
        if cur and cur_bytes + add > max_bytes:
            chunks.append(" ".join(cur))
            cur, cur_bytes = [w], wb
        else:
            cur.append(w)
            cur_bytes += add
    if cur:
        chunks.append(" ".join(cur))
    return [c for c in chunks if c.strip()]


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def cer(reference: str, hypothesis: str | None) -> float:
    """Character error rate; frame không decode được tính CER = 1.0."""
    if hypothesis is None:
        return 1.0
    if not reference:
        return 0.0 if not hypothesis else 1.0
    return min(1.0, levenshtein(reference, hypothesis) / len(reference))


def gzip_bytes(text: str) -> int:
    return len(zlib.compress(text.encode("utf-8"), 9))


@dataclass(frozen=True)
class FrameResult:
    index: int
    reference: str
    decoded: str | None       # text sau parse, None nếu không đọc được QR
    checksum_ok: bool

    @property
    def exact(self) -> bool:
        return self.decoded is not None and self.decoded == self.reference


def summarize(frames: list[FrameResult]) -> dict[str, float]:
    n = len(frames)
    if n == 0:
        return {"frames": 0, "decode_rate": 0.0, "checksum_ok_rate": 0.0,
                "exact_rate": 0.0, "mean_cer": 1.0}
    return {
        "frames": n,
        "decode_rate": sum(f.decoded is not None for f in frames) / n,
        "checksum_ok_rate": sum(f.checksum_ok for f in frames) / n,
        "exact_rate": sum(f.exact for f in frames) / n,
        "mean_cer": sum(cer(f.reference, f.decoded) for f in frames) / n,
    }
