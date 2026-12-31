"""Local, opt-in per-job trace of the query graph (Round 3 PR-R3-10).

Off by default. It runs only when BOTH are set:

- ``RAG_LOCAL_TRACE=1`` (also ``true``/``yes``/``on``)
- ``RAG_LOCAL_TRACE_PATH=<local file>``: one JSON object per query job is appended there.

``RAG_LOCAL_TRACE_SALT`` (optional) makes the job hash stable across restarts; without it a
random per-process salt is used, so hashes cannot be joined across processes.

The flag is read when the graph is BUILT (``build_query_graph``). With it off, the graph,
its nodes and its log sink are the exact objects they were before this module existed.

What a record holds: codes, counts, durations, booleans and a salted hash of the job id.
What it never holds: the question, rewritten queries, chunk or document text, answers,
file names or stems, user ids, exception messages, tokens or secrets. Every value is
either a number, a bool, or a string that matches ``_CODE_RE`` (an identifier-shaped code),
and metadata keys come from ``_EVENT_KEYS`` only. This is an allowlist, not a redactor:
a new field must be added here on purpose.

Writes go to a local file only. There is no network client in this module.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from app.log_privacy import exception_kind, node_metadata, safe_error_class

_log = logging.getLogger(__name__)

ENV_FLAG = "RAG_LOCAL_TRACE"
ENV_PATH = "RAG_LOCAL_TRACE_PATH"
ENV_SALT = "RAG_LOCAL_TRACE_SALT"
SCHEMA = "rag_local_trace/v1"

_CODE_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$")

# Metadata keys copied from a node's log event, all of them counts or fixed codes in
# query_graph.py. Deliberately absent: "error" and "user_message" (free text from an
# exception), "reason" outside CheckSources, anything that could carry a stem.
_EVENT_KEYS = frozenset({
    "hit", "chunks", "candidates", "kept", "backend", "status", "score_kind",
    "timeout_sec", "phase", "route", "route_reason", "query_type", "best_similarity",
    "conflicts", "dropped", "grade", "rewrite_count", "changed", "retry",
    "low_confidence", "error_code", "action",
})

RUNTIME_PATHS = frozenset({
    "cache", "memory_tree", "full_retrieval", "empty_scope", "invalid_scope",
    "retrieval_empty", "single_flight_cache", "cancelled", "interrupted", "error",
})

_PROCESS_SALT = os.urandom(16).hex()
_write_lock = threading.Lock()
_warned: set[str] = set()
_version_cache: dict[str, str] = {}

_CTX: contextvars.ContextVar[Optional["_Trace"]] = contextvars.ContextVar(
    "rag_local_trace", default=None)


def _flag_on() -> bool:
    return (os.environ.get(ENV_FLAG) or "").strip().lower() in ("1", "true", "yes", "on")


def trace_path() -> Optional[Path]:
    raw = (os.environ.get(ENV_PATH) or "").strip()
    if not raw or "://" in raw:
        return None  # a URL is never a local file; refuse rather than guess
    return Path(raw)


def enabled() -> bool:
    """True only with the flag on AND a local file path set."""
    if not _flag_on():
        return False
    if trace_path() is None:
        _warn_once("no_path", "local trace flag is on but %s is unset or not a local path; tracing off", ENV_PATH)
        return False
    return True


def _warn_once(key: str, msg: str, *args: Any) -> None:
    if key in _warned:
        return
    _warned.add(key)
    _log.warning("[local_trace] " + msg, *args)


def _code(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value)
    return s if _CODE_RE.match(s) else "other"


def _clean(value: Any) -> Any:
    """Numbers and bools pass; strings only as codes; anything else is dropped."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, str):
        return _code(value)
    return None


def job_hash(job_id: Any) -> str:
    salt = (os.environ.get(ENV_SALT) or "").strip() or _PROCESS_SALT
    return hashlib.sha256(f"{salt}:{job_id}".encode("utf-8")).hexdigest()[:16]


def app_version() -> str:
    """Deploy label if it is SHA-shaped, else the local checkout's HEAD, else unknown."""
    if "v" in _version_cache:
        return _version_cache["v"]
    value = "unknown"
    for key in ("APP_BUILD_SHA", "RENDER_GIT_COMMIT", "GIT_SHA"):
        cand = (os.environ.get(key) or "").strip().lower()
        if _HEX_RE.match(cand):
            value = cand
            break
    else:
        try:
            out = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=str(Path(__file__).resolve().parent),
                capture_output=True, text=True, timeout=2, check=False)
            cand = (out.stdout or "").strip().lower()
            if _HEX_RE.match(cand):
                value = cand
        except Exception:
            pass
    _version_cache["v"] = value
    return value


