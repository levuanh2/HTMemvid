"""
Cache 3 tầng cho pipeline LLM/RAG — tầng 2 (semantic response) + tầng 3 (retrieval).

Spec đầy đủ: docs/SEMANTIC_CACHE_SPEC.md. Tóm tắt thiết kế:

- Semantic cache cắm vào `_get_cached_query`/`_set_cached_query` (main.py) — nhận
  cache_key JSON do `main._make_query_cache_key` sinh (đổi format bên đó → bên này
  parse fail → miss im lặng, hướng fail-safe).
- Bucket key encode MỌI điều kiện match (prompt_version, embedding model, index_version,
  sources, language, category, use_memory_tree) → chống cache poisoning theo cấu trúc:
  khác điều kiện = khác bucket, không bao giờ so cosine với nhau. Ingest/delete đổi
  mtime index.json → index_version đổi → bucket mới (tự invalidate, không cần xoá).
  Soft delete KHÔNG đổi index.json: bucket còn gồm epoch (PR-R3-07, `read_epoch`), và
  một lượt ghi mang epoch lúc query bắt đầu — đổi rồi thì bị từ chối.
- Fail-open tuyệt đối: mọi lỗi Redis chỉ là cache miss (mark_unavailable + đếm errors).
- Chỉ cache câu hỏi low-risk (classify_risk); multi-turn đã bị chặn từ cache_lookup_node.
"""

from __future__ import annotations

import base64
import collections
import dataclasses
import hashlib
import json
import logging
import os
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from app.clients import redis_client
from app.clients.llm_factory import encode_query_cached  # monkeypatch điểm này trong test

try:
    from shared.env_loader import load_project_env
    load_project_env(override=False)
except Exception:
    pass

from app.log_privacy import exception_kind

logger = logging.getLogger(__name__)

# Root logger của app không config level/handler (repo log vận hành bằng print) →
# event cache sẽ vô hình trong Docker. Gắn handler riêng CHỈ cho logger này.
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(getattr(logging, (os.getenv("CACHE_LOG_LEVEL", "INFO") or "INFO").upper(), logging.INFO))
    logger.propagate = False

# Bump khi đổi system prompt của qa_chain._qa_messages (hoặc logic sinh answer)
# để tự vô hiệu mọi answer đã cache — cùng nguyên tắc PIPELINE_VERSION của mindmap.
PROMPT_VERSION = "qa-v1"

_NS = (os.getenv("CACHE_NAMESPACE", "memvid") or "memvid").strip()
_ENV = (os.getenv("CACHE_ENV", "dev") or "dev").strip()

_SEMANTIC_ENABLED = (os.getenv("SEMANTIC_CACHE_ENABLED", "1") or "").strip().lower() not in ("0", "false", "no", "off")
_RETRIEVAL_ENABLED = (os.getenv("RETRIEVAL_CACHE_ENABLED", "1") or "").strip().lower() not in ("0", "false", "no", "off")
_SEMANTIC_TTL = int(os.getenv("SEMANTIC_CACHE_TTL_SECONDS", "172800"))   # 48h — answer từ tài liệu tĩnh
_RETRIEVAL_TTL = int(os.getenv("RETRIEVAL_CACHE_TTL_SECONDS", "3600"))   # 1h
_BUCKET_SCAN_CAP = 200            # trần số entry so cosine mỗi lookup (bucket vốn nhỏ)
_NEAR_THRESHOLD_MARGIN = 0.03     # log các cú suýt-hit để tune threshold
_LLM_AVG_MS = int(os.getenv("SEMANTIC_CACHE_LLM_AVG_MS", "20000"))  # ước lượng latency tiết kiệm/hit
_COST_PER_CALL_USD = float(os.getenv("SEMANTIC_CACHE_COST_PER_CALL_USD", "0") or "0")

# Borderline judge: sim trong [_JUDGE_LOW, _JUDGE_HIGH) → hỏi LLM "cùng intent + reuse an toàn?"
# (strict JSON). Cho phép hit DƯỚI threshold config (tới 0.80) nhưng có người gác — calibration
# bge-m3 (docs/SEMANTIC_CACHE_SPEC.md) cho thấy vùng 0.80-0.88 chồng lấn positive/negative.
_JUDGE_ENABLED = (os.getenv("SEMANTIC_CACHE_JUDGE_ENABLED", "1") or "").strip().lower() not in ("0", "false", "no", "off")
_JUDGE_TIMEOUT_SEC = float(os.getenv("SEMANTIC_CACHE_JUDGE_TIMEOUT_SEC", "15"))
# S6-PD-002: the judge deadline bounds how long the *request* waits for a verdict,
# measured from the judge_reuse call. A late worker is abandoned, never waited for;
# its own HTTP call to the local model carries the same timeout, so it ends on its
# own. At most _JUDGE_MAX_INFLIGHT judge calls may run at once (late ones included);
# beyond that the judge is skipped at once (deny), so stalled calls cannot pile up.
_JUDGE_MAX_INFLIGHT = max(1, int(os.getenv("SEMANTIC_CACHE_JUDGE_MAX_INFLIGHT", "2")))
_judge_slots = threading.BoundedSemaphore(_JUDGE_MAX_INFLIGHT)
_judge_executor = None
_judge_executor_lock = threading.Lock()


def _get_judge_executor():
    global _judge_executor
    with _judge_executor_lock:
        if _judge_executor is None:
            from concurrent.futures import ThreadPoolExecutor
            _judge_executor = ThreadPoolExecutor(
                max_workers=_JUDGE_MAX_INFLIGHT, thread_name_prefix="cache-judge")
        return _judge_executor
_JUDGE_LOW = 0.80    # = threshold floor; KHÔNG hạ (poisoning)
_JUDGE_HIGH = 0.88   # trên mức này khỏi cần judge

_THRESHOLD_FLOOR = 0.80


def _resolve_threshold() -> float:
    raw = float(os.getenv("SEMANTIC_CACHE_THRESHOLD", "0.85"))
    override = (os.getenv("SEMANTIC_CACHE_THRESHOLD_FLOOR_OVERRIDE", "0") or "").strip().lower() in ("1", "true", "yes", "on")
    if raw < _THRESHOLD_FLOOR and not override:
        logger.warning(
            "[cache] SEMANTIC_CACHE_THRESHOLD=%.2f dưới sàn %.2f — nguy cơ cache poisoning; "
            "đã clamp về %.2f. Muốn thấp hơn phải set SEMANTIC_CACHE_THRESHOLD_FLOOR_OVERRIDE=1.",
            raw, _THRESHOLD_FLOOR, _THRESHOLD_FLOOR,
        )
        return _THRESHOLD_FLOOR
    return raw


