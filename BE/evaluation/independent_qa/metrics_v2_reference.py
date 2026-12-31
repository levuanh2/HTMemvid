"""Proposed duplicate-ID metric semantics; not wired into historical runner outputs."""
import math

METRIC_VERSION = "unique-credit-original-ranks-v2-proposal"


def retrieval_metrics(ranked_ids, relevant_ids, k):
    if type(k) is not int or k < 0:
        raise ValueError("k must be a nonnegative integer")
    relevant = set(relevant_ids)
    seen = set()
    hits = []
    for identifier in ranked_ids[:k]:
        hits.append(int(identifier in relevant and identifier not in seen))
        seen.add(identifier)
    credit = sum(hits)
    p = credit / k if k else 0.
    r = credit / len(relevant) if relevant else 0.
    rr = next((1 / position for position, hit in enumerate(hits, 1) if hit), 0.)
    dcg = sum(hit / math.log2(position + 1) for position, hit in enumerate(hits, 1))
    idcg = sum(1 / math.log2(position + 1) for position in range(1, min(len(relevant), k) + 1))
    return {"metric_version": METRIC_VERSION, f"precision@{k}": p, f"recall@{k}": r,
            "mrr": rr, f"ndcg@{k}": dcg / idcg if idcg else 0.,
            f"f1@{k}": 2 * p * r / (p + r) if p + r else 0., "n_relevant": len(relevant)}
