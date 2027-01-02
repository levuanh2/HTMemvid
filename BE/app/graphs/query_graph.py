from __future__ import annotations

import json
import hashlib
import inspect
import logging
import math
import os
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from langgraph.graph import END, StateGraph

from app.log_privacy import QUERY_FAILURE_MESSAGE, exception_kind, node_metadata
from app.graphs.logger import _Timer, ctx_submit, log_node_event
from app.graphs import local_trace as _local_trace
from app.graphs.rag_adapters import HybridRetrieverAdapter, LegacyRerankerAdapter, LegacyMemoryAnswer
from app.graphs import evidence_gate as _evidence_gate
from app.graphs import evidence_presentation as _evidence_presentation
from app.graphs import evidence_parity as _evidence_parity
from app.domains.auth import query_scope as _query_scope
from app.domains.vectorstore.allowlist import AllowlistError
from app.graphs.sqlite_checkpointer import sqlite_saver_from_path
from app.graphs.state import QueryState
from app.domains.cache import llm_cache
from shared.interfaces import errors as _loi
from app.domains.retrieval import citation, grading, nli, query_rewrite, rerank
from app.domains.retrieval import adaptive_profile as _adaptive
from app.domains.retrieval.ensemble_retriever import hybrid_retrieve_with_ensemble
from shared.interfaces.retriever import Retriever, PublicRetriever
from shared.config import get_settings
def _phan_loai_loi(exc: BaseException) -> Optional[str]:
    """Mã lỗi cho một ngoại lệ bắt được ở đường truy hồi.

    Thứ tự có chủ đích:

    1. Ngoại lệ TỰ KHAI mã (`MA_LOI`) — mọi lỗi của tầng embedding và của chỉ mục đều
       thuộc nhóm này. Đây là đường chính, và nó không đoán gì cả.
    2. Chỉ khi nào không ai khai, mới xét tới hình dạng chuỗi — và CHỈ cho đúng một
       thứ: `ValueError` về số chiều/hình dạng do numpy/FAISS ném khi vector truy vấn
       không khớp index. Đó là lỗi chỉ mục THẬT.

    Vì sao bước 2 hẹp đến thế: bản cũ dò chữ "embedding" trong thông báo, mà mọi lỗi
    của nhà cung cấp embedding đều có chữ đó. Ở đây bước 1 đã bắt hết chúng trước, nên
    bước 2 không còn cách nào chạm tới lỗi provider nữa.
    """
    ma = _loi.ma_loi(exc)
    if ma:
        return ma
    if isinstance(exc, ValueError):
        van = str(exc).lower()
        if any(k in van for k in ("dim mismatch", "dimension", "shape", "not aligned")):
            return _loi.INDEX_INCOMPATIBLE
    return None


_log = logging.getLogger(__name__)

def run_with_timeout(fn: Callable[[], Any], timeout: float, *, propagate_ctx: bool = False) -> Any:
    """Chạy `fn` và BỎ CHỜ sau `timeout` giây. Ném TimeoutError khi quá hạn.

    Vì sao cần hàm này thay vì `with ThreadPoolExecutor(...) as ex:` như trước:
    `__exit__` của executor gọi `shutdown(wait=True)`, nên nó CHẶN cho tới khi
    worker chạy xong rồi TimeoutError mới tới được `except`. Kết quả là timeout
    hoàn toàn vô hiệu — đo được: đặt timeout=2 cho một việc 8 giây thì khối
    `with` vẫn thoát ở giây 8, không phải giây 2.

    Điều đó làm mọi hạn giờ trong graph này thành trang trí, trong đó nặng nhất
    là NLI: `NLI_TIMEOUT_SEC=90` mà node `VerifyContext` chạy 197 giây.

    `shutdown(wait=False)` không giết được thread (Python không cho), nhưng nó
    trả quyền điều khiển về ngay — đúng nghĩa của timeout: thôi chờ, đi tiếp
    bằng đường dự phòng. Công việc bỏ lại tự kết thúc rồi thread tự thu.
    """
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        fut = ctx_submit(ex, fn) if propagate_ctx else ex.submit(fn)
        return fut.result(timeout=timeout)
    finally:
        ex.shutdown(wait=False)


def _project_parallel(state: dict, idxs: list[int]) -> dict:
    """Áp CÙNG MỘT hoán vị/lọc `idxs` lên mọi danh sách song song với `retrieved_chunks`.

    `retrieved_chunks`, `retrieved_chunk_ids`, `retrieved_stems`, `rerank_scores` là các
    list khớp nhau theo vị trí; `_attach_evidence` (main.py) đọc chúng theo cùng chỉ số
    `i` để dựng khung "Bằng chứng". Node nào sắp lại chunk mà quên sắp lại một list —
    như rerank từng làm với `retrieved_stems` (POST-01) — là gắn nhầm tên tài liệu cho
    đoạn trích. Mọi node lọc/sắp chunk đi qua đây.

    Một list phụ dài KHÁC `retrieved_chunks` thì đã lệch từ trước; chiếu nó theo chỉ số
    chỉ đổi lỗi này lấy lỗi khác, nên trả `[]` (không biết) thay vì một ánh xạ sai.
    `retrieved_sources` dựng lại từ stems đã chiếu (thứ tự xuất hiện, không trùng)."""
    chunks = state.get("retrieved_chunks") or []
    n = len(chunks)
    out: dict = {"retrieved_chunks": [chunks[i] for i in idxs]}
    parallel_keys = ["retrieved_chunk_ids", "retrieved_stems", "rerank_scores"]
    if "public_evidence_refs" in state:
        parallel_keys.append("public_evidence_refs")
    for key in parallel_keys:
        seq = state.get(key)
        if not isinstance(seq, list) or not seq:
            if key != "rerank_scores":
                out[key] = []
            continue
        if len(seq) != n:
            _log.warning("[project] %s có %d phần tử, retrieved_chunks có %d → bỏ (không chiếu lệch)",
                         key, len(seq), n)
            out[key] = []
            continue
        out[key] = [seq[i] for i in idxs]
    stems = out.get("retrieved_stems") or []
    sources: list[str] = []
    for s in stems:
        s = (s or "").strip()
        if s and s not in sources:
            sources.append(s)
    # Ghi cả khi phép chiếu làm rỗng stems (lệch độ dài, hoặc lọc hết): nếu không, nguồn
    # CŨ chưa lọc của state còn nguyên và lọt vào payload.sources (review agy P2-3).
    if stems or state.get("retrieved_stems"):
        out["retrieved_sources"] = sources
    return out


def _valid_unique_indices(ranked, n: int) -> list[int]:
    """Chỉ số hợp lệ, không trùng, giữ thứ tự reranker trả về."""
    seen: set[int] = set()
    idxs: list[int] = []
    for item in ranked or []:
        try:
            i = int(item[0])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= i < n and i not in seen:
            seen.add(i)
            idxs.append(i)
    return idxs


class _LateBoundCacheFacade:
    """Looks up `llm_cache` (this module's global) on every attribute access."""

    def __getattr__(self, name: str) -> Any:
        return getattr(llm_cache, name)


def _gate_data_version(cache_facade: Any, cache_scope: str) -> Any:
    """PR-R3-06: index version + cache epoch (PR-R3-07 `data_version`) for the evidence
    gate's STALE_EVIDENCE check; None when it cannot be read (the gate then cannot decide
    and never reports STALE_EVIDENCE). Called only with RAG_EVIDENCE_GATE=1."""
    try:
        dv = getattr(cache_facade, "data_version", None) or llm_cache.data_version
        return dv(cache_scope)
    except Exception:
        return None


def _adaptive_profile_of(state: dict) -> str:
    """The profile chosen for this request. Missing or unknown -> QUALITY (today's path)."""
    d = state.get("retrieval_profile")
    p = d.get("selected_route") if isinstance(d, dict) else None
    return _adaptive.FAST if p == _adaptive.FAST else _adaptive.QUALITY