THRESHOLD = _resolve_threshold()

# Counter per-process (gunicorn nhiều worker → số liệu per-worker). Phase 0:
# MirroredCounter mirror mỗi increment lên Redis INCRBY (fail-open) →
# /stats["aggregate"] đọc được tổng cross-worker.
from app.clients.redis_client import MirroredCounter as _MirroredCounter

METRICS: collections.Counter = _MirroredCounter("cache")

# --- Risk classifier -------------------------------------------------------
# Allowlist tinh thần: chỉ cache low-risk (FAQ / giải thích tài liệu đã ingest).
# Deny khi câu hỏi mang tính cá nhân/tài khoản/bí mật hoặc cần dữ liệu realtime.
import re

_PERSONAL_RE = re.compile(
    # tiếng Việt + biến thể không dấu (classify chạy trên cả 2 form) + EN.
    r"tài khoản|tai khoan|mật khẩu|mat khau|số dư|so du|của tôi|của em|của mình|"
    r"đăng nhập|dang nhap|phiên làm việc|\botp\b|mã xác thực|ma xac thuc|"
    r"thanh toán|thanh toan|hóa đơn|hoa don|chuyển khoản|chuyen khoan|"
    r"thẻ tín dụng|the tin dung|credit card|\binvoice\b|\bpayment\b|\blogin\b|\bsession\b|"
    r"my account|password|balance|my grade|api[ _-]?key|secret|token|credential",
    re.IGNORECASE,
)
_REALTIME_RE = re.compile(
    r"hôm nay|bây giờ|hiện tại|lúc này|mới nhất|"
    r"\btoday\b|\bnow\b|\bcurrent\b|\blatest\b|weather|thời tiết|\bgiá\b|\bprice\b",
    re.IGNORECASE,
)
# Câu RA LỆNH hành động (xóa/hủy/sửa) không phải câu hỏi tri thức — answer không tái sử dụng
# được và cache nhầm lệnh là nguy hiểm. Conservative: dính từ là deny (chỉ mất cache).
_ACTION_RE = re.compile(
    r"\b(xóa|xoá|xoa|hủy|huỷ|huy)\b|\bdelete\b|\bremove\b|\bdrop\b|ghi đè|ghi de|overwrite",
    re.IGNORECASE,
)


def classify_risk(question: str) -> tuple:
    """(cacheable, risk_class). Deny = không ghi cache (đọc cũng không bao giờ hit vì chưa từng ghi).
    Check cả form bỏ dấu — user gõ 'so du tai khoan' vẫn phải bị chặn."""
    q = question or ""
    probe = f"{q}\n{strip_diacritics(q)}"
    if _PERSONAL_RE.search(probe):
        return (False, "personal")
    if _REALTIME_RE.search(probe):
        return (False, "realtime")
    if _ACTION_RE.search(probe):
        return (False, "action")
    return (True, "low")


# --- Standalone vs follow-up ------------------------------------------------
# Câu standalone (tự đứng, không phụ thuộc ngữ cảnh hội thoại) vẫn được cache
# dù đang multi-turn — generate sẽ BỎ history khỏi prompt cho các câu này để
# answer context-free (lookup/store nhất quán). Heuristic CONSERVATIVE:
# nghi ngờ → follow-up (chỉ mất cache); nhận nhầm follow-up thành standalone
# mới nguy hiểm (answer thiếu ngữ cảnh + poisoning cache).
# ponytail: regex heuristic, nâng lên LLM-classify nếu đo thấy hit-rate quá thấp.

_FOLLOWUP_START_RE = re.compile(
    r"^\s*(còn|thế|vậy|tiếp|rồi|nữa|và|what about|how about|and|so|then|also)\b",
    re.IGNORECASE,
)
_FOLLOWUP_BODY_RE = re.compile(
    r"\b(nó|này|đó|kia|lúc nãy|ban nãy|khi nãy|vừa rồi|vừa nói|đã nói|"
    r"it|its|this|that|these|those|above|previous|previously|earlier|again|aforementioned)\b"
    r"|ở trên|như trên|bên trên|nói trên|phía trên|as mentioned",
    re.IGNORECASE,
)


def is_standalone_question(question: str) -> bool:
    """True nếu câu hỏi tự đứng được (cache an toàn trong multi-turn)."""
    q = (question or "").strip()
    if len(q.split()) < 4:  # câu cụt ("tại sao?", "nói rõ hơn") = follow-up
        return False
    if _FOLLOWUP_START_RE.search(q) or _FOLLOWUP_BODY_RE.search(q):
        return False
    return True


# --- index_version ---------------------------------------------------------
# Mirror đường dẫn META_PATH của app/domains/vectorstore/store.py (INDEX_DIR/index.json)
# — KHÔNG import store (kéo faiss+langchain nặng). _save_meta bên đó ghi atomic
# tmp→replace nên mtime đổi mỗi lần ingest/delete → dùng làm phiên bản index toàn cục.
def _meta_path() -> Path:
    try:
        from shared.paths import BE_ROOT
        data_root = Path(os.environ.get("DATA_DIR", str(BE_ROOT)))
    except Exception:
        data_root = Path(os.environ.get("DATA_DIR", "."))
    return Path(os.environ.get("INDEX_DIR", str(data_root / "index"))) / "index.json"


def _memory_paths() -> List[Path]:
    """Hai file mà câu trả lời Memory Tree đọc: index vector của node và cây tóm tắt.
    Mirror `memory/tree.py` (MEMORY_DIR) — không import module đó (kéo faiss + LLM)."""
    try:
        from shared.paths import BE_ROOT
        data_root = Path(os.environ.get("DATA_DIR", str(BE_ROOT)))
    except Exception:
        data_root = Path(os.environ.get("DATA_DIR", "."))
    mem = Path(os.environ.get("MEMORY_DIR", str(data_root / "memory")))
    return [mem / "memory_index.json", mem / "memory_trees.json"]


def _stat_part(path: Path) -> str:
    try:
        st = os.stat(path)
        return f"{st.st_mtime_ns}-{st.st_size}"
    except OSError:
        return "0"


