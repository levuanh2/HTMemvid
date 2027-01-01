"""Ported from StudyMap d8b3e0d2 (HTMemvid has no documents API: the three
soft-delete route tests are replaced by test_generation_that_spans_a_delete_cannot_write_its_answer).

Round 3 PR-R3-07: cache generation / epoch for the answer (L1 + Redis L2) and
retrieval caches.

Each test that guards a fix says so in its docstring ("Guards"). Those fail on the base
commit (checked by reverting app/ to the base and re-running; see
docs/research/modular-rag/round3/CACHE-CONSISTENCY.md).

"Redis on" uses the local Redis named by REDIS_URL (db 5 in env5.sh) under a random
namespace, and is skipped when that Redis is not reachable. "Redis off" runs with no
Redis client at all. Redis stays disabled in production config; nothing here enables it.
"""
from __future__ import annotations

import json
import os
import threading
import uuid

import numpy as np
import pytest

from app.clients import redis_client
from app.domains.cache import llm_cache
from tests._qg_build import StubRetriever, base_env, build, run, user_state

def _chunk(text, stem="doc", cid=1):
    """A real RetrievedChunk: the Redis retrieval cache serialises dataclasses (a stub
    object makes retrieval_put raise and mark Redis unavailable, hiding the L2 path)."""
    from app.domains.retrieval.hybrid import RetrievedChunk
    return RetrievedChunk(chunk_id=cid, text=text, video_stem=stem)


_VAL = {"payload": {"answer": "answer from doc"}, "status": 200,
        "evaluation_provenance": {"chunk_ids": [1]}}


def _local_redis():
    url = (os.getenv("REDIS_URL") or "").strip()
    if not url.startswith("redis://localhost") and not url.startswith("redis://127.0.0.1"):
        return None
    try:
        import redis
        c = redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=0.5,
                           decode_responses=True)
        c.ping()
        return c
    except Exception:
        return None


