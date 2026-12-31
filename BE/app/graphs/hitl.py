"""HITL: read the review payload of a query graph paused at interrupt()."""
from __future__ import annotations

from typing import Any, Optional

INTERRUPT = "__interrupt__"


class ReviewStateUnknown(RuntimeError):
    """The review state of a paused thread could not be established.

    Callers must not finalize the answer: the query job fails instead (Codex V9.6 #247 P1).
    The ReviewGate interrupts after the answer exists, so "unknown" read as "no review" would
    publish an unapproved answer."""


def pending_review(graph: Any, thread_id: str) -> Optional[dict]:
    """Payload of the pending interrupt, or None when the thread is not paused.

    langgraph 0.2.x does not put '__interrupt__' in the invoke result, so read get_state().
    A thread paused under 0.2.x keeps its interrupt as a pending write under the task id 0.2
    derived from trigger channel `<node>`; langgraph 1.x migrates that channel to
    `branch:to:<node>`, derives another task id and no longer attaches the write to the task
    (proven on tests/fixtures/checkpoints_lg0257_cp2021.sqlite). Fall back to the pending
    writes of the current checkpoint so such a review is not lost by the upgrade.

    Fails closed: when the state of a graph with a checkpointer cannot be read, or a paused
    thread has no single interrupt that can be tied to its one waiting node, it raises
    ReviewStateUnknown instead of returning None.
    """
    config = {"configurable": {"thread_id": thread_id}}
    try:
        st = graph.get_state(config)
    except Exception as exc:
        if getattr(graph, "checkpointer", None) is None:
            # Compiled without a checkpointer (HITL off; build_query_graph refuses HITL
            # without one): get_state cannot work and nothing can be paused.
            return None
        raise ReviewStateUnknown("could not read the query graph state") from exc
    waiting = tuple(getattr(st, "next", None) or ())
    if not waiting:
        return None
    # Exactly one waiting node and exactly one review, whichever branch finds it: a second
    # node or review means the payload cannot be tied to the gate (Codex V9.6 #247 P2).
    if len(waiting) != 1:
        raise ReviewStateUnknown("paused on several nodes; the review cannot be attributed")
    intrs = [i for task in (getattr(st, "tasks", []) or [])
             for i in (getattr(task, "interrupts", None) or ())]
    if not intrs:
        # Migrated 0.2 thread: the interrupt is a pending write no longer attached to a task.
        try:
            tup = graph.checkpointer.get_tuple(config)
        except Exception as exc:
            raise ReviewStateUnknown("could not read the paused checkpoint") from exc
        found = [value for _task_id, channel, value in (getattr(tup, "pending_writes", None) or ())
                 if channel == INTERRUPT]
        if len(found) != 1:
            raise ReviewStateUnknown(f"paused thread has {len(found)} interrupt writes, expected 1")
        intrs = list(found[0]) if isinstance(found[0], (list, tuple)) else [found[0]]
    if len(intrs) != 1:
        raise ReviewStateUnknown(f"paused thread holds {len(intrs)} reviews, expected 1")
    return getattr(intrs[0], "value", None) or {}
