"""Versioned offline reports. Only a final version directory is a publication."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Sources:
    def __init__(self):
        self.inputs = {}
        self.metrics = {}

    def read(self, path):
        path = path.resolve()
        data = path.read_bytes()
        value = digest(data)
        if self.inputs.setdefault(path, value) != value:
            raise ValueError(f"source changed: {path}")
        return data

    def rows(self, path):
        return [json.loads(line) for line in self.read(path).splitlines() if line.strip()]


def output_hashes(directory):
    return {str(p.relative_to(directory).as_posix()): digest(p.read_bytes())
            for p in sorted(directory.rglob("*")) if p.is_file()
            and p != directory / "publication.json"}


def verify(directory, expected_manifest_sha256):
    raw = (directory / "publication.json").read_bytes()
    if digest(raw) != expected_manifest_sha256:
        raise ValueError("publication manifest digest mismatch")
    manifest = json.loads(raw)
    if output_hashes(directory) != manifest["outputs"]:
        raise ValueError("derived artifact digest mismatch")
    for path, value in manifest["sources"].items():
        if digest(Path(path).read_bytes()) != value:
            raise ValueError(f"source digest mismatch: {path}")


@contextmanager
def publication(root, kind, version, sources):
    version = uuid4().hex if version is None else version
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}", version):
        raise ValueError("invalid publication version")
    parent = root / "publications" / kind
    claims = parent / ".claims"
    claims.mkdir(parents=True, exist_ok=True)
    final = parent / version
    # Permanent exclusive reservation. After an interrupted attempt use a fresh version.
    (claims / version).mkdir()
    if final.exists() or final.is_symlink():
        raise FileExistsError(final)
    with tempfile.TemporaryDirectory(dir=claims) as temp:
        stage = Path(temp) / "artifacts"
        stage.mkdir()
        yield stage, final
        scope = {"aggregate": "official_export", "recalculate": "historical_replay"}[kind]
        manifest = {"schema_version": 2, "scope": scope, "version": version, "operation": kind,
                    "sources": {str(p): h for p, h in sources.inputs.items()},
                    "metric_identity": sources.metrics, "outputs": output_hashes(stage)}
        raw = json.dumps(manifest, sort_keys=True, indent=2).encode()
        (stage / "publication.json").write_bytes(raw)
        verify(stage, digest(raw))
        stage.rename(final)
        print(f"Published {scope} {final}  publication.json sha256={digest(raw)}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Verify a published report against its receipt.")
    parser.add_argument("directory", type=Path)
    parser.add_argument("manifest_sha256")
    args = parser.parse_args()
    verify(args.directory, args.manifest_sha256)