class _Trace:
    def __init__(self, job_id: Any, resumed: bool) -> None:
        self.lock = threading.Lock()
        self.job = job_hash(job_id)
        self.resumed = resumed
        self.t0 = time.perf_counter()
        self.nodes: list[dict] = []
        self.events: list[dict] = []
        self.calls = {"llm": 0, "embedding": 0, "embedding_cache_hit": 0, "rerank": 0}
        self.retrieval_cache: Optional[str] = None
        self.pre_graph_path: Optional[str] = None

    def add_node(self, name: str, ms: float, status: str) -> None:
        with self.lock:
            self.nodes.append({"node": _code(name), "ms": round(ms, 2), "status": status})

    def add_event(self, node: Any, status: Any, duration_ms: Any, metadata: Any) -> None:
        md: dict = {}
        if isinstance(metadata, dict):
            metadata = node_metadata(metadata)
            for k, v in metadata.items():
                if k not in _EVENT_KEYS:
                    continue
                c = _clean(v)
                if c is not None:
                    md[k] = c
            # CheckSources puts a fixed scope code under "reason" (query_scope.SCOPE_*).
            if str(node) == "CheckSources" and "reason" in metadata:
                c = _clean(metadata.get("reason"))
                if c is not None:
                    md["reason"] = c
        try:
            dur = round(float(duration_ms or 0.0), 2)
        except (TypeError, ValueError):
            dur = 0.0
        with self.lock:
            self.events.append({"node": _code(node), "status": _code(status),
                                "ms": dur, "md": md})

    def bump(self, kind: str, n: int = 1) -> None:
        with self.lock:
            if kind in self.calls:
                self.calls[kind] += n

    # ---------------------------------------------------------------- record
    def _events_for(self, node: str) -> list[dict]:
        return [e for e in self.events if e["node"] == node]

    def build(self, out: Any, exc_type: Optional[str]) -> dict:
        state = out if isinstance(out, dict) else {}
        status_code = state.get("status_code")
        try:
            status_code = int(status_code) if status_code is not None else None
        except (TypeError, ValueError):
            status_code = None

        # --- runtime path
        rp = state.get("runtime_path")
        if self.pre_graph_path:
            path = self.pre_graph_path
        elif exc_type:
            path = "error"
        elif state.get("cancelled"):
            path = "cancelled"
        elif "__interrupt__" in state:
            path = "interrupted"
        elif state.get("error_code") or (status_code or 0) >= 500 or state.get("error"):
            path = "error"
        elif rp in RUNTIME_PATHS:
            path = rp
        else:
            path = "full_retrieval"

        # --- cache
        cache_ev = self._events_for("CacheLookup")
        node_names = {n["node"] for n in self.nodes}
        if cache_ev:
            last = cache_ev[-1]
            if last["status"] == "error":
                answer_cache = "error"
            else:
                answer_cache = "hit" if last["md"].get("hit") is True else "miss"
        elif "CacheLookup" in node_names:
            answer_cache = "bypassed"
        else:
            answer_cache = "not_reached"
        if self.pre_graph_path == "single_flight_cache":
            layer = "single_flight"
        elif answer_cache == "hit":
            layer = "answer_cache"
        elif self.retrieval_cache == "hit":
            layer = "retrieval_cache"
        else:
            layer = None

        # --- rerank
        rr_ev = [e for e in self._events_for("RerankDocuments") if e["status"] == "ok"]
        rr_md = rr_ev[-1]["md"] if rr_ev else {}
        rerank_status = node_metadata({"status": state.get("rerank_status")}).get("status") or ("not_run" if not rr_ev else rr_md.get("status"))
        rerank_calls = sum(1 for e in rr_ev if e["md"].get("status") in ("applied", "fallback"))
        rerank_calls += sum(1 for e in self._events_for("RerankDocuments") if e["status"] == "error")

        # --- scope
        scope_status = state.get("payload", {}).get("scope_status") if isinstance(state.get("payload"), dict) else None
        cs_err = [e for e in self._events_for("CheckSources") if e["md"].get("status") == "invalid_scope"]
        scope = {
            "status": "INVALID_SCOPE" if (scope_status == "INVALID_SCOPE" or cs_err) else
                      ("EMPTY_SCOPE" if rp == "empty_scope" else "OK"),
            "invalid_scope_count": len(cs_err),
            "reason": cs_err[-1]["md"].get("reason") if cs_err else None,
        }

        # --- fallbacks, timeouts, cancel
        fallbacks: set[str] = set()
        for key in ("rerank_status", "nli_status", "crag_status"):
            if state.get(key) == "fallback":
                fallbacks.add(f"{key.split('_')[0]}_fallback")
        if state.get("crag_fallback"):
            fallbacks.add("crag_fallback")
        if state.get("gen_fallback"):
            fallbacks.add("gen_fallback")
        if rp == "retrieval_empty":
            fallbacks.add("retrieval_empty")
        ec = node_metadata({"error_code": state.get("error_code")}).get("error_code")
        if ec:
            fallbacks.add(f"error:{ec}")
        timeouts: list[str] = []
        cancelled_at: Optional[str] = None
        for e in self.events:
            if e["status"] == "timeout":
                timeouts.append(e["node"])
                fallbacks.add(f"{(e['node'] or 'node').lower()}_timeout")
            elif e["status"] == "error":
                fallbacks.add(f"{(e['node'] or 'node').lower()}_error")
            elif e["status"] == "cancelled" and cancelled_at is None:
                cancelled_at = e["node"]  # first node that saw the cancel flag
            rr = e["md"].get("route_reason")
            if e["node"] == "RetrieveMemory" and rr:
                fallbacks.add(f"memory_route:{rr}")

        evidence = state.get("retrieved_chunk_ids")
        evidence_count = len(evidence) if isinstance(evidence, list) else 0

        return {
            "schema": SCHEMA,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "job": self.job,
            "app_version": app_version(),
            "resumed": self.resumed,
            "runtime_path": path,
            "status_code": status_code,
            "graph_ms": round((time.perf_counter() - self.t0) * 1000.0, 2),
            "nodes": list(self.nodes),
            "cache": {"answer": answer_cache, "retrieval": self.retrieval_cache or "not_reached",
                      "layer": layer},
            "rerank": {"status": rerank_status, "candidates": rr_md.get("candidates"),
                       "kept": rr_md.get("kept"), "backend": rr_md.get("backend")},
            "nli_status": node_metadata({"status": state.get("nli_status")}).get("status") or "not_run",
            "crag_status": node_metadata({"status": state.get("crag_status")}).get("status") or "not_run",
            "evidence_count": evidence_count,
            "scope": scope,
            "fallback_codes": sorted(c for c in (_code(x) for x in fallbacks) if c),
            "provider_calls": {**self.calls, "rerank": rerank_calls},
            "timeouts": timeouts,
            "cancelled": bool(state.get("cancelled")) or cancelled_at is not None,
            "cancelled_at": cancelled_at,
            "error_type": safe_error_class(exc_type) if exc_type else None,
        }


