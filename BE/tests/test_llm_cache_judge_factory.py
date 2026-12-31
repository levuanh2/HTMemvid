"""S6-PD-001: judge_reuse must reach HTMemvid's real local factory boundary.

Patches only `llm_factory._ollama_chat_llm` (no model, no network) so the call goes
through the actual `get_llm` signature, not a mocked `judge_reuse`/`get_llm`.
"""
import time

import pytest

from app.clients import llm_factory
from app.domains.cache import llm_cache


class _FakeLLM:
    def __init__(self, reply=None, delay=0.0, exc=None):
        self.reply, self.delay, self.exc, self.calls = reply, delay, exc, 0

    def invoke(self, prompt):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.reply


@pytest.fixture
def live_judge(monkeypatch):
    monkeypatch.delenv("SKIP_MODEL_LOAD", raising=False)

    def install(fake):
        factory_calls = []

        def _chat(*args, **kwargs):
            factory_calls.append((args, kwargs))
            return fake
        monkeypatch.setattr(llm_factory, "_ollama_chat_llm", _chat)
        return factory_calls
    return install


def test_positive_verdict_reaches_factory_and_allows_reuse(live_judge):
    fake = _FakeLLM(reply='{"same_intent": true, "safe_to_reuse": true}')
    calls = live_judge(fake)
    errors = llm_cache.METRICS["judge_errors"]
    assert llm_cache.judge_reuse("video QR là gì", "video QR là gì vậy") is True
    assert len(calls) == 1 and fake.calls == 1
    assert llm_cache.METRICS["judge_errors"] == errors


def test_usage_context_argument_does_not_break_local_factory(live_judge):
    fake = _FakeLLM(reply='{"same_intent": true, "safe_to_reuse": true}')
    live_judge(fake)
    assert llm_cache.judge_reuse("a", "b", usage_context=object()) is True


def test_negative_verdict_denies(live_judge):
    fake = _FakeLLM(reply='{"same_intent": true, "safe_to_reuse": false}')
    live_judge(fake)
    assert llm_cache.judge_reuse("a", "b") is False
    assert fake.calls == 1


def test_error_and_timeout_fail_safe(live_judge, monkeypatch):
    live_judge(_FakeLLM(exc=RuntimeError("boom")))
    assert llm_cache.judge_reuse("a", "b") is False
    monkeypatch.setattr(llm_cache, "_JUDGE_TIMEOUT_SEC", 0.05)
    live_judge(_FakeLLM(reply='{"same_intent": true, "safe_to_reuse": true}', delay=0.3))
    assert llm_cache.judge_reuse("a", "b") is False


# S6-PD-002: the judge deadline bounds the request's wait, not just the verdict.

class _GateLLM:
    """Controllable transport: blocks until released, then returns a positive verdict."""

    def __init__(self):
        import threading
        self.release = threading.Event()
        self.finished = threading.Event()
        self.calls = 0

    def invoke(self, prompt):
        self.calls += 1
        try:
            self.release.wait(5)
            return '{"same_intent": true, "safe_to_reuse": true}'
        finally:
            self.finished.set()


def test_timeout_bounds_wall_time_and_passes_transport_timeout(live_judge, monkeypatch):
    monkeypatch.setattr(llm_cache, "_JUDGE_TIMEOUT_SEC", 0.05)
    fake = _GateLLM()
    calls = live_judge(fake)
    t0 = time.monotonic()
    assert llm_cache.judge_reuse("a", "b") is False
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"judge waited {elapsed:.3f}s past a 0.05s deadline"
    assert calls[0][1].get("timeout") == 0.05, "transport must carry the judge timeout"
    fake.release.set()
    assert fake.finished.wait(2), "abandoned worker must finish on its own"


def _wait_for_free_slots(limit=3.0):
    end = time.monotonic() + limit
    while llm_cache._judge_slots._value < llm_cache._JUDGE_MAX_INFLIGHT and time.monotonic() < end:
        time.sleep(0.01)
    assert llm_cache._judge_slots._value == llm_cache._JUDGE_MAX_INFLIGHT


def test_stalled_calls_cannot_pile_up_and_next_request_recovers(live_judge, monkeypatch):
    _wait_for_free_slots()  # late workers from earlier tests end on their own
    monkeypatch.setattr(llm_cache, "_JUDGE_TIMEOUT_SEC", 0.05)
    stalled = [_GateLLM() for _ in range(llm_cache._JUDGE_MAX_INFLIGHT)]
    for fake in stalled:
        live_judge(fake)
        assert llm_cache.judge_reuse("a", "b") is False
    # Every slot is held by a stalled worker: the next judge is skipped at once.
    busy = llm_cache.METRICS["judge_busy"]
    spare = _FakeLLM(reply='{"same_intent": true, "safe_to_reuse": true}')
    live_judge(spare)
    t0 = time.monotonic()
    assert llm_cache.judge_reuse("a", "b") is False
    assert time.monotonic() - t0 < 0.05
    assert spare.calls == 0 and llm_cache.METRICS["judge_busy"] == busy + 1
    # Once the stalled workers end, a normal judge works again.
    for fake in stalled:
        fake.release.set()
        assert fake.finished.wait(2)
    _wait_for_free_slots()
    monkeypatch.setattr(llm_cache, "_JUDGE_TIMEOUT_SEC", 1.0)
    assert llm_cache.judge_reuse("a", "b") is True
    assert spare.calls == 1


def test_real_local_client_gets_finite_transport_timeout():
    """S6-PD-002: the timeout must reach the installed ChatOllama's HTTP clients.

    Constructs the real client only (no network, no inference)."""
    pytest.importorskip("langchain_ollama")
    llm = llm_factory.get_llm("chat", timeout=0.05)
    sync_t = llm._client._client.timeout
    async_t = llm._async_client._client.timeout
    for t in (sync_t, async_t):
        assert t.connect == 0.05 and t.read == 0.05
    no_t = llm_factory.get_llm("chat")
    assert no_t._client._client.timeout.read != 0.05


def test_stalled_local_server_releases_worker(monkeypatch):
    """S6-PD-002: with the real client against a local server that never answers,
    the request returns at the deadline and the worker ends on the transport timeout."""
    pytest.importorskip("langchain_ollama")
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    held = []
    stop = threading.Event()

    def _accept():
        srv.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
                held.append(conn)  # read nothing, answer nothing
            except OSError:
                continue
    t = threading.Thread(target=_accept, daemon=True)
    t.start()
    try:
        _wait_for_free_slots()
        monkeypatch.delenv("SKIP_MODEL_LOAD", raising=False)
        monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{srv.getsockname()[1]}")
        monkeypatch.setattr(llm_cache, "_JUDGE_TIMEOUT_SEC", 0.2)
        t0 = time.monotonic()
        assert llm_cache.judge_reuse("a", "b") is False
        assert time.monotonic() - t0 < 1.0
        _wait_for_free_slots(limit=3.0)  # worker freed by the transport timeout
    finally:
        stop.set()
        for c in held:
            c.close()
        srv.close()
