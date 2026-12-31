# Bộ đo round-trip văn bản ↔ video QR (NCKH MemVidX)

Câu hỏi đo: khi MemVidX lưu tri thức thành video mã QR, mỗi cấu hình tốn bao nhiêu
dung lượng và khôi phục lại đúng được bao nhiêu văn bản?

Biến thay đổi: codec video (`mp4v` như ingest hiện tại, `avc1`, `MJPG`, `FFV1` không
mất dữ liệu), mức sửa lỗi QR (L/M/Q/H), cỡ khung (px), cỡ chunk (byte), định dạng
payload (`prod` như ingest hiện tại, `fixed` có dấu `]` đóng metadata), bộ
giải mã (`opencv` = `cv2.QRCodeDetector` như ingest hiện tại, `aruco` = `cv2.QRCodeDetectorAruco`).

Chỉ số mỗi cấu hình:

| Cột | Ý nghĩa |
|---|---|
| `decode_rate` | tỉ lệ khung đọc được QR |
| `checksum_ok_rate` | tỉ lệ khung tách được metadata và checksum khớp |
| `exact_rate` | tỉ lệ chunk khôi phục giống hệt bản gốc |
| `mean_cer` | character error rate trung bình (khung không đọc được = 1.0) |
| `silent_corrupt` | số khung sai mà checksum vẫn qua (nguy hiểm nhất cho RAG) |
| `video_bytes`, `expansion_vs_text` | dung lượng video và hệ số phình so với text UTF-8 |
| `gzip_bytes` | đối chứng nén text thường |
| `px_per_module` | số pixel cho mỗi module QR, yếu tố chính quyết định độ bền khi nén |
| `encode_sec`, `decode_sec` | thời gian ghi và khôi phục |

## Chạy

Từ thư mục `BE`, cần `opencv-python-headless`, `qrcode[pil]`, `numpy` (có trong `requirements.txt`):

```
python -m research.qr_roundtrip.cli --input duong/dan/tai_lieu.txt --out ket_qua.csv
python -m pytest -q tests/test_qr_roundtrip_payload.py tests/test_qr_roundtrip_bench.py
```

Lưới mặc định: `mp4v,FFV1` × `L,M` × `512,768,1024` px × `800,1700` byte × `prod,fixed` × `opencv,aruco`.

## Phát hiện khi đọc code (commit 9c157f6)

`chunk_processor._make_metadata_string` không ghi dấu `]` đóng metadata, trong khi
`video_utils.decode_video_qr`, `decode_frame` và `rebuild_index_from_video` đều tìm `]`
để tách metadata. Hệ quả:

1. Text khôi phục từ video dính cả chuỗi `[METADATA:...` ở đầu, và checksum không bao
   giờ được kiểm (`chunk_text_store.rebuild_from_videos` sẽ ghi text bẩn vào sqlite).
2. Nếu chunk chứa `]` (ví dụ `a[0]`), decoder cắt sai chỗ, checksum lệch, khung bị bỏ.
3. Tham số `total` được truyền vào nhưng không được ghi vào payload.

`tests/test_qr_roundtrip_payload.py` ghi nhận hành vi này. Bộ đo chạy cả `prod` và
`fixed` để lượng hoá ảnh hưởng. Sửa ingest cần parser tương thích ngược với video cũ.
