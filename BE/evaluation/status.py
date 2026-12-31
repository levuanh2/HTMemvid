"""Run outcomes; only SUCCESS is eligible for official aggregation."""
from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile


class RunStatus(StrEnum):
    SUCCESS = "SUCCESS"   # Every selected question completed without system error.
    PARTIAL = "PARTIAL"   # Interrupted after at least one completed question.
    INVALID = "INVALID"   # Integrity mismatch or any per-question adapter error.
    FAILED = "FAILED"     # Unexpected runner/infrastructure failure, no valid result.
    NOT_RUN = "NOT_RUN"   # Preflight prerequisite unavailable; no question attempted.


def write_status(run_dir: Path, status: RunStatus, *, n_questions: int = 0,
                 n_completed: int = 0, n_errors: int = 0, reason: str | None = None) -> None:
    payload = {"status": status.value, "n_questions": n_questions,
               "n_completed": n_completed, "n_errors": n_errors}
    if reason:
        payload["reason"] = reason[:240]
    # Readers see either the old verdict or the complete new one, never partial JSON.
    staged: Path | None = None
    try:
        with NamedTemporaryFile(dir=run_dir, prefix=".run-status-", encoding="utf-8",
                                mode="w", delete=False) as handle:
            staged = Path(handle.name)
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        staged.replace(Path(run_dir) / "run_status.json")
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
