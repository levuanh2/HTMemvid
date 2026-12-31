import math

import pytest

from evaluation.independent_qa.metrics_v2_reference import METRIC_VERSION, retrieval_metrics
from tests._codex_offline import codex_offline_network  # noqa: F401


def test_relevant_duplicate_does_not_create_additional_credit():
    metrics = retrieval_metrics([7, 7, 7], {7}, 3)
    assert metrics["precision@3"] == pytest.approx(1 / 3)
    assert metrics["recall@3"] == 1.
    assert metrics["mrr"] == 1.
    assert metrics["ndcg@3"] == 1.
    assert metrics["f1@3"] == .5
    assert metrics["metric_version"] == METRIC_VERSION


def test_duplicates_consume_original_rank_slots_without_compaction():
    metrics = retrieval_metrics([9, 7, 7, 8], {7, 8}, 4)
    assert metrics["precision@4"] == .5 and metrics["recall@4"] == 1.
    assert metrics["mrr"] == .5
    expected = (1 / math.log2(3) + 1 / math.log2(5)) / (1 + 1 / math.log2(3))
    assert metrics["ndcg@4"] == pytest.approx(expected)
    assert metrics["f1@4"] == pytest.approx(2 / 3)


@pytest.mark.parametrize("ranked,gold,k", [([9, 7, 8], {7, 8}, 3), ([], set(), 0), ([1], {1, 2}, 6)])
def test_unique_id_results_preserve_legacy_numbers(ranked, gold, k):
    from evaluation import metrics as production
    proposed = retrieval_metrics(ranked, gold, k)
    historical = getattr(production, "LEGACY_RETRIEVAL_METRIC_VERSION", None)
    kwargs = {"metric_version": historical} if historical is not None else {}
    legacy = production.retrieval_metrics(ranked, gold, k, **kwargs)
    # This is comparison with v1's numbers, not a comparison of version labels.
    for key in (f"precision@{k}", f"recall@{k}", "mrr", f"ndcg@{k}", "n_relevant"):
        assert proposed[key] == pytest.approx(legacy[key])


@pytest.mark.parametrize("ranked", [[7] * 10, [9, 7, 7, 8, 8], []])
def test_all_metrics_remain_bounded(ranked):
    metrics = retrieval_metrics(ranked, {7, 8}, 5)
    assert all(0 <= metrics[key] <= 1 for key in ("precision@5", "recall@5", "mrr", "ndcg@5", "f1@5"))
