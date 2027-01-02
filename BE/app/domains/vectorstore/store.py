"""
Index FAISS + index.json — LangChain LC store (USE_LC_VECTOR_STORE) + legacy faiss-cpu.
Thay thế hoàn toàn faiss_utils.py + phần LC trước đây tách file.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import json
import logging
import os
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import faiss
import numpy as np
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document

from app.clients.llm_factory import (
    DEFAULT_EMBEDDING_MODEL_NAME,
    get_embedding_model,
    get_embeddings,
)
from app.domains.vectorstore.embedding_utils import normalize_embeddings_array
try:
    from shared.env_loader import load_project_env
    load_project_env(override=False)
except Exception:
    pass

logger = logging.getLogger(__name__)

from shared.interfaces import errors as _loi
from shared.paths import BE_ROOT
DATA_ROOT = Path(os.environ.get("DATA_DIR", str(BE_ROOT)))
INDEX_DIR = Path(os.environ.get("INDEX_DIR", str(DATA_ROOT / "index")))


def _optional_prefix_embedding_list(text: str) -> Optional[List[float]]:
    """Embed text[:512] lưu vào meta index.json — LEGACY, mặc định TẮT (PR#6).

    Đây là lần embed THỨ HAI mỗi chunk (vector chính đã vào FAISS) và phình
    index.json. Consumer duy nhất còn lại là helper legacy
    services/mindmap/worker.collect_chunks_for_sources (None-safe, chỉ test gọi);
    pipeline mindmap thật (input_collector + skeleton TF-IDF) không đọc field này.
    Cần lại hành vi cũ → STORE_PREFIX_EMBEDDINGS=1."""
    if (os.getenv("STORE_PREFIX_EMBEDDINGS", "0") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    model = get_embedding_model()
    if model is None:
        return None
    prefix = (text or "")[:512].strip()
    if not prefix:
        return None
    arr = model.encode([prefix], convert_to_numpy=True, show_progress_bar=False)
    return np.asarray(arr[0], dtype=float).tolist()
INDEX_PATH = str(INDEX_DIR / "index.faiss")
META_PATH = str(INDEX_DIR / "index.json")
# Round 3 PR-R3-04: a READ-ONLY index directory override that is local to the current
# context (thread / LangGraph task), for the evaluation adapter. It replaces mutating
# INDEX_DIR / META_PATH / INDEX_PATH, which every thread of the process shares: while an
# evaluation ran, a production request in the same process read the frozen eval index.
# Only readers consult it (`load_meta`, `chunk_text_store`); writers refuse to run under it.
_INDEX_DIR_OVERRIDE: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "mr_index_dir_override", default=None)


def active_index_dir() -> Path:
    o = _INDEX_DIR_OVERRIDE.get()
    return Path(o) if o is not None else Path(INDEX_DIR)


def active_meta_path() -> str:
    o = _INDEX_DIR_OVERRIDE.get()
    return str(Path(o) / "index.json") if o is not None else str(META_PATH)


def index_override_active() -> bool:
    return _INDEX_DIR_OVERRIDE.get() is not None


@contextlib.contextmanager
def read_only_index_override(index_dir):
    """Read the index from `index_dir` in this context only. Nested use is allowed."""
    token = _INDEX_DIR_OVERRIDE.set(str(index_dir))
    try:
        yield Path(index_dir)
    finally:
        _INDEX_DIR_OVERRIDE.reset(token)


def refuse_writes(op: str) -> None:
    """Raise before any index write while a read-only override is active.

    Writers still target the module globals (production). Under an override the caller is
    an evaluation reading a private copy, so a write would land in production, possibly
    half-done. Every writer calls this as its FIRST statement (review P1-1, PR #303)."""
    if index_override_active():
        raise RuntimeError(f"store: {op} refused under a read-only index override")
    if (Path(INDEX_DIR) / "manifest.json").is_file():
        raise RuntimeError(f"store: {op} refused on a frozen owner snapshot")


def _index_writer(fn):
    @functools.wraps(fn)
    def _guarded(*args, **kwargs):
        refuse_writes(fn.__name__)
        return fn(*args, **kwargs)
    return _guarded
os.makedirs(str(INDEX_DIR), exist_ok=True)
MODEL_NAME = os.environ.get("EMBEDDING_MODEL_NAME", DEFAULT_EMBEDDING_MODEL_NAME)


def _use_lc_vector_store() -> bool:
    return (os.getenv("USE_LC_VECTOR_STORE", "0") or "").strip().lower() in ("1", "true", "yes", "on")


@_index_writer
def cleanup_old_backups(index_dir: Path, max_keep: int = 3) -> None:
    try:
        max_keep = int(max_keep)
    except Exception:
        max_keep = 3
    max_keep = max(0, max_keep)

    parent = Path(index_dir).resolve().parent
    prefix = f"{Path(index_dir).name}_backup_"

    backups: list[Path] = []
    for p in parent.iterdir():
        if p.is_dir() and p.name.startswith(prefix):
            backups.append(p)

    backups.sort(key=lambda p: p.name, reverse=True)
    to_delete = backups if max_keep == 0 else backups[max_keep:]

    for p in to_delete:
        try:
            shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass


@_index_writer
def save_index_with_backup(index: Any, index_dir: Path, keep: int = 3) -> None:
    index_dir = Path(index_dir).resolve()
    parent = index_dir.parent
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = parent / f"{index_dir.name}_backup_{ts}"

    if index_dir.exists() and index_dir.is_dir():

        def _ignore(_dir: str, names: list[str]) -> set[str]:
            ignored = []
            for n in names:
                if n.startswith(f"{index_dir.name}_backup_"):
                    ignored.append(n)
            return set(ignored)

        try:
            shutil.copytree(index_dir, backup_dir, ignore=_ignore)
        except Exception:
            pass

    cleanup_old_backups(index_dir, max_keep=keep)

    faiss_path = str(index_dir / "index.faiss")
    faiss.write_index(index, faiss_path)


def _skip_faiss_in_ci() -> bool:
    return os.getenv("SKIP_MODEL_LOAD") == "1"


def _require_embedding_model():
    model = get_embedding_model(MODEL_NAME)
    if model is None:
        raise RuntimeError("Embedding model not available (CI mode)")
    return model


def _load_meta() -> Dict[str, Dict]:
    if index_override_active():
        return load_meta()
    if os.path.exists(META_PATH):
        with open(META_PATH, encoding="utf-8") as f:
            meta = json.load(f)
            if isinstance(meta, dict) and "__meta__" not in meta:
                num_chunks = sum(1 for k in meta.keys() if isinstance(k, str) and k.isdigit())
                meta["__meta__"] = {
                    "version": "1.0",
                    "created_at": datetime.now().isoformat(),
                    "num_chunks": num_chunks,
                }
                try:
                    _save_meta(meta)
                except Exception:
                    pass
            return meta
    return {}


def load_meta() -> Dict[str, Dict]:
    """Đọc THUẦN index.json (chunk_id -> {text, video, embedding, ...}) cho các
    consumer ngoài (memory_tree, retrieval) — seam VectorStore.load_meta().

    Khác _load_meta() nội bộ: KHÔNG tự thêm khoá __meta__ và KHÔNG ghi lại file
    (tránh side-effect khi chỉ đọc). Hành vi khớp memory_tree._load_index_meta cũ.
    """
    p = Path(active_meta_path())
    if not p.exists():
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"⚠️ Không thể đọc index metadata: {exc}")
        return {}


@_index_writer
def _save_meta(meta: dict) -> None:
    os.makedirs(os.path.dirname(META_PATH), exist_ok=True)
    tmp_path = Path(META_PATH).with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    tmp_path.replace(META_PATH)


def _normalize_source_id(name: str) -> str:
    from unicodedata import normalize

    name = (name or "").strip()
    if not name:
        return ""
    if "/" in name or "\\" in name:
        name = os.path.basename(name)
    if "." in name:
        name = os.path.splitext(name)[0]
    cleaned = normalize("NFKD", name).replace("\u00a0", " ")
    import re

    cleaned = re.sub(r"_\d{8}_\d{6}$", "", cleaned)
    return cleaned.strip().lower()


def _get_current_embedding_dim() -> int:
    """Lấy embedding dimension thực tế từ model hiện tại (tránh hard-code)."""
    model = _require_embedding_model()
    dummy = model.encode(["dimension_check"], convert_to_numpy=True, show_progress_bar=False)
    return int(dummy.shape[1])


INDEX_IDENTITY_KEYS = ("embedding_provider", "embedding_model_name", "embedding_strategy")


class IndexIdentityMismatch(RuntimeError):
    MA_LOI = _loi.INDEX_INCOMPATIBLE


class IndexMissing(RuntimeError):
    MA_LOI = _loi.INDEX_MISSING


def embedding_identity() -> dict:
    """Configured local vector space; does not load or call a model."""
    if os.getenv("SKIP_MODEL_LOAD") == "1":
        return {"embedding_provider": "fixture", "embedding_model_name": "FakeEmbeddings",
                "embedding_strategy": "fake"}
    late = (os.getenv("LATE_CHUNKING", "1") or "").strip().lower() in ("1", "true", "yes", "on")
    if not late and (os.getenv("LLM_GATEWAY_ADDR") or "").strip():
        # Remote encoder's real space is not established by its requested model name.
        return dict.fromkeys(INDEX_IDENTITY_KEYS)
    name = os.getenv("EMBEDDING_MODEL_NAME") or ("BAAI/bge-m3" if late else DEFAULT_EMBEDDING_MODEL_NAME)
    if late:
        name = name.strip() or "BAAI/bge-m3"
    return {"embedding_provider": "local", "embedding_model_name": name,
            "embedding_strategy": "mean_late" if late else "encode"}


def _complete_identity(value) -> bool:
    return (isinstance(value, dict) and set(value) == set(INDEX_IDENTITY_KEYS)
            and all(isinstance(v, str) and v.strip() for v in value.values()))


def _actual_encoder_identity(encoder) -> dict | None:
    """Identify the encoder actually used, rather than stamping the env onto vectors.

    A gateway/unknown adapter cannot prove its embedding space here.
    LateChunkEncoder.encode and the late-span path share the same model/mean pooling.
    """
    from app.clients.llm_factory import LateChunkEmbeddings, LangChainEmbeddingAdapter
    from app.domains.ingest.late_chunk import LateChunkEncoder
    from langchain_core.embeddings.fake import FakeEmbeddings

    if isinstance(encoder, LangChainEmbeddingAdapter):
        encoder = get_embeddings()
    if isinstance(encoder, LateChunkEmbeddings):
        encoder = encoder._enc
    if isinstance(encoder, LateChunkEncoder):
        return {"embedding_provider": "local", "embedding_model_name": encoder.model_name,
                "embedding_strategy": "mean_late"}
    if isinstance(encoder, FakeEmbeddings):
        return {"embedding_provider": "fixture", "embedding_model_name": "FakeEmbeddings",
                "embedding_strategy": "fake"}
    from langchain_huggingface import HuggingFaceEmbeddings
    if isinstance(encoder, HuggingFaceEmbeddings):
        return {"embedding_provider": "local", "embedding_model_name": encoder.model_name,
                "embedding_strategy": "encode"}
    return None


def _precomputed_identity(value: dict | None) -> dict | None:
    """Caller supplies the actual producer identity at generation time, not append time.

    Legacy untyped vectors remain UNKNOWN; they cannot be added to a known index.
    """
    if value is None:
        return None
    if not _complete_identity(value) or value["embedding_provider"] not in ("local", "fixture"):
        raise IndexIdentityMismatch("invalid_precomputed_embedding_identity")
    return dict(value)


def _append_identity(meta: dict, incoming: dict | None, *, existing: bool) -> dict:
    recorded = index_identity(meta)
    if _complete_identity(recorded):
        if not _complete_identity(incoming):
            raise IndexIdentityMismatch("precomputed_or_encoder_identity_required")
        mismatch = check_index_identity(meta, expected=incoming)
        if mismatch:
            raise IndexIdentityMismatch(mismatch)
        return recorded
    if existing or any(isinstance(k, str) and k.isdigit() for k in meta):
        # No amount of new known vectors proves the identity of older unknown rows.
        return recorded
    return incoming if _complete_identity(incoming) else dict.fromkeys(INDEX_IDENTITY_KEYS)


def _read_append_meta() -> dict:
    """Do not mutate historical metadata while validating a prospective append."""
    if not Path(META_PATH).exists():
        return {}
    with open(META_PATH, encoding="utf-8") as f:
        result = json.load(f)
    if not isinstance(result, dict):
        raise IndexIdentityMismatch("existing_index_metadata_invalid")
    return result


def index_identity(meta=None) -> dict:
    if meta is None:
        meta = load_meta()
    recorded = meta.get("__meta__") if isinstance(meta, dict) else None
    return {key: recorded.get(key) if isinstance(recorded, dict) else None
            for key in INDEX_IDENTITY_KEYS}


def check_index_identity(meta=None, *, expected=None) -> Optional[str]:
    """Compare explicit vector identity only. Legacy incomplete identity is UNKNOWN.

    Old HTMemvid meta `MODEL_NAME` sometimes differs from the actual late-chunk
    encoder; do not silently relabel or claim compatibility from that field.
    """
    actual = index_identity(meta)
    if not _complete_identity(actual):
        return None
    expected = embedding_identity() if expected is None else expected
    wrong = [key for key in INDEX_IDENTITY_KEYS if actual[key] != expected.get(key)]
    return "embedding_identity_mismatch:" + ",".join(wrong) if wrong else None


@_index_writer
def _load_index(dim: int):
    """Open a compatible raw vector index; never destroy an existing incompatible file."""
    if os.path.exists(INDEX_PATH):
        try:
            idx = faiss.read_index(INDEX_PATH)
        except Exception as exc:
            raise IndexIdentityMismatch("existing_index_unreadable") from exc
        if idx.d != dim:
            raise IndexIdentityMismatch("existing_index_dimension_mismatch")
        if not isinstance(idx, faiss.IndexIDMap):
            # LC position ids and raw chunk ids are not interchangeable. Do not infer
            # a mapping or overwrite the only index if the backend is incompatible.
            raise IndexIdentityMismatch("existing_index_has_no_chunk_id_map")
        return idx
    return faiss.IndexIDMap(faiss.IndexFlatL2(dim))


# ----- LC helpers -----
@_index_writer
def _backup_dir_before_write(index_dir: Path, keep: int = 3) -> None:
    index_dir = Path(index_dir).resolve()
    parent = index_dir.parent
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = parent / f"{index_dir.name}_backup_{ts}"
    prefix = f"{index_dir.name}_backup_"

    if index_dir.exists() and index_dir.is_dir():

        def _ignore(_dir: str, names: list[str]) -> set[str]:
            ignored = []
            for n in names:
                if n.startswith(prefix):
                    ignored.append(n)
            return set(ignored)

        try:
            shutil.copytree(index_dir, backup_dir, ignore=_ignore)
        except Exception:
            pass

    cleanup_old_backups(index_dir, max_keep=keep)


# PR#7: cache LC vectorstore per-process cho HOT PATH retrieval — FAISS.load_local
# deserialize toàn bộ docstore pickle MỖI query. Key = mtime+size của index.faiss
# + index.pkl → append/delete/rebuild (đều save_local ghi lại file) tự vô hiệu ở
# lần đọc kế. Writer (append/remove) PHẢI load fresh (use_cache=False, mặc định):
# họ mutate instance rồi save — mutate bản cache đang được query dùng là race.
_VS_CACHE: dict = {"key": None, "vs": None}
_VS_CACHE_LOCK = threading.Lock()


def _vs_cache_key() -> Optional[tuple]:
    try:
        f = (INDEX_DIR / "index.faiss").stat()
        p = (INDEX_DIR / "index.pkl").stat()
        return (str(Path(INDEX_DIR).resolve()), f.st_mtime_ns, f.st_size, p.st_mtime_ns, p.st_size,
                tuple(sorted(embedding_identity().items())))
    except OSError:
        return None


def load_vectorstore(use_cache: bool = False) -> Optional[FAISS]:
    if _skip_faiss_in_ci():
        return None
    if index_override_active():
        use_cache = False
    vs_dir = active_index_dir()
    faiss_file = vs_dir / "index.faiss"
    if not faiss_file.exists():
        return None
    pkl = vs_dir / "index.pkl"
    if not pkl.exists():
        return None
    if check_index_identity():
        return None
    key = _vs_cache_key() if use_cache else None
    if use_cache and key is not None:
        with _VS_CACHE_LOCK:
            if _VS_CACHE["key"] == key and _VS_CACHE["vs"] is not None:
                return _VS_CACHE["vs"]
    try:
        vs = FAISS.load_local(str(vs_dir), get_embeddings(), allow_dangerous_deserialization=True)
    except Exception:
        return None
    if use_cache and key is not None and _vs_cache_key() == key:
        with _VS_CACHE_LOCK:
            _VS_CACHE["key"] = key
            _VS_CACHE["vs"] = vs
    return vs


@_index_writer
def append_chunks_to_lc_index(
    chunks: List[str],
    video_name: str = "",
    custom_metadata: Optional[List[Dict[str, Any]]] = None,
    batch_size: int = 32,
    embeddings: Optional[Any] = None,
    ids: Optional[List[int]] = None,
    *, vector_identity: dict | None = None,
) -> List[int]:
    if embeddings is None and _skip_faiss_in_ci():
        print("[vector_store] Skipped append (CI mode)")
        return []
    if not chunks:
        return []

    meta = _read_append_meta()
    existing_ids: List[int] = []
    for k in (meta or {}).keys():
        if isinstance(k, str) and k.isdigit():
            existing_ids.append(int(k))
    if ids is not None:
        ids = [int(i) for i in ids]
        if len(ids) != len(chunks) or len(set(ids)) != len(ids) or set(ids) & set(existing_ids):
            raise ValueError("append_chunks_to_lc_index: explicit ids must be unique, new, one per chunk")
    else:
        next_id = max(existing_ids) + 1 if existing_ids else 0
        ids = list(range(next_id, next_id + len(chunks)))

    now = datetime.now().isoformat()
    docs: List[Document] = []
    for i, chunk in enumerate(chunks):
        cid = ids[i]
        md: Dict[str, Any] = {"chunk_id": cid, "video": video_name}
        if custom_metadata and i < len(custom_metadata):
            for kk, vv in (custom_metadata[i] or {}).items():
                md[kk] = vv
        docs.append(Document(page_content=chunk, metadata=md))

    emb = get_embeddings()
    actual_identity = _actual_encoder_identity(emb)
    incoming = _precomputed_identity(vector_identity) if embeddings is not None else actual_identity
    if embeddings is None and vector_identity is not None:
        raise IndexIdentityMismatch("identity_only_for_precomputed_vectors")
    if embeddings is not None and incoming is not None and incoming != actual_identity:
        raise IndexIdentityMismatch("precomputed_query_encoder_identity_mismatch")
    stored_identity = _append_identity(meta, incoming, existing=Path(INDEX_PATH).exists())
    os.makedirs(str(INDEX_DIR), exist_ok=True)

    # Writer always loads fresh using the same encoder object above; reader's
    # model-disabled guard cannot turn an existing precomputed LC index into a new one.
    faiss_file, pkl_file = INDEX_DIR / "index.faiss", INDEX_DIR / "index.pkl"
    vs_existing = None
    if faiss_file.exists() or pkl_file.exists():
        if not faiss_file.is_file() or not pkl_file.is_file():
            raise IndexIdentityMismatch("existing_lc_index_unreadable")
        try:
            vs_existing = FAISS.load_local(str(INDEX_DIR), emb, allow_dangerous_deserialization=True)
        except Exception as exc:
            raise IndexIdentityMismatch("existing_lc_index_unreadable") from exc

    if embeddings is not None:
        # LATE CHUNKING: dùng vector precomputed; `emb` chỉ để embed query lúc truy vấn.
        vecs = np.asarray(embeddings, dtype="float32")
        if vecs.ndim != 2 or vecs.shape[1] <= 0 or not np.isfinite(vecs).all() or vecs.shape[0] != len(chunks):
            raise ValueError(
                f"invalid embeddings shape {vecs.shape} for {len(chunks)} chunks"
            )
        text_embeddings = list(zip(chunks, [v.tolist() for v in vecs]))
        metadatas = [d.metadata for d in docs]
        if vs_existing is None:
            vs = FAISS.from_embeddings(text_embeddings, emb, metadatas=metadatas)
        else:
            vs = vs_existing
            if vs.index.d != vecs.shape[1]:
                raise IndexIdentityMismatch("existing_index_dimension_mismatch")
            vs.add_embeddings(text_embeddings, metadatas=metadatas)
    else:
        if vs_existing is None:
            vs = FAISS.from_documents(docs, emb)
        else:
            vs = vs_existing
            vs.add_documents(docs)

    # PR#6: KHÔNG full-dir backup mỗi append — backup chưa từng có đường restore
    # tự động, chỉ là snapshot thủ công, mà copytree cả index dir mỗi lần append
    # là chi phí lớn nhất của ingest. Backup GIỮ ở thao tác phá huỷ
    # (remove_chunks_*/rebuild_*); recovery còn rebuild_sqlite_from_videos.
    vs.save_local(str(INDEX_DIR))

    text_items = []
    for i, chunk in enumerate(chunks):
        cid = ids[i]
        meta_entry: Dict[str, Any] = {
            "video": video_name,
            "timestamp": now,
        }
        if custom_metadata and i < len(custom_metadata):
            meta_entry.update(custom_metadata[i])

        meta_entry["text_sha256"] = hashlib.sha256(chunk.encode("utf-8")).hexdigest()
        has_video = bool(meta_entry.get("video")) and meta_entry.get("frame_index") is not None
        if has_video:
            text_items.append((cid, chunk))
        else:
            meta_entry["text"] = chunk
            text_items.append((cid, chunk))

        emb_vec = _optional_prefix_embedding_list(chunk)
        if emb_vec is not None:
            meta_entry["embedding"] = emb_vec
        meta[str(cid)] = meta_entry

    if text_items:
        import app.domains.vectorstore.chunk_text_store as chunk_text_store
        chunk_text_store.put_many(text_items)


    num_chunks = sum(1 for k in meta.keys() if isinstance(k, str) and k.isdigit())
    model_name = stored_identity.get("embedding_model_name")
    emb_dim = int(vs.index.d)
    meta["__meta__"] = {
        "version": "1.1",
        "created_at": meta.get("__meta__", {}).get("created_at") or now,
        "num_chunks": num_chunks,
        **stored_identity,
        "embedding_dim": emb_dim,
        "vector_backend": "langchain_faiss",
        "pooling": "mean_late" if embeddings is not None else "encode",
    }
    _save_meta(meta)
    print(f"[vector_store] added {len(chunks)} chunks video={video_name!r} (total={num_chunks}, model={model_name})")

    return [int(i) for i in ids]



@_index_writer
def rebuild_lc_index_from_meta(meta: Dict[str, Any]) -> None:
    if _skip_faiss_in_ci():
        return

    pairs: List[tuple[int, Dict[str, Any]]] = []
    for k, v in meta.items():
        if not isinstance(k, str) or not k.isdigit():
            continue
        if not isinstance(v, dict):
            continue
        pairs.append((int(k), v))

    if not pairs:
        for fn in ("index.faiss", "index.pkl"):
            p = INDEX_DIR / fn
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass
        if os.path.exists(INDEX_PATH):
            try:
                os.remove(INDEX_PATH)
            except Exception:
                pass
        return

    pairs.sort(key=lambda x: x[0])
    docs: List[Document] = []
    from app.domains.vectorstore import chunk_text_store
    for cid, v in pairs:
        t = chunk_text_store.get_text(cid) or v.get("text") or ""
        docs.append(
            Document(
                page_content=t,
                metadata={
                    "chunk_id": cid,
                    "video": v.get("video") or "",
                    # Rebuild copies only the explicit source binding from the
                    # authoritative metadata row. Missing legacy fields stay
                    # missing; the owner retriever still validates both against
                    # the current registry, never synthesizes IDs from filenames.
                    **{key: v[key] for key in ("source_id", "source_stem") if key in v},
                },
            )
        )

    emb = get_embeddings()
    actual_identity = _actual_encoder_identity(emb) or dict.fromkeys(INDEX_IDENTITY_KEYS)
    vs = FAISS.from_documents(docs, emb)
    keep = int(os.environ.get("FAISS_BACKUP_KEEP", "3"))
    _backup_dir_before_write(INDEX_DIR, keep=keep)
    vs.save_local(str(INDEX_DIR))

    num_chunks = len(pairs)
    emb_dim = int(vs.index.d)
    meta["__meta__"] = {
        "version": "1.1",
        "created_at": meta.get("__meta__", {}).get("created_at") or datetime.now().isoformat(),
        "num_chunks": num_chunks,
        **actual_identity,
        "embedding_dim": emb_dim,
        "vector_backend": "langchain_faiss",
    }
    _save_meta(meta)
    print(f"[vector_store] rebuilt LC FAISS vectors={num_chunks} (model={MODEL_NAME})")


def similarity_search_lc(query: str, k: int = 5) -> List[str]:
    vs = load_vectorstore(use_cache=True)  # hot path đọc-only → dùng cache
    if vs is None:
        return []
    docs = vs.similarity_search(query, k=k)
    return [(d.page_content or "").strip() for d in docs if (d.page_content or "").strip()]


@_index_writer
def remove_chunks_from_lc_index(chunk_ids: list[int]) -> int:
    if _skip_faiss_in_ci():
        return 0
    if not chunk_ids:
        return 0

    vs = load_vectorstore()
    if vs is None:
        return 0

    wanted = {int(cid) for cid in chunk_ids}
    docstore_ids: list[str] = []
    doc_dict = getattr(vs.docstore, "_dict", {}) or {}
    for docstore_id, doc in doc_dict.items():
        md = getattr(doc, "metadata", {}) or {}
        try:
            cid = int(md.get("chunk_id"))
        except Exception:
            continue
        if cid in wanted:
            docstore_ids.append(str(docstore_id))

    if not docstore_ids:
        return 0

    ok = vs.delete(ids=docstore_ids)
    if ok is False:
        raise RuntimeError("LangChain FAISS.delete returned False")

    keep = int(os.environ.get("FAISS_BACKUP_KEEP", "3"))
    _backup_dir_before_write(INDEX_DIR, keep=keep)
    vs.save_local(str(INDEX_DIR))
    return len(docstore_ids)


@_index_writer
def remove_chunks_from_raw_index(chunk_ids: list[int]) -> int:
    if _skip_faiss_in_ci():
        return 0

    ids = [int(cid) for cid in chunk_ids]
    if not ids or not os.path.exists(INDEX_PATH):
        return 0

    idx = faiss.read_index(INDEX_PATH)
    removed = idx.remove_ids(np.array(ids, dtype="int64"))
    keep = int(os.environ.get("FAISS_BACKUP_KEEP", "3"))
    save_index_with_backup(idx, INDEX_DIR, keep=keep)
    return int(removed)


@_index_writer
def _save_meta_with_updated_num_chunks(meta: Dict[str, Dict]) -> None:
    meta_to_save = dict(meta)
    old_meta = meta.get("__meta__", {}) if isinstance(meta.get("__meta__"), dict) else {}
    num_chunks = sum(1 for k in meta_to_save.keys() if isinstance(k, str) and k.isdigit())
    meta_to_save["__meta__"] = {
        **old_meta,
        "num_chunks": num_chunks,
        "created_at": old_meta.get("created_at") or datetime.now().isoformat(),
    }
    _save_meta(meta_to_save)


# ----- Public API (thay faiss_utils) -----
@_index_writer
def append_to_index(
    chunks: List[str],
    video_name: str = "",
    custom_metadata: List[Dict] = None,
    batch_size: int = 32,
    embeddings: Optional[Any] = None,
    ids: Optional[List[int]] = None,
    *, vector_identity: dict | None = None,
) -> List[int]:
    """Thêm chunk vào index.

    `embeddings` (LATE CHUNKING): mảng (n_chunks, dim) ĐÃ mean-pool sẵn ở chunk_node.
    Khi có, BỎ QUA encode lại (vector late-chunk không tái tạo được từ text chunk).
    Vì không cần model, đường này vẫn chạy dưới SKIP_MODEL_LOAD.
    vector_identity mô tả producer tại thời điểm tạo vectors; thiếu identity giữ UNKNOWN,
    không được append vào index đã có identity hoàn chỉnh.
    """
    if not chunks:
        return []

    if embeddings is None and _skip_faiss_in_ci():
        print("[vector_store] Skipped append_to_index (CI mode)")
        return []

    if _use_lc_vector_store():
        # Never fall through to a different backend after a failed LC write.
        return append_chunks_to_lc_index(chunks, video_name, custom_metadata, batch_size,
                                         embeddings, ids=ids, vector_identity=vector_identity)

    if embeddings is not None:
        incoming = _precomputed_identity(vector_identity)
        embeds = np.asarray(embeddings, dtype="float32")
    else:
        if vector_identity is not None:
            raise IndexIdentityMismatch("identity_only_for_precomputed_vectors")
        model = _require_embedding_model()
        incoming = _actual_encoder_identity(model)
        all_embeds = []
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i : i + batch_size]
            batch_embeds = model.encode(
                batch,
                convert_to_numpy=True,
                batch_size=batch_size,
                show_progress_bar=False,
            ).astype("float32")
            print(f"[vector_store] batch {i//batch_size}: type={type(batch_embeds)}, shape={getattr(batch_embeds, 'shape', None)}")
            all_embeds.append(batch_embeds)
        embeds = np.vstack(all_embeds) if len(all_embeds) > 1 else all_embeds[0]

    # Validate embeddings trước khi add vào index
    try:
        embeds = normalize_embeddings_array(
            embeds,
            expected_count=len(chunks),
            context="append_to_index",
        )
    except ValueError as e:
        print(f"[vector_store] ERROR: embedding validation failed: {e}")
        raise

    dim = embeds.shape[1]
    print(f"[vector_store] append_to_index: model={MODEL_NAME} chunks={len(chunks)} embeds_shape={embeds.shape}")

    meta = _read_append_meta()

    existing_ids: List[int] = []
    for k in (meta or {}).keys():
        if isinstance(k, str) and k.isdigit():
            existing_ids.append(int(k))
    if ids is not None:
        # Dựng lại từ video giữ nguyên chunk_id cũ (sơ đồ tư duy, tóm tắt, Memory Tree đã lưu
        # trỏ tới các id này). Id phải duy nhất và chưa có trong index hiện tại.
        ids = np.asarray([int(i) for i in ids], dtype="int64")
        if len(ids) != len(chunks) or len(set(ids.tolist())) != len(ids) or set(ids.tolist()) & set(existing_ids):
            raise ValueError("append_to_index: explicit ids must be unique, new, one per chunk")
    else:
        next_id = max(existing_ids) + 1 if existing_ids else 0
        ids = np.arange(next_id, next_id + len(chunks), dtype="int64")

    idx = _load_index(dim)
    stored_identity = _append_identity(meta, incoming, existing=Path(INDEX_PATH).exists())
    idx.add_with_ids(embeds, ids)
    # PR#6: append ghi thẳng, không full-dir backup (xem append_chunks_to_lc_index).
    faiss.write_index(idx, INDEX_PATH)

    now = datetime.now().isoformat()
    text_items = []
    for i, chunk in enumerate(chunks):
        cid = int(ids[i])
        meta_entry = {
            "video": video_name,
            "timestamp": now,
        }
        if custom_metadata and i < len(custom_metadata):
            meta_entry.update(custom_metadata[i])

        meta_entry["text_sha256"] = hashlib.sha256(chunk.encode("utf-8")).hexdigest()
        has_video = bool(meta_entry.get("video")) and meta_entry.get("frame_index") is not None
        if has_video:
            text_items.append((cid, chunk))
        else:
            meta_entry["text"] = chunk
            text_items.append((cid, chunk))

        emb_vec = _optional_prefix_embedding_list(chunk)
        if emb_vec is not None:
            meta_entry["embedding"] = emb_vec

        meta[str(cid)] = meta_entry

    if text_items:
        import app.domains.vectorstore.chunk_text_store as chunk_text_store
        chunk_text_store.put_many(text_items)


    num_chunks = sum(1 for k in meta.keys() if isinstance(k, str) and k.isdigit())
    meta["__meta__"] = {
        "version": "1.1",
        "created_at": meta.get("__meta__", {}).get("created_at") or now,
        "num_chunks": num_chunks,
        **stored_identity,
        "embedding_dim": dim,
        # mean_late: vector late-chunk (mean-pool theo span); encode: tự encode 1 vector/chunk.
        "pooling": "mean_late" if embeddings is not None else "encode",
    }
    _save_meta(meta)
    print(f"[INDEX] added {len(chunks)} chunks video={video_name!r} (total={num_chunks}, model={MODEL_NAME}, dim={dim})")
    return [int(i) for i in ids]




