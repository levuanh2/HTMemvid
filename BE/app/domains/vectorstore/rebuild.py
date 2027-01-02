"""Build and validate a new private QR-backed index directory; never replace active.

A local adaptation of StudyMap's staging/validation separation. Chunk IDs are the
original IDs from the owner-qualified JSON index; no positional relabeling, no
Postgres mapping, no shared production restore or activation.
"""
from __future__ import annotations

from pathlib import Path
import json
import sqlite3
import shutil
import tempfile
from contextlib import closing
from typing import Callable

import faiss
import numpy as np

from app.domains.vectorstore.allowlist import AllowlistError
from app.domains.vectorstore.owner_index import (read_owner_index, read_owned_texts,
    checked_video_path, text_digest)
from app.domains.vectorstore.persistence import write_manifest, verify_manifest, file_sha256


def rebuild_owned_index(*, registry_path: Path, index_dir: Path, video_root: Path,
                        user_id: str, destination: Path, embed: Callable,
                        embedding_identity: dict, requested_sources=None,
                        decode_frame: Callable | None = None) -> dict:
    """A deliberate offline build, with a caller-supplied embedding function/identity.

    The output is staged and validated in a fresh sibling directory, then copied
    into a newly reserved destination with the manifest as the final commit marker.
    Existing directories are never overwritten. Caller owns the private destination;
    no external storage or paid API is selected by this function.
    """
    required = {"embedding_provider", "embedding_model_name", "embedding_strategy"}
    if (not isinstance(embedding_identity, dict) or set(embedding_identity) != required or
        any(not isinstance(v, str) or not v.strip() for v in embedding_identity.values()) or
        embedding_identity["embedding_provider"] not in ("local", "fixture")):
        raise AllowlistError("explicit_embedding_identity_required")
    destination = Path(destination).resolve()
    source = Path(index_dir).resolve()
    if destination.exists() or destination.is_relative_to(source) or source.is_relative_to(destination):
        raise AllowlistError("destination_must_be_fresh_and_separate")
    if not destination.parent.is_dir():
        raise AllowlistError("destination_parent_missing")
    snapshot = read_owner_index(registry_path=registry_path, index_dir=source,
        video_root=video_root, user_id=user_id, requested_sources=requested_sources)
    texts = read_owned_texts(snapshot, decode_frame=decode_frame)
    if not texts:
        raise AllowlistError("empty_owner_index")
    ids = [row.chunk_id for row in snapshot.chunks]
    vectors = np.asarray(embed([texts[cid] for cid in ids]), dtype="float32")
    if (vectors.ndim != 2 or vectors.shape[0] != len(ids) or vectors.shape[1] <= 0
            or not np.isfinite(vectors).all()):
        raise AllowlistError("invalid_embedding_vectors")
    # No automatic normalization: embedder's strategy and vector space are explicit.
    staging = Path(tempfile.mkdtemp(prefix=".owner-index-", dir=destination.parent))
    try:
        index = faiss.IndexIDMap(faiss.IndexFlatL2(vectors.shape[1]))
        index.add_with_ids(vectors, np.asarray(ids, dtype="int64"))
        faiss.write_index(index, str(staging / "index.faiss"))
        verified = faiss.read_index(str(staging / "index.faiss"))
        if (verified.d != vectors.shape[1] or verified.ntotal != len(ids) or
                faiss.vector_to_array(verified.id_map).tolist() != ids):
            raise AllowlistError("staged_vector_identity_mismatch")
        meta = {"__meta__": {"version": "htmemvid-owner-index-v1", "num_chunks": len(ids),
                             "embedding_dim": int(vectors.shape[1]), "vector_backend": "raw_faiss",
                             **embedding_identity}}
        copied = {}
        for row in snapshot.chunks:
            entry = {"source_id": row.source_id, "source_stem": row.source_stem,
                     "text_sha256": text_digest(texts[row.chunk_id]),
                     "category": row.category, "language": row.language}
            entry.update(dict(row.structure))  # headings and part order survive the private copy
            if row.video and row.frame_index is not None:
                src = checked_video_path(snapshot, row)
                target = staging / "videos" / src.name
                target.parent.mkdir(exist_ok=True)
                if src not in copied:
                    if target.exists():
                        raise AllowlistError("duplicate_qr_artifact_name")
                    original = file_sha256(src)
                    shutil.copyfile(src, target)
                    if file_sha256(target) != original or file_sha256(src) != original:
                        raise AllowlistError("qr_copy_integrity_failed")
                    copied[src] = target
                entry.update(video=copied[src].relative_to(staging).as_posix(), frame_index=row.frame_index)
                if row.qr_checksum:
                    entry["qr_checksum"] = row.qr_checksum  # keep the copy checksum-verifiable
                # QR remains canonical: do not embed duplicate inline text for video rows.
            else:
                entry["text"] = texts[row.chunk_id]
            meta[str(row.chunk_id)] = entry
        (staging / "index.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        with closing(sqlite3.connect(staging / "chunks.sqlite")) as db:
            db.execute("CREATE TABLE chunks (chunk_id INTEGER PRIMARY KEY, text TEXT)")
            db.executemany("INSERT INTO chunks(chunk_id,text) VALUES (?,?)", [(i, texts[i]) for i in ids])
            db.commit()
            if db.execute("SELECT count(*) FROM chunks").fetchone()[0] != len(ids):
                raise AllowlistError("staged_text_count_mismatch")
        # Store only selected roster, never export other registry rows or input paths.
        registry = {sid: {"source_stem": stem, "user_id": user_id, "status": "ready",
                          "capabilities": {"chunk_query": True}} for sid, stem in snapshot.grant.documents}
        (staging / "source_registry.json").write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
        manifest = write_manifest(staging, owner_id=user_id,
            source_registry_sha256=snapshot.grant.registry_sha256,
            source_metadata_sha256=snapshot.metadata_sha256, chunk_ids=ids,
            embedding_identity=embedding_identity)
        verify_manifest(staging, owner_id=user_id)
        snapshot.assert_current()
        # Atomic no-clobber directory reservation (rename can overwrite an empty
        # directory on POSIX). A partial destination has no manifest and fails closed.
        try:
            destination.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise AllowlistError("destination_exists") from exc
        for child in staging.iterdir():
            if child.name != "manifest.json":
                child.rename(destination / child.name)
        (staging / "manifest.json").rename(destination / "manifest.json")
        verify_manifest(destination, owner_id=user_id)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)
