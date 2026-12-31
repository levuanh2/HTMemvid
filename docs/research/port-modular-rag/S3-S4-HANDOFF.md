# Slice 3–4: retrieval và kho QR có scope theo chủ sở hữu

Nguồn StudyMap `d8b3e0d2d53eb9b9fcd5d961a540beb52f9ea295`, base HTMemvid `13101d18d53ed9ff6c62a5474a13e7a9407ea067` (`claude/nckh-port-modular-rag`). Scope theo #30, không nối route triển khai thật, không merge main.

## Lát 3

- Mang hybrid RRF scored, scoped FAISS (global/adaptive/subset/exact phục vụ nghiên cứu; adapter owner chọn subset), cache index snapshot nội tiến trình, kiểm kích thước vector; giữ canonical alias video cũ trong legacy hybrid.
- Mang citation strip khi chấm grade, không coi L2 distance là relevance; NLI device và log không lộ exception text; rerank status/calibration, chặn score không hữu hạn/ID lặp hoặc ngoài pool. `query_rewrite`, `adaptive_profile` và feature extractor Round 4 đồng phiên bản; lớp chọn profile không cấp quyền truy xuất.
- HTMemvid không có FPT embedding / quota accounting; không mang FPT rerank API, không mở provider mới. Giữ provider cục bộ và các backend cũ; usage arguments tương thích chỉ là metadata. Không bật adaptive runtime. `round4_shadow_execution` là dependency thuần của CLI feature extractor; phần evaluator/bộ fixture graph (slice 7) vẫn do lead phụ trách. Bộ test `test_round4_shadow_execution.py` upstream có 2 test gọi các module evaluator/pipeline chưa được mang; chưa đưa toàn bộ file test này vào slice 3 để tránh lấn slice 7, không sửa assertion hoặc skip test đang có. Query-structure test upstream giữ nguyên bao gồm CLI.

## Lát 4: API để lead nối ở slice 5–6

```python
from app.domains.auth.query_scope import authorize_sources
from app.domains.retrieval.owner_retriever import OwnerScopedRetriever

scope, grant = authorize_sources(registry_path, user_id=authenticated_uid, raw_sources=selected)
retriever = OwnerScopedRetriever(registry_path=registry_path, index_dir=index_dir,
                                 video_root=video_root, user_id=authenticated_uid,
                                 expected_grant=grant)
chunks = (retriever.retrieve(question, selected_sources=list(scope.source_stems), top_k=6)
          if scope.source_stems else [])
```

`OwnerScopedRetriever` phải cấu tạo với user_id xác minh từ auth, không phải request body; nhận các locator đã chọn, đọc lại registry và metadata *trước* khi đọc text và xếp hạng, so digest hai file sau retrieval. `expected_grant` binds route snapshot document IDs and registry digest to the retrieval invocation. Các request all-owned không chọn gì chỉ thấy tất cả source của owner tại thời điểm snapshot. Anonymous/public bị từ chối; không infer quyền từ filename hoặc ownership cache. Registry phải có owner rõ ràng, trạng thái `index_ready`/`ready`, canonical stem không trùng; chunk phải khớp cả `source_id` và `source_stem`. Legacy chỉ có stem/video không đủ bằng chứng ownership; bị loại khỏi adapter owner. Metadata dẫn video phải nằm trong video root đã cấp và tên video phải khớp stem. Không dùng `docstore.page_content` làm evidence; map LC position về ID được cấp và đọc text từ kho đủ điều kiện. IDMap raw phải là IDMap thực, không gán ID theo vị trí. Cần truyền expected embedding identity khi dùng query-vector injection cho index có identity đầy đủ.

Tier đọc owner: SQLite chỉ khi digest text khớp metadata (digest ghi trên đường append mới, không relabel dữ liệu cũ); fallback inline từ metadata đã ràng buộc, tiếp theo giải mã `(video,frame_index)` thật. Không coi row SQLite cũ trùng id là proof. QR checksum/format do DOT Anh làm riêng; test hiện tại chứng minh fixture ASCII có thể đọc qua QR chứ không chứng minh tỷ lệ phục hồi payload sản phẩm. Read-only override scope theo context, giữ decode cache legacy và cấm ghi; QR pointer của frozen copy không được thoát thư mục override.

`rebuild_owned_index` là adapter local, rebuild IDMap từ text đã được owner adapter cho phép và embedding callback tường minh, giữ đúng chunk ID, hash/copy bytes của các video đã chọn, không đưa text inline vào row có video. Tạo mới SQLite derived, metadata/registry riêng và manifest SHA256; không đổi active dir, không ghi Postgres, không upload object storage, không tự restore. `verify_manifest` chỉ kiểm integrity và owner của gói, **không** thay auth live hoặc chữ ký số. Registry gói chỉ dùng cho research snapshot cô lập. Chỉ mở gói private đã cấp quyền, không dùng manifest/FAISS pickle tải bên ngoài chưa tin cậy. Cần thêm quiescence / atomic version binding / final delivery recheck ở slice 5–6 trước khi coi là runtime isolation; registry snapshot có thể đổi sau lần recheck cuối. L1/semantic cache, Memory Tree, route status, stream và HITL cũng cần revalidation theo source ID, không dùng stem-only helper như proof thực tế. Legacy route hiện vẫn chưa đổi, public path không được bật.

Guard store: từ chối append vào raw index sai dimension, hỏng hoặc không có map ID; không xoá index để chữa. Existing LC không đọc được phải refuse thay vì đè index mới; index identity hoàn chỉnh lệch thì refuse, identity legacy không đủ bằng chứng vẫn UNKNOWN. Không rebuild index production hoặc đổi flags.

## Evidence

Python 3.11.18, requirements hiện tại + pin local `transformers==5.18.0` (không đổi manifest). PyTorch 2.5.1+cpu, sentence-transformers 6.3.0; imports thật thành công và `transformers.utils.is_torch_available()` True; chưa chạy model thật. `python scripts/build_proto.py` trước full tests. Isolated SQLite/file fixtures, không credentials, model load/warmup disabled, offline HF, Python network guard non-loopback. FAISS thật, OpenCV QR video fixture thật; không phải số đo research benchmark. Test #29 sửa fixture summary vẫn là PR riêng, không cherry-pick vào nhánh này; chạy prospective ghép local để thẩm định, không gọi là tích hợp. CI hiện chỉ chạy pull_request target main; cần lead chạy gate trên đúng SHA kết hợp sau review/owner approval.
