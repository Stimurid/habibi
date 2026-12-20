"""B20 (2026-11-21): loop results and stall detection for the dashboard.

`view` summarises the strict loop states in `<root>/state/loops/<kind>-<order>.json` (review/rework loops: phase, reason, round),
`silence_seconds` / `is_stalled` tell a RUNNING job whose logs have not grown for a long time from one that is simply slow.
Both are read-only and never raise: the panel must not break because of a loop file."""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any

STALL_AFTER_SECONDS = int(os.environ.get("AIYE_STALL_AFTER_SECONDS", "600"))
LOG_FILES = ("stdout.log", "stderr.log", "status.json")
RECENT = 5


def view(root: Path) -> dict[str, Any]:
    rows: list[tuple[float, dict[str, Any]]] = []
    folder = root / "state" / "loops"
    try:
        paths = list(folder.glob("*-od-*.json"))
    except OSError:
        paths = []
    for p in paths:
        try:
            rec = json.loads(p.read_text(encoding="utf-8-sig"))
            mtime = p.stat().st_mtime
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        rows.append((mtime, {"kind": rec.get("kind"), "order": rec.get("order_id"), "phase": rec.get("phase") or "?",
                             "reason": rec.get("reason"), "round": rec.get("round", 0)}))
    rows.sort(key=lambda x: -x[0])
    counts = Counter(r["phase"] for _, r in rows)
    return {"total": len(rows), "counts": dict(counts), "recent": [r for _, r in rows[:RECENT]]}


def silence_seconds(job_folder: Path, now: float | None = None) -> float | None:
    """Seconds since the newest write to the job's logs/status; None when none of them exists."""
    latest = None
    for name in LOG_FILES:
        try:
            m = (job_folder / name).stat().st_mtime
        except OSError:
            continue
        latest = m if latest is None else max(latest, m)
    if latest is None:
        return None
    return max(0.0, (now if now is not None else time.time()) - latest)


def is_stalled(silent_s: float | None, threshold: int = STALL_AFTER_SECONDS) -> bool:
    return silent_s is not None and silent_s >= threshold