def index_version() -> str:
    """Phiên bản dữ liệu mà một câu trả lời có thể dựa vào — rẻ tiền (chỉ stat).

    Gồm chunk index (`index.json`) VÀ Memory Tree (`memory_index.json`, `memory_trees.json`).
    Bản cũ chỉ xem `index.json`: dựng lại cây tóm tắt mà không đổi chunk index thì câu trả
    lời Memory Tree cũ vẫn trúng cache. Không có file → phần đó là '0'.

    Giữ dạng cũ ('<mtime_ns>-<size>') khi không có file Memory Tree nào, để key/bucket đã có
    không đổi vô cớ trên máy không dùng Memory Tree."""
    parts = [_stat_part(_meta_path())]
    mem = [_stat_part(p) for p in _memory_paths()]
    if any(m != "0" for m in mem):
        parts.extend(mem)
    return "|".join(parts)


# --- Cache epochs (Round 3 PR-R3-07) -------------------------------------------
# A version counter per cache scope plus one for the whole corpus. The token is part of
# every answer bucket and retrieval key, and a write must carry the token it read when the
# query started: if an invalidation ran in between, the write is refused, and even a write
# that races past the check lands in a bucket that no new reader computes.
#
# Redis on: the counters live in ONE Redis hash (`<ns>:<env>:epoch:state`, fields `nonce`,
# `g`, `s:<scope tag>`; HINCRBY, never deleted by `invalidate_all`). The token is
# `r<nonce>.<g>.<s>`. The nonce is created with HSETNX when the hash has none, so a reset
# (restart without persistence, FLUSHDB, eviction) removes counters and nonce together and
# the next reader creates a NEW nonce: no token from before the reset is current again.
# While Redis is configured but cannot be read (error, or the 60 s unavailable window),
# `read_epoch` returns None: no cache read or write, never a local token that another
# worker's delete cannot move. A bump that could not reach Redis is replayed (one HINCRBY
# of `g`) before the next token is handed out.
#
# Redis off (not configured): in-process counters. The local token carries a boot nonce,
# so a checkpoint key from before a restart (counters back at 0) is never current again.
#
# `begin_invalidation` / `end_invalidation` bracket a data change (soft delete): while one
# is open `read_epoch` returns None, which no key ever matches, so nothing is read from or
# written to the cache until the change has committed and the epoch has moved again.
import threading as _threading
import uuid as _uuid

_EPOCH_LOCK = _threading.Lock()
_EPOCH_BOOT = _uuid.uuid4().hex[:8]
_local_global_epoch = 0
_local_scope_epochs: Dict[str, int] = {}
_local_busy = 0
# A Redis epoch bump failed (or Redis was unavailable): replay it before the next token.
_redis_bump_pending = False
# Safety TTL of the shared "change in progress" marker: a crashed process cannot leave the
# cache disabled for longer than this. A change slower than this reopens reads early; the
# epoch bump at the end still invalidates whatever was written meanwhile.
_EPOCH_BUSY_TTL = int(os.getenv("CACHE_EPOCH_BUSY_TTL_SECONDS", "60"))

# The busy marker is changed by one script each, so it never exists without a TTL and a
# worker that closes its window never deletes a marker another worker has just raised.
_BUSY_BEGIN_LUA = ("local v = redis.call('INCR', KEYS[1]) "
                   "redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1])) return v")
_BUSY_END_LUA = ("local v = redis.call('DECR', KEYS[1]) "
                 "if v <= 0 then redis.call('DEL', KEYS[1]) end return v")


def _scope_tag(cache_scope: Optional[str]) -> str:
    return hashlib.sha256(str(cache_scope or "public").encode("utf-8")).hexdigest()[:16]


def _epoch_state_key() -> str:
    return f"{_NS}:{_ENV}:epoch:state"


def _epoch_scope_field(cache_scope: Optional[str]) -> str:
    return f"s:{_scope_tag(cache_scope)}"


def _epoch_busy_key() -> str:
    return f"{_NS}:{_ENV}:epoch:busy"


def _is_epoch_key(name: Any) -> bool:
    return ":epoch:" in str(name)


def _redis_configured() -> bool:
    """Redis is meant to be on (REDIS_URL set and cache enabled, or a test client
    injected), whether or not it answers right now. Only when this is False do the epoch
    helpers use in-process tokens."""
    return bool(getattr(redis_client, "_injected", False)) or redis_client._enabled()


def _redis_epoch_error(op: str, e: Exception) -> None:
    redis_client.mark_unavailable()
    METRICS["errors"] += 1
    logger.warning("[cache] event=redis_error op=%s fail-closed err=%s", op, exception_kind(e))


def read_epoch(cache_scope: Optional[str] = "public") -> Optional[str]:
    """Current epoch token of a cache scope, or None while a data change is in progress,
    or while Redis is configured but the shared counters cannot be read (until Redis
    answers again). None is never current: callers neither read nor write the cache."""
    global _redis_bump_pending
    scope = str(cache_scope or "public")
    with _EPOCH_LOCK:
        if _local_busy > 0:
            return None
        local = f"l{_EPOCH_BOOT}.{_local_global_epoch}.{_local_scope_epochs.get(scope, 0)}"
        pending = _redis_bump_pending
    r = redis_client.get_redis()
    if r is None:
        if _redis_configured():
            METRICS["epoch_redis_unavailable"] += 1
            return None
        return local
    try:
        if pending:
            r.hincrby(_epoch_state_key(), "g", 1)
            with _EPOCH_LOCK:
                _redis_bump_pending = False
            METRICS["epoch_bump_replayed"] += 1
        busy = r.get(_epoch_busy_key())
        if busy is not None and int(busy) > 0:
            return None
        sf = _epoch_scope_field(scope)
        nonce, g, s = r.hmget(_epoch_state_key(), ["nonce", "g", sf])
        if not nonce:
            # No hash (first use, or reset): a fresh nonce makes every older token stale.
            r.hsetnx(_epoch_state_key(), "nonce", _uuid.uuid4().hex[:12])
            nonce, g, s = r.hmget(_epoch_state_key(), ["nonce", "g", sf])
            if not nonce:
                raise RuntimeError("epoch nonce missing after HSETNX")
        return f"r{nonce}.{int(g or 0)}.{int(s or 0)}"
    except Exception as e:
        _redis_epoch_error("read_epoch", e)
        return None