def search_index(query: str, k: int = 5) -> List[str]:
    if _skip_faiss_in_ci():
        print("[vector_store] Skipped search_index (CI mode)")
        return []

    if _use_lc_vector_store():
        try:
            if load_vectorstore(use_cache=True) is not None:
                return similarity_search_lc(query, k)
        except Exception as exc:
            print(f"[vector_store] LC search failed, fallback legacy: {exc}")

    index_path = str(active_index_dir() / "index.faiss") if index_override_active() else INDEX_PATH
    if not os.path.exists(index_path):
        return []

    model = _require_embedding_model()
    qv = model.encode([query], convert_to_numpy=True).astype("float32")
    
    # Validate query vector shape
    if qv.ndim == 1:
        qv = qv.reshape(1, -1)
    if qv.ndim != 2 or qv.shape[0] != 1:
        logger.warning("[vector_store] Invalid query vector shape: %s", qv.shape)
        return []
    
    try:
        idx = faiss.read_index(index_path)
    except Exception as exc:
        logger.error("[vector_store] Cannot read FAISS index: %s", exc)
        return []
    
    # Validate dimension match
    if qv.shape[1] != idx.d:
        logger.warning(
            "[vector_store] Query dim=%d != index dim=%d. Cannot search.",
            qv.shape[1], idx.d
        )
        return []
    
    _, I = idx.search(qv, k)

    meta = _load_meta()
    results = []
    for iid in I[0]:
        if iid == -1:
            continue
        key = str(int(iid))
        if key in meta:
            from app.domains.vectorstore import chunk_text_store
            t = chunk_text_store.get_text(int(key))
            if t:
                results.append(t)
    return results


