"""Ported score semantics without remote providers or real model calls."""
import pytest
from app.domains.retrieval import rerank as r

@pytest.mark.parametrize("score,kind,expected",[(0.2,r.SCORE_PROBABILITY,0.2),(8,r.SCORE_SCALE_0_10,0.8),(0,r.SCORE_LOGIT,0.5)])
def test_score_calibration(score,kind,expected):
    assert r.to_unit_interval(score,kind)==pytest.approx(expected)


def test_identity_is_not_applied_score(monkeypatch):
    monkeypatch.setattr(r,"get_reranker",lambda:r.IdentityReranker())
    ranks,status,_=r.rerank_texts_with_status("q",["a","b"],top_n=1)
    assert ranks==[(0,0.)] and status==r.RERANK_SKIPPED


@pytest.mark.parametrize("bad",[[],[(99,0.5)],[(0,0.5),(0,0.6)],[(0,float('nan'))]])
def test_invalid_reranker_outputs_do_not_become_evidence_scores(monkeypatch,bad):
    class Bad:
        def rerank(self,*a,**k): return bad
    monkeypatch.setattr(r,"get_reranker",lambda:Bad())
    ranks,status,_=r.rerank_texts_with_status("q",["a","b"],top_n=2)
    assert ranks==[(0,0.),(1,0.)] and status==r.RERANK_FALLBACK