def bump_epoch(cache_scope: Optional[str] = None) -> None:
    """Advance the corpus epoch (always) and, when given, one scope's epoch. When Redis
    is configured but the bump cannot reach it, it is remembered and replayed by the next
    `read_epoch` that reaches Redis (tokens are None until then)."""
    global _local_global_epoch, _redis_bump_pending
    with _EPOCH_LOCK:
        _local_global_epoch += 1
        if cache_scope is not None:
            s = str(cache_scope or "public")
            _local_scope_epochs[s] = _local_scope_epochs.get(s, 0) + 1
    r = redis_client.get_redis()
    if r is None:
        if _redis_configured():
            with _EPOCH_LOCK:
                _redis_bump_pending = True
            METRICS["epoch_bump_failed"] += 1
        return
    try:
        r.hincrby(_epoch_state_key(), "g", 1)
        with _EPOCH_LOCK:
            _redis_bump_pending = False
        if cache_scope is not None:
            r.hincrby(_epoch_state_key(), _epoch_scope_field(cache_scope), 1)
        METRICS["epoch_bumps"] += 1
    except Exception as e:
        with _EPOCH_LOCK:
            _redis_bump_pending = True
        METRICS["epoch_bump_failed"] += 1
        _redis_epoch_error("bump_epoch", e)


def begin_invalidation(cache_scope: Optional[str] = None) -> None:
    """Open a data-change window: no cache read or write until `end_invalidation`."""
    global _local_busy
    with _EPOCH_LOCK:
        _local_busy += 1
    r = redis_client.get_redis()
    if r is not None:
        try:
            r.eval(_BUSY_BEGIN_LUA, 1, _epoch_busy_key(), _EPOCH_BUSY_TTL)
        except Exception as e:
            _redis_epoch_error("begin_invalidation", e)
    bump_epoch(cache_scope)


def end_invalidation(cache_scope: Optional[str] = None) -> None:
    """Close the window. The epoch moves BEFORE the window closes, so an answer computed
    inside the window (old data) can never match the token that readers see afterwards."""
    global _local_busy
    bump_epoch(cache_scope)
    r = redis_client.get_redis()
    if r is not None:
        try:
            r.eval(_BUSY_END_LUA, 1, _epoch_busy_key())
        except Exception as e:
            _redis_epoch_error("end_invalidation", e)
    with _EPOCH_LOCK:
        _local_busy = max(0, _local_busy - 1)


def data_version(cache_scope: Optional[str] = "public") -> Optional[str]:
    """Index version + epoch token, read once before a retrieval runs and handed to
    `retrieval_get` / `retrieval_put`. None while a data change is in progress."""
    ep = read_epoch(cache_scope)
    if ep is None:
        return None
    return f"{index_version()}#{ep}"


_LIVE = object()       # _bucket_id: use the live epoch
_NO_EPOCH = object()   # _bucket_id: leave the epoch out (conversation scoping)


# --- Vietnamese-aware normalization ------------------------------------------

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[?!.,;:…\"'“”‘’()\[\]{}<>~`*_|\\/]+")


def normalize_question(q: str) -> str:
    """Chuẩn hoá cho exact-match tier: NFC unicode, lowercase, bỏ punctuation phổ biến,
    gộp khoảng trắng. GIỮ NGUYÊN dấu tiếng Việt — dấu mang nghĩa ('bán'≠'bàn').
    Câu gốc luôn được lưu nguyên trong entry (field q)."""
    s = unicodedata.normalize("NFC", (q or "")).lower()
    s = _PUNCT_RE.sub(" ", s)
    return _WS_RE.sub(" ", s).strip()


def strip_diacritics(s: str) -> str:
    """Bỏ dấu (NFD → drop combining marks) + đ→d. CHỈ dùng làm khoá PHỤ (alias) —
    hit qua alias bắt buộc verify cosine ≥ threshold vì đồng tự khác nghĩa."""
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.replace("đ", "d").replace("Đ", "D")


# --- key helpers ------------------------------------------------------------

def _norm_q(q: str) -> str:
    return normalize_question(q)


def _bucket_id(sources: List[str], language: Optional[str], category: Optional[str],
               use_memory_tree: bool, cache_scope: str = "public", *,
               index_ver: Optional[str] = None, epoch: Any = _LIVE) -> str:
    """Auth Hardening Phase E: cache_scope is the FIRST stable key component so User A's
    bucket can never equal User B's under enforcement. "public" (flag off) reproduces the
    pre-Phase-E shared bucket exactly (same hash as before — cache_scope prefixed, but the
    flag-off path always passes "public").

    PR-R3-07: `index_ver` / `epoch` let a WRITE use the versions its query started with
    (from the cache key) instead of the live ones, so a slow query never lands in the
    bucket readers use after a delete. `epoch=_NO_EPOCH` keeps the pre-epoch hash (the
    conversation layer's `source_context_hash` must not reset on every invalidation)."""
    emb_model = os.getenv("EMBEDDING_MODEL_NAME", "") or ""
    late = os.getenv("LATE_CHUNKING", "1") or ""
    parts = [
        str(cache_scope or "public"),
        _NS, _ENV, PROMPT_VERSION, emb_model, late,
        index_version() if index_ver is None else str(index_ver),
        "|".join(sorted(str(s) for s in (sources or []))),
        str(language or ""), str(category or ""), "1" if use_memory_tree else "0",
    ]
    if epoch is not _NO_EPOCH:
        ep = read_epoch(cache_scope) if epoch is _LIVE else epoch
        parts.append(f"epoch={ep}")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def source_context_hash(
    sources: Optional[List[str]] = None,
    language: Optional[str] = None,
    category: Optional[str] = None,
    use_memory_tree: bool = True,
    cache_scope: str = "public",
) -> str:
    """Public alias for the cache bucket — the source-scope signature that already
    encodes prompt_version + embedding model + index_version + sources + filters.
    Reused by the Conversation Context Layer to scope turns to a document set so
    context never leaks across unrelated sources. cache_scope (Phase E) scopes it per
    user under enforcement so a follow-up cannot match another user's turns."""
    return _bucket_id(list(sources or []), language, category, use_memory_tree, cache_scope,
                      epoch=_NO_EPOCH)


def _entry_key(bucket: str, eid: str) -> str:
    return f"{_NS}:{_ENV}:sc:{bucket}:e:{eid}"


def _ids_key(bucket: str) -> str:
    return f"{_NS}:{_ENV}:sc:{bucket}:ids"


def _alias_key(bucket: str, eid_nd: str) -> str:
    """Khoá phụ theo form bỏ dấu → trỏ về eid chính (value = eid)."""
    return f"{_NS}:{_ENV}:sc:{bucket}:a:{eid_nd}"


def _eid(q_norm: str) -> str:
    return hashlib.sha256(q_norm.encode("utf-8")).hexdigest()[:16]


