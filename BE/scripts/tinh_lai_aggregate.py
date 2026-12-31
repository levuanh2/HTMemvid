"""Recalculate derived retrieval reports. Sources stay byte-identical.

Use --ghi to publish below reports-root/publications/recalculate. An explicit
--version is single use, including interrupted attempts. Retry with a new version.
"""

from __future__ import annotations

from contextlib import nullcontext
import argparse
import json
import sys
from pathlib import Path


def nhan_vang_theo_query(dataset_dir: Path, representation_id: str | None, sources) -> dict[str, int]:
    """query_id -> số chunk vàng, theo ĐÚNG cách `runner.py` dựng `relevant_ids`."""
    def doc(p: Path):
        if not p.exists():
            return []
        return sources.rows(p)

    qrels: dict[str, set[int]] = {}
    for r in doc(dataset_dir / "representation_qrels.jsonl"):
        if r.get("representation_id") == representation_id:
            qrels.setdefault(r["query_id"], set()).add(int(r["chunk_id"]))

    out: dict[str, int] = {}
    for q in doc(dataset_dir / "queries.jsonl"):
        qid = q["query_id"]
        # Cùng thứ tự ưu tiên với runner: qrel theo representation TRƯỚC, không có
        # thì rơi về gold_evidence_chunk_ids của canonical.
        ids = qrels.get(qid) or set(map(int, q.get("gold_evidence_chunk_ids") or []))
        out[qid] = len(ids)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--reports-root", type=Path, default=Path("reports/evaluation"))
    ap.add_argument("--dataset", type=Path, default=Path("reports/evaluation/datasets/corpus_v1"))
    ap.add_argument("--ghi", action="store_true", help="xuất phiên bản mới (mặc định chỉ xem)")
    ap.add_argument("--version")
    args = ap.parse_args(argv)

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from evaluation.metrics import (LEGACY_RETRIEVAL_METRIC_VERSION, bootstrap_ci,
                                    summarize, validate_retrieval_metric_version)
    from evaluation.publication import Sources, publication

    sources = Sources()
    target = (publication(args.reports_root, "recalculate", args.version, sources)
              if args.ghi else nullcontext((None, None)))

    with target as (stage, _):
        runs = sorted((args.reports_root / "runs").glob("*"))
        for run_dir in runs:
            ret = run_dir / "retrieval.jsonl"
            man = run_dir / "manifest.json"
            if not (ret.is_file() and man.is_file()):
                continue
            manifest = json.loads(sources.read(man))
            cfg = manifest["config"]
            metric = validate_retrieval_metric_version(
                manifest.get("retrieval_metric_version", LEGACY_RETRIEVAL_METRIC_VERSION))
            sources.metrics[run_dir.name] = {"recorded": manifest.get("retrieval_metric_version")}
            seed = int(cfg.get("seed") or 20260811)
            so_nhan = nhan_vang_theo_query(args.dataset, cfg.get("representation_id"), sources)

            rows = sources.rows(ret)
            for r in rows:
                if r.get("retrieval_metric_version", metric) != metric:
                    raise ValueError(f"{run_dir.name}: row metric version differs from manifest")
                r["n_relevant"] = int(r.get("n_relevant", so_nhan.get(r["query_id"], 0)))
            cham = [r for r in rows if r["n_relevant"] > 0]
            bo = [r["query_id"] for r in rows if r["n_relevant"] == 0]

            agg = {"n_queries": len(rows), "n_scored": len(cham), "n_no_gold": len(bo),
                   "no_gold_query_ids": bo}
            for key in (cham[0].keys() - {"query_id", "n_relevant", "retrieval_metric_version"}) if cham else []:
                vals = [r[key] for r in cham]
                agg[key] = {**summarize(vals), "ci95_bootstrap": bootstrap_ci(vals, seed=seed)}

            cu = run_dir / "aggregate_metrics.json"
            truoc = None
            if cu.is_file():
                j = json.loads(sources.read(cu))
                k = next((x for x in j if x.startswith("recall@")), None)
                truoc = (j.get(k) or {}).get("mean") if k else None
            k2 = next((x for x in agg if x.startswith("recall@")), None)
            sau = (agg.get(k2) or {}).get("mean") if k2 else None
            print(f"{run_dir.name}  {cfg['experiment_id']:20s} n={len(rows)} chấm={len(cham)} "
                  f"bỏ={len(bo)}  recall {truoc if truoc is None else round(truoc, 4)} "
                  f"-> {sau if sau is None else round(sau, 4)}")

            if args.ghi:
                derived = stage / run_dir.name
                derived.mkdir()
                (derived / ret.name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                               encoding="utf-8")
                (derived / cu.name).write_text(json.dumps(agg, indent=2, ensure_ascii=False), encoding="utf-8")
    if not args.ghi:
        print("\nChạy lại với --ghi để xuất phiên bản mới.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