def _delete_chunk_texts(chunk_ids: List[int]) -> None:
    """Text của chunk đã xoá khỏi index cũng phải rời chunks.sqlite (xoá tài liệu = xoá thật)."""
    try:
        import app.domains.vectorstore.chunk_text_store as chunk_text_store
        chunk_text_store.delete_many(chunk_ids)
    except Exception as exc:
        print(f"[vector_store] chunk text cleanup failed: {exc}")


@_index_writer
def delete_source_from_index(video_name: str):
    meta = _load_meta()
    chunk_ids: List[int] = []
    keep_meta: Dict[str, Dict] = {}

    for k, v in meta.items():
        if not isinstance(v, dict):
            keep_meta[k] = v
            continue
        if isinstance(k, str) and k.isdigit() and v.get("video") == video_name:
            chunk_ids.append(int(k))
            continue
        keep_meta[k] = v

    if not chunk_ids:
        return

    try:
        if _use_lc_vector_store():
            remove_chunks_from_lc_index(chunk_ids)
        else:
            remove_chunks_from_raw_index(chunk_ids)
        _save_meta_with_updated_num_chunks(keep_meta)
    except Exception:
        _save_meta_with_updated_num_chunks(keep_meta)
        rebuild_chunk_index(keep_meta)
    _delete_chunk_texts(chunk_ids)


