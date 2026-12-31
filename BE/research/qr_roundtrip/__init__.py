"""Bộ đo round-trip văn bản ↔ video QR cho đề tài NCKH MemVidX.

Đo một câu hỏi: khi lưu tri thức dạng video mã QR, mỗi cấu hình (codec, mức sửa lỗi
QR, cỡ khung, cỡ chunk) tốn bao nhiêu dung lượng và khôi phục đúng được bao nhiêu
văn bản. Không gọi LLM, không cần GPU, chạy được trên CPU.
"""