def single_flight_key(
    question: str,
    sources: List[str],
    language: Optional[str] = None,
    category: Optional[str] = None,
    use_memory_tree: bool = True,
    cache_scope: str = "public",
) -> Optional[str]:
    """Redis lock key for request coalescing (Phase 3 single-flight).

    Scope = the SAME bucket the semantic cache uses (`_bucket_id`): it hashes
    sources + language + category + memory-tree + index_version, so two DIFFERENT
    documents/contexts get DIFFERENT keys — a generic question like "nội dung là gì"
    can never coalesce across documents. The query part uses the NO-DIACRITICS
    normalized form so Vietnamese variants ("noi dung la gi" / "nội dung là gì" /
    "nọi dung là gì") share ONE leader; followers still read the answer back through
    the exact→alias→cosine→judge cache path, which is where homograph safety lives.

    Returns None for unsafe/non-cacheable questions (never coalesce private/payment/
    realtime queries) — the caller must then run the normal path.
    """
    cacheable, _risk = classify_risk(question)
    if not cacheable:
        return None
    # bucket already folds cache_scope in (Phase E) → A and B never share a leader.
    bucket = _bucket_id(list(sources or []), language, category, use_memory_tree, cache_scope)
    eid_nd = _eid(strip_diacritics(_norm_q(question)))
    return f"{_NS}:{_ENV}:sf:{bucket}:{eid_nd}"


def _vec_to_b64(vec: np.ndarray) -> str:
    return base64.b64encode(np.asarray(vec, dtype=np.float32).tobytes()).decode("ascii")


def _vec_from_b64(b64: str, dim: int) -> Optional[np.ndarray]:
    try:
        arr = np.frombuffer(base64.b64decode(b64), dtype=np.float32)
        return arr if arr.size == dim else None
    except Exception:
        return None


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    # cosine đầy đủ — encode_query_cached KHÔNG đảm bảo vector đã normalize (late-chunk path)
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _parse_cache_key(cache_key: str) -> Optional[Dict[str, Any]]:
    """cache_key = JSON của main._make_query_cache_key. Parse fail → None (miss im lặng)."""
    try:
        d = json.loads(cache_key)
        if not isinstance(d, dict) or "q" not in d:
            return None
        return d
    except Exception:
        return None


def _key_versions(d: Dict[str, Any], scope: str) -> Optional[tuple]:
    """(index_version, epoch) that a parsed cache key's bucket must use, or None when the
    key is stale: its query started before a reindex or an invalidation, or a data change
    is in progress. Keys without the fields (old format) use the live values."""
    live_ep = read_epoch(scope)
    if live_ep is None:
        return None
    if "epoch" in d and d.get("epoch") != live_ep:
        return None
    live_iv = index_version()
    if "index_version" in d and d.get("index_version") != live_iv:
        return None
    return live_iv, live_ep


# --- Borderline judge ---------------------------------------------------------

_JUDGE_PROMPT = """You are a cache safety judge. Decide whether a cached answer can be reused for a new user question.

Cached question: {cached_q}
New question: {new_q}

Return only valid JSON:
{{"same_intent": true/false, "safe_to_reuse": true/false, "risk_class": "low|medium|high", "reason": "short reason under 30 words"}}

Rules:
- Reuse only if both questions ask for the same information with the same intent.
- Do not reuse for private, account-specific, financial, authentication, destructive, or real-time data.
- If meaning is ambiguous, safe_to_reuse must be false.
"""


def judge_reuse(
    new_q: str,
    cached_q: str,
    *,
    usage_context=None,
    usage_attempt_id: str = "query-cache-judge:0",
) -> bool:
    """LLM gác cổng cho hit vùng borderline. Mọi lỗi/timeout/JSON hỏng → False (miss, fail-safe).
    Monkeypatch điểm này trong test."""
    if os.getenv("SKIP_MODEL_LOAD") == "1":
        return False
    METRICS["judge_calls"] += 1
    deadline = time.monotonic() + _JUDGE_TIMEOUT_SEC
    if not _judge_slots.acquire(blocking=False):
        METRICS["judge_busy"] += 1
        logger.info("[cache] event=cache_borderline_judge verdict=deny reason=judge_busy")
        return False
    try:
        from app.clients.llm_factory import get_llm

        timeout = _JUDGE_TIMEOUT_SEC

        def _ask() -> str:
            # HTMemvid's local factory is get_llm(feature[, timeout]) only: no usage
            # accounting was ported from StudyMap (S6-PD-001). Passing StudyMap's usage
            # kwargs raised TypeError here, so every borderline judge silently became a miss.
            llm = get_llm("chat", timeout=timeout)
            resp = llm.invoke(_JUDGE_PROMPT.format(cached_q=cached_q[:300], new_q=new_q[:300]))
            return str(getattr(resp, "content", None) or resp)

        try:
            fut = _get_judge_executor().submit(_ask)
        except BaseException:
            _judge_slots.release()
            raise
        fut.add_done_callback(lambda _f: _judge_slots.release())
        try:
            raw = fut.result(timeout=max(0.0, deadline - time.monotonic()))
        except BaseException:
            fut.cancel()
            raise
        start, end = raw.find("{"), raw.rfind("}")
        data = json.loads(raw[start:end + 1])
        ok = bool(data.get("same_intent")) and bool(data.get("safe_to_reuse"))
        if not ok:
            METRICS["judge_denied"] += 1
            logger.info("[cache] event=cache_borderline_judge verdict=deny reason=model_denied")
        return ok
    except Exception as e:
        METRICS["judge_errors"] += 1
        logger.info("[cache] event=cache_borderline_judge verdict=deny reason=judge_error error_class=%s", exception_kind(e))
        return False


# --- Tier 2: semantic response cache ----------------------------------------

def _answer_ok(entry: dict) -> bool:
    """Entry chỉ được phép serve khi answer non-empty — entry rỗng coi như không tồn tại."""
    p = entry.get("payload")
    ok = isinstance(p, dict) and bool(str(p.get("answer") or "").strip())
    if not ok:
        METRICS["empty_cached_answer"] += 1
        logger.info("[cache] event=cache_miss_empty_cached_answer")
    return ok


def _hit(entry: dict, kind: str, bucket: str, sim: Optional[float] = None) -> dict:
    METRICS[f"hits_{kind}"] += 1
    METRICS["saved_llm_calls"] += 1
    METRICS["latency_saved_ms"] += _LLM_AVG_MS
    logger.info("[cache] event=cache_hit kind=%s sim=%s",
                kind, f"{sim:.4f}" if sim is not None else "exact")
    return {"payload": entry.get("payload"), "status": int(entry.get("status", 200))}


