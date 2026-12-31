# Thiết kế đo cho NCKH MemVidX: video QR làm kho tri thức cho RAG

Ngày: 2026-12-31. Mốc so sánh: `main` @ `9c157f68`. Hạn đề tài: cuối tháng 3/2027.

Phạm vi (theo Anh): đề tài làm rõ việc lưu dữ liệu dạng video mã QR. Tầng RAG kế thừa từ
StudyMap và được giữ cố định khi đo, để mọi khác biệt đo được là do tầng lưu trữ.

## Câu hỏi nghiên cứu

| RQ | Câu hỏi | Chỉ số chính | Công cụ |
|---|---|---|---|
| RQ1 | Video QR tốn bao nhiêu dung lượng và thời gian so với lưu text thường, và codec, mức sửa lỗi, cỡ khung, cỡ chunk thay đổi điều đó thế nào? | `expansion_vs_text`, `video_bytes`, `encode_sec`, `decode_sec` | `BE/research/qr_roundtrip` (đã có) |
| RQ2 | Video chịu được bao nhiêu hỏng hóc (mất khung, nén lại, thu nhỏ, nhiễu) trước khi mất dữ liệu, và bộ giải mã hay mã sửa lỗi giữa các khung cải thiện được bao nhiêu? | `exact_rate`, `mean_cer`, `silent_corrupt` theo mức hỏng | mở rộng bench (Le Le, issue #30) |
| RQ3 | Đọc text từ video thay vì sqlite thì độ trễ và chất lượng truy xuất thay đổi thế nào? | nDCG@6, MRR@6, Recall@6, P50/P95 độ trễ truy vấn | bộ đánh giá mang từ StudyMap (lát 1, 7) |

## Biến

- **Độc lập:** codec (`mp4v`, `MJPG`, `FFV1`, H.264 khi có), mức sửa lỗi QR (L/M/Q/H), cỡ khung
  (512/768/1024 px), cỡ chunk (800/1100/1700 byte), định dạng payload (`prod`/`fixed`), bộ giải mã
  (`cv2.QRCodeDetector`/`QRCodeDetectorAruco`), mức hỏng (RQ2), nguồn text (sqlite/video, RQ3).
- **Cố định:** corpus, model embedding, cấu hình retrieval (E2/E3/Adaptive như StudyMap), seed.

## Quy trình

1. Mỗi cấu hình chạy trên cùng corpus, ghi CSV một dòng một cấu hình (đã có ở RQ1).
2. Lặp lại 5 lần cho chỉ số thời gian, báo trung vị và khoảng tứ phân vị.
3. So sánh giữa hai cấu hình dùng bootstrap ghép cặp theo chunk (RQ1, RQ2) hoặc theo câu hỏi
   (RQ3), 5.000 mẫu, seed cố định, CI 95%; nhiều phép so sánh thì hiệu chỉnh Holm.
4. Mỗi kết quả kèm commit, phiên bản OpenCV/qrcode/Python và băm SHA-256 của CSV.

## Dữ liệu

- RQ1, RQ2: tài liệu tiếng Việt của repo (lần đo đầu, 17,5 KB) rồi mở rộng sang corpus v2.
- RQ3: corpus v2 và bộ câu hỏi từ StudyMap. Theo quyết định D4, nhãn được một người duyệt có AI
  hỗ trợ, không phải nhãn người độc lập, và corpus v2 không phải blind test. Báo cáo phải ghi rõ.

## Kết quả đã có (31/12, lần đo 1-2, 252 cấu hình)

- Định dạng `prod` hiện tại: khôi phục đúng 0% chunk, do metadata thiếu dấu `]`.
- Với `fixed`: `cv2.QRCodeDetector` đúng trung bình 57%, kể cả trên FFV1 không mất dữ liệu;
  `QRCodeDetectorAruco` đúng 80-87%, và 100% ở 34/54 cấu hình. Không có `silent_corrupt`.
- Dung lượng: mp4v khoảng 150 lần text, FFV1 31-58 lần, gzip 0,42 lần.
- Nhận định ban đầu: điểm nghẽn là bộ giải mã, không phải codec. Cần lặp lại và có CI trước khi đưa
  vào báo cáo.

## Giới hạn đã biết

- Corpus lần đầu nhỏ (17-23 chunk mỗi cấu hình), nên tỉ lệ còn thô.
- OpenCV bản pip trên máy thử không ghi được `avc1` (H.264); RQ2 cần ffmpeg để nén lại.
- Chỉ chạy CPU, model miễn phí, không API trả phí, không GPU (D5).