@pytest.fixture(params=["redis_off", "redis_on"])
def backend(request, monkeypatch, tmp_path):
    """Isolated index files, empty L1, fresh epochs, and Redis on or off."""
    import app.main as main

    idx, mem = tmp_path / "index", tmp_path / "memory"
    idx.mkdir()
    mem.mkdir()
    (idx / "index.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("INDEX_DIR", str(idx))
    monkeypatch.setenv("MEMORY_DIR", str(mem))
    monkeypatch.setattr(llm_cache, "encode_query_cached",
                        lambda q: np.ones(8, dtype=np.float32))
    monkeypatch.setattr(llm_cache, "_NS", f"r3t{uuid.uuid4().hex[:10]}")
    # raising=False: the same fixture runs against the base commit for the guard check.
    monkeypatch.setattr(llm_cache, "_local_global_epoch", 0, raising=False)
    monkeypatch.setattr(llm_cache, "_local_scope_epochs", {}, raising=False)
    monkeypatch.setattr(llm_cache, "_local_busy", 0, raising=False)
    client = None
    if request.param == "redis_on":
        client = _local_redis()
        if client is None:
            pytest.skip("local Redis (REDIS_URL) not reachable")
        redis_client.reset_for_tests(client)
    else:
        monkeypatch.setenv("REDIS_URL", "")
        redis_client.reset_for_tests(None)
    main._query_cache.clear()
    yield main, client
    main._query_cache.clear()
    if client is not None:
        for k in client.scan_iter(match=f"{llm_cache._NS}:*"):
            client.delete(k)
    redis_client.reset_for_tests(None)


def _key(main, q="what is in the doc", scope="public", sources=("doc",)):
    return main._make_query_cache_key(q, list(sources), False, None, scope)


def _GLOBAL_EPOCH():
    # Spelled out (not an llm_cache helper) so the guard tests also run on older commits:
    # the plain counter of 1489a5df, and the epoch hash (`g` field) since the ABA fix.
    return f"{llm_cache._NS}:{llm_cache._ENV}:epoch:global"


def _EPOCH_STATE():
    return f"{llm_cache._NS}:{llm_cache._ENV}:epoch:state"


def _BUSY():
    return f"{llm_cache._NS}:{llm_cache._ENV}:epoch:busy"


def _other_worker_bump(client):
    """What another worker's `invalidate_query_caches` does to the shared counters."""
    client.incr(_GLOBAL_EPOCH())
    client.hincrby(_EPOCH_STATE(), "g", 1)


def _l2_entries(client):
    return [k for k in client.scan_iter(match=f"{llm_cache._NS}:*:sc:*:e:*")]


def _ret_entries(client):
    return [k for k in client.scan_iter(match=f"{llm_cache._NS}:*:ret:*")]


# --------------------------------------------------------------------- epoch API
def test_epoch_moves_on_bump_and_is_none_inside_a_change_window(backend):
    main, client = backend
    e0 = llm_cache.read_epoch("public")
    assert e0 and e0.startswith("r" if client else "l")
    llm_cache.bump_epoch()
    e1 = llm_cache.read_epoch("public")
    assert e1 != e0
    llm_cache.begin_invalidation()
    try:
        assert llm_cache.read_epoch("public") is None
        assert llm_cache.data_version("public") is None
        assert json.loads(_key(main))["epoch"] is None
    finally:
        llm_cache.end_invalidation()
    assert llm_cache.read_epoch("public") not in (None, e0, e1)


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_invalidate_all_never_resets_an_epoch(backend):
    """Guards: a reset counter would make a token read before the bump current again.

    Since CACHE-RACE-01 `invalidate_all` also bumps the corpus epoch (it is a fence), so
    the token moves; what must hold is that it only moves FORWARD under the same nonce,
    never back to a token handed out before."""
    main, client = backend
    first = llm_cache.read_epoch("public")
    main.invalidate_query_caches("test")
    before = llm_cache.read_epoch("public")
    assert before and before.startswith("r")
    llm_cache.invalidate_all()
    after = llm_cache.read_epoch("public")
    nonce_b, g_b, _ = before.split(".")
    nonce_a, g_a, _ = after.split(".")
    assert nonce_a == nonce_b, "epoch state hash was reset (new nonce)"
    assert int(g_a) == int(g_b) + 1
    assert after not in (first, before)


# ----------------------------------------------------- invalidation by epoch alone
def test_epoch_bump_alone_invalidates_answer_and_retrieval_caches(backend, monkeypatch):
    """Guards: the Redis bucket and retrieval key had no generation, so an entry written
    before a soft delete stayed reachable whenever the key scan did not remove it."""
    main, client = backend
    key = _key(main)
    main._set_cached_query(key, _VAL)
    from app.domains.retrieval.hybrid import RetrievedChunk
    chunks = [RetrievedChunk(chunk_id=1, text="text of doc", video_stem="doc")]
    llm_cache.retrieval_put("what", ["doc"], 4, None, None, chunks, "public")
    assert main._get_cached_query(key) is not None
    if client is not None:
        assert _l2_entries(client) and _ret_entries(client)
        assert llm_cache.retrieval_get("what", ["doc"], 4, None, None, "public") == chunks

    monkeypatch.setattr(llm_cache, "invalidate_all", lambda: 0)   # no key scan
    main.invalidate_query_caches("document_soft_delete")

    fresh = _key(main)
    assert fresh != key
    assert main._get_cached_query(fresh) is None
    assert main._get_cached_query(key) is None
    assert llm_cache.semantic_lookup(fresh) is None
    assert llm_cache.retrieval_get("what", ["doc"], 4, None, None, "public") is None


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_l2_write_that_races_an_invalidation_is_never_served(backend, monkeypatch):
    """Guards (Round 2 ceiling): `_set_cached_query` checked the generation, then a delete
    ran, then `semantic_store` wrote the pre-delete answer into the live bucket."""
    main, client = backend
    monkeypatch.setattr(llm_cache, "invalidate_all", lambda: 0)
    fired = []

    def encode_then_delete(q):
        # semantic_store embeds right before writing: the delete lands in between.
        if not fired:
            fired.append(1)
            main.invalidate_query_caches("document_soft_delete")
        return np.ones(8, dtype=np.float32)

    monkeypatch.setattr(llm_cache, "encode_query_cached", encode_then_delete)
    key = _key(main)
    main._set_cached_query(key, _VAL)
    assert fired
    assert llm_cache.semantic_lookup(_key(main)) is None
    assert _l2_entries(client) == []


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_delete_in_another_worker_invalidates_this_workers_l1(backend):
    """Guards: the generation was per process; with Redis on, another worker's delete
    bumps the shared epoch, so this worker's L1 entry and in-flight write are stale."""
    main, client = backend
    done = _key(main, "done question")
    main._set_cached_query(done, _VAL)
    in_flight = _key(main, "running question")
    assert main._get_cached_query(done) is not None

    _other_worker_bump(client)        # worker B: invalidate_query_caches

    assert main._get_cached_query(done) is None
    main._set_cached_query(in_flight, _VAL)
    assert in_flight not in main._query_cache
    assert llm_cache.semantic_lookup(_key(main, "running question")) is None


@pytest.mark.parametrize("backend", ["redis_off"], indirect=True)
def test_checkpoint_key_from_before_a_restart_is_not_current(backend, monkeypatch):
    """Guards: after a restart the process generation is 0 again, so a paused job's key
    (gen 0, same index files after a soft delete) looked current and could be written."""
    main, client = backend
    monkeypatch.setattr(main, "_query_cache_gen", 0)
    old = _key(main)
    main.invalidate_query_caches("document_soft_delete")
    # restart: new process, generation and local counters back at 0
    monkeypatch.setattr(main, "_query_cache_gen", 0)
    monkeypatch.setattr(llm_cache, "_local_global_epoch", 0, raising=False)
    monkeypatch.setattr(llm_cache, "_EPOCH_BOOT", "newboot1", raising=False)
    assert not main._cache_key_is_current(old)
    main._set_cached_query(old, _VAL)
    assert old not in main._query_cache


def test_cross_user_isolation_still_holds(backend):
    main, client = backend
    ka, kb = _key(main, scope="user-A"), _key(main, scope="user-B")
    assert ka != kb
    main._set_cached_query(ka, _VAL)
    assert main._get_cached_query(ka) is not None
    assert main._get_cached_query(kb) is None
    assert llm_cache.semantic_lookup(kb) is None
    main._set_cached_query(kb, {**_VAL, "payload": {"answer": "B's answer"}})

    assert main._get_cached_query(ka) == _VAL      # B's write did not touch A's entry
    assert main._get_cached_query(kb)["payload"]["answer"] == "B's answer"


def test_scope_epoch_bump_invalidates_both_scopes_through_the_corpus_epoch(backend):
    main, _client = backend
    main._set_cached_query(_key(main, scope="user-A"), _VAL)
    main._set_cached_query(_key(main, scope="user-B"), _VAL)
    tb = llm_cache.read_epoch("user-B")
    llm_cache.bump_epoch("user-A")      # a change in A's scope; the corpus epoch moves too
    assert llm_cache.read_epoch("user-A") != llm_cache.read_epoch("user-B")
    assert llm_cache.read_epoch("user-B") != tb
    assert main._get_cached_query(_key(main, scope="user-A")) is None
    assert main._get_cached_query(_key(main, scope="user-B")) is None
    assert _key(main, scope="user-A") != _key(main, scope="user-B")


def test_scope_epoch_differs_between_users(backend):
    main, _client = backend
    llm_cache.bump_epoch("user-A")
    a, b = llm_cache.read_epoch("user-A"), llm_cache.read_epoch("user-B")
    assert a.rsplit(".", 1)[1] == "1" and b.rsplit(".", 1)[1] == "0"


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_retrieval_put_with_a_version_from_before_a_delete_is_refused(backend):
    main, client = backend
    from app.domains.retrieval.hybrid import RetrievedChunk
    chunks = [RetrievedChunk(chunk_id=1, text="deleted text", video_stem="doc")]
    ver = llm_cache.data_version("public")          # retrieval starts
    main.invalidate_query_caches("document_soft_delete")
    llm_cache.retrieval_put("what", ["doc"], 4, None, None, chunks, "public", ver)
    assert _ret_entries(client) == []
    llm_cache.retrieval_put("what", ["doc"], 4, None, None, chunks, "public", None)
    assert _ret_entries(client) == []


# ------------------------------------------------- the graph: a job that started earlier
def _graph(monkeypatch, main, retriever=None, summarize=None):
    base_env(monkeypatch)
    g, _ = build(
        make_cache_key=main._make_query_cache_key,
        get_cached=main._get_cached_query,
        set_cached=main._set_cached_query,
        retriever=retriever or StubRetriever([_chunk("text of doc")]),
        summarize=summarize,
    )
    return g


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_slow_retrieval_started_before_a_delete_cannot_fill_the_retrieval_cache(backend, monkeypatch):
    """Guards: retrieval_put used the live index version, so chunks retrieved before a
    soft delete were cached under the post-delete key."""
    main, client = backend

    class DeleteWhileRetrieving(StubRetriever):
        def retrieve(self, q, **kwargs):
            out = super().retrieve(q, **kwargs)
            main.invalidate_query_caches("document_soft_delete")
            return out

    g = _graph(monkeypatch, main, retriever=DeleteWhileRetrieving([_chunk("text")]))
    run(g, user_state("slow retrieval question", "user-A", "doc"), thread_id="ret-slow")
    assert redis_client.get_redis() is not None      # the L2 path stayed live
    assert _ret_entries(client) == []
    assert _l2_entries(client) == []
    assert main._query_cache == {}
    # Control: the same question without a concurrent delete fills both caches.
    g2 = _graph(monkeypatch, main)
    run(g2, user_state("slow retrieval question", "user-A", "doc", job_id="j2"), thread_id="ret-ok")
    assert len(_ret_entries(client)) == 1 and len(_l2_entries(client)) == 1


def test_generation_that_spans_a_delete_cannot_write_its_answer(client, backend, monkeypatch):
    """HTMemvid port: a job generates while a source delete invalidates the caches
    (invalidate_query_caches, called by both delete routes): its answer used the deleted
    source, so Finalize must not cache it, in L1 or L2."""
    main, rc = backend
    in_generation, deleted = threading.Event(), threading.Event()

    def summarize(*a, **k):
        in_generation.set()
        assert deleted.wait(5)
        return "answer citing the deleted doc"

    g = _graph(monkeypatch, main, summarize=summarize)
    out = {}
    t = threading.Thread(target=lambda: out.update(
        run(g, user_state("spanning question", "user-A", "doc"), thread_id="gen-span")))
    t.start()
    assert in_generation.wait(5)
    main.invalidate_query_caches("test_delete")
    deleted.set()
    t.join(10)
    assert out["payload"]["answer"] == "answer citing the deleted doc"
    assert main._query_cache == {}
    if rc is not None:
        assert redis_client.get_redis() is not None and _l2_entries(rc) == []
    g2 = _graph(monkeypatch, main)
    again = run(g2, user_state("spanning question", "user-A", "doc", job_id="j2"), thread_id="gen-2")
    assert again.get("runtime_path") != "cache"
    assert len(main._query_cache) == 1


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_generation_spanning_a_delete_in_another_worker_cannot_write(backend, monkeypatch):
    """Guards: same as above, but the delete runs in another worker (Redis epoch only)."""
    main, client = backend

    def summarize(*a, **k):
        _other_worker_bump(client)
        return "answer citing the deleted doc"

    g = _graph(monkeypatch, main, summarize=summarize)
    run(g, user_state("other worker question", "user-A", "doc"), thread_id="gen-w")
    assert redis_client.get_redis() is not None
    assert main._query_cache == {}
    assert _l2_entries(client) == []


# ------------------------------------------------------- L1 soft-delete micro-window
def test_redis_off_behaviour_is_unchanged_for_a_plain_hit(backend):
    """No delete: the same key hits, as before the change (Redis on or off)."""
    main, _client = backend
    k = _key(main)
    main._set_cached_query(k, _VAL)
    assert main._get_cached_query(_key(main)) == _VAL


# ------------------------------------------- review PR #308: P2-1, P2-2, P2-3 guards
class _Faulty:
    """Wraps the real Redis client: raises on chosen ops, or runs a hook right after one
    (to place another worker's command at an exact interleaving point)."""

    def __init__(self, inner):
        self._inner = inner
        self.fail: set = set()
        self.after: dict = {}

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*a, **k):
            if name in self.fail:
                raise ConnectionError(f"injected failure on {name}")
            out = attr(*a, **k)
            hook = self.after.get(name)
            if hook is not None:
                hook(*a)
            return out
        return call


