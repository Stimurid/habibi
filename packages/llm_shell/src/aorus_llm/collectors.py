"""Collectors that turn provider-side evidence into budget events. Stdlib only."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import budget

def _codex1_sessions() -> Path:
    """Codex = the Business account, pinned to its own profile folder (see executor.CODEX1_HOME): the default ~/.codex follows whatever account the
    owner's Codex app has switched on, and on 2026-11-08 that made Codex and Codex 2 the same account."""
    home = Path(os.environ.get("AIYE_CODEX1_HOME", str(Path.home() / ".codex-profiles" / "account2")))
    return (home if (home / "auth.json").is_file() else Path.home() / ".codex") / "sessions"


CODEX_SESSIONS = Path(os.environ.get("CODEX_SESSIONS_DIR", _codex1_sessions()))
CODEX2_SESSIONS = Path(os.environ.get("CODEX2_SESSIONS_DIR", r"C:\AI\llm\codex-home-2\sessions"))
CLAUDE_PROJECTS = Path(os.environ.get("CLAUDE_PROJECTS_DIR", Path.home() / ".claude" / "projects"))


def _latest_files(root: Path, pattern: str, limit: int) -> list[Path]:
    if not root.exists():
        return []
    files = sorted(root.rglob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[:limit]


def collect_codex(key: str = "codex", *, newer_than: Optional[str] = None) -> Optional[dict]:
    """Record the newest Codex rate_limits snapshot as exact observations (once per snapshot): the primary window and,
    when the plan has one, the secondary (Plus: 5h primary + weekly secondary; business prolite: weekly primary only).
    key="codex2" reads the second account's own session directory. Returns the first new observation, if any.
    After a void, only a snapshot measured strictly after that void can start a new epoch."""
    cutoff = datetime.fromisoformat(newer_than.replace("Z", "+00:00")) if newer_than else None
    for path in _latest_files(CODEX2_SESSIONS if key == "codex2" else CODEX_SESSIONS, "*.jsonl", 5):
        snapshot = None
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"rate_limits"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                rl = (rec.get("payload") or {}).get("rate_limits") or {}
                if (rl.get("primary") or {}).get("used_percent") is not None:
                    snapshot = (rl, rec.get("timestamp"))
        if not snapshot:
            continue
        snapshot, observed_at = snapshot
        try:
            measured = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            if measured.tzinfo is None:
                measured = measured.replace(tzinfo=timezone.utc)
            observed_at = measured.astimezone(timezone.utc).isoformat(timespec="seconds")
        except (AttributeError, ValueError):
            continue  # source time is required for freshness
        if cutoff is not None and datetime.fromisoformat(observed_at) <= cutoff:
            continue
        recorded = []
        for name in ("primary", "secondary"):
            w = snapshot.get(name) or {}
            if w.get("used_percent") is None:
                continue
            resets = w.get("resets_at")
            resets_iso = datetime.fromtimestamp(resets, timezone.utc).isoformat(timespec="seconds") if resets else None
            # A new source timestamp refreshes freshness even when usage and reset are unchanged.
            known = [e for e in budget.events(key) if e["type"] == "observation"
                     and budget._window(e) == int(w.get("window_minutes") or 10080)
                     and e.get("observed_at") == observed_at]
            if not known:
                recorded.append(budget.record_observation(key, w["used_percent"] / 100, int(w.get("window_minutes") or 10080),
                                                          resets_iso, f"{key}_logs:{path.name[:40]}", observed_at=observed_at))
        return recorded[0] if recorded else None
    return None


def claude_transcript_tokens(since: datetime, now: datetime) -> int:
    """Tokens billed to the Claude plan in [since, now) across ALL local Claude Code sessions.

    Counts input + cache creation + output (cache reads excluded); the unit only has to be
    consistent with the ceiling learned at limit hits, not identical to Anthropic's accounting.
    """
    total = 0
    if not CLAUDE_PROJECTS.exists():
        return 0
    cutoff = since.timestamp()
    for path in CLAUDE_PROJECTS.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
            with path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"usage"' not in line or '"assistant"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    ts = rec.get("timestamp")
                    if not ts:
                        continue
                    at = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    if not (since <= at < now):
                        continue
                    u = (rec.get("message") or {}).get("usage") or {}
                    total += int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) \
                        + int(u.get("output_tokens") or 0)
        except OSError:
            continue
    return total


def collect_all() -> list[dict]:
    out = []
    for key in ("codex", "codex2"):
        obs = collect_codex(key)
        if obs:
            out.append(obs)
    return out
