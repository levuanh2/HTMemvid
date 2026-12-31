"""Recompute retrieval F1@K from per-question result rows."""
from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path

from evaluation.metrics import (
    bootstrap_ci,
    validate_retrieval_metric_version,
)


def summarize_csv(path: Path, *, k: int = 6, seed: int = 20260811,
                  samples: int = 2000) -> list[dict]:
    groups: dict[tuple[str, str], list[tuple[float, float, float]]] = defaultdict(list)
    versions: dict[tuple[str, str], str | None] = {}
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if not row["experiment_id"].endswith("_R1"):
                continue
            key = (row["experiment_id"], row["run_id"])
            version = row.get("retrieval_metric_version") or None
            if version is not None:
                validate_retrieval_metric_version(version)
            if key in versions and versions[key] != version:
                raise ValueError("one run cannot mix retrieval metric versions")
            versions[key] = version
            if int(row["n_relevant"]) <= 0:
                continue
            p, r = float(row[f"precision@{k}"]), float(row[f"recall@{k}"])
            f1 = 2 * p * r / (p + r) if p + r else 0.0
            groups[key].append((p, r, f1))
    output = []
    for (experiment, run_id), values in sorted(groups.items()):
        mean_p = statistics.fmean(x[0] for x in values)
        mean_r = statistics.fmean(x[1] for x in values)
        f1_values = [x[2] for x in values]
        output.append({"experiment_id": experiment, "run_id": run_id, "n_scored": len(values),
                       "retrieval_metric_version": versions[(experiment, run_id)],
                       f"macro_f1@{k}": statistics.fmean(f1_values),
                       f"harmonic_of_means@{k}": 2 * mean_p * mean_r / (mean_p + mean_r) if mean_p + mean_r else 0.0,
                       "ci95_bootstrap": bootstrap_ci(f1_values, seed=seed, samples=samples)})
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--k", type=int, default=6)
    args = parser.parse_args(argv)
    print(json.dumps(summarize_csv(args.csv, k=args.k), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
