"""Top work lines (tickets) by tokens spent: the dashboard's 'Потраченные токены' left column.

Tokens of a finished job come from its receipt: the measured counters (input + output, opencode family) or the figure the CLI
printed ('tokens used', Codex). Claude and Cursor jobs have neither, so they are not in these sums (the panel says so).
A line is the ticket, or '· <client>' for jobs without one (same key as the matrix of the panel)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_EVO = re.compile(r"^HUB-EVO-[0-9a-f]{8,}$")     # one ticket per repair case of the hub itself: shown as a single line
_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}   # receipt path -> (mtime, parsed row)


def _row(path: Path) -> dict[str, Any] | None:
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        ended = datetime.fromisoformat(r["ended_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    t = r.get("tokens") if isinstance(r.get("tokens"), dict) else {}
    n = int(t.get("input") or 0) + int(t.get("output") or 0)
    if not n:
        n = int(r.get("usage_tokens") or 0)
    if not n:
        return None
    line = r.get("ticket") or f"· {r.get('client') or '?'}"
    return {"line": "HUB-EVO (самолечение хаба)" if _EVO.match(line) else line, "tokens": n, "ended": ended}


def top_lines(root: Path, now: datetime | None = None, k: int = 5) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    week_ago, day_ago = now - timedelta(days=7), now - timedelta(days=1)
    sums = {"day": {}, "week": {}}
    for path in (root / "jobs").glob("jx-*/receipt.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < week_ago.timestamp():
            continue
        key = str(path)
        hit = _CACHE.get(key)
        if hit is None or hit[0] != mtime:
            hit = _CACHE[key] = (mtime, _row(path))
        row = hit[1]
        if not row or row["ended"] < week_ago:
            continue
        for win, since in (("week", week_ago), ("day", day_ago)):
            if row["ended"] >= since:
                cell = sums[win].setdefault(row["line"], [0, 0])
                cell[0] += row["tokens"]
                cell[1] += 1
    return {win: [{"line": line, "tokens": v[0], "jobs": v[1], "ticket": not line.startswith("· ")}
                  for line, v in sorted(cells.items(), key=lambda kv: -kv[1][0])[:k]]
            for win, cells in sums.items()}
