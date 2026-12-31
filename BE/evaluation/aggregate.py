from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from evaluation.publication import Sources, publication
from evaluation.metrics import validate_retrieval_metric_version


def aggregate(reports_root: Path, version: str | None = None) -> Path:
    root = Path(reports_root)
    sources = Sources()
    with publication(root, "aggregate", version, sources) as (stage, final):
        _write_results(root, stage, sources)
    return final


def _official_run(run_dir, sources):
    def document(name):
        value = json.loads(sources.read(run_dir / name))
        if not isinstance(value, dict):
            raise ValueError(f"{name}: expected object")
        return value

    status = document("run_status.json")
    count = status.get("n_questions")
    if (status.get("status") != "SUCCESS" or type(count) is not int or count < 0
            or type(status.get("n_completed")) is not int or status["n_completed"] != count
            or type(status.get("n_errors")) is not int or status["n_errors"] != 0):
        raise ValueError("incomplete SUCCESS record")
    manifest = document("manifest.json")
    version = validate_retrieval_metric_version(manifest.get("retrieval_metric_version"))
    config = manifest["config"]
    if not isinstance(config, dict) or not isinstance(config.get("experiment_id"), str):
        raise ValueError("invalid experiment config")
    for name in ("aggregate.json", "aggregate_metrics.json"):
        metrics = document(name)
        if (metrics.get("retrieval_metric_version") != version
                or type(metrics.get("n_queries")) is not int or metrics["n_queries"] != count):
            raise ValueError(f"{name}: inconsistent metric version or count")

    def read_rows(name):
        lines = sources.read(run_dir / name).splitlines()
        if len(lines) != count:
            raise ValueError(f"{name}: inconsistent row count")
        rows = [json.loads(line) for line in lines]
        if any(not isinstance(row, dict) or not isinstance(row.get("query_id"), str)
               or not row["query_id"] for row in rows):
            raise ValueError(f"{name}: invalid row")
        ids = {row["query_id"] for row in rows}
        if len(ids) != count:
            raise ValueError(f"{name}: duplicate query ID")
        return rows, ids

    retrieval, retrieval_ids = read_rows("retrieval.jsonl")
    qa, qa_ids = read_rows("qa.jsonl")
    if retrieval_ids != qa_ids:
        raise ValueError("retrieval and QA query IDs differ")
    if any(row.get("retrieval_metric_version") != version for row in retrieval):
        raise ValueError("unverified retrieval row metric version")
    return config, version, metrics, retrieval, qa


def _write_results(root, result_dir, sources):
    retrieval, qa, ablations, aggregate_metrics = [], [], [], {}
    bo_qua: list[str] = []
    for run_dir in sorted((root / "runs").glob("*")):
        if not run_dir.is_dir():
            continue
        try:
            cfg, metric_version, metrics, run_rows, qa_rows = _official_run(run_dir, sources)
        except (OSError, ValueError, KeyError) as exc:
            bo_qua.append(f"{run_dir.name} ({exc})")
            continue
        experiment = cfg["experiment_id"]
        sources.metrics[run_dir.name] = {"recorded": metric_version}
        retrieval.extend({**row, "run_id": run_dir.name, "experiment_id": experiment}
                         for row in run_rows)
        for row in qa_rows:
            qa.append({**row, "run_id": run_dir.name, "experiment_id": experiment})
        aggregate_metrics[run_dir.name] = {"experiment_id": experiment, "retrieval_metric_version": metric_version,
                                           "metrics": metrics}
        ablations.append({"run_id": run_dir.name, "experiment_id": experiment,
                          "retrieval_metric_version": metric_version,
                          "representation_id": cfg.get("representation_id")})
    def write_csv(name, rows):
        path = result_dir / name
        fields = sorted({k for row in rows for k in row})
        with path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader(); writer.writerows(rows)
    write_csv("retrieval_results.csv", retrieval)
    write_csv("qa_results.csv", qa)
    write_csv("ablation_results.csv", ablations)
    (result_dir / "aggregate_metrics.json").write_text(json.dumps(aggregate_metrics, indent=2), encoding="utf-8")
    # Kêu ra thay vì bỏ qua im lặng: người đọc bảng phải biết có run nào không được tính.
    if bo_qua:
        print("[aggregate] BỎ QUA %d run dở dang: %s" % (len(bo_qua), "; ".join(bo_qua)))



if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("reports_root", type=Path, nargs="?", default=Path("reports/evaluation"))
    p.add_argument("--version")
    args = p.parse_args()
    print(aggregate(args.reports_root, args.version))