def semantic_lookup(
    cache_key: str,
    *,
    usage_context=None,
    usage_attempt_id: str = "query-cache-judge:0",
) -> Optional[dict]:
    """Trả {'payload':..., 'status':...} nếu hit, None nếu miss/bypass/lỗi.
    Thứ tự: exact (O(1)) → alias không-dấu (verify cosine) → semantic scan (direct ≥0.88,
    borderline [0.80, 0.88) qua judge nếu bật, else threshold thường)."""
    if not _SEMANTIC_ENABLED:
        return None
    r = redis_client.get_redis()
    if r is None:
        return None
    d = _parse_cache_key(cache_key)
    if d is None:
        return None
    q = str(d.get("q") or "")
    q_norm = _norm_q(q)
    if not q_norm:
        return None
    # Phase E: old keys without cache_scope parse as "public" (backward compatible).
    scope = d.get("cache_scope") or "public"
    # PR-R3-07: a key whose query started before an invalidation (or during a data change)
    # never reads; the bucket uses the epoch, so entries from before it are unreachable.
    versions = _key_versions(d, scope)
    if versions is None:
        METRICS["stale_key_lookups"] += 1
        return None
    bucket = _bucket_id(d.get("sources") or [], d.get("language"), d.get("category"),
                        bool(d.get("use_memory_tree")), scope,
                        index_ver=versions[0], epoch=versions[1])

    def accept_candidate(entry: dict, kind: str, sim: Optional[float] = None) -> Optional[dict]:
        # Selection/validation may finish after the snapshot changes. Recheck before
        # handing the candidate to the caller or incrementing hit counters.
        index_ver, epoch = versions
        if index_version() != index_ver or read_epoch(scope) != epoch:
            METRICS["stale_key_lookups"] += 1
            return None
        return _hit(entry, kind, bucket, sim)

    try:
        # 1) exact repeat: O(1), không cần embed
        raw = r.get(_entry_key(bucket, _eid(q_norm)))
        if raw:
            entry = json.loads(raw)
            if _answer_ok(entry):
                return accept_candidate(entry, "exact")

        judge_active = _JUDGE_ENABLED and THRESHOLD >= _JUDGE_LOW

        # 2) alias không-dấu: 'noi dung la gi' ↔ 'nội dung là gì'. KHÔNG verify bằng cosine —
        # đo thật (2026-07-06): cặp có-dấu/không-dấu CÙNG nghĩa sim chỉ 0.558 (bge-m3 embed
        # 2 form rất khác), còn cặp homograph KHÁC nghĩa ('bán'/'bàn', lệch 1 ký tự) sim ~cao
        # → cosine gác NGƯỢC chiều. Gác đúng = judge (so intent 2 câu chữ). Judge tắt →
        # trả thẳng: toàn bộ câu normalized trùng modulo dấu là tín hiệu rất mạnh.
        q_nd = strip_diacritics(q_norm)
        # Query không dấu (q_nd == q_norm): entry chính đã miss ở bước 1 → chỉ còn alias
        # (trỏ tới entry CÓ dấu). Query có dấu: thử alias, rồi entry chính keyed theo form
        # không dấu (trường hợp entry gốc KHÔNG dấu — phía store không ghi alias).
        target_eid = r.get(_alias_key(bucket, _eid(q_nd)))
        if not target_eid and q_nd != q_norm:
            target_eid = _eid(q_nd)
        if target_eid:
            raw = r.get(_entry_key(bucket, str(target_eid)))
            if raw:
                entry = json.loads(raw)
                if _answer_ok(entry):
                    if not judge_active:
                        return accept_candidate(entry, "exact_nodia")
                    judge_ok = (
                        judge_reuse(
                            q, str(entry.get("q", "")), usage_context=usage_context,
                            usage_attempt_id=usage_attempt_id,
                        )
                        if usage_context is not None
                        else judge_reuse(q, str(entry.get("q", "")))
                    )
                    if judge_ok:
                        return accept_candidate(entry, "exact_nodia")
                    METRICS["misses"] += 1
                    logger.info("[cache] event=cache_miss reason=nodia_judge_denied")
                    return None

        # 3) semantic scan: embed rồi so cosine trong bucket
        vec = encode_query_cached(q)
        if vec is None:  # SKIP_MODEL_LOAD / CI / lỗi model
            METRICS["bypass_no_embedding"] += 1
            logger.info("[cache] event=cache_bypass reason=no_embedding")
            return None
        qv = np.asarray(vec, dtype=np.float32).reshape(-1)

        ids = list(r.smembers(_ids_key(bucket)))[:_BUCKET_SCAN_CAP]
        if not ids:
            METRICS["misses"] += 1
            logger.info("[cache] event=cache_miss reason=empty_bucket")
            return None
        keys = [_entry_key(bucket, i) for i in ids]
        raws = r.mget(keys)

        best_sim, best_entry, dead = -1.0, None, []
        for i, rw in zip(ids, raws):
            if not rw:
                dead.append(i)  # entry hết TTL nhưng id còn trong SET → dọn
                continue
            try:
                entry = json.loads(rw)
                if not _answer_ok(entry):  # entry rỗng không được thắng scan
                    continue
                ev = _vec_from_b64(entry.get("vec_b64", ""), int(entry.get("dim", 0)))
                if ev is None or ev.size != qv.size:
                    continue
                sim = _cosine(qv, ev)
                if sim > best_sim:
                    best_sim, best_entry = sim, entry
            except Exception:
                continue
        if dead:
            try:
                r.srem(_ids_key(bucket), *dead)
                METRICS["expired_cleaned"] += len(dead)
                logger.info("[cache] event=cache_expired cleaned=%d", len(dead))
            except Exception:
                pass

        # Judge chỉ gác khi threshold ở vùng bình thường (≥ floor). Admin override
        # floor (<0.80) = tự chịu trách nhiệm → giữ nguyên rule threshold thuần.
        if best_entry is not None:
            if judge_active:
                if best_sim >= max(THRESHOLD, _JUDGE_HIGH):
                    return accept_candidate(best_entry, "semantic", best_sim)
                if best_sim >= _JUDGE_LOW:
                    judge_ok = (
                        judge_reuse(
                            q, str(best_entry.get("q", "")), usage_context=usage_context,
                            usage_attempt_id=usage_attempt_id,
                        )
                        if usage_context is not None
                        else judge_reuse(q, str(best_entry.get("q", "")))
                    )
                    if judge_ok:
                        return accept_candidate(best_entry, "semantic_judged", best_sim)
                    METRICS["misses"] += 1
                    logger.info("[cache] event=cache_miss reason=judge_denied sim=%.4f",
                                best_sim)
                    return None
            elif best_sim >= THRESHOLD:
                return accept_candidate(best_entry, "semantic", best_sim)

        if best_entry is not None and best_sim >= THRESHOLD - _NEAR_THRESHOLD_MARGIN:
            logger.info("[cache] semantic near-threshold sim=%.4f (threshold=%.2f)",
                        best_sim, THRESHOLD)
        METRICS["misses"] += 1
        logger.info("[cache] event=cache_miss reason=below_threshold best_sim=%.4f",
                    best_sim)
        return None
    except Exception as e:
        redis_client.mark_unavailable()
        METRICS["errors"] += 1
        logger.info("[cache] event=redis_error op=semantic_lookup fail-open error_class=%s", exception_kind(e))
        return None


