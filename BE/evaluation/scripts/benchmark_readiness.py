"""Metadata-only R7 readiness. Stdin accepts the readiness envelope, never runtime YAML.

Values are checked against a separately approved lock. Evidence IDs are opaque
references, not paths. This tool neither authenticates an attestor nor verifies
raw data/model bytes. An observed probe may supply independently checked
metadata for a logical field; absent evidence is never copied from the lock.

CLI: python -m evaluation.scripts.benchmark_readiness --format json < envelope.json
Use --probe-this-host only inside the intended offline eval environment. It
reads local OS/package metadata; it never imports Torch or starts a generator.
Exit: 0 ready for independent review (not execution); 2 blocked.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
from collections.abc import Callable, Mapping
from typing import Any

METRIC = "unique-credit-original-ranks-v2"
MESSAGE = "BENCHMARK NOT RUN"
MAX_INPUT = 256 * 1024
GIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:\+[a-zA-Z0-9.]+)?", re.ASCII)
EVIDENCE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:#-]{0,127}", re.ASCII)
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}(?:/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127})?", re.ASCII)
IDENTITY = (
    "code_sha", "tree_sha", "corpus_manifest_sha256",
    "dataset_split_manifest_sha256", "index_manifest_sha256",
    "authorized_scope_sha256", "qrels_manifest_sha256",
    "protocol_manifest_sha256", "metric_version",
)
# Embedded identities are in existing v1 attestations, not new envelope fields.
# An exact-byte digest alone does not establish a manifest's semantic linkage.
LINKED_IDENTITIES = {
    "independent_scope": ("authorized_scope_sha256", "dataset_split_manifest_sha256"),
    "annotation_readiness": ("qrels_manifest_sha256", "dataset_split_manifest_sha256"),
    "index_embedding_parity": ("index_manifest_sha256", "corpus_manifest_sha256"),
}
ATTESTATIONS = (
    "model_cache", "model_revision", "model_checksums", "loader_safety",
    "index_embedding_parity", "independent_scope", "annotation_readiness",
    "frozen_configuration", "offline_isolation", "runtime_parity",
    "runtime_mapping", "cor03",
)
# Default validation is pure; optional probes are intentionally injected.
DigestProbe = Callable[[str], str | None]


@dataclass(frozen=True)
class Gate:
    name: str
    status: str
    reason: str


def _match(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _object(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _version(value: Any) -> tuple[int, ...] | None:
    # Cap components before int() to avoid unreasonable versions from input.
    if isinstance(value, str) and len(value) <= 64 and (m := VERSION.fullmatch(value)):
        return tuple(int(x) for x in m.groups())
    return None


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _identity(field: str, expected: Any, observed: Any) -> Gate:
    if expected is None or observed is None:
        return Gate(field, "PENDING", "IDENTITY_MISSING")
    if field == "metric_version":
        if expected != METRIC or observed != METRIC:
            return Gate(field, "FAIL", "METRIC_NOT_APPROVED_FOR_NEW_RUN")
    else:
        pattern = GIT if field in {"code_sha", "tree_sha"} else DIGEST
        if not all(_match(pattern, v) and set(v) != {"0"} for v in (expected, observed)):
            return Gate(field, "FAIL", "IDENTITY_FORMAT")
    if expected != observed:
        return Gate(field, "FAIL", "IDENTITY_MISMATCH")
    return Gate(field, "PASS", "IDENTITY_MATCH")


def _receipt(
    field: str,
    value: Any,
    code_sha: Any,
    protocol_sha: Any,
) -> Gate:
    if value is None:
        return Gate(field, "PENDING", "RECEIPT_MISSING")
    rec = _object(value)
    if rec.get("verdict") not in ("PASS", "FAIL", "PENDING"):
        return Gate(field, "FAIL", "RECEIPT_FORMAT")
    if rec["verdict"] != "PASS":
        return Gate(field, rec["verdict"], "EVIDENCE_NOT_CLEARED")
    if not (_match(EVIDENCE_ID, rec.get("ref")) and _match(EVIDENCE_ID, rec.get("attestor"))):
        return Gate(field, "FAIL", "RECEIPT_FORMAT")
    if not (_match(GIT, code_sha) and _match(DIGEST, protocol_sha)):
        return Gate(field, "PENDING", "RECEIPT_LOCK_MISSING")
    if rec.get("code_sha") != code_sha or rec.get("protocol_manifest_sha256") != protocol_sha:
        return Gate(field, "FAIL", "RECEIPT_WRONG_LOCK")
    return Gate(field, "PASS", "ATTESTED_FOR_LOCK")


def _evidence_gate(
    field: str,
    value: Any,
    expected: Mapping[str, Any],
) -> Gate:
    gate = _receipt(field, value, expected.get("code_sha"), expected.get("protocol_manifest_sha256"))
    if gate.status != "PASS" or field not in LINKED_IDENTITIES:
        return gate
    receipt = _object(value)
    missing = False
    for key in LINKED_IDENTITIES[field]:
        actual = receipt.get(key)
        planned = expected.get(key)
        if actual is None or planned is None:
            missing = True
            continue
        if not _match(DIGEST, actual):
            return Gate(field, "FAIL", "EMBEDDED_LINK_FORMAT")
        if actual != planned:
            return Gate(field, "FAIL", "EMBEDDED_LINK_CONFLICT")
    if missing:
        return Gate(field, "PENDING", "EMBEDDED_LINK_UNVERIFIED")
    return Gate(field, "PASS", "ATTESTED_LINK_MATCH")


def _minimum(field: str, minimum: Any, actual: Any, parse: Callable[[Any], Any]) -> Gate:
    planned = parse(minimum) if minimum is not None else None
    observed = parse(actual) if actual is not None else None
    if (minimum is not None and planned is None) or (actual is not None and observed is None):
        return Gate(field, "FAIL", "RESOURCE_FORMAT")
    if planned is None or observed is None:
        return Gate(field, "PENDING", "RESOURCE_UNKNOWN")
    if observed < planned:
        return Gate(field, "FAIL", "RESOURCE_BELOW_MINIMUM")
    return Gate(field, "PASS", "RESOURCE_MINIMUM_MET")


def _model_roles(
    policy: Gate,
    config: Mapping[str, Any],
    limits: Mapping[str, Any],
) -> tuple[Gate, set[str]]:
    field = "model_role_coverage"
    if policy.status == "FAIL":
        return Gate(field, "FAIL", "MODEL_POLICY_INVALID"), set()
    if policy.status != "PASS":
        return Gate(field, "PENDING", "MODEL_POLICY_UNAPPROVED"), set()
    track = config.get("track")
    arm_lock = config.get("arm_config_sha256")
    roles = config.get("model_role_applicability")
    if track is None or arm_lock is None or roles is None:
        return Gate(field, "PENDING", "MODEL_POLICY_MISSING"), set()
    if (track not in ("whole_system", "retrieval_only") or not _match(DIGEST, arm_lock)
            or not isinstance(roles, dict)
            or any(not _match(EVIDENCE_ID, key) or value not in ("required", "N/A")
                   for key, value in roles.items())):
        return Gate(field, "FAIL", "MODEL_POLICY_FORMAT"), set()
    if not {"embedder", "reranker", "generator"} <= roles.keys():
        return Gate(field, "PENDING", "MODEL_ROLE_APPLICABILITY_MISSING"), set()
    generator_required = track == "whole_system"
    if (roles["embedder"] != "required"
            or (roles["generator"] == "required") != generator_required):
        return Gate(field, "FAIL", "MODEL_POLICY_TRACK_CONFLICT"), set()
    required_by_resource = limits.get("requires_generator")
    if required_by_resource is None:
        return Gate(field, "PENDING", "MODEL_RESOURCE_APPLICABILITY_MISSING"), set()
    if required_by_resource is not generator_required:
        return Gate(field, "FAIL", "MODEL_POLICY_RESOURCE_CONFLICT"), set()
    return Gate(field, "PASS", "MODEL_POLICY_APPROVED_FOR_LOCK"), {
        role for role, value in roles.items() if value == "required"
    }


def _models(expected: Any, observed: Any, torch: Any,
            role_gate: Gate, required_roles: set[str]) -> Gate:
    if role_gate.status != "PASS":
        return Gate("model_inventory", role_gate.status, "MODEL_ROLE_COVERAGE_UNVERIFIED")
    if expected is None or observed is None:
        return Gate("model_inventory", "PENDING", "MODEL_INVENTORY_MISSING")
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        return Gate("model_inventory", "FAIL", "MODEL_INVENTORY_FORMAT")
    if (set(expected) | set(observed)) - required_roles:
        return Gate("model_inventory", "FAIL", "UNAPPROVED_MODEL_ROLE")
    if required_roles - set(expected):
        return Gate("model_inventory", "PENDING", "MODEL_REQUIRED_PIN_MISSING")
    if required_roles - set(observed):
        return Gate("model_inventory", "PENDING", "MODEL_CACHE_MISSING")
    for role, spec in expected.items():
        report = observed[role]
        if not _match(EVIDENCE_ID, role) or not isinstance(spec, dict) or not isinstance(report, dict):
            return Gate("model_inventory", "FAIL", "MODEL_INVENTORY_FORMAT")
        if not all(_match(MODEL_ID, v.get("model_id")) and
                   (_match(GIT, v.get("revision")) or _match(DIGEST, v.get("revision"))) and
                   _match(DIGEST, v.get("files_manifest_sha256"))
                   for v in (spec, report)):
            return Gate("model_inventory", "FAIL", "MODEL_PIN_FORMAT")
        for key in ("model_id", "revision", "files_manifest_sha256", "format"):
            if spec.get(key) != report.get(key):
                return Gate("model_inventory", "FAIL", "MODEL_PIN_MISMATCH")
        if report.get("trust_remote_code") is not False:
            return Gate("model_inventory", "FAIL", "MODEL_LOADER_UNSAFE")
        if report.get("format") == "bin":
            if not (spec.get("allow_eval_bin") is True and report.get("weights_only") is True):
                return Gate("model_inventory", "FAIL", "MODEL_LOADER_UNSAFE")
            if _version(torch) is None:
                return Gate("model_inventory", "PENDING", "MODEL_TORCH_UNKNOWN")
            if _version(torch) < (2, 10, 0):
                return Gate("model_inventory", "FAIL", "MODEL_LOADER_UNSAFE")
        elif report.get("format") not in ("safetensors", "gguf"):
            return Gate("model_inventory", "FAIL", "MODEL_LOADER_UNSAFE")
    return Gate("model_inventory", "PASS", "MODEL_PINS_MATCH")


def assess(
    envelope: Any,
    *,
    digest_probe: DigestProbe | None = None,
    host: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    root = _object(envelope)
    if type(root.get("schema_version")) is not int or root["schema_version"] != 1:
        return _result([Gate("schema_version", "FAIL", "ENVELOPE_VERSION")])
    expected, observed = (_object(root.get(side)) for side in ("expected", "observed"))
    sources = _object(root.get("identity_provenance"))
    ev = _object(root.get("attestations"))
    gates = []
    for field in IDENTITY:
        actual = observed.get(field)
        if digest_probe is not None and field.endswith("_sha256"):
            try:
                probed = digest_probe(field)
            except OSError:
                gates.append(Gate(field, "PENDING", "OBSERVATION_UNAVAILABLE"))
                continue
            if probed is not None:
                if actual is not None and actual != probed:
                    gates.append(Gate(field, "FAIL", "OBSERVATION_CONFLICT"))
                    continue
                actual = probed
        gate = _identity(field, expected.get(field), actual)
        if gate.status == "PASS":
            provenance = _object(sources.get(field))
            if not all(_match(EVIDENCE_ID, provenance.get(k)) for k in ("expected_ref", "observed_ref")):
                gate = Gate(field, "PENDING", "PROVENANCE_MISSING")
            elif provenance["expected_ref"] == provenance["observed_ref"]:
                gate = Gate(field, "FAIL", "OBSERVATION_IS_LOCK_COPY")
            elif provenance.get("observed_mode") not in ("attested", "recomputed"):
                gate = Gate(field, "FAIL", "OBSERVATION_MODE")
            elif provenance["observed_mode"] == "recomputed" and field.endswith("_sha256"):
                # A supplied assertion is not evidence that this invocation ran the probe.
                if digest_probe is None or probed is None:
                    gate = Gate(field, "PENDING", "RECOMPUTATION_UNVERIFIED")
        gates.append(gate)
    lock = (expected.get("code_sha"), expected.get("protocol_manifest_sha256"))
    gates.extend(_evidence_gate(field, ev.get(field), expected) for field in ATTESTATIONS)
    limits = _object(root.get("resource_minimums"))
    inventory = _object(root.get("host")) if host is None else host
    config = _object(ev.get("frozen_configuration"))
    policy = _receipt("frozen_configuration", ev.get("frozen_configuration"), *lock)
    role_gate, required_roles = _model_roles(policy, config, limits)
    gates.append(role_gate)
    gates.append(_models(root.get("expected_models"), root.get("observed_models"),
                         inventory.get("torch"), role_gate, required_roles))
    for field in ("python", "torch", "cpu_threads", "ram_available_bytes", "disk_free_bytes"):
        parse = _version if field in ("python", "torch") else lambda v: v if _positive(v) else None
        gates.append(_minimum(field, limits.get(field), inventory.get(field), parse))
    for field, name in (("gpu", "requires_gpu"), ("local_generator", "requires_generator")):
        required = limits.get(name)
        if field == "local_generator" and role_gate.status != "PASS":
            state = role_gate.status, "MODEL_ROLE_COVERAGE_UNVERIFIED"
        elif required is False:
            # Applicability must be supported by the frozen configuration, not an unchecked toggle.
            state = ("N/A", "NOT_REQUIRED_BY_LOCK") if (
                policy.status == "PASS" and _object(config.get("resource_minimums")) == limits
            ) else ("PENDING", "APPLICABILITY_UNVERIFIED")
        elif required is True:
            gate = _receipt(field, ev.get(field), *lock)
            state = gate.status, gate.reason
        elif required is None:
            state = "PENDING", "APPLICABILITY_UNVERIFIED"
        else:
            state = "FAIL", "APPLICABILITY_FORMAT"
        gates.append(Gate(field, *state))
    # Minima themselves must be bound to the protocol; raising/lowering unsigned minima is not readiness.
    if not limits or _object(config.get("resource_minimums")) != limits:
        gates.append(Gate("resource_lock", "PENDING", "RESOURCE_MINIMUMS_UNVERIFIED"))
    return _result(gates)


def _result(gates: list[Gate]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "readiness": "BLOCKED" if any(g.status in ("FAIL", "PENDING") for g in gates) else "READY_FOR_REVIEW",
        "benchmark_status": MESSAGE,
        "gates": [asdict(g) for g in gates],
    }


def markdown(result: Mapping[str, Any]) -> str:
    lines = [f"**{result['benchmark_status']} — {result['readiness']}**", "",
             "| Gate | Status | Reason |", "| --- | --- | --- |"]
    lines.extend(f"| {g['name']} | {g['status']} | {g['reason']} |" for g in result["gates"])
    return "\n".join(lines)


def local_host(work_dir: Path = Path(".")) -> dict[str, Any]:
    """Probe this interpreter and destination disk, without executing external commands."""
    try:
        torch = metadata.version("torch")
    except (metadata.PackageNotFoundError, OSError):
        torch = None
    try:
        threads = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
        if os.name == "posix":
            try:
                quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
                if quota != "max" and threads is not None:
                    threads = min(threads, max(1, int(quota) // int(period)))
            except FileNotFoundError:
                pass
    except (OSError, ValueError, ZeroDivisionError):
        threads = None
    try:
        free = shutil.disk_usage(work_dir).free
    except OSError:
        free = None
    available = None
    if os.name == "posix":
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) * 1024
                    break
            try:
                cap = Path("/sys/fs/cgroup/memory.max").read_text().strip()
                if cap != "max" and available is not None:
                    used = int(Path("/sys/fs/cgroup/memory.current").read_text())
                    available = max(0, min(available, int(cap) - used))
            except FileNotFoundError:
                pass
        except (OSError, ValueError, IndexError):
            available = None
    return {"python": platform.python_version(), "torch": torch, "cpu_threads": threads,
            "ram_available_bytes": available, "disk_free_bytes": free}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("non-JSON constant")


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--format", choices=("json", "markdown"), default="json")
    cli.add_argument("--probe-this-host", action="store_true")
    args = cli.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("input too large")
        envelope = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        result = assess(envelope, host=local_host() if args.probe_this_host else None)
    except (OSError, ValueError, RecursionError):
        result = _result([Gate("input", "FAIL", "ENVELOPE_UNREADABLE")])
    print(markdown(result) if args.format == "markdown" else json.dumps(result, indent=2))
    return 0 if result["readiness"] == "READY_FOR_REVIEW" else 2


if __name__ == "__main__":
    raise SystemExit(main())
