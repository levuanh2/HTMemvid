import os
import re
import cv2
import qrcode
import numpy as np
from typing import List, Optional
from datetime import datetime
from pathlib import Path
import hashlib

# DATA_DIR=/app (docker-compose) hoặc mặc định chạy local
from shared.paths import BE_ROOT
DATA_DIR_DEFAULT = str(BE_ROOT)
DATA_DIR = Path(os.environ.get("DATA_DIR", DATA_DIR_DEFAULT))
VIDEO_DIR = Path(os.environ.get("VIDEO_DIR", str(DATA_DIR / "videos")))
VIDEOS_DIR = str(VIDEO_DIR)
QR_FRAME_RATE = 1

# Tạo thư mục videos nếu chưa tồn tại
os.makedirs(VIDEOS_DIR, exist_ok=True)

# def generate_qr_frames(chunks: List[str]) -> List[np.ndarray]:
#     frames: List[np.ndarray] = []
#     for txt in chunks:
#         qr = qrcode.QRCode(
#             version=None,  # None + fit=True = auto chọn version hợp lệ (1–40)
#             error_correction=qrcode.constants.ERROR_CORRECT_L,
#             box_size=10,
#             border=4,
#         )
#         qr.add_data(txt)
#         qr.make(fit=True)
#
#         qr_img = qr.make_image(fill_color="black", back_color="white")
#         resized = qr_img.resize((512, 512))
#         frame = cv2.cvtColor(np.array(resized.convert("RGB")), cv2.COLOR_RGB2BGR)
#
#         frames.append(frame)
#     return frames

# Lưu các frame thành video MP4 với tên động
def _to_bgr_uint8(frame: np.ndarray) -> np.ndarray:
    """Chuẩn hoá frame về BGR uint8 cho VideoWriter."""
    if frame.dtype != np.uint8:
        frame = frame.astype(np.uint8)
    if frame.ndim == 3 and frame.shape[2] == 4:
        return cv2.cvtColor(frame, cv2.COLOR_RGBA2BGR)
    return frame


def _video_is_valid(path: str) -> bool:
    """File video coi là HỢP LỆ khi tồn tại, đủ lớn, và đọc lại được ≥1 frame.
    Tin cậy hơn writer.isOpened()/write() (headless: open OK nhưng không encode)."""
    try:
        if not os.path.exists(path) or os.path.getsize(path) < 1024:
            return False
        cap = cv2.VideoCapture(path)
        ok, _ = cap.read()
        cap.release()
        return bool(ok)
    except Exception:
        return False


def _reservation(prefix: str, ts: str) -> str:
    return os.path.join(VIDEOS_DIR, f".{prefix}_{ts}.reserve")


