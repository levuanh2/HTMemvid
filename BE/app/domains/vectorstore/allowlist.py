"""HTMemvid owner-only allowlist from the authoritative JSON source registry.

No public mode, no Postgres, no inferred ownership from a filename or a cache.
Every grant is a snapshot and must be checked again before delivering evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from shared.source_id import canonical_source_stem


class AllowlistError(RuntimeError):
    """A fixed reason code, never document text or a filesystem path."""


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise AllowlistError("duplicate_json_key")
        out[key] = value
    return out


def read_json_snapshot(path: Path) -> tuple[dict[str, Any], str]:
    try:
        data = Path(path).read_bytes()
        obj = json.loads(data, object_pairs_hook=_pairs)
    except (OSError, ValueError, TypeError) as exc:
        raise AllowlistError("registry_or_index_unreadable") from exc
    if not isinstance(obj, dict):
        raise AllowlistError("invalid_registry_or_index")
    return obj, hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class OwnerGrant:
    user_id: str
    # (source_id, canonical source stem). IDs remain authoritative; stems are locators.
    documents: tuple[tuple[str, str], ...]
    registry_sha256: str
    all_sources: bool

    @property
    def stems(self) -> tuple[str, ...]:
        return tuple(stem for _sid, stem in self.documents)

    def allows_chunk(self, row: Any) -> bool:
        if not isinstance(row, dict):
            return False
        sid, stem = row.get("source_id"), row.get("source_stem")
        # An unbound legacy video locator alone is not owner evidence.
        return (isinstance(sid, str) and isinstance(stem, str) and
                stem == canonical_source_stem(stem) and (sid, stem) in self.documents)


def owner_grant(registry_path: Path, user_id: str, requested_sources=None) -> OwnerGrant:
    """Resolve trusted caller ID against a fresh registry, never request body identity."""
    if not isinstance(user_id, str) or not user_id.strip() or user_id.strip().lower() == "public":
        raise AllowlistError("authentication_required")
    if requested_sources is None:
        requested_sources = []
    if not isinstance(requested_sources, (tuple, list)):
        raise AllowlistError("invalid_requested_sources")
    raw, revision = read_json_snapshot(registry_path)
    # Count all canonical locators (even deleted/unowned/not-ready), so an ambiguous
    # stem cannot accidentally grant someone else's old video or indexed text.
    by_stem: dict[str, list[tuple[str, dict]]] = {}
    for sid, row in raw.items():
        if not isinstance(sid, str) or not sid or not isinstance(row, dict):
            raise AllowlistError("invalid_registry_row")
        value = row.get("source_stem") or row.get("filename")
        if not isinstance(value, str) or not canonical_source_stem(value):
            raise AllowlistError("invalid_registry_stem")
        if row.get("source_id", sid) != sid:
            raise AllowlistError("registry_identity_mismatch")
        by_stem.setdefault(canonical_source_stem(value), []).append((sid, row))
    eligible = {}
    for stem, records in by_stem.items():
        if len(records) != 1:
            continue
        sid, row = records[0]
        if (row.get("user_id") == user_id and row.get("status") in ("index_ready", "ready")
                and row.get("source_stem") == stem):
            capabilities = row.get("capabilities")
            if capabilities is not None and (not isinstance(capabilities, dict)
                                             or capabilities.get("chunk_query") is not True):
                continue
            eligible[stem] = sid
    selected = set()
    for requested in requested_sources:
        if not isinstance(requested, str) or not requested.strip():
            raise AllowlistError("invalid_requested_sources")
        stem = canonical_source_stem(requested)
        if not stem or stem not in eligible:
            raise AllowlistError("forbidden_source")
        selected.add(stem)
    if not requested_sources:
        selected = set(eligible)
    return OwnerGrant(user_id, tuple((eligible[s], s) for s in sorted(selected)),
                      revision, not requested_sources)
