"""Exercise both offline publication CLIs using only invented data."""
import csv
import hashlib
import shutil
import json
import subprocess
import sys
from pathlib import Path

import pytest

from evaluation.metrics import LEGACY_RETRIEVAL_METRIC_VERSION, RETRIEVAL_METRIC_VERSION
from evaluation.publication import verify

BE = Path(__file__).resolve().parents[1]


def hashes(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def archive(tmp_path):
    for name, version in [("old", None), ("new", RETRIEVAL_METRIC_VERSION)]:
        run = tmp_path / "runs" / name
        run.mkdir(parents=True)
        metadata = {"retrieval_metric_version": version} if version else {}
        for file, data in {
            "manifest.json": {"config": {"experiment_id": name}, **metadata},
            "retrieval.jsonl": {"query_id": "q", "recall@2": 0.5, **metadata},
            "qa.jsonl": {"query_id": "q"},
            "aggregate.json": {"n_queries": 1, **metadata},
            "aggregate_metrics.json": {"n_queries": 1, "recall@2": {"mean": 0.25}, **metadata},
        }.items():
            (run / file).write_text(json.dumps(data) + "\n")
    from evaluation.status import RunStatus, write_status
    write_status(tmp_path / "runs/new", RunStatus.SUCCESS, n_questions=1, n_completed=1)
    (tmp_path / "queries.jsonl").write_text('{"query_id":"q","gold_evidence_chunk_ids":[1]}\n')
    results = tmp_path / "results"
    results.mkdir()
    (results / "aggregate_metrics.json").write_bytes(b"historical\r\n")
    return tmp_path


def command(root, kind, version):
    if kind == "recalculate":
        args = ["scripts.tinh_lai_aggregate", "--ghi", "--reports-root", str(root),
                "--dataset", str(root)]
    else:
        args = ["evaluation.aggregate", str(root)]
    return [sys.executable, "-m", *args, "--version", version]


@pytest.mark.parametrize("kind", ["aggregate", "recalculate"])
def test_cli_publication(archive, kind):
    before = hashes(archive)
    cmd = command(archive, kind, "v1")
    workers = [subprocess.Popen(cmd, cwd=BE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True) for _ in range(2)]
    outputs = [worker.communicate(timeout=20) for worker in workers]
    assert sorted(w.returncode for w in workers) == [0, 1], outputs
    winner = next(out for worker, (out, _) in zip(workers, outputs) if worker.returncode == 0)
    assert any("FileExistsError" in err for _, err in outputs)
    receipt = winner.split("sha256=")[1].split()[0]
    final = archive / "publications" / kind / "v1"
    verify(final, receipt)
    manifest = json.loads((final / "publication.json").read_bytes())
    assert manifest["metric_identity"]["new"]["recorded"] == RETRIEVAL_METRIC_VERSION
    for path, digest in manifest["sources"].items():
        assert before[Path(path).relative_to(archive)] == digest
    if kind == "aggregate":
        assert manifest["scope"] == "official_export"
        assert "old" not in manifest["metric_identity"]
    if kind == "recalculate":
        assert manifest["scope"] == "historical_replay"
        assert manifest["metric_identity"]["old"] == {"recorded": None}
        agg = json.loads((final / "new/aggregate_metrics.json").read_bytes())
        assert agg["recall@2"]["mean"] == 0.5 and "retrieval_metric_version" not in agg
        assert "retrieval_metric_version" not in (final / "old/retrieval.jsonl").read_text()
    published = hashes(final)
    retry = subprocess.run(command(archive, kind, "v2"), cwd=BE, capture_output=True)
    assert retry.returncode == 0, retry.stderr
    assert hashes(final) == published
    now = hashes(archive)
    assert {p: now[p] for p in before} == before
    artifact = final / next(iter(manifest["outputs"]))
    artifact.write_bytes(b"changed")
    with pytest.raises(ValueError, match="artifact digest"):
        verify(final, receipt)
    (final / "publication.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="manifest digest"):
        verify(final, receipt)


def test_abrupt_exit_and_retry(archive):
    code = """
import os, sys
from pathlib import Path
from evaluation.publication import Sources, publication
with publication(Path(sys.argv[1]), "aggregate", "killed", Sources()) as (stage, _):
    (stage / "partial").write_bytes(b"incomplete")
    os._exit(19)
"""
    killed = subprocess.run([sys.executable, "-c", code, str(archive)], cwd=BE)
    assert killed.returncode == 19
    parent = archive / "publications/aggregate"
    assert not (parent / "killed").exists()
    assert subprocess.run(command(archive, "aggregate", "killed"), cwd=BE).returncode != 0
    assert subprocess.run(command(archive, "aggregate", "fresh"), cwd=BE).returncode == 0


def test_invalid_input_after_first_run(archive):
    (archive / "runs/old/retrieval.jsonl").write_bytes(b"invalid")
    before = hashes(archive / "runs")
    result = subprocess.run(command(archive, "recalculate", "broken"), cwd=BE)
    assert result.returncode != 0
    assert not (archive / "publications/recalculate/broken").exists()
    assert hashes(archive / "runs") == before

@pytest.mark.parametrize("bad_version", [None, "unknown", LEGACY_RETRIEVAL_METRIC_VERSION])
def test_official_receipt_quarantines_entire_run(archive, bad_version):
    bad = archive / "runs/bad"
    shutil.copytree(archive / "runs/new", bad)
    row = {"query_id": "invalid-final", "recall@2": 0.5}
    if bad_version is not None:
        row["retrieval_metric_version"] = bad_version
    (bad / "retrieval.jsonl").write_text(json.dumps(row) + "\n")
    before = hashes(archive / "runs")
    result = subprocess.run(command(archive, "aggregate", "combined"), cwd=BE,
                            capture_output=True, text=True, check=True)
    final = archive / "publications/aggregate/combined"
    receipt = result.stdout.split("sha256=")[1].split()[0]
    verify(final, receipt)
    manifest = json.loads((final / "publication.json").read_bytes())
    assert manifest["metric_identity"] == {"new": {"recorded": RETRIEVAL_METRIC_VERSION}}
    assert manifest["scope"] == "official_export"
    for name in ("new", "bad"):
        for file in ("manifest.json", "retrieval.jsonl", "aggregate.json", "aggregate_metrics.json"):
            path = Path(name) / file
            assert manifest["sources"][str(archive / "runs" / path)] == before[path]
    for name in ("retrieval_results.csv", "qa_results.csv", "ablation_results.csv"):
        with (final / name).open() as handle:
            assert [row["run_id"] for row in csv.DictReader(handle)] == ["new"]
    assert list(json.loads((final / "aggregate_metrics.json").read_bytes())) == ["new"]
    assert hashes(archive / "runs") == before


def test_official_cli_reconciles_committed_evidence(archive):
    good = archive / "runs/new"

    def variant(name):
        return shutil.copytree(good, archive / "runs" / name)

    for filename in ("retrieval.jsonl", "qa.jsonl"):
        for suffix, data in (("missing", None), ("short", b""), ("extra", (good / filename).read_bytes() * 2),
                             ("malformed", b"{"), ("nonobject", b"[]"), ("blank", b"\n")):
            path = variant(f"{filename}-{suffix}") / filename
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
    for name in ("aggregate.json", "aggregate_metrics.json"):
        for value in (0, True, "1"):
            path = variant(f"{name}-{type(value).__name__}") / name
            payload = json.loads(path.read_bytes())
            path.write_text(json.dumps({**payload, "n_queries": value}))
    (variant("absent-status") / "run_status.json").unlink()
    for field, value in (("status", "INVALID"), ("n_completed", 0), ("n_questions", True),
                         ("n_errors", 1)):
        path = variant(field) / "run_status.json"
        path.write_text(json.dumps({**json.loads(path.read_bytes()), field: value}))

    # Timing is a runner diagnostic. The four official outputs consume no timing rows.
    (good / "timing.jsonl").write_bytes(b"not a timing row\n{}\n")
    before = hashes(archive / "runs")
    result = subprocess.run(command(archive, "aggregate", "strict"), cwd=BE, capture_output=True,
                            text=True, check=True)
    final = archive / "publications/aggregate/strict"
    verify(final, result.stdout.split("sha256=")[1].split()[0])
    receipt = json.loads((final / "publication.json").read_bytes())
    assert receipt["scope"] == "official_export" and set(receipt["metric_identity"]) == {"new"}
    assert str(good / "timing.jsonl") not in receipt["sources"]
    for name in ("retrieval_results.csv", "qa_results.csv", "ablation_results.csv"):
        with (final / name).open() as handle:
            assert [row["run_id"] for row in csv.DictReader(handle)] == ["new"]
    assert set(json.loads((final / "aggregate_metrics.json").read_bytes())) == {"new"}
    assert hashes(archive / "runs") == before


def test_cli_pairs_unique_query_ids_before_official_export(archive):
    from evaluation.status import RunStatus, write_status

    good = archive / "runs/new"
    write_status(good, RunStatus.SUCCESS, n_questions=2, n_completed=2)
    for name in ("aggregate.json", "aggregate_metrics.json"):
        path = good / name
        path.write_text(json.dumps({**json.loads(path.read_bytes()), "n_queries": 2}))

    def write_ids(run, name, ids):
        path = run / name
        template = json.loads(path.read_bytes().splitlines()[0])
        path.write_text("".join(json.dumps({**template, "query_id": q}) + "\n" for q in ids))

    write_ids(good, "retrieval.jsonl", ["a", "b"])
    write_ids(good, "qa.jsonl", ["b", "a"])
    for name, artifact, ids in (("mismatch", "qa.jsonl", ["a", "c"]),
                                ("duplicate-qa", "qa.jsonl", ["a", "a"]),
                                ("duplicate-retrieval", "retrieval.jsonl", ["b", "b"])):
        write_ids(shutil.copytree(good, archive / "runs" / name), artifact, ids)
    both = shutil.copytree(good, archive / "runs/both-duplicate")
    for artifact in ("qa.jsonl", "retrieval.jsonl"):
        write_ids(both, artifact, ["a", "a"])

    before = hashes(archive / "runs")
    result = subprocess.run(command(archive, "aggregate", "paired"), cwd=BE,
                            capture_output=True, text=True, check=True)
    final = archive / "publications/aggregate/paired"
    verify(final, result.stdout.split("sha256=")[1].split()[0])
    manifest = json.loads((final / "publication.json").read_bytes())
    assert manifest["scope"] == "official_export" and set(manifest["metric_identity"]) == {"new"}
    for name, expected in (("retrieval_results.csv", ["a", "b"]), ("qa_results.csv", ["b", "a"])):
        with (final / name).open() as handle:
            assert [(r["run_id"], r["query_id"]) for r in csv.DictReader(handle)] == [
                ("new", q) for q in expected]
    with (final / "ablation_results.csv").open() as handle:
        assert [r["run_id"] for r in csv.DictReader(handle)] == ["new"]
    assert set(json.loads((final / "aggregate_metrics.json").read_bytes())) == {"new"}
    assert hashes(archive / "runs") == before
