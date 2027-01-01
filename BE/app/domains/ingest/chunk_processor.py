# chunk_processor.py
import os
import re
import json
from typing import List, Dict, Tuple, Optional
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import qrcode
from qrcode import constants
import cv2

from app.domains.vectorstore.store import append_to_index
from app.domains.ingest import video_utils
from app.domains.ingest.video_utils import save_qr_frames_to_video
  # giữ nguyên hàm cũ để lưu video
# Ngưỡng an toàn cho QR code (version 40, error correction L)
MAX_QR_BYTES = 2953  # tối đa byte
MAX_QR_CHARS = 2300  # ước lượng an toàn cho tiếng Việt/Anh (khoảng 80-85% capacity)
# Giới hạn thực tế khi đã có prefix metadata (đã trừ buffer cho metadata + checksum)
SAFE_CHUNK_CHARS = 1700  # Đảm bảo sau khi thêm prefix vẫn < MAX_QR_CHARS

# Định dạng payload QR: định nghĩa DUY NHẤT ở video_utils (ghi và đọc dùng chung).
QR_METADATA_PREFIX = video_utils.QR_METADATA_PREFIX
QR_METADATA_SUFFIX = video_utils.QR_METADATA_SUFFIX


def _compute_checksum(text: str) -> str:
    # SHA256 cắt 16 hex trên text nguyên văn (decoder cũng không strip) → checksum khớp.
    return video_utils.qr_checksum(text)


# fmt=2: phần của một chunk được cắt KHÔNG MẤT dữ liệu ("".join(parts) == chunk gốc), và
# header mang frame/frames (vị trí frame / tổng frame của video) để dựng lại phát hiện được
# frame bị mất, kể cả mất trọn một parent hoặc frame cuối (QR-PD-004/-005).
QR_PAYLOAD_FORMAT = "2"


def _make_metadata_string(parent_id: str, order: int | str, total: int | str, video_name: str,
                          timestamp: str, checksum: str, *, frame: int | None = None,
                          frames: int | None = None, fmt: str | None = None) -> str:
    """
        Tạo chuỗi metadata chuẩn để nhúng vào đầu text QR (checksum luôn là trường cuối,
        có dấu "]" đóng). Payload = metadata + " " + text.
        Ví dụ: [METADATA:parent=1000,order=1,total=5,video=doc_pdf,ts=2025-12-17T12:34:56,checksum=0123456789abcdef]
    """
    sv = video_utils.sanitize_meta_value
    extra = ""
    if fmt is not None:
        extra += f"fmt={sv(fmt)},"
    if frame is not None and frames is not None:
        extra += f"frame={int(frame)},frames={int(frames)},"
    return (
        f"{QR_METADATA_PREFIX}parent={sv(parent_id)},order={sv(order)},total={sv(total)},"
        f"{extra}video={sv(video_name)},ts={sv(timestamp)},checksum={checksum}{QR_METADATA_SUFFIX}"
    )


def _extract_metadata_from_text(text: str) -> dict[str, str] | None:
    """
        Parse metadata từ text QR nếu có prefix (không kiểm checksum).
        Trả về dict hoặc None nếu không có / sai cấu trúc.
    """
    meta, _body = video_utils.parse_qr_payload(text)
    return meta


def _split_long_chunk(chunk_text:str,max_chars:int=MAX_QR_CHARS)->list[str] :
    """
        Chia chunk dài thành các sub-chunk nhỏ hơn max_chars
        Cố gắng chia theo câu hoàn chỉnh để giữ ngữ nghĩa
    """
    if len(chunk_text.encode('utf-8'))<=max_chars:
        return [chunk_text]
    sentences = re.split(r'(?<=[.!?])\s+', chunk_text)
    sub_chunks=[]
    current=[]
    current_bytes=0
    for sent in sentences:
        sent_bytes=len(sent.encode('utf-8'))
        if current_bytes+sent_bytes>max_chars and current:
            sub_chunks.append(" ".join(current).strip())
            current=[sent]
            current_bytes=sent_bytes
        else:
            current.append(sent)
            current_bytes+=sent_bytes
    if current:
        sub_chunks.append(" ".join(current).strip())
    return [sc for sc in sub_chunks if sc]
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
_WORD = re.compile(r"\S+\s*|\s+")


def _hard_split_utf8(text: str, max_bytes: int) -> list[str]:
    """Cắt theo byte UTF-8, không bao giờ cắt giữa một ký tự."""
    out, cur, cur_b = [], [], 0
    for ch in text:
        b = len(ch.encode("utf-8"))
        if cur and cur_b + b > max_bytes:
            out.append("".join(cur))
            cur, cur_b = [], 0
        cur.append(ch)
        cur_b += b
    if cur:
        out.append("".join(cur))
    return out