def _reset_shared_epoch(client, how):
    if how == "flushdb":
        db = int(client.connection_pool.connection_kwargs.get("db", 0) or 0)
        if db == 0:
            pytest.skip("FLUSHDB only on a non-default test db (env5.sh uses db 5)")
        client.flushdb()
    else:   # eviction of the epoch keys, or a restart without persistence
        for k in list(client.scan_iter(match=f"{llm_cache._NS}:*")):
            client.delete(k)


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
@pytest.mark.parametrize("how", ["evict_epoch_keys", "flushdb"])
def test_epoch_counter_reset_never_revives_an_old_token(backend, how):
    """Guards P2-1 (ABA): the shared counters vanish (restart without persistence,
    FLUSHDB, allkeys-* eviction) and climb back; a token read before the reset, at 0 or
    at a later count, must never be current again."""
    main, client = backend
    at_zero = _key(main, "question at epoch 0")
    main._set_cached_query(at_zero, _VAL)
    for _ in range(3):
        _other_worker_bump(client)                 # another worker deletes documents
    later = _key(main, "question at epoch 3")
    main._set_cached_query(later, _VAL)
    assert main._get_cached_query(later) is not None
    _other_worker_bump(client)
    assert main._get_cached_query(at_zero) is None
    assert main._get_cached_query(later) is None

    _reset_shared_epoch(client, how)
    assert main._get_cached_query(at_zero) is None, "token from before the reset revived"
    for _ in range(3):
        _other_worker_bump(client)                 # counters climb back to the old values
        assert main._get_cached_query(at_zero) is None
    assert main._get_cached_query(later) is None, "token from before the reset revived"
    assert not main._cache_key_is_current(later)
    # the cache works again under the new nonce
    fresh = _key(main, "question after the reset")
    main._set_cached_query(fresh, _VAL)
    assert main._get_cached_query(fresh) == _VAL