@_index_writer
def delete_chunks_by_source(source_id: str) -> int:
    meta = _load_meta()
    if not meta:
        return 0

    target = _normalize_source_id(source_id)
    keep_meta: Dict[str, Dict] = {}
    deleted = 0
    chunk_ids: List[int] = []

    for k, v in meta.items():
        if not isinstance(v, dict):
            keep_meta[k] = v
            continue
        video_raw = v.get("video", "")
        vid_norm = _normalize_source_id(video_raw)
        if isinstance(k, str) and k.isdigit() and vid_norm == target:
            deleted += 1
            chunk_ids.append(int(k))
            continue
        keep_meta[k] = v

    if deleted == 0:
        return 0

    try:
        if _use_lc_vector_store():
            remove_chunks_from_lc_index(chunk_ids)
        else:
            remove_chunks_from_raw_index(chunk_ids)
        _save_meta_with_updated_num_chunks(keep_meta)
    except Exception:
        _save_meta_with_updated_num_chunks(keep_meta)
        rebuild_chunk_index(keep_meta)
    _delete_chunk_texts(chunk_ids)

    return deleted


@_index_writer
def rebuild_chunk_index(existing_meta: Dict[str, Dict] | None = None) -> None:
    if _skip_faiss_in_ci():
        print("[vector_store] Skipped rebuild_chunk_index (CI mode)")
        return

    meta = existing_meta if existing_meta is not None else _load_meta()

    if not meta:
        if os.path.exists(INDEX_PATH):
            os.remove(INDEX_PATH)
        pkl = INDEX_DIR / "index.pkl"
        if pkl.exists():
            try:
                pkl.unlink()
            except Exception:
                pass
        return

    from app.domains.vectorstore import chunk_text_store
    texts: List[str] = []
    ids: List[int] = []
    for k, v in meta.items():
        try:
            if not isinstance(k, str) or not k.isdigit():
                continue
            t = chunk_text_store.get_text(int(k)) or v.get("text") or ""
            ids.append(int(k))
            texts.append(t)
        except ValueError:
            continue

    if not texts or not ids:
        if os.path.exists(INDEX_PATH):
            os.remove(INDEX_PATH)
        pkl = INDEX_DIR / "index.pkl"
        if pkl.exists():
            try:
                pkl.unlink()
            except Exception:
                pass
        try:
            meta["__meta__"] = {
                "version": "1.0",
                "created_at": meta.get("__meta__", {}).get("created_at") or datetime.now().isoformat(),
                "num_chunks": 0,
            }
            _save_meta(meta)
        except Exception:
            pass
        return

    if _use_lc_vector_store():
        try:
            rebuild_lc_index_from_meta(meta)
            return
        except Exception as exc:
            print(f"[vector_store] LC rebuild failed, fallback legacy: {exc}")

    model = _require_embedding_model()
    actual_identity = _actual_encoder_identity(model) or dict.fromkeys(INDEX_IDENTITY_KEYS)

    batch_size = 32
    all_embeds = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        batch_embeds = model.encode(
            batch,
            convert_to_numpy=True,
            batch_size=batch_size,
            show_progress_bar=False,
        ).astype("float32")
        print(f"[vector_store] rebuild batch {i//batch_size}: shape={getattr(batch_embeds, 'shape', None)}")
        all_embeds.append(batch_embeds)

    embeds = np.vstack(all_embeds) if len(all_embeds) > 1 else all_embeds[0]
    dim = embeds.shape[1]
    print(f"[vector_store] rebuild_chunk_index: model={MODEL_NAME} texts={len(texts)} embeds_shape={embeds.shape}")

    base = faiss.IndexFlatL2(dim)
    idx = faiss.IndexIDMap(base)
    idx.add_with_ids(embeds, np.array(ids, dtype="int64"))
    keep = int(os.environ.get("FAISS_BACKUP_KEEP", "3"))
    save_index_with_backup(idx, INDEX_DIR, keep=keep)

    num_chunks = len(ids)
    meta["__meta__"] = {
        "version": "1.1",
        "created_at": meta.get("__meta__", {}).get("created_at") or datetime.now().isoformat(),
        "num_chunks": num_chunks,
        **actual_identity,
        "embedding_dim": dim,
    }
    _save_meta(meta)
    print(f"[INDEX] rebuilt FAISS vectors={num_chunks} (model={MODEL_NAME}, dim={dim})")