def _split_for_qr(text: str, max_bytes: int) -> list[str]:
    """Cắt `text` thành các phần <= max_bytes byte UTF-8 mà "".join(parts) == text.

    Ưu tiên ranh giới câu, rồi ranh giới từ, cuối cùng cắt cứng theo byte (dòng dài không
    có khoảng trắng, URL, base64...). Khoảng trắng giữ nguyên, dính vào phần đứng trước.
    """
    if max_bytes < 4:
        raise ValueError("max_bytes too small for UTF-8")
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    units: list[str] = []
    pos = 0
    for m in _SENTENCE_END.finditer(text):
        units.append(text[pos:m.end()])
        pos = m.end()
    if pos < len(text):
        units.append(text[pos:])
    pieces: list[str] = []
    for u in units:
        if len(u.encode("utf-8")) <= max_bytes:
            pieces.append(u)
            continue
        for w in _WORD.findall(u):
            if len(w.encode("utf-8")) <= max_bytes:
                pieces.append(w)
            else:
                pieces.extend(_hard_split_utf8(w, max_bytes))
    parts, cur, cur_b = [], [], 0
    for piece in pieces:
        b = len(piece.encode("utf-8"))
        if cur and cur_b + b > max_bytes:
            parts.append("".join(cur))
            cur, cur_b = [], 0
        cur.append(piece)
        cur_b += b
    if cur:
        parts.append("".join(cur))
    return parts


# OpenCV (cả QRCodeDetectorAruco lẫn QRCodeDetector) đọc hỏng nhiều mã QR phiên bản 21, kể
# cả ảnh gốc chưa nén (đo: 7/40 và 5/8 hỏng; phiên bản 22 cùng nội dung: 40/40). Bỏ qua phiên
# bản này, và đọc lại từng frame ngay khi tạo: frame không đọc lại được thì thử phiên bản lớn
# hơn, vì một frame không đọc được làm cả lần dựng lại từ video bị từ chối.
_UNREADABLE_QR_VERSIONS = frozenset({21})
_QR_VERSION_RETRIES = 3


def _render_qr(prefixed_text: str, version: Optional[int]):
    qr = qrcode.QRCode(
        version=version,
        error_correction=constants.ERROR_CORRECT_L,
        box_size=10,
        border=4,
    )
    qr.add_data(prefixed_text)
    qr.make(fit=version is None)
    img = qr.make_image(fill_color="black", back_color="white")
    resized_img = img.resize((768, 768))
    frame = cv2.cvtColor(np.array(resized_img.convert("RGB")), cv2.COLOR_RGB2BGR)
    return frame, qr.version


def _frame_reads_back(frame, prefixed_text: str) -> bool:
    _meta, expected = video_utils.parse_qr_payload(prefixed_text)
    _m, body = video_utils._decode_frame_payload(frame, video_utils._detectors())
    return body is not None and body == expected


def _create_qr_frame(prefixed_text: str) -> Tuple[Optional[np.ndarray], bool]:
    """
    Tạo QR frame từ prefixed text. Trả về (frame, success).
    Thread-safe function để dùng với ThreadPoolExecutor.
    success=True chỉ khi frame vừa tạo ĐỌC LẠI ĐƯỢC đúng nội dung.
    """
    try:
        prefixed_bytes = len(prefixed_text.encode('utf-8'))
        if prefixed_bytes > MAX_QR_CHARS:
            return None, False

        frame, version = _render_qr(prefixed_text, None)
        for _ in range(_QR_VERSION_RETRIES + 1):
            if version is None or version > 40:
                return None, False
            if version not in _UNREADABLE_QR_VERSIONS and _frame_reads_back(frame, prefixed_text):
                return frame, True
            if version >= 40:
                break
            frame, version = _render_qr(prefixed_text, version + 1)
        print(f"⚠️ QR frame not readable back (last version {version})")
        return None, False
    except Exception as e:
        print(f"⚠️ QR creation failed: {e}")
        return None, False


