"""
Rerank (Two-Stage Retrieval — Stage 2 / Precision).

Stage 1 (Recall) ở HybridRetriever trả candidate pool rộng (bi-encoder, nhanh).
Stage 2 (Precision) ở đây dùng cross-encoder chấm (query, passage) cùng lúc nên
hiểu ngữ cảnh sâu hơn, rồi lọc xuống top_n để đưa vào LLM.

Thiết kế (mirror app.clients.llm_factory.get_embedding_model):
  - lazy-load + cache model, guard SKIP_MODEL_LOAD,
  - MỌI lỗi load/predict → fallback IdentityReranker (giữ nguyên thứ tự) để
    không bao giờ làm vỡ pipeline truy hồi.

Backend cắm-rút qua RERANK_BACKEND:
  - cross_encoder (mặc định): sentence_transformers.CrossEncoder — đã có sẵn dep.
  - cohere: gọi Cohere Rerank API (lazy-import 'cohere', cần API key + internet).
  - llm: tái dùng get_llm() làm LLM-as-reranker.
  - none/identity: passthrough.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import List, Optional, Protocol, Tuple, runtime_checkable

from app.log_privacy import exception_kind
from shared.config import get_settings

logger = logging.getLogger(__name__)


@runtime_checkable
class Reranker(Protocol):
    def rerank(
        self, query: str, texts: List[str], *, top_n: Optional[int] = None
    ) -> List[Tuple[int, float]]:
        """Trả về [(index_trong_texts, relevance_score)] đã sắp giảm dần, cắt top_n."""
        ...


def _clip_top_n(n: int, top_n: Optional[int]) -> int:
    if top_n is None or top_n <= 0:
        return n
    return min(n, top_n)


class IdentityReranker:
    """Giữ nguyên thứ tự (fallback an toàn / backend=none)."""

    def rerank(
        self, query: str, texts: List[str], *, top_n: Optional[int] = None
    ) -> List[Tuple[int, float]]:
        n = _clip_top_n(len(texts), top_n)
        return [(i, 0.0) for i in range(len(texts))][:n]


class CrossEncoderReranker:
    """sentence-transformers CrossEncoder (self-host, offline)."""

    def __init__(self, model_name: str, *, batch_size: int = 16) -> None:
        self.model_name = model_name
        self.batch_size = max(1, int(batch_size))
        self._model = None  # lazy
        self._lock = threading.Lock()  # chống double-load khi warmup + node chạy song song
        self._warmed = False  # đã warm đường inference (forward mồi) chưa

    def _ensure_model(self):
        if self._model is None:  # double-checked locking
            with self._lock:
                if self._model is None:
                    from sentence_transformers import CrossEncoder

                    from shared.device import torch_device

                    # max_length tránh OOM với chunk dài; bge-reranker-v2-m3 tới 8K.
                    # Đặt device TƯỜNG MINH: CrossEncoder tự dò CUDA, nên nếu không
                    # nói rõ thì nó có thể lên GPU trong khi các model khác ở CPU —
                    # tốn VRAM ngoài dự tính và làm số đo không tái lập được.
                    self._model = CrossEncoder(self.model_name, max_length=512, device=torch_device())
        return self._model

    def rerank(
        self, query: str, texts: List[str], *, top_n: Optional[int] = None
    ) -> List[Tuple[int, float]]:
        if not texts:
            return []
        model = self._ensure_model()
        pairs = [(query, t or "") for t in texts]
        scores = model.predict(pairs, batch_size=self.batch_size)
        ranked = sorted(
            ((i, float(s)) for i, s in enumerate(scores)),
            key=lambda x: x[1],
            reverse=True,
        )
        return ranked[: _clip_top_n(len(ranked), top_n)]


class CohereReranker:
    """Cohere Rerank API (lazy-import; cần COHERE_API_KEY)."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name or "rerank-multilingual-v3.0"
        self._client = None

    def _ensure_client(self):
        if self._client is None:
            import cohere

            key = (os.getenv("COHERE_API_KEY") or "").strip()
            if not key:
                raise RuntimeError("COHERE_API_KEY rỗng")
            self._client = cohere.Client(key)
        return self._client

    def rerank(
        self, query: str, texts: List[str], *, top_n: Optional[int] = None
    ) -> List[Tuple[int, float]]:
        if not texts:
            return []
        client = self._ensure_client()
        n = _clip_top_n(len(texts), top_n)
        resp = client.rerank(
            model=self.model_name, query=query, documents=list(texts), top_n=n
        )
        return [(int(r.index), float(r.relevance_score)) for r in resp.results]


