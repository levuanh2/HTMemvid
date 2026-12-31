"""Local owner-scoped snapshot integrity, replacing remote object storage persistence.

No automatic restore, promotion or production directory replacement. The caller needs
an explicit fresh destination. The manifest binds every file, including QR videos.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.domains.vectorstore.allowlist import AllowlistError

MANIFEST = "manifest.json"
FORMAT = "htmemvid.owner-index.v1"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inventory(root: Path) -> dict:
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise AllowlistError("snapshot_symlink")
        if path.is_file() and path.relative_to(root).as_posix() != MANIFEST:
            out[path.relative_to(root).as_posix()] = {"bytes": path.stat().st_size,
                                                        "sha256": file_sha256(path)}
    return out


def write_manifest(root: Path, *, owner_id: str, source_registry_sha256: str,
                   source_metadata_sha256: str, chunk_ids: list[int], embedding_identity: dict) -> dict:
    root = Path(root)
    manifest = {"format": FORMAT, "owner_id": owner_id,
                "source_registry_sha256": source_registry_sha256,
                "source_metadata_sha256": source_metadata_sha256,
                "chunk_ids": chunk_ids, "embedding_identity": embedding_identity,
                "files": _inventory(root)}
    with (root / MANIFEST).open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, sort_keys=True, indent=2)
    return manifest


def verify_manifest(root: Path, *, owner_id: str) -> dict:
    root = Path(root)
    if (root / MANIFEST).is_symlink():
        raise AllowlistError("snapshot_symlink")
    try:
        manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AllowlistError("snapshot_manifest_unreadable") from exc
    if (not isinstance(manifest, dict) or manifest.get("format") != FORMAT or
            not isinstance(owner_id, str) or not owner_id.strip() or owner_id.lower() == "public" or
            manifest.get("owner_id") != owner_id or manifest.get("files") != _inventory(root)):
        raise AllowlistError("snapshot_manifest_mismatch")
    return manifest
