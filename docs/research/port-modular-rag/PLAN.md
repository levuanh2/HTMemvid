# Kế hoạch mang Modular RAG từ StudyMap sang HTMemvid

Ngày: 2026-12-31. Nhánh: `claude/nckh-port-modular-rag`.

- **Nguồn:** `levuanh2/memvid_baocaototnghiep`, nhánh `integ/modular-rag` @ `d8b3e0d2` (29/12/2026).
- **Đích:** `levuanh2/HTMemvid` `main` @ `9c157f68` (18/7/2026). Mốc so sánh: tag `baseline/htmemvid-9c157f6`.
- Hai repo không chung lịch sử git (StudyMap không có commit `9c157f68`), nên mang sang bằng cách chép file theo từng lát, mỗi lát kèm test của StudyMap.

## Phạm vi

Mang sang: tầng RAG (retrieval, rerank, NLI, evidence gate, query graph, cache) và bộ đánh giá
(metrics nDCG/MRR, bootstrap, aggregate, judge, dataset, corpus v2), cùng các bản sửa của chúng.

Chưa mang sang: quiz, study map, review, attempts, tài liệu và chia sẻ công khai trên Postgres,
đo usage, hạ tầng phát hành M1 (Caddy, GHCR, restore). Đây là tính năng của ứng dụng StudyMap,
không thuộc tầng RAG. Cần Anh xác nhận nếu muốn mang cả những phần này.

## Chỗ đụng với lưu trữ video QR

1. **`chunk_text_store`:** StudyMap đã bỏ tầng giải mã video (chỉ còn sqlite và text inline).
   HTMemvid phải GIỮ tầng thứ ba `(video, frame_index)` + LRU, vì đề tài NCKH đo chính tầng này.
2. **Phạm vi truy vấn:** `auth/query_scope`, `vectorstore/allowlist`, `persistence`, `rebuild` của
   StudyMap đọc Postgres (`app.db`, `documents`). HTMemvid dùng JSON + sqlite, nên cần adapter:
   chỉ tài liệu của chủ sở hữu, không có tài liệu công khai, fail-closed (giữ quyết định D3).
3. **`llm_factory`:** gọi `usage.accounting` (đo quota). HTMemvid chưa có, dùng stub không làm gì.
4. **`ingest_graph`:** StudyMap không ghi video. Giữ `chunk_processor` + `video_utils` của HTMemvid,
   chỉ gộp phần late chunking, enrich, document loader mới.
5. **`main.py`:** 3.631 dòng (HTMemvid) so với 7.541 dòng (StudyMap). Chỉ mang route và cờ cấu hình
   liên quan `/query` và đánh giá, không chép cả file.
6. **Nhãn corpus v2:** theo quyết định D4, nhãn được một người duyệt có AI hỗ trợ, không phải nhãn
   người độc lập, và corpus v2 không phải blind test. Báo cáo NCKH phải ghi rõ điều này.

## Các lát

| Lát | Nội dung | Trạng thái |
|---|---|---|
| 1 | `evaluation/` phần lá: metrics, publication, status, aggregate, judge, quality_metrics, f1_at_k, benchmark_readiness, metrics_v2_reference, `scripts/tinh_lai_aggregate.py` + 5 file test | xong, 63 test qua |
| 2 | `shared/` phần lá: log_privacy, device, text_norm, interfaces rag/retriever/errors, bản sửa đường dẫn Windows trong source_id (giữ ghi chú video) + 2 file test | xong, 34 test qua |
| 3 | `domains/retrieval`: hybrid, rerank, nli, grading, citation, query_rewrite, scoped_faiss, adaptive_profile | xong (PR #33, Dot Business, merge d66e504) |
| 4 | `domains/vectorstore` + `chunk_text_store` giữ tầng video; adapter phạm vi thay Postgres | xong (PR #33) |
| 5 | `graphs`: evidence_gate, evidence_parity, rag_adapters, hitl, local_trace, state, query_graph | đang làm: 4 module lá (evidence_gate, rag_adapters, hitl, local_trace) đã vào; test của chúng cần evidence_parity + query_graph nên vào cùng phần còn lại |
| 6 | cấu hình + nối `main.py` cho `/query`; `llm_factory` + `llm_cache` | 6a xong: `llm_cache` epoch/scope + `evidence_parity` (2ef66db, 865 test qua); còn 6b |
| 7 | `evaluation` dataset/runner + corpus v2; chạy đo baseline và bản đã mang sang | chưa |

Mỗi lát: chạy test StudyMap tương ứng, và test cũ của HTMemvid không được vỡ.

Ghi chú lát 2: chưa mang `shared/interfaces/object_storage.py` (kho object của StudyMap) và
`migration_guard`/`e2e_guard` (gắn với Postgres); xét lại ở lát 6 nếu `llm_factory` cần.

Môi trường test: Python 3.11 (như CI), `pip install -r BE/requirements.txt`, rồi ghim
`transformers==5.18.0` (như StudyMap) vì bản mới hơn lỗi import với `torch==2.5.1+cpu`.
Chạy `python scripts/build_proto.py` trước khi chạy test gRPC. Trên `main`: 644 test qua,
2 hỏng sẵn (`test_source_id::test_path_and_backslash_stripped`, được lát 2 sửa, và
`test_summary_ownership::test_owner_generate_cache_hit`).

Ghi chú phụ thuộc (31/12): thử mang riêng `llm_cache` + `evidence_parity` thì 23 test cũ
(`test_llm_cache`, `test_single_flight`) hỏng, vì API cache của StudyMap đòi phạm vi (scope)
và epoch, kéo theo `query_graph` và `main.py`. Nên lát 5-6 phải dựng trên kết quả lát 3-4
(Dot Business, xem issue #30), không làm song song từng file.

## Việc còn lại của lát 5-6 (31/12, sau 2ef66db)

Thử chép `query_graph.py` của StudyMap (giữ `IngestState` của HTMemvid, chỉ thay `QueryState`):
import được, nhưng 37 test hỏng vì những thứ sau chưa có ở HTMemvid:

1. `wiring.build_graphs` và `main.py` còn gọi `build_query_graph(index_meta_path=..., search_index=...,
   get_session_history=...)` theo chữ ký cũ. Bản mới bắt buộc `retriever`, nhận thêm `da_huy`,
   `find_memory_candidates`, `answer_from_memory`. Phải giữ `process_and_store_chunks` (ingest QR).
2. `main.py` chưa có `RETRIEVER` (composition root), `_query_da_huy`, `_hitl_active`,
   `_evidence_gate_on`.
3. `memory/tree.py` chưa có hai pha `find_memory_candidates` / `answer_from_memory_candidates`.
4. Route `/query` chưa dựng `authorized_scope` (dùng `query_scope.build_query_scope` của #33).
   `check_sources_node` mới từ chối `cache_scope` khác public nếu thiếu scope này.
5. Thêm cờ `RAG_PIPELINE=legacy|modular` để chạy lại đường cũ khi so với baseline.

Bản làm dở được lưu ngoài repo, không đẩy lên.