def semantic_store(cache_key: str, value: dict) -> None:
    """Ghi answer vào semantic cache — chỉ khi câu hỏi được classify_risk cho phép."""
    if not _SEMANTIC_ENABLED:
        return
    r = redis_client.get_redis()
    if r is None:
        return
    d = _parse_cache_key(cache_key)
    if d is None or not isinstance(value, dict):
        return
    q = str(d.get("q") or "")
    q_norm = _norm_q(q)
    if not q_norm:
        return

    # INVARIANT: answer rỗng/whitespace không bao giờ được ghi.
    _p = value.get("payload")
    if not (isinstance(_p, dict) and str(_p.get("answer") or "").strip()):
        METRICS["write_skipped_empty"] += 1
        logger.info("[cache] event=cache_write_skipped_empty_answer")
        return

    cacheable, risk_class = classify_risk(q)
    if not cacheable:
        METRICS["bypass_risk"] += 1
        logger.info("[cache] event=cache_unsafe reason=risk_%s", risk_class)
        return

    # Phase E: bucket is scoped by cache_scope (public when flag off / old keys).
    scope = d.get("cache_scope") or "public"
    # CACHE-RACE-01: a key without `epoch` / `index_version` (older callers, tests) used to
    # take the LIVE values after the embedding below, so an invalidation that ran while it
    # embedded was invisible and the old answer went into the new bucket. Pin the versions
    # now, before the slow step, so the check after it compares against them.
    versions = _key_versions(d, scope)
    if versions is None:
        METRICS["write_skipped_stale"] += 1
        logger.info("[cache] event=cache_write_skipped_stale layer=l2")
        return
    if "index_version" not in d or "epoch" not in d:
        d = {**d, "index_version": d.get("index_version", versions[0]),
             "epoch": d.get("epoch", versions[1])}

    vec = encode_query_cached(q)
    if vec is None:
        METRICS["bypass_no_embedding"] += 1
        logger.info("[cache] event=cache_bypass reason=no_embedding_on_store")
        return
    qv = np.asarray(vec, dtype=np.float32).reshape(-1)

    # PR-R3-07 write validation: the key carries the index version and epoch read when
    # its query started. Changed since → the answer may use deleted evidence → refuse.
    # The bucket is built from those SAME versions, so a write that races past this
    # check (bump right after it) lands in a bucket no reader computes any more.
    versions = _key_versions(d, scope)
    if versions is None:
        METRICS["write_skipped_stale"] += 1
        logger.info("[cache] event=cache_write_skipped_stale layer=l2")
        return
    bucket = _bucket_id(d.get("sources") or [], d.get("language"), d.get("category"),
                        bool(d.get("use_memory_tree")), scope,
                        index_ver=versions[0], epoch=versions[1])
    q_nd = strip_diacritics(q_norm)
    now = time.time()
    entry = {
        "q": q,                                  # original_question
        "q_norm": q_norm,                        # normalized_question
        "q_norm_no_diacritics": q_nd,            # form bỏ dấu (alias key)
        "payload": value.get("payload"),
        "status": int(value.get("status", 200)),
        "created_at": now,
        "expires_at": now + _SEMANTIC_TTL,
        "ttl_seconds": _SEMANTIC_TTL,
        "model": os.getenv("SLM_MODEL_CHAT") or os.getenv("SLM_MODEL") or "",
        "embedding_model": os.getenv("EMBEDDING_MODEL_NAME") or "",
        "prompt_version": PROMPT_VERSION,
        "index_version": versions[0],
        "epoch": versions[1],
        "context_hash": bucket,                  # bucket = hash MỌI điều kiện match
        "risk_class": risk_class,
        "cache_policy": f"low-risk-static-{_SEMANTIC_TTL}s",
        "vec_b64": _vec_to_b64(qv),
        "dim": int(qv.size),
    }
    try:
        eid = _eid(q_norm)
        r.setex(_entry_key(bucket, eid), _SEMANTIC_TTL, json.dumps(entry, ensure_ascii=False))
        r.sadd(_ids_key(bucket), eid)
        r.expire(_ids_key(bucket), _SEMANTIC_TTL)
        if q_nd != q_norm:  # alias chỉ khi form bỏ dấu khác form chuẩn
            r.setex(_alias_key(bucket, _eid(q_nd)), _SEMANTIC_TTL, eid)
        if read_epoch(scope) != versions[1]:
            # Invalidated while writing: the bucket is already dead; drop the entry anyway.
            r.delete(_entry_key(bucket, eid), _alias_key(bucket, _eid(q_nd)))
            METRICS["write_skipped_stale"] += 1
            logger.info("[cache] event=cache_write_undone_stale layer=l2")
            return
        METRICS["writes"] += 1
        logger.info("[cache] event=cache_write_success risk=%s ttl=%ds", risk_class, _SEMANTIC_TTL)
    except Exception as e:
        redis_client.mark_unavailable()
        METRICS["errors"] += 1
        METRICS["write_failed"] += 1
        logger.info("[cache] event=redis_error op=semantic_store fail-open error_class=%s", exception_kind(e))


# --- Tier 3: retrieval result cache ------------------------------------------