def test_epoch_counter_reset_on_fakeredis_never_revives_an_old_token(monkeypatch, tmp_path):
    """Guards P2-1 against a second Redis implementation (skipped without fakeredis)."""
    fakeredis = pytest.importorskip("fakeredis")
    import app.main as main
    idx = tmp_path / "index"
    idx.mkdir()
    (idx / "index.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("INDEX_DIR", str(idx))
    monkeypatch.setenv("MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.setattr(llm_cache, "encode_query_cached", lambda q: np.ones(8, dtype=np.float32))
    monkeypatch.setattr(llm_cache, "_NS", f"r3t{uuid.uuid4().hex[:10]}")
    monkeypatch.setattr(llm_cache, "_local_busy", 0, raising=False)
    fake = fakeredis.FakeRedis(decode_responses=True)
    redis_client.reset_for_tests(fake)
    main._query_cache.clear()
    try:
        k = _key(main)
        main._set_cached_query(k, _VAL)
        _other_worker_bump(fake)
        assert main._get_cached_query(k) is None
        fake.flushall()
        assert main._get_cached_query(k) is None
    finally:
        main._query_cache.clear()
        redis_client.reset_for_tests(None)


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
@pytest.mark.parametrize("fault", ["read_error", "unavailable_window"])
def test_redis_read_failure_means_no_cache_read_or_write(backend, fault):
    """Guards P2-2: Redis is configured but the epoch cannot be read. Until Redis answers
    again there is no token (no L1/L2 read or write), never a local token that another
    worker's delete cannot move."""
    main, client = backend
    faulty = _Faulty(client)
    redis_client.reset_for_tests(faulty)
    cached = _key(main, "cached before the outage")
    main._set_cached_query(cached, _VAL)
    assert main._get_cached_query(cached) == _VAL

    if fault == "read_error":
        faulty.fail |= {"get", "hmget", "hsetnx"}
        assert llm_cache.read_epoch("public") is None
        faulty.fail.clear()                        # Redis is fine, window still open
    else:
        redis_client.mark_unavailable()            # e.g. a failed metrics INCRBY
    assert redis_client.get_redis() is None
    assert llm_cache.read_epoch("public") is None
    k = _key(main, "asked during the outage")
    assert json.loads(k)["epoch"] is None
    main._set_cached_query(k, _VAL)
    assert k not in main._query_cache
    assert main._get_cached_query(k) is None
    assert main._get_cached_query(cached) is None
    _other_worker_bump(client)                     # another worker deletes meanwhile

    redis_client.reset_for_tests(faulty)           # Redis answers again
    assert main._get_cached_query(cached) is None
    again = _key(main, "asked during the outage")
    main._set_cached_query(again, _VAL)
    assert main._get_cached_query(again) == _VAL


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_redis_bump_failure_means_no_cache_until_the_bump_is_replayed(backend):
    """Guards P2-2: the epoch bump of a delete cannot reach Redis. No token until Redis
    answers again, and then the bump is replayed first, so a token read before the
    delete is never current."""
    main, client = backend
    faulty = _Faulty(client)
    redis_client.reset_for_tests(faulty)
    before = _key(main, "cached before the delete")
    main._set_cached_query(before, _VAL)
    t0 = llm_cache.read_epoch("public")

    faulty.fail |= {"incr", "hincrby"}
    llm_cache.bump_epoch("public")                 # the delete's bump fails
    faulty.fail.clear()
    assert llm_cache.read_epoch("public") is None
    k = _key(main, "asked after the failed bump")
    main._set_cached_query(k, _VAL)
    assert k not in main._query_cache
    assert main._get_cached_query(before) is None

    redis_client.reset_for_tests(faulty)           # Redis answers again
    t1 = llm_cache.read_epoch("public")
    assert t1 is not None and t1 != t0
    assert main._get_cached_query(before) is None
    assert not main._cache_key_is_current(before)


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_busy_marker_has_a_ttl_even_if_the_process_dies_after_incr(backend):
    """Guards P2-3: INCR and EXPIRE are one step. Simulated crash: the client fails on
    EXPIRE right after INCR (head 1489a5df left a marker with no TTL, so every worker's
    cache stayed closed until some later end_invalidation)."""
    main, client = backend
    faulty = _Faulty(client)
    faulty.fail.add("expire")
    redis_client.reset_for_tests(faulty)
    try:
        llm_cache.begin_invalidation("public")
        assert client.exists(_BUSY()) == 1
        assert client.ttl(_BUSY()) > 0
    finally:
        faulty.fail.clear()
        redis_client.reset_for_tests(faulty)
        llm_cache.end_invalidation("public")


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_closing_a_window_never_deletes_another_workers_marker(backend):
    """Guards P2-3: worker B opens its window right after worker A's DECR reached 0.
    A must not delete B's marker (head 1489a5df: DECR, then a separate DEL)."""
    main, client = backend
    faulty = _Faulty(client)
    redis_client.reset_for_tests(faulty)
    llm_cache.begin_invalidation("public")

    def worker_b_begins(*args):
        client.incr(_BUSY())
        client.expire(_BUSY(), 60)

    faulty.after["decr"] = worker_b_begins
    faulty.after["eval"] = lambda *a: ("DECR" in str(a[0])) and worker_b_begins()
    llm_cache.end_invalidation("public")
    faulty.after.clear()

    assert llm_cache._local_busy == 0
    assert client.get(_BUSY()) == "1", "worker B's marker was deleted"
    assert client.ttl(_BUSY()) > 0
    assert llm_cache.read_epoch("public") is None   # B's window is still visible here


@pytest.mark.parametrize("backend", ["redis_on"], indirect=True)
def test_busy_marker_always_has_a_ttl_under_concurrent_begin_end(backend):
    """P2-3 stress: many concurrent begin/end pairs. The marker never exists without a
    TTL, is never missing while a window is open, and is gone after the last close.
    (Timing-based; the deterministic guards are the two tests above.)"""
    main, client = backend
    stop = threading.Event()
    problems: list = []

    def observer():
        while not stop.is_set():
            if client.ttl(_BUSY()) == -1:          # exists, no expiry
                problems.append("marker without TTL")

    def worker():
        for _ in range(40):
            llm_cache.begin_invalidation("public")
            try:
                if int(client.get(_BUSY()) or 0) < 1:
                    problems.append("marker missing inside an open window")
            finally:
                llm_cache.end_invalidation("public")

    obs = threading.Thread(target=observer)
    obs.start()
    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stop.set()
    obs.join()
    assert redis_client.get_redis() is not None
    assert problems == []
    assert client.exists(_BUSY()) == 0
    assert llm_cache._local_busy == 0


def test_delete_route_keeps_caches_closed_while_it_mutates(backend, monkeypatch, tmp_path):
    """Personal Dot on ea84b57: the delete must fence the caches for the whole mutation,
    not invalidate after it. A key made before the delete is neither served nor
    writable while the index is being changed, nor after."""
    main, _rc = backend
    key = _key(main)
    main._set_cached_query(key, _VAL)
    assert main._get_cached_query(key) is not None
    meta = tmp_path / "meta.json"
    meta.write_text(json.dumps({"1": {"source_stem": "doc", "video": "doc.mp4"}}), encoding="utf-8")
    monkeypatch.setattr(main, "INDEX_META_JSON_PATH", meta)
    seen = {}

    def probe(stored):
        seen["epoch"] = llm_cache.read_epoch("public")
        seen["hit"] = main._get_cached_query(key)
        main._set_cached_query(key, _VAL)
        seen["l1_after_write"] = dict(main._query_cache)

    monkeypatch.setattr(main, "delete_source_from_index", probe)
    resp = main.app.test_client().post("/delete-source", json={"video": "doc"})
    assert resp.status_code == 200 and "epoch" in seen, (resp.status_code, resp.get_json())
    assert seen["epoch"] is None and seen["hit"] is None and seen["l1_after_write"] == {}
    assert llm_cache.read_epoch("public") is not None  # the window closed again
    assert main._get_cached_query(key) is None
    assert main._get_cached_query(_key(main)) is None  # nothing was written meanwhile