class LLMReranker:
    """LLM-as-reranker — tái dùng get_llm(); chấm điểm 0-10 từng passage."""

    _SYS = (
        "Bạn là bộ chấm độ liên quan. Cho câu hỏi và một đoạn văn bản, "
        "trả về DUY NHẤT một số nguyên 0-10 thể hiện mức độ đoạn này trả lời "
        "được câu hỏi (10 = rất liên quan, 0 = không liên quan). Không giải thích."
    )

    def __init__(self, *, feature: str = "grade") -> None:
        # 'grade' → factual temperature (≈0): chấm điểm 0-10 cần tất định, không "sáng tạo".
        self.feature = feature

    def _score_one(
        self, query: str, text: str, *, usage_context=None,
        usage_attempt_id: str = "query-rerank:0:0",
    ) -> float:
        from langchain_core.messages import HumanMessage, SystemMessage

        from app.clients.llm_factory import get_llm, lc_ai_message_text

        # HTMemvid provider factory does not have a quota-accounting service; the
        # usage arguments remain compatibility metadata only for later composition.
        llm = get_llm(feature=self.feature)
        prompt = f"Câu hỏi: {query}\n\nĐoạn văn bản:\n{(text or '')[:2000]}"
        out = llm.invoke(
            [SystemMessage(content=self._SYS), HumanMessage(content=prompt)],
            stream=False,
        )
        raw = (lc_ai_message_text(out) or "").strip()
        m = re.search(r"\d+(?:\.\d+)?", raw)
        return float(m.group()) if m else 0.0

    def rerank(
        self, query: str, texts: List[str], *, top_n: Optional[int] = None,
        usage_context=None, attempt_prefix: str = "query-rerank:0",
    ) -> List[Tuple[int, float]]:
        if not texts:
            return []
        scored = [
            (i, self._score_one(
                query, t, usage_context=usage_context,
                usage_attempt_id=f"{attempt_prefix}:{i}",
            ))
            for i, t in enumerate(texts)
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[: _clip_top_n(len(scored), top_n)]


# --- Factory (cache theo backend+model) ---
_reranker_cache: Optional[Reranker] = None
_reranker_key: Optional[str] = None
_warmup_lock = threading.Lock()  # serialize warmup cold-path → warm đúng 1 lần
_IDENTITY = IdentityReranker()


def _build_reranker(backend: str, model_name: str, batch_size: int) -> Reranker:
    backend = (backend or "").strip().lower()
    if backend in ("", "none", "identity", "off"):
        return _IDENTITY
    if backend == "cross_encoder":
        return CrossEncoderReranker(model_name, batch_size=batch_size)
    if backend == "cohere":
        return CohereReranker(model_name)
    if backend == "llm":
        return LLMReranker()
    logger.warning("RERANK_BACKEND không hợp lệ → identity.")
    return _IDENTITY


def get_reranker() -> Reranker:
    """Singleton. SKIP_MODEL_LOAD=1 hoặc lỗi build → IdentityReranker."""
    global _reranker_cache, _reranker_key

    s = get_settings()
    if not s.rerank_enabled:
        return _IDENTITY

    # Preserve the HTMemvid offline/CI skip model behaviour, including remote backends.
    if os.getenv("SKIP_MODEL_LOAD") == "1":
        return _IDENTITY

    key = f"{s.rerank_backend}|{s.rerank_model}|{s.rerank_batch}"
    if _reranker_cache is not None and _reranker_key == key:
        return _reranker_cache

    try:
        _reranker_cache = _build_reranker(s.rerank_backend, s.rerank_model, s.rerank_batch)
    except Exception as exc:  # pragma: no cover - phòng thủ
        logger.warning("get_reranker: build thất bại (%s) → identity.", exception_kind(exc))
        _reranker_cache = _IDENTITY
    _reranker_key = key
    return _reranker_cache


# Trạng thái một lượt rerank — một bộ từ vựng cho mọi tầng (graph, log, trace):
#   applied  : reranker thật trả điểm; thứ tự và điểm là của nó.
#   skipped  : không có reranker để chạy (tắt cờ, backend identity, SKIP_MODEL_LOAD với
#              backend cục bộ). Thứ tự giữ nguyên, KHÔNG có điểm.
#   fallback : reranker được gọi nhưng lỗi / trả rỗng / quá hạn. Thứ tự giữ nguyên, cắt
#              top_n, KHÔNG có điểm.
#   failed   : node rerank ném lỗi ngoài dự kiến (graph tự gán). Như fallback.
# Chỉ `applied` được phép đưa điểm vào CRAG grade: các trạng thái còn lại trả điểm 0.0
# của IdentityReranker, mà sigmoid(0.0) = 0.5 thì vượt ngưỡng `correct`.
RERANK_APPLIED = "applied"
RERANK_SKIPPED = "skipped"
RERANK_FALLBACK = "fallback"
RERANK_FAILED = "failed"

# Thang điểm mỗi backend trả về — điểm phải đưa về (0, 1) đúng cách trước khi so ngưỡng.
#   logit       : số thực bất kỳ → sigmoid.
#   probability : đã nằm trong [0, 1] (Cohere `relevance_score`) → giữ nguyên.
#                 Áp sigmoid lên nó (như trước) nén về [0.5, 0.73] → mọi chunk "correct".
#   scale_0_10  : LLMReranker hỏi số 0-10 → chia 10.
SCORE_LOGIT = "logit"
SCORE_PROBABILITY = "probability"
SCORE_SCALE_0_10 = "scale_0_10"


def score_kind_of(reranker) -> str:
    """Thang điểm của một reranker. CrossEncoder: hỏi activation thật của model vì
    sentence-transformers đổi mặc định giữa các phiên bản (Sigmoid với 1 nhãn ở bản mới)."""
    if isinstance(reranker, CohereReranker):
        return SCORE_PROBABILITY
    if isinstance(reranker, LLMReranker):
        return SCORE_SCALE_0_10
    if isinstance(reranker, CrossEncoderReranker):
        model = reranker._model
        act = None
        if model is not None:
            act = getattr(model, "activation_fn", None) or getattr(model, "default_activation_function", None)
        # nn.Sigmoid() là module (tên ở type), torch.sigmoid là hàm (tên ở __name__).
        name = f"{type(act).__name__} {getattr(act, '__name__', '')}".lower() if act is not None else ""
        return SCORE_PROBABILITY if "sigmoid" in name else SCORE_LOGIT
    return SCORE_LOGIT


def to_unit_interval(score: float, kind: str) -> float:
    """Đưa một điểm rerank về [0, 1] theo đúng thang của backend."""
    s = float(score)
    if kind == SCORE_PROBABILITY:
        return min(1.0, max(0.0, s))
    if kind == SCORE_SCALE_0_10:
        return min(1.0, max(0.0, s / 10.0))
    # logit — chặn để exp không tràn.
    s = max(-60.0, min(60.0, s))
    return 1.0 / (1.0 + math.exp(-s))


def rerank_texts_with_status(
    query: str, texts: List[str], *, top_n: Optional[int] = None,
    usage_context=None, attempt_prefix: str = "query-rerank:0",
) -> Tuple[List[Tuple[int, float]], str, str]:
    """Như `rerank_texts` nhưng nói thật chuyện gì đã xảy ra.

    Trả `(ranked, status, score_kind)`. `status` theo bộ từ vựng ở trên. Khi status khác
    `applied`, `ranked` là thứ tự gốc cắt top_n với điểm 0.0 — người gọi KHÔNG được coi
    các điểm đó là độ liên quan."""
    if not texts:
        return [], RERANK_SKIPPED, SCORE_LOGIT
    reranker = get_reranker()
    if reranker is _IDENTITY or isinstance(reranker, IdentityReranker):
        return _IDENTITY.rerank(query, texts, top_n=top_n), RERANK_SKIPPED, SCORE_LOGIT
    try:
        if isinstance(reranker, LLMReranker):
            out = reranker.rerank(
                query, texts, top_n=top_n, usage_context=usage_context,
                attempt_prefix=attempt_prefix,
            )
        else:
            out = reranker.rerank(query, texts, top_n=top_n)
        if out:
            # Do not let an invalid/duplicate position or non-finite score turn into
            # an applied evidence score in the later graph. Backend output is untrusted.
            seen = set()
            for position, score in out:
                if (type(position) is not int or not 0 <= position < len(texts) or
                        position in seen or not math.isfinite(float(score))):
                    raise ValueError("invalid_reranker_result")
                seen.add(position)
            return out[:_clip_top_n(len(out), top_n)], RERANK_APPLIED, score_kind_of(reranker)
        logger.warning("rerank_texts: reranker trả rỗng → giữ nguyên thứ tự.")
    except Exception as exc:
        logger.warning("rerank_texts: predict thất bại (%s) → giữ nguyên thứ tự.", exception_kind(exc))
    return _IDENTITY.rerank(query, texts, top_n=top_n), RERANK_FALLBACK, SCORE_LOGIT


def rerank_texts(
    query: str, texts: List[str], *, top_n: Optional[int] = None,
    usage_context=None, attempt_prefix: str = "query-rerank:0",
) -> List[Tuple[int, float]]:
    """Wrapper an toàn: trả [(index, score)]; mọi lỗi predict → giữ nguyên thứ tự.

    Giữ cho người gọi cũ. Ai cần biết rerank có thật sự chạy không thì dùng
    `rerank_texts_with_status`."""
    ranked, _status, _kind = rerank_texts_with_status(
        query, texts, top_n=top_n, usage_context=usage_context, attempt_prefix=attempt_prefix,
    )
    return ranked


def warmup(timeout_sec: float = 120.0) -> None:
    """Nạp model NGAY (đồng bộ), trước khi node chấm điểm trong vùng timeout inference.

    Vì sao: `_ensure_model()` (tải/khởi tạo CrossEncoder) là lazy nên lần đầu nó
    chạy NGAY TRONG block `result(timeout=RERANK_TIMEOUT)`. Trên CPU/cache nguội,
    thời gian tải model > timeout (mặc định 10s) → TimeoutError → rerank âm thầm
    fallback identity ở query ĐẦU TIÊN. Tách load ra ngoài để timeout chỉ bao
    inference. Có timeout riêng (rộng) để model lỗi không treo vô hạn.

    SKIP_MODEL_LOAD / backend không có model cục bộ (identity/cohere/llm) / lỗi → no-op.
    Idempotent: warm xong set cờ `_warmed` → các lần sau no-op (KHÔNG forward lại)."""
    if os.getenv("SKIP_MODEL_LOAD") == "1":
        return
    try:
        reranker = get_reranker()
    except Exception:  # pragma: no cover - get_reranker đã tự nuốt lỗi
        return
    ensure = getattr(reranker, "_ensure_model", None)
    if not callable(ensure):
        return  # identity/cohere/llm: không có model cục bộ cần preload
    if getattr(reranker, "_warmed", False):
        return  # hot-path (đã warm) → no-op rẻ, KHÔNG khoá, KHÔNG forward lại mỗi query

    def _load():
        ensure()
        # Warm cả đường INFERENCE: lần forward đầu tốn thêm JIT/trace (một-lần).
        # Chạy 1 cặp mồi để chi phí này nằm NGOÀI vùng timeout của node.
        try:
            reranker.rerank("warmup", ["warmup"], top_n=1)
        except Exception:  # pragma: no cover - mồi lỗi không sao
            pass
        reranker._warmed = True

    # Serialize cold-path: 2 query cold-start đồng thời chỉ 1 cái warm (cái kia
    # thấy _warmed=True ở double-check). Hot-path đã return ở trên nên không kẹt khoá.
    with _warmup_lock:
        if getattr(reranker, "_warmed", False):
            return
        if not (timeout_sec and timeout_sec > 0):
            try:
                _load()
            except Exception as exc:
                logger.warning("rerank.warmup: bỏ qua (%s).", exception_kind(exc))
            return

        # KHÔNG dùng `with ThreadPoolExecutor` (shutdown(wait=True) sẽ chặn tới khi load
        # xong → vô hiệu hoá timeout). shutdown(wait=False): hết timeout thì TRẢ NGAY,
        # model nạp tiếp ở nền, node tự xử lý (double-load đã được _lock của engine chặn).
        ex = ThreadPoolExecutor(max_workers=1)
        try:
            ex.submit(_load).result(timeout=timeout_sec)
        except FuturesTimeout:
            logger.warning("rerank.warmup: nạp model quá %ss → nạp tiếp ở nền, node tự xử lý.", timeout_sec)
        except Exception as exc:
            logger.warning("rerank.warmup: bỏ qua (%s).", exception_kind(exc))
        finally:
            ex.shutdown(wait=False)


def reset_cache() -> None:
    """Cho test sau khi đổi env (giống config.reload)."""
    global _reranker_cache, _reranker_key
    _reranker_cache = None
    _reranker_key = None
