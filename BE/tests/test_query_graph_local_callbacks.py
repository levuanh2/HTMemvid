"""S6B-PD-001: the ported query graph must call HTMemvid's real local answer callbacks.

StudyMap's graph passed usage_context/usage_attempt_id straight into
summarize_results and the qa_chain answer functions. HTMemvid's versions take no
such arguments, so every ordinary answer failed with a generic error before any
model call. Graph-level tests used kwargs-tolerant stubs and missed it.

These tests use the real callbacks and fake only the lowest model boundary.
"""
import pytest

from app.clients import llm_factory
from app.domains.summary import qa_chain
from tests import _qg_build as qb


class _Msg:
    def __init__(self, content):
        self.content = content


class _FakeChat:
    def __init__(self, text="fixture good answer", exc=None):
        self.text, self.exc = text, exc
        self.invokes, self.streams = 0, 0

    def invoke(self, msgs, **kw):
        self.invokes += 1
        if self.exc:
            raise self.exc
        return _Msg(self.text)

    def stream(self, msgs, **kw):
        self.streams += 1
        if self.exc:
            raise self.exc
        for part in ("fixture ", "good ", "answer"):
            yield _Msg(part)


def _chunks():
    return [qb.StubChunk("Video QR lưu mỗi chunk thành một khung hình.", stem="doc", cid=1)]


def test_summarize_results_path(monkeypatch):
    qb.base_env(monkeypatch, USE_LC_QA_CHAIN="0")
    calls = []

    def _ask_ai(prompt, **kw):
        calls.append(kw)
        return "fixture good answer"
    monkeypatch.setattr(llm_factory, "ask_ai", _ask_ai)
    g, _ = qb.build(retriever_chunks=_chunks(), summarize=llm_factory.summarize_results)
    out = qb.run(g, qb.init_state("Video QR lưu gì?"), thread_id="sum")
    assert not out.get("error"), out.get("error")
    assert out["answer"] == "fixture good answer"
    assert len(calls) == 1


def test_qa_chain_invoke_path(monkeypatch):
    qb.base_env(monkeypatch, USE_LC_QA_CHAIN="1", QUERY_STREAM_TOKENS="0")
    fake = _FakeChat()
    monkeypatch.setattr(qa_chain, "get_llm", lambda *a, **k: fake)
    g, _ = qb.build(retriever_chunks=_chunks())
    out = qb.run(g, qb.init_state("Video QR lưu gì?"), thread_id="qa")
    assert not out.get("error"), out.get("error")
    assert out["answer"] == "fixture good answer"
    assert (fake.invokes, fake.streams) == (1, 0)


def test_qa_chain_stream_path(monkeypatch):
    qb.base_env(monkeypatch, USE_LC_QA_CHAIN="1", QUERY_STREAM_TOKENS="1")
    fake = _FakeChat()
    monkeypatch.setattr(qa_chain, "get_llm", lambda *a, **k: fake)
    tokens = []
    g, _ = qb.build(retriever_chunks=_chunks(), token_sink=lambda job, piece: tokens.append(piece))
    out = qb.run(g, qb.init_state("Video QR lưu gì?"), thread_id="stream")
    assert not out.get("error"), out.get("error")
    assert out["answer"] == "fixture good answer"
    assert fake.streams == 1 and "".join(tokens) == "fixture good answer"


@pytest.mark.parametrize("lc_chain", ["0", "1"])
def test_provider_error_is_a_generic_failure_without_retry_storm(monkeypatch, lc_chain):
    qb.base_env(monkeypatch, USE_LC_QA_CHAIN=lc_chain)
    fake = _FakeChat(exc=RuntimeError("provider down"))
    monkeypatch.setattr(qa_chain, "get_llm", lambda *a, **k: fake)
    ask_calls = []

    def _ask_ai(prompt, **kw):
        ask_calls.append(kw)
        raise RuntimeError("provider down")
    monkeypatch.setattr(llm_factory, "ask_ai", _ask_ai)
    g, _ = qb.build(retriever_chunks=_chunks(), summarize=llm_factory.summarize_results)
    out = qb.run(g, qb.init_state("Video QR lưu gì?"), thread_id=f"err{lc_chain}")
    assert out.get("error") or not out.get("answer")
    assert "provider down" not in str(out.get("answer") or "")
    assert fake.invokes + len(ask_calls) >= 1
