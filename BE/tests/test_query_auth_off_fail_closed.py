"""D3: with auth off, /query fails closed unless the benchmark-only flag is set.

Baseline 9c157f68 searched the whole corpus with auth off. That path now exists only
behind QUERY_LEGACY_WHOLE_CORPUS=1, for the paired legacy/modular benchmark.
"""
import pytest

from app.domains.auth import query_scope as qs
from tests import _qg_build as qb


@pytest.fixture
def flag(monkeypatch):
    def set_(value):
        if value is None:
            monkeypatch.delenv("QUERY_LEGACY_WHOLE_CORPUS", raising=False)
        else:
            monkeypatch.setenv("QUERY_LEGACY_WHOLE_CORPUS", value)
    return set_


def test_default_auth_off_fails_closed(flag):
    flag(None)
    assert qs.check_state_scope({"cache_scope": "public"}, auth_required=False) == (None, qs.SCOPE_MISSING)


def test_benchmark_flag_allows_whole_corpus(flag):
    flag("1")
    assert qs.check_state_scope({"cache_scope": "public"}, auth_required=False) == (None, None)


@pytest.mark.parametrize("state,auth", [
    ({"cache_scope": "user-1"}, False),   # keyed to a user
    ({"cache_scope": "public"}, True),    # auth enforced
])
def test_flag_never_opens_user_or_enforced_paths(flag, state, auth):
    flag("1")
    assert qs.check_state_scope(state, auth_required=auth) == (None, qs.SCOPE_MISSING)


def test_graph_refuses_before_generation_without_flag(monkeypatch):
    qb.base_env(monkeypatch)
    monkeypatch.delenv("QUERY_LEGACY_WHOLE_CORPUS", raising=False)
    calls = []
    g, _ = qb.build(summarize=lambda *a, **k: calls.append(1) or "should not run")
    out = qb.run(g, qb.init_state("Video QR lưu gì?"), thread_id="d3")
    assert calls == []
    assert out.get("error") or out.get("answer") != "should not run"