def _reserve_video_ts(prefix: str) -> str:
    from datetime import timedelta
    base = datetime.now()
    for k in range(3600):
        ts = (base + timedelta(seconds=k)).strftime('%Y%m%d_%H%M%S')
        if any(os.path.exists(f"{VIDEOS_DIR}/{prefix}_{ts}{ext}") for ext in ('.mp4', '.avi')):
            continue
        try:
            fd = os.open(_reservation(prefix, ts), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return ts
        except FileExistsError:
            continue
    raise RuntimeError("no free video name")


def _release_reservation(prefix: str, ts: str) -> None:
    try:
        os.remove(_reservation(prefix, ts))
    except OSError:
        pass


def save_qr_frames_to_video(frames: List[np.ndarray], prefix: str = 'memory') -> str:
    """Lưu video QR. Chọn codec bằng cách GHI THỬ rồi KIỂM TRA file đọc được —
    headless (opencv-python-headless) thường mở writer OK nhưng không encode được
    (0 frame). Ghép codec↔container đúng: mp4v/avc1→.mp4, MJPG/XVID→.avi.
    """
    if not frames:
        raise ValueError("No frames to save")

    safe_prefix = "".join(c if c.isalnum() or c in ('_', '-') else '_' for c in prefix)
    # Tên video = prefix + "_YYYYMMDD_HHMMSS" (canonical_source_stem bỏ đúng hậu tố này, nên
    # không đổi định dạng). Hai lần ingest cùng tên trong cùng một giây từng GHI ĐÈ video của
    # lần đầu → giữ chỗ bằng O_EXCL, trùng thì lùi sang giây kế tiếp.
    ts = _reserve_video_ts(safe_prefix)
    height, width = frames[0].shape[:2]
    bgr = [_to_bgr_uint8(f) for f in frames]

    # (codec, đuôi container ăn khớp). Ưu tiên .mp4 (mp4v/avc1), fallback .avi (MJPG/XVID).
    candidates = [('mp4v', '.mp4'), ('avc1', '.mp4')]
    tried: list[str] = []
    for codec_str, ext in candidates:
        out_path = f"{VIDEOS_DIR}/{safe_prefix}_{ts}{ext}"
        tried.append(codec_str)
        writer = None
        try:
            fourcc = cv2.VideoWriter_fourcc(*codec_str)  # type: ignore[attr-defined]
            writer = cv2.VideoWriter(out_path, fourcc, QR_FRAME_RATE, (width, height), isColor=True)
            if not writer.isOpened():
                writer.release()
                continue
            for frame in bgr:
                writer.write(frame)
            writer.release()
        except Exception as e:
            print(f"[video] codec '{codec_str}' lỗi: {e}")
            try:
                if writer is not None:
                    writer.release()
            except Exception:
                pass
            continue

        if _video_is_valid(out_path):
            print(f"[video] saved {len(frames)} frames via '{codec_str}' -> {out_path}")
            _release_reservation(safe_prefix, ts)
            return out_path
        # file hỏng (0 frame) → xoá, thử codec/đuôi khác
        try:
            os.remove(out_path)
        except OSError:
            pass

    _release_reservation(safe_prefix, ts)
    raise RuntimeError(f"Không codec nào ghi được video hợp lệ (đã thử {tried})")

# ---------------------------------------------------------------------------
# Định dạng payload QR (dùng chung cho ghi và đọc)
#   [METADATA:parent=<id>,order=<n>,total=<m>,video=<name>,ts=<ts>,checksum=<sha256[:16]>] <text>
# checksum luôn là trường CUỐI; text giữ nguyên từng ký tự (không strip) để checksum khớp.
# Video cũ (trước bản sửa) thiếu dấu "]" đóng metadata: regex dưới đây đọc được cả hai.
# ---------------------------------------------------------------------------
QR_METADATA_PREFIX = "[METADATA:"
QR_METADATA_SUFFIX = "]"
_PAYLOAD_RE = re.compile(
    r"\A\[METADATA:(?P<meta>[^\]]*?checksum=(?P<checksum>[0-9a-f]{16}))\]? (?P<body>.*)\Z",
    re.S,
)


def qr_checksum(text: str) -> str:
    """sha256 cắt 16 hex trên text NGUYÊN VĂN (không strip)."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def sanitize_meta_value(value) -> str:
    """Giá trị metadata không được chứa ký tự phân cách của header."""
    return "".join("_" if c in ",=]\r\n" else c for c in str(value))


def parse_qr_payload(decoded: str) -> tuple[Optional[dict], Optional[str]]:
    """Tách (meta, body) từ payload QR.

    - Không có prefix metadata → (None, decoded): QR văn bản thuần.
    - Có prefix nhưng sai cấu trúc → (None, None): payload hỏng.
    """
    if decoded is None:
        return None, None
    if not decoded.startswith(QR_METADATA_PREFIX):
        return None, decoded
    m = _PAYLOAD_RE.match(decoded)
    if not m:
        return None, None
    meta: dict = {}
    for part in m.group("meta").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            meta[k.strip()] = v.strip()
    return meta, m.group("body")


def verify_qr_payload(decoded: str) -> tuple[Optional[dict], Optional[str]]:
    """Như parse_qr_payload nhưng trả (None, None) khi checksum không khớp."""
    meta, body = parse_qr_payload(decoded)
    if meta is None:
        return None, body
    if body is None or meta.get("checksum") != qr_checksum(body):
        return None, None
    return meta, body


def _detectors() -> list:
    """QRCodeDetectorAruco đọc QR version cao ổn định hơn nhiều so với QRCodeDetector
    (đo 22/22 so với 14/22 khung chưa nén). Giữ QRCodeDetector làm phương án thứ hai."""
    dets = []
    if hasattr(cv2, "QRCodeDetectorAruco"):
        dets.append(cv2.QRCodeDetectorAruco())
    dets.append(cv2.QRCodeDetector())
    return dets


def _binarize(frame):
    """Ảnh xám + ngưỡng Otsu: khử nhiễu nén mp4v quanh cạnh module (cứu QR version cao)."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    _t, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return bw


def _decode_frame_payload(frame, detectors) -> tuple[Optional[dict], Optional[str]]:
    """Thử lần lượt các bộ đọc trên ảnh gốc, rồi trên ảnh nhị phân hoá; trả payload
    đầu tiên qua được kiểm tra checksum (checksum chặn mọi kết quả đọc sai)."""
    def _images():
        yield frame
        if isinstance(frame, np.ndarray):
            yield _binarize(frame)

    for img in _images():
        for det in detectors:
            try:
                text, _pts, _ = det.detectAndDecode(img)
            except cv2.error:
                continue
            if not text:
                continue
            meta, body = verify_qr_payload(text)
            if body is not None:
                return meta, body
    return None, None


def decode_video_qr_payloads(path: str) -> List[tuple[int, Optional[dict], str]]:
    """Decode theo THỨ TỰ frame. Trả [(frame_index, meta, text)] chỉ gồm frame đọc được
    và đúng checksum; frame hỏng bị bỏ nhưng KHÔNG đổi frame_index của frame khác."""
    cap = cv2.VideoCapture(path)
    detectors = _detectors()
    out: List[tuple[int, Optional[dict], str]] = []
    idx = 0
    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            meta, body = _decode_frame_payload(frame, detectors)
            if body is not None:
                out.append((idx, meta, body))
            idx += 1
    finally:
        cap.release()
    return out


def decode_video_qr(path: str) -> List[tuple[int, str]]:
    """Decode QR theo THỨ TỰ frame. Trả [(frame_index, chunk_text)] đã kiểm checksum."""
    return [(idx, body) for idx, _meta, body in decode_video_qr_payloads(path)]


def decode_frame(path: str, frame_index: int, expected_checksum: Optional[str] = None) -> Optional[str]:
    """Decode 1 frame theo index (recovery on-demand). None nếu không đọc được hoặc sai checksum.

    `expected_checksum` (checksum header của ĐÚNG chunk cần đọc, lưu trong index): frame
    đọc được nhưng là của chunk khác (video nén lại đổi fps, lặp/mất frame, seek lệch) →
    None thay vì trả nhầm nội dung mà checksum riêng của frame vẫn đúng."""
    cap = cv2.VideoCapture(path)
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(frame_index))
        ret, frame = cap.read()
        if not ret:
            return None
        meta, body = _decode_frame_payload(frame, _detectors())
        if body is not None and expected_checksum and (meta or {}).get("checksum") != expected_checksum:
            return None
        return body
    finally:
        cap.release()
