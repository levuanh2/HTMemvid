"""Tầng truy cập text DUY NHẤT cho chunk.

SQLite derived text → inline legacy text → on-demand canonical QR video/frame.
HTMemvid retains the QR recovery tier. Read-only overrides never create a database
or decode video outside their own directory.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from typing import Iterable, Optional

_lock = threading.RLock()
# Round 3 PR-R3-04: one connection PER PATH. A single module-level handle was closed and
# reopened whenever the path changed, so an evaluation reading a private index copy and
# a production request in the same process kept swapping each other's handle.
_conns: dict[tuple[str, bool], sqlite3.Connection] = {}
_decode_cache: OrderedDict[tuple[str, str, int, str], str] = OrderedDict()
_DECODE_CACHE_MAX = max(0, int(os.getenv("CHUNK_TEXT_DECODE_CACHE", "512")))


def _db_path() -> str:
    from app.domains.vectorstore import store
    return str(store.active_index_dir() / "chunks.sqlite")


def _get_conn() -> Optional[sqlite3.Connection]:
    path = _db_path()
    with _lock:
        readonly = store_override_active()
        key = (path, readonly)
        conn = _conns.get(key)
        if conn is not None:
            return conn
        from app.domains.vectorstore import store
        if readonly:
            # Read-only override: never create the file, its WAL or the table (review P2-2).
            if not os.path.exists(path):
                return None
            conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
            _conns[key] = conn
            return conn
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS chunks (chunk_id INTEGER PRIMARY KEY, text TEXT)")
        conn.commit()
        _conns[key] = conn
        return conn


def store_override_active() -> bool:
    from app.domains.vectorstore import store
    return store.index_override_active()


def open_paths() -> list[str]:
    with _lock:
        return sorted({path for path, _readonly in _conns})


def init() -> None:
    _get_conn()


def reset_cache(index_dir=None) -> None:
    """Close cached handles: all of them, or only the one for `index_dir`."""
    with _lock:
        if index_dir is None:
            paths = list(_conns)
        else:
            target = str(Path(index_dir) / "chunks.sqlite")
            paths = [k for k in _conns if k[0] == target]
        for p in paths:
            conn = _conns.pop(p, None)
            if conn is not None:
                try: conn.close()
                except Exception: pass
        _decode_cache.clear()


def put_many(items: list[tuple[int, str]]) -> None:
    from app.domains.vectorstore import store
    store.refuse_writes("chunk text write")
    if not items:
        return
    with _lock:
        conn = _get_conn()
        conn.executemany(
            "INSERT OR REPLACE INTO chunks (chunk_id, text) VALUES (?, ?)",
            [(int(cid), str(t or "")) for cid, t in items],
        )
        conn.commit()


def delete_many(ids: Iterable[int]) -> int:
    """Xoá text của các chunk đã bị xoá khỏi index. Không có bước này thì "xoá tài liệu"
    vẫn để nguyên văn bản trên đĩa trong chunks.sqlite, và id được dùng lại có thể đọc nhầm."""
    from app.domains.vectorstore import store
    store.refuse_writes("chunk text delete")  # a read-only override never deletes from the frozen copy
    rows = [(int(cid),) for cid in ids]
    if not rows:
        return 0
    conn = _get_conn()
    with _lock:
        cur = conn.executemany("DELETE FROM chunks WHERE chunk_id=?", rows)
        conn.commit()
        _decode_cache.clear()
        return cur.rowcount if cur.rowcount is not None else 0


def delete_except(keep_ids: Iterable[int]) -> int:
    """Xoá mọi dòng có chunk_id KHÔNG thuộc keep_ids (dọn sau khi dựng lại index)."""
    from app.domains.vectorstore import store
    store.refuse_writes("chunk text cleanup")  # a read-only override never deletes from the frozen copy
    keep = {int(c) for c in keep_ids}
    conn = _get_conn()
    with _lock:
        ids = [r[0] for r in conn.execute("SELECT chunk_id FROM chunks").fetchall() if int(r[0]) not in keep]
        if ids:
            conn.executemany("DELETE FROM chunks WHERE chunk_id=?", [(i,) for i in ids])
            conn.commit()
        _decode_cache.clear()
        return len(ids)


def _from_sqlite(chunk_id: int) -> Optional[str]:
    with _lock:
        conn = _get_conn()
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT text FROM chunks WHERE chunk_id=?", (int(chunk_id),)).fetchone()
        except sqlite3.OperationalError:
            if not store_override_active():
                raise
            return None  # read-only copy without a chunks table: fall back to index.json
    return row[0] if row else None


def _from_inline_or_video(chunk_id: int) -> Optional[str]:
    from app.domains.vectorstore import store
    meta = store.load_meta() or {}
    entry = meta.get(str(int(chunk_id)))
    if not isinstance(entry, dict):
        return None
    t = (entry.get("text") or "").strip()
    if t:
        return t
    video, fi = entry.get("video"), entry.get("frame_index")
    if not isinstance(video, str) or not video or type(fi) is not int or fi < 0:
        return None
    if store.index_override_active():
        # A frozen index may not quietly follow pointers to the live corpus.
        root = store.active_index_dir().resolve()
        path = (root / video).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
        video = str(path)
    # The checksum is part of the key: a cached text is only served for the chunk it was
    # verified against, never for another row that points at the same frame.
    key = (str(store.active_index_dir()), video, fi, entry.get("qr_checksum") or "")
    with _lock:
        if key in _decode_cache:
            _decode_cache.move_to_end(key)
            return _decode_cache[key]
    from app.domains.ingest import video_utils
    try:
        txt = video_utils.decode_frame(video, fi, entry.get("qr_checksum"))
    except Exception:
        return None
    if txt:
        with _lock:
            _decode_cache[key] = txt
            while len(_decode_cache) > _DECODE_CACHE_MAX:
                _decode_cache.popitem(last=False)
    return txt


def get_text(chunk_id: int) -> Optional[str]:
    t = _from_sqlite(chunk_id)
    if t is not None:
        return t
    return _from_inline_or_video(chunk_id)


def get_texts(ids: Iterable[int]) -> dict[int, str]:
    out: dict[int, str] = {}
    for cid in ids:
        t = get_text(int(cid))
        if t is not None:
            out[int(cid)] = t
    return out


def iter_all() -> Iterable[tuple[int, str]]:
    with _lock:
        conn = _get_conn()
        try:
            rows = conn.execute("SELECT chunk_id, text FROM chunks").fetchall() if conn is not None else []
        except sqlite3.OperationalError:
            if not store_override_active():
                raise
            rows = []
    seen = set()
    for cid, t in rows:
        seen.add(int(cid))
        yield int(cid), t or ""
    # Keep legacy inline text even for a partial derived cache.
    from app.domains.vectorstore import store
    meta = store.load_meta() or {}
    for k, v in meta.items():
        if isinstance(k, str) and k.isdigit() and int(k) not in seen and isinstance(v, dict):
            t = (v.get("text") or "").strip()
            if t:
                yield int(k), t


def mtime() -> float:
    p = _db_path()
    if os.path.exists(p):
        return os.path.getmtime(p)
    from app.domains.vectorstore import store
    meta = store.active_meta_path()
    return os.path.getmtime(meta) if os.path.exists(meta) else 0.0


def rebuild_from_videos() -> int:
    """Recovery: dựng lại sqlite từ index.json pointer + decode video. Trả số chunk dựng được."""
    from app.domains.vectorstore import store
    store.refuse_writes("QR rebuild")
    from app.domains.ingest import video_utils
    meta = store.load_meta() or {}
    items: list[tuple[int, str]] = []
    for k, v in meta.items():
        if not (isinstance(k, str) and k.isdigit() and isinstance(v, dict)):
            continue
        t = (v.get("text") or "").strip()
        if not t and v.get("video") and v.get("frame_index") is not None:
            try:
                t = video_utils.decode_frame(str(v["video"]), int(v["frame_index"]), v.get("qr_checksum")) or ""
            except Exception:
                t = ""
        if t:
            items.append((int(k), t))
    put_many(items)
    return len(items)
