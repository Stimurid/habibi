from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .planner import stable_hash, utc_now


def append_event(path: Path, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = "GENESIS"
    if path.exists():
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if lines:
            previous = json.loads(lines[-1])["event_hash"]
    event = {"event_type": event_type, "at": utc_now(), "previous_hash": previous, "payload": payload}
    event["event_hash"] = stable_hash(event)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
    return event


def verify_chain(path: Path) -> bool:
    previous = "GENESIS"
    for line in path.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        claimed = event.pop("event_hash")
        if event["previous_hash"] != previous or stable_hash(event) != claimed:
            return False
        previous = claimed
    return True