def _retrieval_key(query: str, sources: List[str], top_k: int,
                   category: Optional[str], language: Optional[str],
                   cache_scope: str = "public", version: Optional[str] = None) -> str:
    """`version` = `data_version(cache_scope)` (index version + epoch). Without it the
    live value is used, which also carries the epoch."""
    emb_model = os.getenv("EMBEDDING_MODEL_NAME", "") or ""
    ver = data_version(cache_scope) if version is None else version
    parts = [
        str(cache_scope or "public"),
        _norm_q(query), "|".join(sorted(str(s) for s in (sources or []))),
        str(top_k), str(ver), emb_model, str(category or ""), str(language or ""),
    ]
    h = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"{_NS}:{_ENV}:ret:{h}"


def retrieval_get(query: str, sources: List[str], top_k: int,
                  category: Optional[str] = None, language: Optional[str] = None,
                  cache_scope: str = "public", version: Any = _LIVE) -> Optional[list]:
    """Trả list[RetrievedChunk] nếu hit, None nếu miss/lỗi.

    PR-R3-07: `version` is the `data_version()` the caller read before retrieving. If it
    is None (data change in progress) or no longer the live one, this is a miss."""
    if not _RETRIEVAL_ENABLED:
        return None
    r = redis_client.get_redis()
    if r is None:
        return None
    live = data_version(cache_scope)
    if live is None or (version is not _LIVE and version != live):
        METRICS["ret_stale_lookups"] += 1
        return None
    try:
        raw = r.get(_retrieval_key(query, sources, top_k, category, language, cache_scope, live))
        if not raw:
            METRICS["ret_misses"] += 1
            return None
        from app.domains.retrieval.hybrid import RetrievedChunk  # lazy: tránh import cycle
        chunks = [RetrievedChunk(**c) for c in json.loads(raw)]
        # Decode first; hand off only a candidate whose original snapshot still matches.
        if data_version(cache_scope) != live:
            METRICS["ret_stale_lookups"] += 1
            return None
        METRICS["ret_hits"] += 1
        return chunks
    except Exception as e:
        redis_client.mark_unavailable()
        METRICS["errors"] += 1
        logger.debug("[cache] retrieval_get fail-open error_class=%s", exception_kind(e))
        return None


def retrieval_put(query: str, sources: List[str], top_k: int,
                  category: Optional[str], language: Optional[str], chunks: list,
                  cache_scope: str = "public", version: Any = _LIVE) -> None:
    """PR-R3-07 write validation: `version` is the `data_version()` read BEFORE the
    retrieval ran. A delete or reindex since then means `chunks` may hold deleted
    evidence: refuse. The key uses that same version, so a write that races past the
    check is unreachable for readers that read the new version."""
    if not _RETRIEVAL_ENABLED or not chunks:
        return
    r = redis_client.get_redis()
    if r is None:
        return
    live = data_version(cache_scope)
    expected = live if version is _LIVE else version
    if live is None or expected != live:
        METRICS["ret_write_skipped_stale"] += 1
        logger.info("[cache] event=retrieval_write_skipped_stale")
        return
    try:
        key = _retrieval_key(query, sources, top_k, category, language, cache_scope, expected)
        payload = json.dumps([dataclasses.asdict(c) for c in chunks], ensure_ascii=False)
        r.setex(key, _RETRIEVAL_TTL, payload)
        if data_version(cache_scope) != expected:
            r.delete(key)
            METRICS["ret_write_skipped_stale"] += 1
    except Exception as e:
        redis_client.mark_unavailable()
        METRICS["errors"] += 1
        logger.debug("[cache] retrieval_put fail-open error_class=%s", exception_kind(e))


# --- Invalidation + stats -----------------------------------------------------

def invalidate_all() -> int:
    """Xoá toàn bộ key cache của namespace/env hiện tại. Best-effort, trả số key đã xoá.

    CACHE-RACE-01: the corpus epoch moves FIRST, so this is a fence and not only a purge.
    A `semantic_store` / `retrieval_put` that read its versions before this call is
    refused by its own check, or (if it raced past that check) writes into a bucket that
    no reader computes any more. Without the bump, a store paused across the key scan
    wrote its answer back into the live bucket after the scan had passed it.
    `main.invalidate_query_caches` already bumps before calling this; the second bump is
    harmless (epochs only need to move, never by an exact amount)."""
    bump_epoch()
    r = redis_client.get_redis()
    if r is None:
        return 0
    deleted = 0
    try:
        batch = []
        for k in r.scan_iter(match=f"{_NS}:{_ENV}:*", count=500):
            if _is_epoch_key(k):
                # Never reset an epoch: back at 0, a token read before the bump would
                # be current again (ABA) and a slow job could write its stale answer.
                continue
            batch.append(k)
            if len(batch) >= 500:
                deleted += int(r.delete(*batch) or 0)
                batch = []
        if batch:
            deleted += int(r.delete(*batch) or 0)
        if deleted:
            METRICS["stale_cache_invalidations"] += deleted
            logger.info("[cache] invalidate_all: xoá %d key", deleted)
    except Exception as e:
        redis_client.mark_unavailable()
        METRICS["errors"] += 1
        logger.debug("[cache] invalidate_all fail-open error_class=%s", exception_kind(e))
    return deleted


def stats() -> dict:
    hits = (METRICS["hits_exact"] + METRICS["hits_exact_nodia"]
            + METRICS["hits_semantic"] + METRICS["hits_semantic_judged"])
    bypasses = METRICS["bypass_risk"] + METRICS["bypass_history"] + METRICS["bypass_no_embedding"]
    lookups = hits + METRICS["misses"]
    return {
        **dict(METRICS),
        "hit_rate": round(hits / lookups, 4) if lookups else 0.0,
        "miss_rate": round(METRICS["misses"] / lookups, 4) if lookups else 0.0,
        "bypass_rate": round(bypasses / (lookups + bypasses), 4) if (lookups + bypasses) else 0.0,
        "estimated_cost_saved_usd": round(METRICS["saved_llm_calls"] * _COST_PER_CALL_USD, 4),
        "semantic_cache_judge_enabled": _JUDGE_ENABLED,
        # echo config (flat — test_llm_cache.py assert các key này)
        "semantic_cache_enabled": _SEMANTIC_ENABLED,
        "retrieval_cache_enabled": _RETRIEVAL_ENABLED,
        "semantic_cache_threshold": THRESHOLD,
        "semantic_cache_ttl_seconds": _SEMANTIC_TTL,
        "retrieval_cache_ttl_seconds": _RETRIEVAL_TTL,
        "cache_namespace": _NS,
        "cache_env": _ENV,
        "prompt_version": PROMPT_VERSION,
        "redis_configured": bool((os.getenv("REDIS_URL") or "").strip()),
    }
