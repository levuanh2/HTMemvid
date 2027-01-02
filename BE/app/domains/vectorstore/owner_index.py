"""Scoped JSON/SQLite/QR evidence snapshot for HTMemvid.

The JSON registry binds owner→source id→stem; index metadata must bind chunk id
back to that same source id and stem. Legacy anonymous and unbound rows never
enter this adapter. No provider or deployment activation here.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Callable

from app.domains.vectorstore.allowlist import AllowlistError, OwnerGrant, owner_grant, read_json_snapshot
from shared.source_id import canonical_source_stem


@dataclass(frozen=True)
class OwnedChunk:
    chunk_id: int
    source_id: str
    source_stem: str
    inline_text: str | None
    text_sha256: str | None
    video: str | None
    frame_index: int | None
    category: str | None = None
    language: str | None = None
    qr_checksum: str | None = None  # checksum of this chunk's QR payload, from ingest/rebuild
    # Structural metadata the mind map, Memory Tree and a later /rebuild-index need: section
    # heading, parent/part order and the logical QR frame (QR-PD-009). Scalars only.
    structure: tuple = ()


_STRUCTURE_KEYS = ("heading_path", "parent_id", "sub_order", "total_parts", "is_subchunk", "qr_frame")


def _structure(row: dict) -> tuple:
    out = []
    for k in _STRUCTURE_KEYS:
        v = row.get(k)
        if v is None:
            continue
        # Copied, never trusted: a value of another shape is left out rather than failing reads.
        if isinstance(v, bool) or (isinstance(v, int) and v >= 0) or (isinstance(v, str) and len(v) <= 4096):
            out.append((k, v))
    return tuple(out)


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _metadata_row(cid: int, row: dict) -> OwnedChunk:
    digest = row.get("text_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise AllowlistError("invalid_chunk_digest")
    inline = row.get("text")
    if inline is not None and not isinstance(inline, str):
        raise AllowlistError("invalid_inline_text")
    checksum = row.get("qr_checksum")
    if checksum is not None and (not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{16}", checksum)):
        raise AllowlistError("invalid_qr_checksum")
    video, frame = row.get("video"), row.get("frame_index")
    if video and (not isinstance(video, str) or type(frame) is not int or frame < 0):
        # A plain legacy inline document may have a video label but no frame pointer.
        if frame is not None or not inline:
            raise AllowlistError("invalid_qr_pointer")
        video = None
    return OwnedChunk(cid, row["source_id"], row["source_stem"], inline, digest,
                      video or None, frame if video else None, row.get("category"), row.get("language"),
                      checksum if video else None,
                      tuple(kv for kv in _structure(row) if video or kv[0] != "qr_frame"))


@dataclass(frozen=True)
class OwnerIndexSnapshot:
    registry_path: Path
    index_dir: Path
    video_root: Path
    grant: OwnerGrant
    metadata_sha256: str
    chunks: tuple[OwnedChunk, ...]
    vector_backend: str | None
    embedding_identity: tuple[tuple[str, str], ...]

    def assert_current(self) -> None:
        # A change in either file means the caller must take a new snapshot; do not
        # return partial results from a previously permitted but now revoked corpus.
        _, registry_revision = read_json_snapshot(self.registry_path)
        _, metadata_revision = read_json_snapshot(self.index_dir / "index.json")
        if registry_revision != self.grant.registry_sha256 or metadata_revision != self.metadata_sha256:
            raise AllowlistError("scope_or_index_changed")


def read_owner_index(*, registry_path: Path, index_dir: Path, video_root: Path,
                     user_id: str, requested_sources=None) -> OwnerIndexSnapshot:
    registry_path, index_dir, video_root = map(Path, (registry_path, index_dir, video_root))
    grant = owner_grant(registry_path, user_id, requested_sources)
    meta, revision = read_json_snapshot(index_dir / "index.json")
    rows = []
    for key, row in meta.items():
        if key == "__meta__":
            continue
        if not isinstance(key, str) or not re.fullmatch(r"0|[1-9][0-9]*", key):
            raise AllowlistError("invalid_chunk_id")
        if not isinstance(row, dict):
            raise AllowlistError("invalid_chunk_metadata")
        if grant.allows_chunk(row):
            rows.append(_metadata_row(int(key), row))
    summary = meta.get("__meta__") or {}
    if not isinstance(summary, dict):
        raise AllowlistError("invalid_index_metadata")
    keys = ("embedding_provider", "embedding_model_name", "embedding_strategy")
    identity = tuple((k, summary[k]) for k in keys if isinstance(summary.get(k), str) and summary[k])
    snapshot = OwnerIndexSnapshot(registry_path, index_dir, video_root, grant, revision,
                                  tuple(sorted(rows, key=lambda r: r.chunk_id)), summary.get("vector_backend"), identity)
    snapshot.assert_current()
    return snapshot


def checked_video_path(snapshot: OwnerIndexSnapshot, row: OwnedChunk) -> Path:
    if row.video is None or row.frame_index is None:
        raise AllowlistError("missing_qr_pointer")
    root = snapshot.video_root.resolve()
    path = Path(row.video)
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    if (not path.is_relative_to(root) or not path.is_file() or
            canonical_source_stem(path.name) != row.source_stem):
        raise AllowlistError("untrusted_qr_pointer")
    return path


def _accept_text(row: OwnedChunk, text) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    if row.text_sha256 is not None and text_digest(text) != row.text_sha256:
        return None
    return text


def read_owned_texts(snapshot: OwnerIndexSnapshot,
                     *, decode_frame: Callable[[str, int], str | None] | None = None) -> dict[int, str]:
    """Only selected rows read. SQLite requires a metadata-bound text digest.

    Legacy rows with no digest may still recover via the owner-bound inline or QR
    pointer; an unbound stale SQLite chunk ID is never silently accepted. QR exact
    payload/checksum validation is the decoder lane, not a claim of this adapter.
    """
    snapshot.assert_current()
    out = {}
    sqlite_rows = {}
    path = snapshot.index_dir / "chunks.sqlite"
    if path.is_symlink():
        raise AllowlistError("derived_store_symlink")
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                conn.execute("BEGIN")
                for row in snapshot.chunks:
                    if row.text_sha256 is None:
                        continue
                    data = conn.execute("SELECT text FROM chunks WHERE chunk_id=?", (row.chunk_id,)).fetchone()
                    if data:
                        sqlite_rows[row.chunk_id] = data[0]
        except sqlite3.DatabaseError:
            # Derived store missing/damaged: the QR/inline tier is still authoritative.
            sqlite_rows = {}
    for row in snapshot.chunks:
        text = _accept_text(row, sqlite_rows.get(row.chunk_id))
        if text is None:
            text = _accept_text(row, row.inline_text)
        if text is None and row.video:
            video = checked_video_path(snapshot, row)
            if decode_frame is None:
                from app.domains.ingest.video_utils import decode_frame as decoder
            else:
                decoder = decode_frame
            before = video.stat()
            # The QR payload checksum, where the row has one, makes the decoder refuse another
            # chunk's frame (re-encoded video): the text digest alone cannot check legacy rows.
            raw = (decoder(str(video), row.frame_index, row.qr_checksum) if row.qr_checksum
                   else decoder(str(video), row.frame_index))
            text = _accept_text(row, raw)
            after = video.stat()
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                raise AllowlistError("qr_video_changed")
        if text is None:
            raise AllowlistError("owned_chunk_text_unavailable")
        out[row.chunk_id] = text
    snapshot.assert_current()
    return out
