"""Cursor's on-demand spend cap (live money in USD) and the hub's automatic block when it runs out.

Cursor's plan has an included weekly budget (percent, free) and, beyond it, a spend cap the owner set in dollars. The limits collector
(services/limits-reader) writes the current figures to `<root>/cursor_spend.json` every poll. When the tighter of the two caps (own / team pool)
is used up, the cursor executor is blocked like a manual stop (block.agents): no new work is routed to it, queued jobs move to other executors,
running ones finish.

The owner can release the block from the dashboard ("Разблокировать"). The release is remembered for the current billing cycle and for that
exact cap state: it ends by itself when the cycle changes, so the guard re-arms next week without anyone remembering to. A second button
re-arms it by hand. Releasing never changes anything on Cursor's side; it only stops the hub from refusing to route work to cursor.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FILE = "cursor_spend.json"
RELEASE = "cursor_spend_release.json"
STALE_AFTER_S = 3 * 3600      # figures older than this are shown as stale; an exhausted state stays in force (money safety), it just says so


def _read(root: Path | None, name: str) -> dict[str, Any]:
    if root is None:
        return {}
    try:
        d = json.loads((root / name).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def status(root: Path | None) -> dict[str, Any] | None:
    """The stored reading plus `released` / `capped` / `age_s`; None when the plan reports no dollar cap."""
    rec = _read(root, FILE)
    if not rec or rec.get("limit_usd") is None:
        return None
    rel = _read(root, RELEASE)
    released = bool(rel) and rel.get("cycle_end") == rec.get("cycle_end")
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(rec.get("at")))).total_seconds()
    except ValueError:
        age = None
    exhausted = bool(rec.get("exhausted"))
    return {**rec, "released": released, "released_at": rel.get("at") if released else None,
            "capped": exhausted and not released, "age_s": age, "stale": age is None or age > STALE_AFTER_S}


def capped_agents(root: Path | None) -> set[str]:
    st = status(root)
    return {"cursor"} if st and st["capped"] else set()


def _write(root: Path, name: str, rec: dict[str, Any]) -> None:
    tmp = root / (name + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(root / name)


def release(root: Path, by: str = "owner (dashboard)") -> dict[str, Any]:
    """Let work flow to cursor again for the rest of this billing cycle."""
    st = status(root)
    if not st:
        raise ValueError("no Cursor spend reading yet")
    rec = {"cycle_end": st.get("cycle_end"), "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by[:80]}
    _write(root, RELEASE, rec)
    return rec


def rearm(root: Path) -> None:
    """Withdraw a release: the guard applies again at once."""
    try:
        (root / RELEASE).unlink()
    except FileNotFoundError:
        pass