def process_and_store_chunks(chunks:list[str],video_name:str,timestamp:str,max_workers:int=4)->tuple[str,list[Dict]]:
    """
        Hàm chính xử lý toàn bộ:
        - Chia chunk dài thành sub-chunk nếu cần
        - Thêm prefix metadata vào mỗi sub-chunk cho QR
        - Tạo QR frames
        - Lưu video
        - Chuẩn bị list metadata entries cho append_to_index
        - Trả về: video_path, list metadata_entries
    """
    if timestamp is None:
        timestamp = datetime.now().isoformat()

    # Danh sách tasks để xử lý song song
    qr_tasks = []  # List of (index, prefixed_text, metadata_entry)
    current_global_id = 0  # sẽ dùng để tạo ID cha và sub

    # Load existing meta để lấy ID tiếp theo
    from app.domains.vectorstore.store import _load_meta
    meta = _load_meta()
    existing_ids = [int(k.split('-')[0]) for k in meta.keys() if '-' in k or k.isdigit()]
    next_parent_id = max(existing_ids + [0]) + 1 if existing_ids else 0

    # Chuẩn bị tasks. Mỗi chunk → 1..N phần, mỗi phần là MỘT frame; header được dựng
    # với độ dài THẬT (không ước lượng), nên mọi phần đều vừa QR.
    def _header(pid: str, order: int, total: int, chk: str, frame: int, frames: int) -> str:
        return _make_metadata_string(pid, order, total, video_name, timestamp, chk,
                                     frame=frame, frames=frames, fmt=QR_PAYLOAD_FORMAT)

    planned: list[tuple[int, str, list[str]]] = []  # (chunk_index, parent_id, parts)
    worst_frames = 10 ** 6  # số chữ số tối đa cho frame/frames khi tính chỗ cho header
    for chunk_index, chunk in enumerate(chunks):
        pid = str(next_parent_id)
        next_parent_id += 1
        guess = 1
        for _ in range(6):  # total có thể tăng số chữ số → tính lại tới khi ổn định
            head = _header(pid, guess, guess, "0" * 16, worst_frames, worst_frames)
            budget = MAX_QR_CHARS - len(head.encode("utf-8")) - 1
            if len(chunk.encode("utf-8")) <= budget:
                parts = [chunk]
            else:
                # Same part size as before (SAFE_CHUNK_CHARS): larger QR versions decode
                # less reliably at 768 px.
                parts = _split_for_qr(chunk, min(SAFE_CHUNK_CHARS, budget))
            if len(str(len(parts))) <= len(str(guess)):
                break
            guess = len(parts)
        planned.append((chunk_index, pid, parts))

    frames_total = sum(len(parts) for _ci, _pid, parts in planned)
    if frames_total > worst_frames:
        raise ValueError(f"too many QR frames for one video: {frames_total}")
    task_index = 0
    for chunk_index, pid, parts in planned:
        total = len(parts)
        for order, part in enumerate(parts, start=1):
            prefixed_text = _header(pid, order, total, _compute_checksum(part),
                                    task_index, frames_total) + " " + part
            metadata_entry = {
                "text": part,
                "video": video_name,
                "timestamp": timestamp,
                "parent_id": pid if total > 1 else None,
                "sub_order": order if total > 1 else None,
                "total_parts": total if total > 1 else None,
                "is_subchunk": total > 1,
                "chunk_index": chunk_index,
                # checksum của phần này trong header QR: decode_frame đối chiếu để không trả
                # nội dung của frame khác (video bị nén lại / đổi fps / lặp frame).
                "qr_checksum": _compute_checksum(part),
            }
            qr_tasks.append((task_index, prefixed_text, metadata_entry))
            task_index += 1

    # Xử lý QR frames song song với ThreadPoolExecutor
    qr_frames = [None] * len(qr_tasks)  # Pre-allocate để giữ thứ tự
    metadata_entries = [None] * len(qr_tasks)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_index = {
            executor.submit(_create_qr_frame, prefixed_text): (idx, metadata_entry)
            for idx, prefixed_text, metadata_entry in qr_tasks
        }
        for future in as_completed(future_to_index):
            idx, metadata_entry = future_to_index[future]
            try:
                frame, success = future.result()
                if success and frame is not None:
                    qr_frames[idx] = frame
                    metadata_entries[idx] = metadata_entry
            except Exception as e:
                print(f"⚠️ Error processing QR task {idx}: {e}")

    # QR-PD-005: không được lặng lẽ bỏ phần nào. Frame nào không tạo được → cả lần ingest
    # thất bại, vì video sẽ thiếu nội dung mà index vẫn tưởng là đủ.
    failed = [i for i, f in enumerate(qr_frames) if f is None]
    if failed:
        raise ValueError(f"QR encode failed for {len(failed)}/{len(qr_tasks)} frames")
    for chunk_index, _pid, parts in planned:
        got = "".join(e["text"] for e in metadata_entries if e["chunk_index"] == chunk_index)
        if got != chunks[chunk_index]:
            raise ValueError(f"QR parts do not cover chunk {chunk_index} exactly")

    for i, e in enumerate(metadata_entries):
        e["frame_index"] = i  # physical seek pointer in the video just written
        e["qr_frame"] = i     # logical identity (header `frame`), stable across rebuilds

    if not qr_frames:
        raise ValueError("No valid QR frames created")

    # Lưu video QR là lưu trữ PHỤ (text chunk đã nằm trong FAISS index). Ghi hỏng (headless
    # thiếu codec) KHÔNG được chặn indexing → nuốt lỗi, trả video_path rỗng, pipeline đi tiếp.
    try:
        video_path = save_qr_frames_to_video(qr_frames, prefix=os.path.splitext(video_name)[0])
    except Exception as e:
        print(f"⚠️ [chunk_processor] Lưu video thất bại (bỏ qua, vẫn index): {e}")
        video_path = ""

    return video_path, metadata_entries