def write_record(record: dict) -> None:
    """Append one JSON line. Fail-silent: tracing never breaks a query."""
    p = trace_path()
    if p is None:
        return
    try:
        line = json.dumps(record, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        with _write_lock:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception as exc:
        _warn_once("write", "trace write failed: %s", exception_kind(exc))


# ---------------------------------------------------------------- hooks
def note_provider_call(kind: str, n: int = 1) -> None:
    """Count one provider call (``llm`` / ``embedding`` / ``embedding_cache_hit``) for the
    job being traced. No trace active (the default) -> nothing happens."""
    try:
        t = _CTX.get()
        if t is not None:
            t.bump(kind, n)
    except Exception:
        pass


def tee_sink(inner: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a node log sink: record an allowlisted copy, then call the inner sink with
    the same arguments. The inner sink's behaviour (and its errors) are unchanged."""
    def sink(*a: Any, **k: Any) -> Any:
        try:
            t = _CTX.get()
            if t is not None:
                args = list(a) + [None] * (5 - len(a))
                node = k.get("node_name", args[1])
                status = k.get("status", args[2])
                dur = k.get("duration_ms", args[3])
                md = k.get("metadata", args[4])
                t.add_event(node, status, dur, md)
        except Exception:
            pass
        return inner(*a, **k)
    return sink


def wrap_retrieval_cache_get(inner: Callable[..., Any]) -> Callable[..., Any]:
    def get(*a: Any, **k: Any) -> Any:
        out = inner(*a, **k)
        try:
            t = _CTX.get()
            if t is not None:
                t.retrieval_cache = "hit" if out is not None else "miss"
        except Exception:
            pass
        return out
    return get


def wrap_node(name: str, fn: Callable[[dict], dict]) -> Callable[[dict], dict]:
    def _traced(state: dict) -> dict:
        t = _CTX.get()
        if t is None:
            return fn(state)
        t0 = time.perf_counter()
        status = "ok"
        try:
            return fn(state)
        except BaseException as exc:
            # GraphInterrupt (HITL) is an exception too; record its class, not its text.
            status = exception_kind(exc)
            raise
        finally:
            try:
                t.add_node(name, (time.perf_counter() - t0) * 1000.0, status)
            except Exception:
                pass
    return _traced


class TracedGraph:
    """Proxy for a compiled graph: ``invoke`` runs inside a trace and appends one record.
    Every other attribute (``get_state``, ``checkpointer``...) is the inner graph's."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        if isinstance(input, dict):
            job_id, resumed = input.get("job_id"), False
        else:
            job_id = ((config or {}).get("configurable") or {}).get("thread_id")
            resumed = True
        trace = _Trace(job_id, resumed)
        token = _CTX.set(trace)
        out: Any = None
        exc_type: Optional[str] = None
        try:
            out = self._inner.invoke(input, config, **kwargs)
            return out
        except BaseException as exc:
            exc_type = type(exc).__name__
            raise
        finally:
            _CTX.reset(token)
            try:
                write_record(trace.build(out, exc_type))
            except Exception as exc:
                _warn_once("build", "trace build failed: %s", exception_kind(exc))


def record_pre_graph(job_id: Any, path: str) -> None:
    """One record for a job served before the graph ran (single-flight cache)."""
    if not enabled():
        return
    try:
        t = _Trace(job_id, False)
        t.pre_graph_path = path if path in RUNTIME_PATHS else "error"
        write_record(t.build({}, None))
    except Exception as exc:
        _warn_once("pre_graph", "trace pre-graph record failed: %s", exception_kind(exc))
