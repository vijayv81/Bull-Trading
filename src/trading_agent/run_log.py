"""One record per checkpoint run, written whatever the run did.

The validation scorecard (reporting/validation.py) needs to tell "ran and had
nothing to do" from "never ran": since the 80/20 allocation, a quiet checkpoint
writes no recommendation, order or email, so a missed run left no trace at all.
Each run appends {status: ran|skipped|halted|error, ...} to
data/runs/<day>/checkpoint_<name>.json (tracked, committed with the snapshot).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from trading_agent.config import DATA_DIR, PROFILE
from trading_agent.utils import append_json, day_dir

RUNS_DIR = DATA_DIR / "runs"


def record_run(checkpoint: str, status: str, **detail: Any) -> None:
    try:
        append_json(day_dir(RUNS_DIR) / f"checkpoint_{checkpoint}.json", {
            "at": datetime.now(timezone.utc).isoformat(), "profile": PROFILE,
            "checkpoint": checkpoint, "status": status, **detail,
        })
    except Exception as exc:  # noqa: BLE001 - the record must never break the run
        print(f"Could not record the {checkpoint} run: {exc}")