def build_query_graph(
    *,
    data_dir: Path,
    jobs_update: Callable[..., None] | None,
    # cache helpers
    make_cache_key: Callable[..., str],
    get_cached: Callable[[str], Optional[dict]],
    set_cached: Callable[[str, dict], None],
    # source status helpers
    check_sources_status: Callable[[list], dict],
    get_source_status_by_stem: Callable[[str], Optional[dict]],
    # retrieval + generation
    summarize_results: Callable[..., str],
    query_with_memory_tree: Callable[..., Any],
    # Bắt buộc: composition root (`main.py`) là nơi duy nhất biết implementation cụ thể.
    # Chú ý — hợp đồng THẬT rộng hơn `Retriever` khi bật USE_LC_ENSEMBLE: nhánh ensemble
    # còn gọi `retrieve_bm25_only`/`retrieve_faiss_only`. Nợ có sẵn, ghi ở .playbook.
    retriever: Retriever,
    da_huy: Callable[[str], bool] | None = None,
    # Round 2 PR-1c: hai pha Memory Tree. Có cả hai thì chỉ PHA TÌM chạy dưới hạn
    # MEMORY_TREE_TIMEOUT; pha sinh chạy đúng một lần sau khi cổng chọn Memory Tree.
    # Thiếu (test cũ, caller cũ) thì dùng `query_with_memory_tree` một phát như trước.
    find_memory_candidates: Callable[..., Any] | None = None,
    answer_from_memory: Callable[..., Any] | None = None,
    log_sink: Callable[..., Any] | None = None,
    retrieval_cache_get: Callable[..., Any] | None = None,
    retrieval_cache_put: Callable[..., Any] | None = None,
    checkpointer_factory: Callable[[Path], Any] | None = None,
    cache_facade: Any = None,
    usage_context_factory: Callable[[Any], Any] | None = None,
    token_sink: Callable[..., Any] | None = None,
    # Round 3 (EVAL-GRAPH-AUTH-01): auth policy for THIS graph instance. None keeps the
    # production behaviour (read AUTH_PROTECT_APP_APIS on every request). Evaluation
    # passes False for its own isolated graph instead of touching the process-wide env,
    # so concurrent production graphs still enforce auth.
    auth_required: Callable[[], bool] | bool | None = None,
    # S5: server-side policy and dedicated public-store seam (not wired in production).
    public_scope_required: Callable[[], bool] | bool | None = None,
    public_retriever: PublicRetriever | None = None,
    # Slice 6b part 2: per-request retriever from the request's verified scope
    # (OwnerScopedRetriever bound to a fresh owner grant, or the legacy retriever only in
    # the benchmark-only whole-corpus mode). None keeps the single `retriever` (tests).
    retriever_for_state: Callable[..., Any] | None = None,
    # Slice 6b part 3: re-read the Memory Tree candidate's evidence texts through the
    # owner-bound retriever before the pre-generation gate (candidates carry IDs only).
    memory_evidence_texts: Callable[..., Any] | None = None,
) -> Any:
    """
    LangGraph Query pipeline:
    CacheLookup -> RetrieveMemory(optional) -> RetrieveFAISS -> ContextBuilder -> GenerateAnswer
    -> Evaluate(optional) -> FeedbackLoop(max_retry=2) -> Finalize

    Giữ nguyên API contract bằng cách trả về (payload, status_code) qua state["payload"]/state["status_code"].
    """
    # Default = production, LATE-bound like the original code: the global name is looked
    # up at call time, so a reload of llm_cache or a monkeypatch of log_node_event still
    # takes effect. Binding the function object as a parameter default froze it at
    # import time (full-suite regression found before review).
    if log_sink is None:
        def log_sink(*a: Any, **k: Any) -> Any:
            return log_node_event(*a, **k)
    if cache_facade is None:
        # Round 3 PR-R3-04: same late binding for the cache facade. A module object as
        # the parameter default froze the identity at import time, so a reloaded or
        # monkeypatched llm_cache was invisible to graphs built with the default.
        cache_facade = _LateBoundCacheFacade()
    if retrieval_cache_get is None:
        def retrieval_cache_get(*a: Any, **k: Any) -> Any:
            return llm_cache.retrieval_get(*a, **k)
    if retrieval_cache_put is None:
        def retrieval_cache_put(*a: Any, **k: Any) -> Any:
            return llm_cache.retrieval_put(*a, **k)
    # PR-R3-10: local opt-in trace (RAG_LOCAL_TRACE=1 + RAG_LOCAL_TRACE_PATH). Read once at
    # build time; off (the default) leaves the sink, the cache getter, every node and the
    # compiled graph exactly as before.
    _trace_on = _local_trace.enabled()
    if _trace_on:
        log_sink = _local_trace.tee_sink(log_sink)
        retrieval_cache_get = _local_trace.wrap_retrieval_cache_get(retrieval_cache_get)

    def _usage_context(state: dict):
        from app.domains.usage import UsageReservationContext
        factory = usage_context_factory or UsageReservationContext.from_dict
        return factory(state.get("usage_context"))

    def _call_with_usage(callback, *args, state: dict, attempt_id: str, **kwargs):
        """Preserve injected-test callback compatibility while production gets context."""
        try:
            parameters = inspect.signature(callback).parameters.values()
            accepts = any(
                item.name == "usage_context" or item.kind == item.VAR_KEYWORD
                for item in parameters
            )
        except (TypeError, ValueError):
            accepts = False
        if accepts:
            kwargs["usage_context"] = _usage_context(state)
            kwargs["usage_attempt_id"] = attempt_id
        return callback(*args, **kwargs)

    AI_TIMEOUT = int(os.getenv("AI_TIMEOUT_SEC", "180"))
    EVAL_ENABLED = (os.getenv("EVAL_ENABLED", "false") or "").strip().lower() == "true"
    EVAL_THRESHOLD = float(os.getenv("EVAL_THRESHOLD", "0.6"))
    HYBRID_TOP_K = int(os.getenv("HYBRID_TOP_K", "4"))
    # Hai cờ anh em, TRƯỚC ĐÂY hai ngữ nghĩa ngược nhau: ENSEMBLE dùng `not in (falsy)`
    # nên giá trị lạ ("maybe") ra True, QA_CHAIN dùng `in (truthy)` nên ra False. Cùng một
    # giá trị env, hai câu trả lời. Thống nhất về danh sách truthy (2026-08-29) — "1"/"0"
    # cho kết quả y hệt trước, chỉ giá trị rác mới đổi, và đổi theo hướng an toàn hơn.
    _truthy = lambda v: (v or "").strip().lower() in ("1", "true", "yes", "on")
    USE_LC_ENSEMBLE = _truthy(os.getenv("USE_LC_ENSEMBLE", "1"))
    USE_LC_QA_CHAIN = _truthy(os.getenv("USE_LC_QA_CHAIN", "1"))
    QUERY_STREAM_TOKENS = (os.getenv("QUERY_STREAM_TOKENS", "1") or "").strip().lower() in ("1", "true", "yes", "on")
    INCLUDE_CHUNK_SOURCE_TAGS = (os.getenv("INCLUDE_CHUNK_SOURCE_TAGS", "0") or "").strip().lower() in (
        "1", "true", "yes", "on"
    )
    # Timeout ri\u00eang cho Memory Tree \u2014 fallback FAISS n\u1ebfu v\u01b0\u1ee3t
    MEMORY_TREE_TIMEOUT = int(os.getenv("MEMORY_TREE_TIMEOUT_SEC", "15"))

    # C\u1edd t\u00ednh n\u0103ng m\u1edbi (CRAG / Supervisor / HITL) \u0111\u1ecdc qua get_settings() \u2014 \u0111\u1ecdc 1 l\u1ea7n
    # t\u1ea1i build time, c\u00f9ng v\u00f2ng \u0111\u1eddi v\u1edbi c\u00e1c os.getenv \u1edf tr\u00ean. M\u1eb7c \u0111\u1ecbnh t\u1eaft \u2192 graph y h\u1ec7t c\u0169.
    _s = get_settings()
    CRAG_ENABLED = _s.crag_enabled
    CRAG_RELEVANCE_THRESHOLD = _s.crag_relevance_threshold
    CRAG_WRONG_FLOOR = _s.crag_wrong_floor
    CRAG_REWRITE_MAX = _s.crag_rewrite_max
    SUPERVISOR_ENABLED = _s.supervisor_enabled
    HITL_ENABLED = _s.hitl_enabled
    # Rerank (Two-Stage Retrieval), bật mặc định và có thể tắt cho ablation.
    RERANK_ENABLED = _s.rerank_enabled
    RERANK_CANDIDATE_K = max(_s.rerank_candidate_k, HYBRID_TOP_K)
    RERANK_TOP_N = _s.rerank_top_n if _s.rerank_top_n > 0 else HYBRID_TOP_K
    RERANK_TIMEOUT = _s.rerank_timeout_sec
    # Khi bật rerank: Stage 1 (RetrieveFAISS) lấy candidate pool rộng, Stage 2
    # (RerankDocuments) lọc xuống RERANK_TOP_N.
    RETRIEVE_TOP_K = RERANK_CANDIDATE_K if RERANK_ENABLED else HYBRID_TOP_K
    # Adaptive E2/E3 (FAST/QUALITY), per request. Off by default: the compiled graph,
    # cache behaviour and every node are exactly as before. It needs the reranker stage,
    # because QUALITY is "the same pool + reranker"; without rerank there is nothing to pick.
    _adaptive_asked = (os.getenv("ADAPTIVE_RETRIEVAL_ENABLED", "0") or "").strip().lower() in (
        "1", "true", "yes", "on")
    ADAPTIVE_RETRIEVAL = _adaptive_asked and RERANK_ENABLED
    if _adaptive_asked and not RERANK_ENABLED:
        _log.warning("adaptive_retrieval_disabled reason=rerank_disabled")
    # Local demo/evidence only: also copy the safe trace into the response payload.
    ADAPTIVE_TRACE_PAYLOAD = ADAPTIVE_RETRIEVAL and (
        os.getenv("ADAPTIVE_TRACE_PAYLOAD", "0") or "").strip().lower() in ("1", "true", "yes", "on")
    # NLI (contradiction-check), bật mặc định và có thể tắt cho ablation.
    NLI_ENABLED = _s.nli_enabled
    NLI_CONTRADICTION_THRESHOLD = _s.nli_contradiction_threshold
    NLI_TIMEOUT = _s.nli_timeout_sec
    NLI_MAX_PAIRS = _s.nli_max_pairs
    # HITL hi\u1ec3n th\u1ecb c\u00e2u tr\u1ea3 l\u1eddi sau khi duy\u1ec7t \u2192 t\u1eaft stream token \u0111\u1ec3 kh\u00f4ng l\u1ed9 b\u1ea3n nh\u00e1p ch\u01b0a duy\u1ec7t.
    if HITL_ENABLED:
        QUERY_STREAM_TOKENS = False

    def _set_job(job_id: str, **kw: Any) -> None:
        if jobs_update is None:
            return
        try:
            jobs_update(job_id, **kw)
        except Exception:
            pass

    def _env_auth_required() -> bool:
        return (os.getenv("AUTH_PROTECT_APP_APIS", "false") or "").strip().lower() in (
            "1", "true", "yes", "on")

    if auth_required is None:
        _auth_required = _env_auth_required
    elif callable(auth_required):
        _auth_policy = auth_required

        def _auth_required() -> bool:
            return bool(_auth_policy())
    elif isinstance(auth_required, bool):
        _auth_fixed = auth_required

        def _auth_required() -> bool:
            return _auth_fixed
    else:
        raise TypeError("auth_required must be None, a bool or a callable returning bool")

    if public_scope_required is None:
        def _public_required() -> bool:
            # Explicitly isolated evaluation/test builders do not inherit this flag.
            return auth_required is None and not _auth_required() and (
                os.getenv("SEC04_ANONYMOUS_PUBLIC_SCOPE", "false") or ""
            ).strip().lower() in ("1", "true", "yes", "on")
    elif isinstance(public_scope_required, bool):
        def _public_required() -> bool:
            return public_scope_required and not _auth_required()
    elif callable(public_scope_required):
        def _public_required() -> bool:
            return bool(public_scope_required()) and not _auth_required()
    else:
        raise TypeError("public_scope_required must be None, a bool or a callable")

    def _checked_scope(state: dict):
        return _query_scope.check_state_scope(
            state, auth_required=_auth_required(), public_scope_required=_public_required())

    def _public_mode(state: dict) -> bool:
        raw = state.get("authorized_scope")
        return bool(_public_required() or
                    (isinstance(raw, dict) and "public_registry" in raw) or
                    (isinstance(raw, str) and "public_registry" in raw))

    def _public_evidence_invalid(state: dict) -> bool:
        if not _public_mode(state):
            return False
        scope, reason = _checked_scope(state)
        return bool(reason or scope is None or
                    not state.get("retrieved_chunks") or
                    not _query_scope.public_state_evidence_valid(scope, state))

    def _public_payload_matches_evidence(state: dict, payload: Any) -> bool:
        """Check recognizable citation identity against S5-bound evidence, not semantics.
        The existing detector's known uncovered citation forms remain release blockers.
        """
        if not isinstance(payload, dict) or _public_evidence_invalid(state):
            return False
        try:
            sources, cited, basis = _evidence_gate.citations_from_payload(state, payload)
            ids = state["retrieved_chunk_ids"]
            stems = state["retrieved_stems"]
            by_id = dict(zip((str(i) for i in ids), stems))
            if basis or any(not isinstance(source, str) or source not in stems for source in sources):
                return False
            for citation_ref in cited:
                if isinstance(citation_ref, (tuple, list)) and len(citation_ref) == 2:
                    stem, cid = citation_ref
                else:
                    stem, cid = None, citation_ref
                if type(cid) not in (int, str) or str(cid) not in by_id:
                    return False
                if stem is not None and stem != by_id[str(cid)]:
                    return False
            return True
        except Exception:
            return False

    def _out_of_scope_evidence(state: dict, stems) -> int:
        """EVIDENCE-CONSUMER-01: retrieved stems outside the route scope (0 = none, or
        no scope enforced). Independent of RAG_EVIDENCE_SET / RAG_EVIDENCE_GATE."""
        return _query_scope.evidence_scope_violations(state, stems, auth_required=_auth_required(),
                                                      public_scope_required=_public_required())

    def _request_retriever(state: dict):
        """The retriever for THIS request. Raises when no retriever may serve it."""
        if retriever_for_state is None:
            return retriever
        return retriever_for_state(state, auth_required=_auth_required())

    def _evidence_scope_rejected(state: dict, node: str, count: int, ms: float) -> dict:
        """Fail closed like CheckSources: same INVALID_SCOPE payload and 403, nothing
        generated, nothing cached, no retrieved text left in state. Logs a fixed reason
        code and a count, never a stem or document text."""
        log_sink(state["job_id"], node, "error", ms,
                 {"status": "invalid_scope", "reason": _query_scope.SCOPE_EVIDENCE_OUTSIDE,
                  "n": int(count)})
        logging.getLogger(__name__).warning(
            "query_scope_rejected reason=%s stage=%s count=%d",
            _query_scope.SCOPE_EVIDENCE_OUTSIDE, node, count)
        payload = {"error": "Không thể xác minh phạm vi tài liệu cho câu hỏi này.",
                   "answer": None, "scope_status": "INVALID_SCOPE"}
        return {**state, "payload": payload, "status_code": 403, "done": True,
                "cache_write_allowed": False, "runtime_path": "invalid_scope",
                "retrieved_chunks": [], "retrieved_chunk_ids": [], "retrieved_stems": [],
                "retrieved_sources": [], "rerank_scores": [], "current_node": node,
                **({"public_evidence_refs": [], "context": "", "answer": "",
                    "evidence_set": None, "cache_key": None} if _public_mode(state) else {}),
                "error": None}

    def check_sources_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], status="running", progress=1, current_node="CheckSources")
            # Round 3 PR-R3-02: retrieval may only search inside the route-built scope.
            # Fail closed BEFORE the cache, Memory Tree or FAISS run; no fallback to a
            # wider source set. The reason is a fixed code, never document text.
            _scope, _scope_err = _checked_scope(state)
            if _scope_err:
                log_sink(state["job_id"], "CheckSources", "error", t.ms(),
                         {"status": "invalid_scope", "reason": _scope_err})
                logging.getLogger(__name__).warning("query_scope_rejected reason=%s", _scope_err)
                payload = {"error": "Không thể xác minh phạm vi tài liệu cho câu hỏi này.",
                           "answer": None, "scope_status": "INVALID_SCOPE"}
                return {**state, "payload": payload, "status_code": 403, "done": True,
                        "cache_write_allowed": False, "runtime_path": "invalid_scope",
                        "retrieved_chunks": [], "retrieved_chunk_ids": [], "retrieved_stems": [],
                        "retrieved_sources": [], "progress": 2, "current_node": "CheckSources",
                        **({"public_evidence_refs": [], "context": "", "answer": "",
                            "evidence_set": None, "cache_key": None} if _public_mode(state) else {})}
            if _scope is not None and _query_scope.scope_is_empty(_scope):
                # The user owns no sources: answer "not found" here instead of sending the
                # sentinel stem down to every retriever (review P2-4 on #299).
                log_sink(state["job_id"], "CheckSources", "ok", t.ms(), {"status": "empty_scope"})
                payload = {"answer": "Không tìm thấy dữ liệu phù hợp trong file đã chọn."}
                return {**state, "payload": payload, "status_code": 200, "done": True,
                        "cache_write_allowed": False, "runtime_path": "empty_scope",
                        "retrieved_chunks": [], "retrieved_chunk_ids": [], "retrieved_stems": [],
                        "retrieved_sources": [], "progress": 2, "current_node": "CheckSources"}
            if _scope is not None and _scope.public_registry is not None:
                # No production adapter exists yet (S6). Never touch the mixed
                # legacy store, status catalog, cache, memory or review checkpoint.
                if public_retriever is None or HITL_ENABLED:
                    return _evidence_scope_rejected(state, "CheckSources", 1, t.ms())
                return {**state, "processing_message": None, "progress": 2,
                        "current_node": "CheckSources", "error": None,
                        "conversation_history": [], "conversation_context": None,
                        "standalone_question": state.get("q"), "rewritten_query": None,
                        "context": "", "answer": "", "public_evidence_refs": [],
                        "cache_key": None, "cache_write_allowed": False,
                        "use_memory_tree": False}
            selected_sources = state.get("selected_sources") or []
            processing_message = None

            if selected_sources:
                sources_status = check_sources_status(selected_sources)
                error_sources = [s for s, st in sources_status.items() if st == "error"]
                if error_sources:
                    error_info = get_source_status_by_stem(error_sources[0])
                    error_msg = error_info.get("error", "Source processing error") if error_info else "Source processing error"
                    payload = {"error": f"Một hoặc nhiều tài liệu đã gặp lỗi: {error_msg}", "answer": None}
                    log_sink(state["job_id"], "CheckSources", "ok", t.ms(), {"status": "error_sources"})
                    return {**state, "payload": payload, "status_code": 400, "done": True, "progress": 2, "current_node": "CheckSources"}

                processing_sources = [s for s, st in sources_status.items() if st == "processing"]
                if processing_sources:
                    processing_message = _evidence_gate.PENDING_SOURCES_NOTICE

            log_sink(state["job_id"], "CheckSources", "ok", t.ms())
            return {**state, "processing_message": processing_message, "progress": 2, "current_node": "CheckSources", "error": None}
        except Exception as e:
            log_sink(state["job_id"], "CheckSources", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "error": QUERY_FAILURE_MESSAGE, "current_node": "CheckSources"}

    def select_profile_node(state: dict) -> dict:
        """Adaptive E2/E3: decide FAST or QUALITY once, after the scope is checked and
        before any cache, retrieval or provider call. Reads the authorized scope only to
        count its sources; never builds, widens or narrows it."""
        t = _Timer()
        count = None
        try:
            _scope, _err = _checked_scope(state)
            if _scope is not None and not _err:
                count = None if _query_scope.scope_is_corpus(_scope) else len(_scope.source_stems)
            elif _scope is None and not _err:
                picked = state.get("selected_sources") or []
                count = len(picked) if picked else None
        except Exception:
            count = None
        q = (state.get("original_question") or state.get("q") or "")
        decision = _adaptive.choose_profile(
            q, source_count=count,
            rewritten_query=(state.get("standalone_question") or None),
        ).to_dict()
        decision["started_monotonic"] = time.monotonic()
        log_sink(state["job_id"], "SelectRetrievalProfile", "ok", t.ms(),
                 {k: decision[k] for k in ("selected_route", "decision_reason", "policy_version",
                                           "intent", "source_count")})
        return {**state, "retrieval_profile": decision, "retrieval_stage_ms": {},
                "current_node": "SelectRetrievalProfile", "error": None}

    def _timed(name: str, fn: Callable[[dict], dict]) -> Callable[[dict], dict]:
        """Adaptive only: add this stage's wall time and pool sizes to the request trace."""
        def _run(state: dict) -> dict:
            started = time.monotonic()
            out = fn(state)
            ms = (time.monotonic() - started) * 1000.0
            stage = dict(state.get("retrieval_stage_ms") or {})
            stage[name] = float(stage.get(name) or 0.0) + ms
            merged = {**state, **out}
            n = len(merged.get("retrieved_chunks") or [])
            if name == "RetrieveFAISS":
                stage["candidate_count"] = n
            elif name == "RerankDocuments":
                stage["final_top_k"] = n
            return {**out, "retrieval_stage_ms": stage}
        return _run

    def _finish_trace(state: dict) -> dict:
        """Adaptive only: one safe trace per request, logged and kept in state."""
        decision = state.get("retrieval_profile")
        if not isinstance(decision, dict):
            return {}
        stage = state.get("retrieval_stage_ms") or {}
        started = decision.get("started_monotonic")
        total = (time.monotonic() - started) * 1000.0 if isinstance(started, (int, float)) else None
        # Timing alone is not execution: an empty pool is timed in RetrieveFAISS but stops
        # before rerank and generation (ADP-PD-001). Only a pass through RerankDocuments
        # counts as a completed FAST/QUALITY retrieval.
        outcome = _adaptive.outcome_of(runtime_path=state.get("runtime_path"),
                                       rerank_stage_ran="RerankDocuments" in stage)
        trace = _adaptive.build_trace(
            {k: v for k, v in decision.items() if k != "started_monotonic"},
            request_id=state.get("job_id"), rerank_status=state.get("rerank_status"),
            candidate_count=stage.get("candidate_count"), final_top_k=stage.get("final_top_k"),
            outcome=outcome, stage_ms=stage, total_ms=total,
            rerank_backend=_s.rerank_backend,
            embedding_backend=(os.getenv("EMBEDDING_MODEL_NAME") or os.getenv("EMBEDDING_MODEL") or None),
        )
        log_sink(state["job_id"], "AdaptiveRoute", "ok", 0.0, trace)
        return {"retrieval_trace": trace}

    def cache_lookup_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=5, current_node="CacheLookup")
            # Legacy answer cache entries do not contain a reusable scope/evidence proof.
            if _public_mode(state) or _evidence_gate.enabled() or state.get("processing_message"):
                return {**state, "cache_key": None, "progress": 5, "current_node": "CacheLookup", "error": None}
            # Adaptive: existing answer-cache entries were produced by the rerank pipeline
            # (= QUALITY). A FAST answer must not be served to QUALITY or the reverse, and a
            # profile suffix on cache_scope would escape that scope's invalidation epoch. So
            # FAST neither reads nor writes the answer cache; QUALITY keeps today's cache.
            if ADAPTIVE_RETRIEVAL and _adaptive_profile_of(state) == _adaptive.FAST:
                log_sink(state["job_id"], "CacheLookup", "ok", t.ms(), {"hit": False, "bypass": "profile_fast"})
                return {**state, "cache_key": None, "progress": 5, "current_node": "CacheLookup", "error": None}
            # Auth Hardening Phase E: no blanket bypass under the flag anymore — the cache is
            # keyed by cache_scope (user id under enforcement) so cross-user reuse is
            # impossible while a user still benefits from their own cache.
            # Multi-turn: chỉ bypass câu FOLLOW-UP (phụ thuộc history). Câu standalone
            # vẫn cache — generate_answer_node sẽ bỏ history khỏi prompt cho các câu
            # có cache_key để answer context-free (lookup/store nhất quán).
            if state.get("conversation_history"):
                if not cache_facade.is_standalone_question(state["q"]):
                    cache_facade.METRICS["bypass_history"] += 1
                    return {**state, "cache_key": None, "progress": 5, "current_node": "CacheLookup", "error": None}
                cache_facade.METRICS["standalone_with_history"] += 1

            cache_key = make_cache_key(
                state["q"],
                state.get("selected_sources") or [],
                bool(state.get("use_memory_tree")),
                {"category": state.get("category"), "language": state.get("language")},
                state.get("cache_scope") or "public",  # Phase E: user-scoped bucket
            )
            cached = _call_with_usage(
                get_cached, cache_key, state=state,
                attempt_id="query-cache-judge:0",
            )
            payload = cached.get("payload") if isinstance(cached, dict) else None
            if (isinstance(payload, dict) and str(payload.get("answer") or "").strip()
                    and not _evidence_presentation.presentation_complete(payload)):
                # Entry written before S6B-PD-003 (no display evidence): not served.
                cache_facade.METRICS["hit_skipped_evidence_presentation"] += 1
                payload = None
                cached = None
            if isinstance(payload, dict) and str(payload.get("answer") or "").strip():
                status = int(cached.get("status", 200))
                log_sink(state["job_id"], "CacheLookup", "ok", t.ms(), {"hit": True})
                return {**state, "payload": payload, "status_code": status, "cache_key": cache_key,
                        "evaluation_provenance": cached.get("evaluation_provenance"),
                        "runtime_path": "cache", "usage_cache_hit": True,
                        "done": True, "progress": 5, "current_node": "CacheLookup"}
            if payload is not None:
                # Hit nhưng answer rỗng (entry độc/di sản) → coi là MISS, đi tiếp pipeline.
                cache_facade.METRICS["empty_cached_answer"] += 1
                cache_facade.logger.info("[cache] event=cache_miss_empty_cached_answer")

            log_sink(state["job_id"], "CacheLookup", "ok", t.ms(), {"hit": False})
            return {**state, "cache_key": cache_key, "progress": 5, "current_node": "CacheLookup", "error": None}
        except Exception as e:
            # INVARIANT: cache là tối ưu — lỗi lookup KHÔNG được chặn đường trả lời.
            # Không set state["error"] (router sẽ đẩy vào ErrorHandler); đi tiếp như miss.
            log_sink(state["job_id"], "CacheLookup", "error", t.ms(), {"error_class": exception_kind(e)})
            cache_facade.METRICS["errors"] += 1
            cache_facade.logger.info("[cache] event=cache_error_fallback_to_llm error_class=%s", exception_kind(e))
            return {**state, "cache_key": None, "progress": 5, "current_node": "CacheLookup", "error": None}

    def retrieve_memory_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=15, current_node="RetrieveMemory")
            if _public_mode(state) or not state.get("use_memory_tree", True):
                return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
            # Có filter metadata (category/language) -> bỏ qua memory tree, ép truy hồi chunk
            # ở RetrieveFAISS (nơi áp được filter); memory tree chỉ lọc theo nguồn.
            if state.get("category") or state.get("language"):
                return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
            # PR-R3-06: data version read BEFORE the Memory Tree reads its evidence.
            mem_gate_patch = {}
            if _evidence_gate.enabled():
                mem_gate_patch["index_version_at_retrieval"] = _gate_data_version(
                    cache_facade, state.get("cache_scope") or "public")

            # Ch\u1ea1y memory tree v\u1edbi timeout ri\u00eang \u2014 n\u1ebfu v\u01b0\u1ee3t th\u00ec fallback FAISS
            def _query_mem():
                return _call_with_usage(
                    query_with_memory_tree,
                    state["q"],
                    selected_sources=state.get("selected_sources") or [],
                    state=state,
                    attempt_id="query-memory-answer:0",
                )

            mem_result = None
            route_info: dict = {}
            two_phase = find_memory_candidates is not None and answer_from_memory is not None
            mem_kwargs: dict = {}
            if two_phase and retriever_for_state is not None:
                try:
                    mem_retriever = _request_retriever(state)
                except Exception:
                    # No retriever may serve this request: no memory read at all; the
                    # retrieve node refuses the request with the same scope check.
                    return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
                if getattr(mem_retriever, "owner_bound", False):
                    mem_kwargs = {"retriever": mem_retriever}
                else:
                    # Benchmark-only whole-corpus mode: keep the one-shot legacy adapter.
                    two_phase = False
            job_id_for_cancel = state.get("job_id")

            def _mem_cancelled() -> bool:
                if da_huy is None or not job_id_for_cancel:
                    return False
                try:
                    return bool(da_huy(job_id_for_cancel))
                except Exception:
                    return False

            if two_phase and mem_kwargs:
                mem_kwargs["cancel_cb"] = _mem_cancelled
            if two_phase:
                # Pha 1 (embedding + FAISS, không LLM) dưới hạn giờ. Quá hạn ở đây chưa có
                # lượt sinh nào bị bỏ rơi, nên hybrid phía sau không sinh trùng.
                try:
                    cand = run_with_timeout(
                        lambda: find_memory_candidates(
                            state["q"], selected_sources=state.get("selected_sources") or [],
                            **mem_kwargs),
                        MEMORY_TREE_TIMEOUT, propagate_ctx=True)
                except TimeoutError:
                    log_sink(state["job_id"], "RetrieveMemory", "timeout", t.ms(),
                                   {"timeout_sec": MEMORY_TREE_TIMEOUT, "phase": "candidates"})
                    return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
                if cand and _out_of_scope_evidence(state, _query_scope.memory_candidate_stems(cand)):
                    # EVIDENCE-CONSUMER-01: like find_memory_candidates' own out-of-scope
                    # drop, no memory answer is generated; the scope-checked hybrid path runs.
                    logging.getLogger(__name__).warning(
                        "memory_scope_rejected reason=%s", _query_scope.SCOPE_EVIDENCE_OUTSIDE)
                    cand = None
                if not cand:
                    route_info = {"route": "hybrid", "route_reason": "no_memory_candidates"}
                else:
                    route_info = {"route": cand.get("route"), "route_reason": cand.get("route_reason"),
                                  "query_type": cand.get("query_type"),
                                  "best_similarity": round(float(cand.get("best_similarity") or 0.0), 4)}
                    if cand.get("route") == "memory":
                        if _evidence_gate.enabled():
                            candidates = cand.get("evidence_chunks") or []
                            if memory_evidence_texts is not None and mem_kwargs.get("retriever") is not None:
                                # Verified text, read now through the request's grant.
                                # Unreadable or changed evidence -> no memory answer.
                                candidates = memory_evidence_texts(cand, mem_kwargs["retriever"])
                                if not candidates:
                                    return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
                            sources = [item.get("source_stem") for item in candidates]
                            candidate_state = {
                                **state, **mem_gate_patch, "runtime_path": "memory_tree",
                                "retrieved_chunks": [item.get("text") for item in candidates],
                                "retrieved_stems": sources, "retrieved_sources": sources,
                                "retrieved_chunk_ids": [item.get("chunk_id") for item in candidates],
                            }
                            verdict = _publication_verdict(
                                candidate_state, {"memory_nodes": cand.get("top_nodes") or []})
                            if verdict.status in (_evidence_gate.INVALID_SCOPE, _evidence_gate.STALE_EVIDENCE):
                                return _block_generated_answer(state, verdict)
                            if verdict.status != _evidence_gate.VERIFIED_PROVENANCE:
                                return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
                        # Pha 2: đúng một lượt sinh, không bọc thêm hạn giờ (provider có
                        # timeout riêng). Lỗi ở đây rơi xuống except cuối node -> hybrid.
                        mem_result = _call_with_usage(
                            answer_from_memory, state["q"], cand,
                            state=state, attempt_id="query-memory-answer:0", **mem_kwargs)
            else:
                if _evidence_gate.enabled():
                    # The one-shot legacy Memory adapter cannot be checked before generation.
                    return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
                try:
                    # ctx_submit: propagate LLM counter (Phase 0) vào thread của pool.
                    mem_result = run_with_timeout(_query_mem, MEMORY_TREE_TIMEOUT, propagate_ctx=True)
                except TimeoutError:
                    log_sink(state["job_id"], "RetrieveMemory", "timeout", t.ms(), {"timeout_sec": MEMORY_TREE_TIMEOUT})
                    return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}

            if (mem_result and isinstance(mem_result, dict) and _out_of_scope_evidence(
                    state, [e.get("stem") for e in (mem_result.get("evidence") or [])
                            if isinstance(e, dict)])):
                # One-shot legacy adapter (no production caller): its generator already ran,
                # but the answer is neither published nor cached; hybrid runs instead.
                logging.getLogger(__name__).warning(
                    "memory_scope_rejected reason=%s", _query_scope.SCOPE_EVIDENCE_OUTSIDE)
                mem_result = None
            if mem_result and isinstance(mem_result, dict) and (mem_result.get("answer") or "").strip():
                if state.get("processing_message"):
                    mem_result["processing_message"] = state["processing_message"]
                log_sink(state["job_id"], "RetrieveMemory", "ok", t.ms(), {"hit": True, **route_info})
                # GEN-01: bằng chứng của Memory Tree đi vào cùng các list song song mà
                # `_attach_evidence` đọc, để FE hiện đúng đoạn đã dùng thay vì không gì cả.
                ev = [e for e in (mem_result.get("evidence") or []) if isinstance(e, dict)]
                ev_patch: dict = {}
                if ev:
                    stems = [str(e.get("stem") or "") for e in ev]
                    ev_patch = {
                        "retrieved_chunks": [str(e.get("text") or "") for e in ev],
                        "retrieved_stems": stems,
                        "retrieved_sources": list(dict.fromkeys(s for s in stems if s)),
                    }
                return {**state, "payload": mem_result, "status_code": 200, **ev_patch, **mem_gate_patch,
                        "retrieved_chunk_ids": list(mem_result.get("evidence_chunk_ids") or []),
                        "runtime_path": "memory_tree", "done": True, "progress": 15, "current_node": "RetrieveMemory"}

            log_sink(state["job_id"], "RetrieveMemory", "ok", t.ms(), {"hit": False, **route_info})
            return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}
        except Exception as e:
            # memory tree l\u1ed7i th\u00ec fallback FAISS, kh\u00f4ng fail to\u00e0n pipeline
            log_sink(state["job_id"], "RetrieveMemory", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "progress": 15, "current_node": "RetrieveMemory", "error": None}

    def retrieve_faiss_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=20, current_node="RetrieveFAISS")
            selected_sources = state.get("selected_sources") or []
            f_category = state.get("category") or None
            f_language = state.get("language") or None
            # Conversation Context Layer: retrieve with the rewritten standalone question
            # when present (resolves "nó"/"phần đó" for better recall); the original q is
            # kept in state for answer generation. Retrieval cache keys on this same query.
            retrieve_q = (
                (state.get("rewritten_query") or "").strip()
                or (state.get("standalone_question") or "").strip()
                or state["q"]
            )
            cache_scope = state.get("cache_scope") or "public"  # Phase E: user-scoped retrieval cache
            _ret_versions: list = []  # PR-R3-06: the version this retrieval read

            req_retriever = None
            if not _public_mode(state):
                try:
                    req_retriever = _request_retriever(state)
                except Exception:
                    return _evidence_scope_rejected(state, "RetrieveFAISS", 1, t.ms())
            owner_bound = bool(getattr(req_retriever, "owner_bound", False))

            def _do_hybrid_retrieve():
                # Tier 3: retrieval cache (Redis, fail-open) — key theo retrieve_q tại
                # thời điểm gọi nên đúng cả khi CRAG/rewrite đổi câu hỏi. Xem docs/SEMANTIC_CACHE_SPEC.md.
                # PR-R3-07: read the data version (index + epoch) BEFORE retrieving and hand
                # the same value to get and put. A delete while the retriever runs changes
                # it, so the put is refused instead of caching chunks of a deleted document.
                _dv = getattr(cache_facade, "data_version", None) or llm_cache.data_version
                try:
                    ret_version = _dv(cache_scope)
                except Exception:
                    ret_version = None   # unknown version: no cache read, no cache write
                _ret_versions.append(ret_version)
                if owner_bound:
                    # Slice 6b part 3 (Personal Dot on e393d96): a retrieval-cache hit would
                    # skip the owner snapshot read and the exact grant check. Owner-bound
                    # requests always read through their OwnerScopedRetriever and never
                    # fill the retrieval cache (the answer cache still applies).
                    return req_retriever.retrieve(
                        retrieve_q, selected_sources=selected_sources, top_k=RETRIEVE_TOP_K,
                        category=f_category, language=f_language)
                cached = retrieval_cache_get(
                    retrieve_q, selected_sources, RETRIEVE_TOP_K, f_category, f_language, cache_scope,
                    ret_version,
                )
                if cached is not None:
                    return cached
                if USE_LC_ENSEMBLE and not owner_bound:
                    # The LC ensemble reads the legacy corpus index; an owner-bound request
                    # retrieves only through its OwnerScopedRetriever.
                    out = hybrid_retrieve_with_ensemble(
                        req_retriever,
                        retrieve_q,
                        selected_sources=selected_sources,
                        top_k=RETRIEVE_TOP_K,
                        category=f_category,
                        language=f_language,
                    )
                else:
                    out = req_retriever.retrieve(
                        retrieve_q,
                        selected_sources=selected_sources,
                        top_k=RETRIEVE_TOP_K,
                        category=f_category,
                        language=f_language,
                    )
                if _out_of_scope_evidence(state, [getattr(c, "video_stem", None) for c in out or []]):
                    return out   # rejected below; never written to the retrieval cache
                retrieval_cache_put(
                    retrieve_q, selected_sources, RETRIEVE_TOP_K, f_category, f_language, out, cache_scope,
                    ret_version,
                )
                return out

            # Audit vòng 8 V8-5: node này TỪNG đọc lại `sessions_store.get_history(sid)`
            # rồi ghi đè `conversation_history` trong state. `sessions_store` khoá theo
            # `session_id` và không biết chủ sở hữu, còn state ở đây KHÔNG mang `user_id`
            # nên node không có cách nào tự giới hạn phạm vi. Nó ghi đè đúng thứ tầng
            # route vừa quyết định có phạm vi (`main.py`, `history = []` khi lệch chủ) —
            # gửi `session_id` của người khác là lịch sử chat của họ cắm thẳng vào prompt.
            #
            # Lần đọc lại đó chỉ mua thêm những lượt vừa ghi trong vài giây trước, còn
            # tầng dưới thì mất trắng phạm vi. Bỏ hẳn: tin tầng đang giữ phạm vi.
            public_refs = None
            public = _public_mode(state)
            if public:
                scope, reason = _checked_scope(state)
                if reason or scope is None or scope.public_registry is None or public_retriever is None:
                    return _evidence_scope_rejected(state, "RetrieveFAISS", 1, t.ms())
                try:
                    retrieved = public_retriever(retrieve_q, scope=scope.public_registry,
                                                 top_k=RETRIEVE_TOP_K, category=f_category,
                                                 language=f_language)
                    public_refs = _query_scope.public_evidence_refs(scope, retrieved)
                except Exception:
                    public_refs = None
                if public_refs is None:
                    return _evidence_scope_rejected(state, "RetrieveFAISS", 1, t.ms())
            else:
                try:
                    retrieved = _do_hybrid_retrieve()
                except AllowlistError:
                    # Grant, registry or index changed under the request: fail closed.
                    return _evidence_scope_rejected(state, "RetrieveFAISS", 1, t.ms())
            # EVIDENCE-CONSUMER-01: a retriever (or a retrieval-cache entry) that ignored the
            # scope must not reach ContextBuilder / GenerateAnswer, whatever the evidence flags.
            _bad = _out_of_scope_evidence(state, [getattr(c, "video_stem", None) for c in retrieved or []])
            if _bad:
                return _evidence_scope_rejected(state, "RetrieveFAISS", _bad, t.ms())

            if not retrieved:
                payload = {"answer": "Không tìm thấy dữ liệu phù hợp trong file đã chọn."}
                log_sink(state["job_id"], "RetrieveFAISS", "ok", t.ms(), {"chunks": 0})
                # GEN-05: câu này KHÔNG được cache. Nó không rỗng nên lọt qua cổng "answer
                # rỗng" ở Finalize; tài liệu vừa tải/đang index xong là hỏi lại sẽ có kết
                # quả, nhưng cache 30 phút giữ "không tìm thấy". Xoá luôn các list truy hồi
                # của lượt trước (CRAG rewrite → retrieve lại rỗng) để provenance không mang
                # chunk id cũ.
                return {**state, "payload": payload, "status_code": 200, "done": True,
                        "cache_write_allowed": False, "runtime_path": "retrieval_empty",
                        "retrieved_chunks": [], "retrieved_chunk_ids": [], "retrieved_stems": [],
                        "retrieved_sources": [], "rerank_scores": [],
                        "progress": 20, "current_node": "RetrieveFAISS",
                        **({"public_evidence_refs": []} if public else {})}

            chunks_with_citation: list[str] = []
            chunk_ids: list[int] = []
            chunk_stems: list[str] = []
            sources_seen: list[str] = []
            for item in retrieved:
                txt = item.text or ""
                if INCLUDE_CHUNK_SOURCE_TAGS:
                    # Dán và gỡ phải cùng một hình dạng — xem `retrieval/citation.py`.
                    chunks_with_citation.append(
                        f"{citation.nhan_nguon(item.video_stem, item.chunk_id)}\n{txt}")
                else:
                    chunks_with_citation.append(txt)
                stem = (item.video_stem or "").strip()
                chunk_ids.append(int(item.chunk_id))
                chunk_stems.append(stem)
                if stem and stem not in sources_seen:
                    sources_seen.append(stem)

            if public_refs is not None:
                for ref, chunk_text in zip(public_refs, chunks_with_citation):
                    ref["content_sha256"] = hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()
            log_sink(state["job_id"], "RetrieveFAISS", "ok", t.ms(), {"chunks": len(chunks_with_citation)})
            gate_patch = {}
            if _evidence_gate.enabled():
                # PR-R3-06: Finalize compares this with the live version (STALE_EVIDENCE).
                # S5 dedicated public retrieval deliberately has no mixed-index token:
                # even valid bound evidence remains UNVERIFIED with the gate on until
                # S6 provides public-store freshness and egress. Never substitute the
                # registry generation or a legacy data version to certify this evidence.
                gate_patch["index_version_at_retrieval"] = _ret_versions[-1] if _ret_versions else None
            return {
                **state,
                **gate_patch,
                **({"public_evidence_refs": public_refs} if public else {}),
                "retrieved_chunks": chunks_with_citation,
                "retrieved_chunk_ids": chunk_ids,
                "retrieved_stems": chunk_stems,
                "retrieved_sources": sources_seen,
                "progress": 20,
                "current_node": "RetrieveFAISS",
                "error": None,
            }
        except Exception as e:
            _log.error("query_stage_failed stage=RetrieveFAISS error_class=%s", exception_kind(e))
            ma = _phan_loai_loi(e)
            log_sink(state["job_id"], "RetrieveFAISS", "error", t.ms(),
                           {"error_class": exception_kind(e), "error_code": ma})
            return {**state, "error": QUERY_FAILURE_MESSAGE, "error_code": ma,
                    "current_node": "RetrieveFAISS"}

    def rerank_documents_node(state: dict) -> dict:
        """Two-Stage Retrieval — Stage 2: cross-encoder lọc candidate pool xuống top_n."""
        t = _Timer()
        chunks = state.get("retrieved_chunks") or []
        stems = state.get("retrieved_stems") or []
        chunk_ids = state.get("retrieved_chunk_ids") or []
        try:
            _set_job(state["job_id"], progress=35, current_node="RerankDocuments")
            if not chunks:
                return {**state, "progress": 35, "current_node": "RerankDocuments", "error": None}
            if ADAPTIVE_RETRIEVAL and _adaptive_profile_of(state) == _adaptive.FAST:
                # FAST (E2): keep the RRF order of the same candidate pool and cut to the same
                # top_n. The reranker is not called at all (no warmup, no provider call).
                idxs = list(range(min(RERANK_TOP_N, len(chunks))))
                proj = _project_parallel({**state, "rerank_scores": []}, idxs)
                log_sink(state["job_id"], "RerankDocuments", "ok", t.ms(),
                         {"candidates": len(chunks), "kept": len(idxs), "backend": _s.rerank_backend,
                          "status": rerank.RERANK_SKIPPED, "skip_reason": "profile_fast"})
                return {**state, **proj, "rerank_scores": [], "rerank_status": rerank.RERANK_SKIPPED,
                        "progress": 35, "current_node": "RerankDocuments", "error": None}

            # Nạp model NGOÀI vùng timeout: nếu để lazy-load chạy trong block
            # result(timeout=RERANK_TIMEOUT), lần đầu (cache nguội) tải model >
            # timeout → rerank âm thầm fallback identity ở query đầu tiên.
            rerank.warmup()

            def _do_rerank():
                retrieval_q = (
                    (state.get("rewritten_query") or "").strip()
                    or (state.get("standalone_question") or "").strip()
                    or state["q"]
                )
                return rerank.rerank_texts_with_status(
                    retrieval_q, chunks, top_n=RERANK_TOP_N,
                    usage_context=_usage_context(state),
                    attempt_prefix=f"query-rerank:{int(state.get('retry_count') or 0)}",
                )

            try:
                ranked, status, score_kind = run_with_timeout(_do_rerank, RERANK_TIMEOUT)
            except TimeoutError:
                # Quá hạn → giữ nguyên thứ tự, chỉ cắt top_n (không làm hỏng câu trả lời).
                ranked = [(i, 0.0) for i in range(min(RERANK_TOP_N, len(chunks)))]
                status, score_kind = rerank.RERANK_FALLBACK, rerank.SCORE_LOGIT

            idxs = _valid_unique_indices(ranked, len(chunks))
            if not idxs:
                # Reranker trả toàn chỉ số hỏng: coi như không chạy được, giữ thứ tự gốc.
                idxs = list(range(min(RERANK_TOP_N, len(chunks))))
                status = rerank.RERANK_FALLBACK
            # Điểm chỉ có nghĩa khi reranker thật sự chạy. Các trạng thái khác mang điểm 0.0
            # của IdentityReranker; đưa nó vào CRAG grade (sigmoid(0)=0.5 ≥ ngưỡng) là bịa
            # ra "liên quan" (POST-07). Điểm được đưa về [0,1] theo ĐÚNG thang của backend.
            score_by_idx: dict[int, float] = {}
            if status == rerank.RERANK_APPLIED:
                for item in ranked:
                    try:
                        i = int(item[0])
                    except (TypeError, ValueError, IndexError):
                        continue
                    if i not in score_by_idx:
                        score_by_idx[i] = rerank.to_unit_interval(item[1], score_kind)
            # Một hoán vị cho mọi list song song (POST-01): chunk, id, stem, điểm.
            proj = _project_parallel(
                {**state, "rerank_scores": [score_by_idx.get(i, 0.0) for i in range(len(chunks))]
                 if score_by_idx else []},
                idxs,
            )
            patch: dict = {
                **proj,
                "rerank_scores": proj.get("rerank_scores", []) if score_by_idx else [],
                "rerank_status": status,
                "progress": 35,
                "current_node": "RerankDocuments",
                "error": None,
            }

            # `status` là thứ QUAN TRỌNG NHẤT ở đây mà log cũ bỏ sót: "fallback" nghĩa
            # là rerank đã chạm hạn giờ / lỗi và thứ hạng giữ nguyên như trước — tức node
            # tốn trọn thời gian mà không đổi gì. Không ghi thì nhìn log không tài nào
            # phân biệt được với một lượt rerank thành công.
            log_sink(
                state["job_id"], "RerankDocuments", "ok", t.ms(),
                {
                    "candidates": len(chunks),
                    "kept": len(patch["retrieved_chunks"]),
                    "backend": _s.rerank_backend,
                    "status": status,
                    "score_kind": score_kind,
                    "timeout_sec": RERANK_TIMEOUT,
                },
            )
            return {**state, **patch}
        except Exception as e:
            # Rerank lỗi KHÔNG fail pipeline — giữ ứng viên đầu, cắt top_n, cùng một phép cắt
            # cho mọi list song song.
            log_sink(state["job_id"], "RerankDocuments", "error", t.ms(), {"error_class": exception_kind(e)})
            proj = _project_parallel({**state, "rerank_scores": []},
                                     list(range(min(RERANK_TOP_N, len(chunks)))))
            return {
                **state,
                **proj,
                "rerank_scores": [],
                "rerank_status": rerank.RERANK_FAILED,
                "progress": 35,
                "current_node": "RerankDocuments",
                "error": None,
            }

    def verify_context_node(state: dict) -> dict:
        """NLI contradiction-check: phát hiện cặp chunk mâu thuẫn (phủ định/thời gian/
        con số) rồi loại chunk hạng thấp, giữ chunk hạng cao. Lỗi/timeout → giữ nguyên."""
        t = _Timer()
        chunks = state.get("retrieved_chunks") or []
        stems = state.get("retrieved_stems") or []
        chunk_ids = state.get("retrieved_chunk_ids") or []
        try:
            _set_job(state["job_id"], progress=42, current_node="VerifyContext")
            # `texts` bỏ chunk rỗng, nên chỉ số trong `texts` KHÁC chỉ số trong `chunks`;
            # `text_pos[k]` đổi ngược về chỉ số chunk trước khi chiếu các list song song.
            text_pos = [i for i, c in enumerate(chunks) if c]
            texts = [str(chunks[i]) for i in text_pos]
            if len(texts) < 2:
                return {**state, "progress": 42, "current_node": "VerifyContext", "error": None}

            # Nạp model NGOÀI vùng timeout: nếu để lazy-load chạy trong block
            # result(timeout=NLI_TIMEOUT), lần đầu (cache nguội) tải model > timeout
            # → detect_conflicts âm thầm trả [] (không khử mâu thuẫn) ở query đầu.
            nli.warmup()

            def _do_detect():
                return nli.detect_conflicts(
                    texts, max_pairs=NLI_MAX_PAIRS, threshold=NLI_CONTRADICTION_THRESHOLD
                )

            try:
                conflicts = run_with_timeout(_do_detect, NLI_TIMEOUT)
            except TimeoutError:
                conflicts = []
                nli_timed_out = True
            else:
                nli_timed_out = False

            if not conflicts:
                log_sink(state["job_id"], "VerifyContext", "ok", t.ms(), {"conflicts": 0})
                return {**state, "context_conflicts": [], "nli_status": "fallback" if nli_timed_out else "applied", "progress": 42, "current_node": "VerifyContext", "error": None}

            keep = [text_pos[k] for k in nli.resolve_conflicts(len(texts), conflicts)
                    if 0 <= k < len(texts)]

            # Một phép lọc cho mọi list song song (chunk, id, stem, rerank_scores).
            patch: dict = {
                **_project_parallel(state, keep),
                "context_conflicts": conflicts,
                "nli_status": "applied",
                "progress": 42,
                "current_node": "VerifyContext",
                "error": None,
            }

            log_sink(
                state["job_id"], "VerifyContext", "ok", t.ms(),
                {"conflicts": len(conflicts), "dropped": len(chunks) - len(patch["retrieved_chunks"])},
            )
            return {**state, **patch}
        except Exception as e:
            # NLI lỗi KHÔNG fail pipeline — giữ nguyên toàn bộ chunk.
            log_sink(state["job_id"], "VerifyContext", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "context_conflicts": [], "nli_status": "fallback", "progress": 42, "current_node": "VerifyContext", "error": None}

    def context_builder_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=50, current_node="ContextBuilder")
            chunks = state.get("retrieved_chunks") or []
            # Truncate nhẹ để tránh prompt quá dài (giữ nguyên nội dung chunk-level)
            max_chunks = int(os.getenv("CTX_MAX_CHUNKS", "18"))
            max_chars = int(os.getenv("MAX_CONTEXT_CHARS", os.getenv("CTX_MAX_CHARS", "5000")))
            parts: list[str] = []
            total = 0
            for c in chunks[:max_chunks]:
                c = (c or "").strip()
                if not c:
                    continue
                if total + len(c) > max_chars:
                    break
                parts.append(c)
                total += len(c)
            context = "\n\n---\n\n".join(parts)
            log_sink(state["job_id"], "ContextBuilder", "ok", t.ms(), {"chunks": len(parts), "chars": total})
            return {**state, "context": context, "progress": 50, "current_node": "ContextBuilder", "error": None}
        except Exception as e:
            log_sink(state["job_id"], "ContextBuilder", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "error": QUERY_FAILURE_MESSAGE, "current_node": "ContextBuilder"}

    def _call_llm_with_timeout(fn: Callable[[], str]) -> str:
        # Phase 0: propagate LLM counter contextvar vào pool thread.
        return run_with_timeout(fn, AI_TIMEOUT, propagate_ctx=True)

    def _publication_verdict(state: dict, payload: Optional[dict] = None):
        cache_scope = state.get("cache_scope") or "public"
        result = _evidence_gate.evaluate_query_state(
            state, payload, auth_enabled=_auth_required() or cache_scope != "public",
            live_index_version=lambda: _gate_data_version(cache_facade, cache_scope))
        return _evidence_gate.stricter(result, state.get("evidence_gate"))

    def _block_generated_answer(state: dict, verdict) -> dict:
        payload, status_code = _evidence_gate.blocked_publication(verdict.status)
        return {**state, "payload": payload, "answer": "", "status_code": status_code,
                "cache_write_allowed": False, "evidence_gate": verdict.to_state(),
                "done": True, "error": None}

    def generate_answer_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=75, current_node="GenerateAnswer")
            verify = _evidence_gate.enabled()
            if verify:
                # Preflight uses only retrieval evidence. The answer itself is checked later.
                verdict = _publication_verdict(state)
                if verdict.status != _evidence_gate.VERIFIED_PROVENANCE:
                    return _block_generated_answer(state, verdict)

            # Giữ behavior cũ: dùng summarize_results(q, chunks_with_file)
            q = (state.get("original_question") or "").strip() or state["q"]
            chunks = state.get("retrieved_chunks") or []
            hist = state.get("conversation_history") or []
            # cache_key được set = câu standalone (hoặc phiên chưa có history):
            # bỏ history khỏi prompt để answer context-free — điều kiện để Finalize
            # được phép ghi answer này vào semantic cache mà không poisoning.
            if _public_mode(state) or verify or (hist and state.get("cache_key")):
                # Prior conversation answers are not evidence for this publication.
                hist = []

            q_effective = q
            usage_attempt_base = f"query-answer:{int(state.get('retry_count') or 0)}"
            if not USE_LC_QA_CHAIN and isinstance(hist, list) and hist:
                lines: list[str] = []
                for m in hist[-8:]:
                    if not isinstance(m, dict):
                        continue
                    role = str(m.get("role") or "").strip().lower()
                    content = str(m.get("content") or "").strip()
                    if not role or not content:
                        continue
                    if role == "assistant":
                        lines.append(f"ASSISTANT: {content}")
                    else:
                        lines.append(f"USER: {content}")
                if lines:
                    q_effective = "Lịch sử trò chuyện gần đây:\n" + "\n".join(lines) + f"\n\nCâu hỏi hiện tại: {q}"

            def _gen() -> str:
                if USE_LC_QA_CHAIN:
                    from app.domains.summary.qa_chain import answer_with_document_context
                    ctx = (state.get("context") or "").strip()
                    if not ctx and chunks:
                        ctx = "\n\n---\n\n".join(str(c) for c in chunks if c)
                    # S6B-PD-001: HTMemvid's local QA/summary callbacks take no usage
                    # arguments; pass them only to callbacks that declare them.
                    return _call_with_usage(
                        answer_with_document_context,
                        q,
                        ctx,
                        state=state,
                        attempt_id=f"{usage_attempt_base}:invoke",
                        history=hist if isinstance(hist, list) else None,
                        feature="answer",  # factual temp (≈0): bám context, giảm bịa
                    )
                return _call_with_usage(
                    summarize_results,
                    q_effective, chunks,
                    state=state,
                    attempt_id=f"{usage_attempt_base}:invoke",
                    model=state.get("model"),
                )

            answer = ""
            if QUERY_STREAM_TOKENS and USE_LC_QA_CHAIN and not verify and not _public_mode(state):
                try:
                    if token_sink is None:
                        from app.domains.jobs.jobs_store import append_token as _append_token
                    else:
                        _append_token = token_sink
                    from app.domains.summary.qa_chain import answer_with_document_context_stream
                    ctx = (state.get("context") or "").strip()
                    if not ctx and chunks:
                        ctx = "\n\n---\n\n".join(str(c) for c in chunks if c)

                    def _stream_answer() -> str:
                        parts: list[str] = []
                        for piece in _call_with_usage(
                            answer_with_document_context_stream,
                            q,
                            ctx,
                            state=state,
                            attempt_id=f"{usage_attempt_base}:stream",
                            history=hist if isinstance(hist, list) else None,
                            feature="answer",  # factual temp (≈0): bám context, giảm bịa
                        ):
                            parts.append(piece)
                            try:
                                _append_token(state["job_id"], piece)
                            except Exception:
                                pass
                        return "".join(parts)

                    answer = _call_llm_with_timeout(_stream_answer)
                except TimeoutError:
                    raise RuntimeError(f"AI timeout sau {AI_TIMEOUT}s")
                except Exception:
                    try:
                        answer = _call_llm_with_timeout(_gen)
                    except TimeoutError:
                        raise RuntimeError(f"AI timeout sau {AI_TIMEOUT}s")
            else:
                try:
                    answer = _call_llm_with_timeout(_gen)
                except TimeoutError:
                    raise RuntimeError(f"AI timeout sau {AI_TIMEOUT}s")

            # Stream đôi khi không yield text (chunk content list/khác định dạng) trong khi invoke vẫn có nội dung.
            if not (answer or "").strip():
                try:
                    answer = _call_llm_with_timeout(_gen)
                except TimeoutError:
                    raise RuntimeError(f"AI timeout sau {AI_TIMEOUT}s")

            gen_fallback = False
            if not (answer or "").strip():
                # Message chẩn đoán — KHÔNG phải answer thật → gen_fallback chặn cache ở Finalize
                # (đã từng bị cache → mọi câu hỏi tương đương sau đó trả message lỗi/rỗng).
                gen_fallback = True
                answer = (
                    "Không nhận được phản hồi từ model (nội dung rỗng). "
                    "Thử: `ollama pull` đúng tag SLM_MODEL_CHAT; đặt OLLAMA_REASONING=0 trong .env nếu dùng Qwen think; "
                    "kiểm tra Ollama/logs. (Backend đã invoke với stream=False + đọc reasoning nếu có.)"
                )

            payload = {"answer": answer}
            if state.get("processing_message"):
                payload["processing_message"] = state["processing_message"]

            log_sink(state["job_id"], "GenerateAnswer", "ok", t.ms())
            return {**state, "payload": payload, "status_code": 200, "answer": answer, "gen_fallback": gen_fallback, "progress": 75, "current_node": "GenerateAnswer", "error": None}
        except Exception as e:
            log_sink(state["job_id"], "GenerateAnswer", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "error": QUERY_FAILURE_MESSAGE, "current_node": "GenerateAnswer"}

    def evaluate_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=85, current_node="Evaluate")
            if not EVAL_ENABLED:
                return {**state, "eval_score": 1.0, "progress": 85, "current_node": "Evaluate", "error": None}
            # Minimal heuristic: answer rỗng -> score thấp
            ans = (state.get("answer") or "").strip()
            score = 0.2 if not ans else 0.9
            log_sink(state["job_id"], "Evaluate", "ok", t.ms(), {"score": score})
            return {**state, "eval_score": score, "progress": 85, "current_node": "Evaluate", "error": None}
        except Exception as e:
            log_sink(state["job_id"], "Evaluate", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "error": QUERY_FAILURE_MESSAGE, "current_node": "Evaluate"}

    def feedback_loop_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=90, current_node="FeedbackLoop")
            if not EVAL_ENABLED:
                return {**state, "progress": 90, "current_node": "FeedbackLoop", "error": None}

            retry = int(state.get("retry_count") or 0)
            score = float(state.get("eval_score") or 1.0)

            if score < EVAL_THRESHOLD and retry < 2:
                log_sink(state["job_id"], "FeedbackLoop", "ok", t.ms(), {"retry": retry + 1})
                return {**state, "retry_count": retry + 1, "answer": "", "progress": 90, "current_node": "FeedbackLoop", "error": None}

            low_conf = score < EVAL_THRESHOLD
            log_sink(state["job_id"], "FeedbackLoop", "ok", t.ms(), {"low_confidence": low_conf})
            return {**state, "low_confidence": bool(low_conf), "progress": 90, "current_node": "FeedbackLoop", "error": None}
        except Exception as e:
            log_sink(state["job_id"], "FeedbackLoop", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "error": QUERY_FAILURE_MESSAGE, "current_node": "FeedbackLoop"}

    def finalize_node(state: dict) -> dict:
        # KHÔNG set status="done" ở đây: result được _finalize_query_job (main.py) gắn SAU
        # khi graph.invoke trả về. Set done sớm → cửa sổ race "done nhưng result=None" —
        # job nhanh (cache hit <1s) bị FE poll trúng → hiện "Không có phản hồi." dù answer có.
        # "done" phải đi CÙNG result trong một lần update (_finalize_query_job lo).
        _set_job(state["job_id"], progress=100, current_node="Finalize")
        cache_key = state.get("cache_key")
        payload = state.get("payload")
        status_code = int(state.get("status_code") or 200)
        if (_public_mode(state) and state.get("runtime_path") not in
                {"invalid_scope", "empty_scope", "retrieval_empty"} and not state.get("cancelled")
                and not _public_payload_matches_evidence(state, payload)):
            return _evidence_scope_rejected(state, "Finalize", 1, 0.0)
        # Không cache câu trả lời fallback "không tìm thấy" — re-index sau có thể truy hồi được.
        # Answer rỗng/whitespace KHÔNG BAO GIỜ được ghi (poisoning → hit sau trả rỗng).
        _ans = str(payload.get("answer") or "").strip() if isinstance(payload, dict) else ""
        if state.get("gen_fallback"):
            _ans = ""  # message chẩn đoán không được cache — coi như rỗng ở tầng ghi
        # Câu trả lời không dựa trên chunk nào thì không cache: nó là thông điệp hệ thống
        # (không tìm thấy, lỗi đã dịch) chứ không phải tri thức từ tài liệu. Riêng cache hit
        # ghi lại chính entry đã qua cổng này từ trước.
        _prov = state.get("evaluation_provenance")
        _ev_ids = (_prov.get("chunk_ids") if isinstance(_prov, dict) else None) \
            or state.get("retrieved_chunk_ids") or []
        _skip_no_ev = bool(_ans) and state.get("runtime_path") != "cache" and not _ev_ids
        if _skip_no_ev:
            cache_facade.METRICS["write_skipped_no_evidence"] += 1
            cache_facade.logger.info("[cache] event=cache_write_skipped_no_evidence path=%s",
                                  state.get("runtime_path") or "unknown")
            _ans = ""
        if (not _public_mode(state) and not _evidence_gate.enabled() and cache_key and not state.get("crag_fallback")
                and state.get("cache_write_allowed", True)):
            if _ans:
                # S6B-PD-003: cache exactly what is published, display evidence included.
                payload = _evidence_presentation.with_display_evidence(payload, state)
                if not _evidence_presentation.presentation_complete(payload):
                    cache_facade.METRICS["write_skipped_evidence_presentation"] += 1
                    cache_facade.logger.info("[cache] event=cache_write_skipped_evidence_presentation")
                    _ans = ""
            if _ans:
                try:
                    provenance = state.get("evaluation_provenance")
                    if not isinstance(provenance, dict):
                        ids = list(state.get("retrieved_chunk_ids") or [])
                        provenance = {
                            "path": state.get("runtime_path") or "full_retrieval",
                            "chunk_ids": ids,
                            "source_ids": list(state.get("retrieved_sources") or []),
                        }
                    set_cached(cache_key, {"payload": payload, "status": status_code,
                                           "evaluation_provenance": provenance})
                except Exception:
                    cache_facade.METRICS["write_failed"] += 1
                    cache_facade.logger.info("[cache] event=cache_write_failed stage=finalize")
            elif isinstance(payload, dict) and not _skip_no_ev:
                cache_facade.METRICS["write_skipped_empty"] += 1
                cache_facade.logger.info("[cache] event=cache_write_skipped_empty_answer")
        log_sink(state["job_id"], "Finalize", "ok", 0.0)
        out = {**state, "progress": 100, "current_node": "Finalize"}
        if isinstance(payload, dict) and payload is not state.get("payload"):
            out["payload"] = payload  # the same presentation the cache now holds
        if ADAPTIVE_RETRIEVAL:
            # After the cache write on purpose: the trace is never stored in the answer cache.
            out.update(_finish_trace(state))
            if ADAPTIVE_TRACE_PAYLOAD and isinstance(out.get("payload"), dict) and out.get("retrieval_trace"):
                out["payload"] = {**out["payload"], "retrieval_trace": out["retrieval_trace"]}
        if _evidence_gate.enabled():
            # Retain the stricter preflight verdict; the route checks again near publication.
            out["evidence_gate"] = _publication_verdict(state, payload).to_state()
        return out

    def error_handler_node(state: dict) -> dict:
        """Dịch lỗi kỹ thuật sang thông điệp cho người dùng, THEO MÃ chứ không theo chuỗi.

        Bản cũ dò `["dim mismatch", "shape", "embedding", "dimension"]` trong thông báo
        lỗi. `"FPT embeddings HTTP 401"` chứa chữ "embedding", nên một lỗi xác thực bị
        báo thành "chỉ mục không tương thích, hãy rebuild index" — đẩy người đọc đi dựng
        lại vài nghìn vector để chữa một biến môi trường sai (.playbook 2026-09-05).
        """
        ma = node_metadata({"error_code": state.get("error_code")}).get("error_code")
        user_msg = _loi.thong_diep(ma) or QUERY_FAILURE_MESSAGE

        _set_job(state["job_id"], status="error", progress=0,
                 current_node="ErrorHandler", error_text=user_msg)
        log_sink(state["job_id"], "ErrorHandler", "error", 0.0,
                       {"error_code": ma})
        payload = {"error": user_msg}
        if ma:
            # Thêm khoá, không đổi khoá cũ: client đang đọc `error` vẫn chạy y nguyên.
            payload["code"] = ma
        return {**state, "current_node": "ErrorHandler", "error_code": ma, "error": user_msg,
                "payload": payload, "status_code": 500}

    # ---- CRAG nodes (chỉ wire khi CRAG_ENABLED) ----
    def grade_documents_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=55, current_node="GradeDocuments")
            grade = grading.grade_documents(
                (
                    (state.get("rewritten_query") or "").strip()
                    or (state.get("standalone_question") or "").strip()
                    or state["q"]
                ),
                state.get("retrieved_chunks") or [],
                relevance_threshold=CRAG_RELEVANCE_THRESHOLD,
                wrong_floor=CRAG_WRONG_FLOOR,
                rerank_scores=state.get("rerank_scores"),
            )
            log_sink(
                state["job_id"], "GradeDocuments", "ok", t.ms(),
                {"grade": grade, "rewrite_count": int(state.get("rewrite_count") or 0)},
            )
            return {**state, "doc_grade": grade, "crag_status": "applied", "progress": 55, "current_node": "GradeDocuments", "error": None}
        except Exception as e:
            log_sink(state["job_id"], "GradeDocuments", "error", t.ms(), {"error_class": exception_kind(e)})
            # The grader is a quality enhancement. If it fails, keep the final
            # evidence set and continue to grounded generation without claiming
            # that CRAG successfully graded it.
            fallback_grade = "correct" if state.get("retrieved_chunks") else "wrong"
            return {
                **state,
                "doc_grade": fallback_grade,
                "crag_status": "fallback",
                "progress": 55,
                "current_node": "GradeDocuments",
                "error": None,
            }

    def rewrite_query_node(state: dict) -> dict:
        t = _Timer()
        rc = int(state.get("rewrite_count") or 0)
        original_q = (
            (state.get("rewritten_query") or "").strip()
            or (state.get("standalone_question") or "").strip()
            or state["q"]
        )
        new_q = original_q
        try:
            _set_job(state["job_id"], progress=58, current_node="RewriteQuery")
            try:
                usage_context = _usage_context(state)
                new_q = _call_llm_with_timeout(lambda: query_rewrite.rewrite_query(
                    original_q,
                    usage_context=usage_context,
                    usage_attempt_id=f"query-crag-rewrite:{rc}",
                ))
            except TimeoutError:
                # LLM rewrite quá hạn → giữ câu gốc nhưng vẫn tăng budget để chặn vòng lặp.
                new_q = original_q
            log_sink(
                state["job_id"], "RewriteQuery", "ok", t.ms(),
                {"changed": bool((new_q or "").strip() and new_q != original_q), "rewrite_count": rc + 1},
            )
            # Clear output truy hồi cũ để RetrieveFAISS chạy lại sạch.
            return {
                **state,
                "rewritten_query": new_q or original_q,
                "rewrite_count": rc + 1,
                "retrieved_chunks": [],
                # Từng thiếu ở nhánh này (nhánh except thì có): chunk id của lượt trước
                # sống sót vào provenance nếu lượt truy hồi sau rỗng.
                "retrieved_chunk_ids": [],
                "retrieved_sources": [],
                "retrieved_stems": [],
                "rerank_scores": [],
                "context_conflicts": [],
                "context": "",
                "progress": 58,
                "current_node": "RewriteQuery",
                "error": None,
            }
        except Exception as e:
            # LLM lỗi cũng không fail pipeline — tăng budget rồi để vòng tiếp quyết định.
            log_sink(state["job_id"], "RewriteQuery", "error", t.ms(), {"error_class": exception_kind(e)})
            return {
                **state,
                "rewritten_query": original_q,
                "rewrite_count": rc + 1,
                "retrieved_chunks": [],
                "retrieved_chunk_ids": [],
                "retrieved_sources": [],
                "retrieved_stems": [],
                "rerank_scores": [],
                "context_conflicts": [],
                "context": "",
                "progress": 58,
                "current_node": "RewriteQuery",
                "error": None,
            }

    def crag_fallback_node(state: dict) -> dict:
        t = _Timer()
        answer = _evidence_gate.CRAG_NOT_FOUND_NOTICE
        payload = {"answer": answer}
        if state.get("processing_message"):
            payload["processing_message"] = state["processing_message"]
        log_sink(state["job_id"], "CRAGFallback", "ok", t.ms())
        return {
            **state,
            "payload": payload,
            "status_code": 200,
            "answer": answer,
            "crag_fallback": True,
            "done": True,
            "current_node": "CRAGFallback",
            "error": None,
        }

    # ---- Supervisor node (chỉ entry khi SUPERVISOR_ENABLED) — Option A: set route + lever sẵn có ----
    def supervisor_node(state: dict) -> dict:
        t = _Timer()
        try:
            _set_job(state["job_id"], progress=1, current_node="Supervisor")
            q = (state.get("q") or "").strip().lower()
            mem_kw = ("tóm tắt", "tom tat", "tổng quan", "tong quan", "overview", "summary", "ý chính", "y chinh")
            route = "memory" if any(k in q for k in mem_kw) else "retrieval"
            patch: dict = {"route": route, "current_node": "Supervisor", "error": None}
            if route == "retrieval":
                patch["use_memory_tree"] = False
            log_sink(state["job_id"], "Supervisor", "ok", t.ms(), {"route": route})
            return {**state, **patch}
        except Exception as e:
            log_sink(state["job_id"], "Supervisor", "error", t.ms(), {"error_class": exception_kind(e)})
            return {**state, "error": QUERY_FAILURE_MESSAGE, "current_node": "Supervisor"}

    # ---- HITL review gate (chỉ wire khi HITL_ENABLED và có checkpointer) ----
    def review_gate_node(state: dict) -> dict:
        decision = state.get("review_decision")
        if not decision:
            # Chưa duyệt → tạm dừng chờ người (side-effect-free trước interrupt để idempotent khi re-run).
            # Khi resume bằng Command(resume=...), interrupt() trả về giá trị resume tại đúng đây.
            from langgraph.types import interrupt

            payload = state.get("payload") or {}
            if _evidence_gate.enabled():
                verdict = _publication_verdict(state, payload)
                if verdict.status != _evidence_gate.VERIFIED_PROVENANCE:
                    return _block_generated_answer(state, verdict)
                # The route reloads/revalidates the checkpoint to release the preview.
                decision = interrupt({"type": "review", "job_id": state.get("job_id")})
            else:
                decision = interrupt({"type": "review", "answer": payload.get("answer"), "job_id": state.get("job_id")})

        # Áp dụng quyết định của người duyệt (dùng chung cho cả resume lẫn review_decision pre-set).
        decision = decision or {}
        payload = dict(state.get("payload") or {})
        action = str(decision.get("action") or "approve").lower()
        answer = state.get("answer") or payload.get("answer") or ""
        if action == "edit" and (decision.get("answer") or "").strip():
            answer = str(decision["answer"]).strip()
        elif action == "reject":
            answer = "Câu trả lời đã bị người duyệt từ chối."
        payload["answer"] = answer
        log_sink(state["job_id"], "ReviewGate", "ok", 0.0, {"action": action})
        # A rejection is a review outcome, not a reusable answer. Keep the visible
        # response, but make Finalize skip semantic-cache writes for this path.
        return {
            **state,
            "payload": payload,
            "answer": answer,
            "review_decision": decision,
            "cache_write_allowed": action != "reject",
            "awaiting_review": False,
            "current_node": "ReviewGate",
        }

    def _route_after_grade(s: dict) -> str:
        if _public_mode(s) and s.get("done") and s.get("runtime_path") == "invalid_scope":
            return "Finalize"
        if s.get("error"):
            return "ErrorHandler"
        grade = s.get("doc_grade") or "correct"
        rc = int(s.get("rewrite_count") or 0)
        if grade == "correct":
            return "Generate"
        if rc >= CRAG_REWRITE_MAX:
            return "Fallback" if grade == "wrong" else "Generate"
        return "Rewrite"

    # LangGraph không cho router trả về '' — phải là một key trong mapping conditional_edges.
    def _route_pre_retrieval(s: dict) -> str:
        if s.get("error"):
            return "ErrorHandler"
        if s.get("done"):
            payload = s.get("payload") or {}
            if hitl_on and not _public_mode(s) and isinstance(payload, dict) and str(payload.get("answer") or "").strip():
                return "Review"
            return "Finalize"
        return "Continue"

    def _route_err_or_continue(s: dict) -> str:
        if _public_mode(s) and s.get("done") and s.get("runtime_path") == "invalid_scope":
            return "Finalize"
        if s.get("error"):
            return "ErrorHandler"
        return "Continue"

    def _route_feedback_loop(s: dict) -> str:
        if s.get("error"):
            return "ErrorHandler"
        if not s.get("done") and EVAL_ENABLED and int(s.get("retry_count") or 0) > 0 and not (s.get("answer") or "").strip():
            return "GenerateAnswer"
        return "Finalize"

    # Dựng checkpointer TRƯỚC khi wiring — HITL (interrupt) bắt buộc có checkpointer.
    ck_path = data_dir / "checkpoints.sqlite"
    checkpointer = None
    try:
        checkpointer = (checkpointer_factory or sqlite_saver_from_path)(ck_path)
    except Exception as exc:
        if HITL_ENABLED:
            raise RuntimeError("HITL is enabled but the query checkpointer is unavailable") from exc
        _log.warning("Query graph: checkpoint SqliteSaver failed (%s); compiling without checkpointer.", exception_kind(exc))
    hitl_on = HITL_ENABLED and checkpointer is not None
    finalize_target = "ReviewGate" if hitl_on else "Finalize"

    g = StateGraph(QueryState)
    def _boc_huy(ten: str, fn):
        """Đọc cờ huỷ TRƯỚC khi chạy node.

        Huỷ chỉ tới được ở RANH GIỚI node: node đang chạy là một request HTTP tới
        Ollama, Python không cắt ngang được. Worst case = thời lượng node đó
        (`AI_TIMEOUT_SEC` với GenerateAnswer). Nói ra trần này, đừng hứa nhiều hơn.

        Hình dạng state trả về trùng với nhánh dừng sớm sẵn có ở `retrieve_faiss_node`
        (khi không có chunk nào): `done=True` + `payload` + `status_code`. Nhờ vậy mọi
        cạnh điều kiện của graph xử lý nó y như một kết thúc bình thường.
        """
        def _chay(state: dict) -> dict:
            # Recheck identity and parallel evidence at each consuming boundary.
            if ten in {"RerankDocuments", "VerifyContext", "GradeDocuments", "ContextBuilder",
                       "GenerateAnswer", "Evaluate", "ReviewGate", "Finalize"}:
                if not state.get("done") and _public_evidence_invalid(state):
                    return _evidence_scope_rejected(state, ten, 1, 0.0)
                if (ten == "Finalize" and _public_mode(state)
                        and state.get("runtime_path") not in {"invalid_scope", "empty_scope", "retrieval_empty"}
                        and not state.get("cancelled") and _public_evidence_invalid(state)):
                    return _evidence_scope_rejected(state, ten, 1, 0.0)
            job_id = state.get("job_id")
            if da_huy is not None and job_id:
                try:
                    huy = bool(da_huy(job_id))
                except Exception:
                    huy = False   # đọc cờ hỏng KHÔNG được giết một job đang chạy tốt
                if huy:
                    log_sink(job_id, ten, "cancelled", 0.0, {})
                    return {**state, "cancelled": True, "done": True,
                            "status_code": 499,
                            "payload": {"answer": None, "cancelled": True},
                            "current_node": ten}
            return fn(state)
        return _local_trace.wrap_node(ten, _chay) if _trace_on else _chay

    def _project_after(fn: Callable[[dict], dict], adapter: Any,
                       parity_stage: str | None = None) -> Callable[[dict], dict]:
        def _run(state: dict) -> dict:
            out = fn(state)
            # Project the merged state, so a node returning a partial update still has
            # authorized_scope and rerank_status (review agy Nit-1).
            merged = {**state, **out}
            patch = adapter.project(merged)
            if patch is None:
                return out
            if parity_stage is not None and _evidence_parity.enabled():
                # PR-R3-05 shadow consumer: derive this stage's set from the PREVIOUS set
                # (`state`), check it against the legacy lists. Legacy keys never change.
                patch = _evidence_parity.run_stage(parity_stage, state, {**merged, **patch})
            return {**out, **patch}
        return _run

    def _parity_after(fn: Callable[[dict], dict], stage: str) -> Callable[[dict], dict]:
        """For nodes with no PR-3 projection (GradeDocuments, ContextBuilder, Finalize).
        Off, or without an evidence_set key in state: the node output, unchanged."""
        def _run(state: dict) -> dict:
            out = fn(state)
            if not _evidence_parity.enabled() or "evidence_set" not in state:
                return out
            if out.get("error") or out.get("cancelled"):
                return out
            merged = {**state, **out}
            return {**out, **_evidence_parity.run_stage(stage, state, merged)}
        return _run

    g.add_node("CheckSources", _boc_huy("CheckSources", check_sources_node))
    if ADAPTIVE_RETRIEVAL:
        g.add_node("SelectRetrievalProfile", _boc_huy("SelectRetrievalProfile", select_profile_node))
    g.add_node("CacheLookup", _boc_huy("CacheLookup", cache_lookup_node))
    g.add_node("RetrieveMemory", _boc_huy("RetrieveMemory", _project_after(retrieve_memory_node, LegacyMemoryAnswer, "construction")))
    _faiss_node = _project_after(retrieve_faiss_node, HybridRetrieverAdapter, "construction")
    if ADAPTIVE_RETRIEVAL:
        _faiss_node = _timed("RetrieveFAISS", _faiss_node)
    g.add_node("RetrieveFAISS", _boc_huy("RetrieveFAISS", _faiss_node))
    g.add_node("ContextBuilder", _boc_huy("ContextBuilder", _parity_after(context_builder_node, "context")))
    g.add_node("GenerateAnswer", _boc_huy("GenerateAnswer", generate_answer_node))
    g.add_node("Evaluate", _boc_huy("Evaluate", evaluate_node))
    g.add_node("FeedbackLoop", _boc_huy("FeedbackLoop", feedback_loop_node))
    g.add_node("Finalize", _boc_huy("Finalize", _parity_after(finalize_node, "serialization")))
    g.add_node("ErrorHandler", _boc_huy("ErrorHandler", error_handler_node))
    if hitl_on:
        g.add_node("ReviewGate", _boc_huy("ReviewGate", review_gate_node))

    # Supervisor: entry point khi bật, fall-through về CheckSources.
    if SUPERVISOR_ENABLED:
        g.add_node("Supervisor", _boc_huy("Supervisor", supervisor_node))
        g.set_entry_point("Supervisor")
        g.add_edge("Supervisor", "CheckSources")
    else:
        g.set_entry_point("CheckSources")

    # Chuỗi sau retrieve: RetrieveFAISS → [RerankDocuments] → [VerifyContext]
    # → [GradeDocuments] → ContextBuilder.
    # Mỗi node giữa chỉ chèn khi cờ bật; tắt hết → topology y hệt cũ.
    post_retrieve_chain = []
    if RERANK_ENABLED:
        post_retrieve_chain.append("RerankDocuments")
    if NLI_ENABLED:
        post_retrieve_chain.append("VerifyContext")
    post_retrieve_chain.append("GradeDocuments" if CRAG_ENABLED else "ContextBuilder")
    retrieve_faiss_next = post_retrieve_chain[0]

    _pre_chain = (
        (("CheckSources", "SelectRetrievalProfile"), ("SelectRetrievalProfile", "CacheLookup"))
        if ADAPTIVE_RETRIEVAL else (("CheckSources", "CacheLookup"),)
    )
    for node_name, next_name in (
        *_pre_chain,
        ("CacheLookup", "RetrieveMemory"),
        ("RetrieveMemory", "RetrieveFAISS"),
        ("RetrieveFAISS", retrieve_faiss_next),
    ):
        pre_targets = {"Finalize": "Finalize", "ErrorHandler": "ErrorHandler", "Continue": next_name}
        if hitl_on:
            pre_targets["Review"] = "ReviewGate"
        g.add_conditional_edges(
            node_name,
            _route_pre_retrieval,
            pre_targets,
        )

    if RERANK_ENABLED:
        _rerank_node = _project_after(rerank_documents_node, LegacyRerankerAdapter, "rerank")
        if ADAPTIVE_RETRIEVAL:
            _rerank_node = _timed("RerankDocuments", _rerank_node)
        g.add_node("RerankDocuments", _boc_huy("RerankDocuments", _rerank_node))
        nxt = post_retrieve_chain[post_retrieve_chain.index("RerankDocuments") + 1]
        g.add_conditional_edges(
            "RerankDocuments",
            _route_err_or_continue,
            {"ErrorHandler": "ErrorHandler", "Continue": nxt, "Finalize": "Finalize"},
        )
    if NLI_ENABLED:
        g.add_node("VerifyContext", _boc_huy("VerifyContext", _project_after(verify_context_node, LegacyRerankerAdapter, "filter")))
        nxt = post_retrieve_chain[post_retrieve_chain.index("VerifyContext") + 1]
        g.add_conditional_edges(
            "VerifyContext",
            _route_err_or_continue,
            {"ErrorHandler": "ErrorHandler", "Continue": nxt, "Finalize": "Finalize"},
        )

    # CRAG grades the post-NLI evidence before context construction. A corrective
    # round returns to RetrieveFAISS and therefore repeats rerank + NLI + grading.
    g.add_conditional_edges(
        "ContextBuilder",
        _route_err_or_continue,
        {"ErrorHandler": "ErrorHandler", "Continue": "GenerateAnswer", "Finalize": "Finalize"},
    )
    if CRAG_ENABLED:
        g.add_node("GradeDocuments", _boc_huy("GradeDocuments", _parity_after(grade_documents_node, "grade")))
        g.add_node("RewriteQuery", _boc_huy("RewriteQuery", rewrite_query_node))
        g.add_node("CRAGFallback", _boc_huy("CRAGFallback", crag_fallback_node))
        g.add_conditional_edges(
            "GradeDocuments",
            _route_after_grade,
            {"Generate": "ContextBuilder", "Rewrite": "RewriteQuery", "Fallback": "CRAGFallback", "ErrorHandler": "ErrorHandler", "Finalize": "Finalize"},
        )
        g.add_conditional_edges(
            "RewriteQuery",
            _route_err_or_continue,
            {"ErrorHandler": "ErrorHandler", "Continue": "RetrieveFAISS", "Finalize": "Finalize"},
        )
        g.add_conditional_edges(
            "CRAGFallback",
            _route_err_or_continue,
            {"ErrorHandler": "ErrorHandler", "Continue": finalize_target, "Finalize": "Finalize"},
        )

    g.add_conditional_edges(
        "GenerateAnswer",
        _route_err_or_continue,
        {"ErrorHandler": "ErrorHandler", "Continue": "Evaluate", "Finalize": "Finalize"},
    )
    g.add_conditional_edges(
        "Evaluate",
        _route_err_or_continue,
        {"ErrorHandler": "ErrorHandler", "Continue": "FeedbackLoop", "Finalize": "Finalize"},
    )
    # HITL: every answer-producing branch is reviewed before Finalize. Error-only
    # terminal states still finalize directly and are never marked as approved.
    g.add_conditional_edges(
        "FeedbackLoop",
        _route_feedback_loop,
        {"GenerateAnswer": "GenerateAnswer", "Finalize": finalize_target, "ErrorHandler": "ErrorHandler"},
    )
    if hitl_on:
        g.add_conditional_edges(
            "ReviewGate",
            _route_err_or_continue,
            {"ErrorHandler": "ErrorHandler", "Continue": "Finalize", "Finalize": "Finalize"},
        )

    g.add_edge("Finalize", END)
    g.add_edge("ErrorHandler", END)

    compiled = g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()
    return _local_trace.TracedGraph(compiled) if _trace_on else compiled

