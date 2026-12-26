"""Collectors that turn provider-side evidence into budget events. Stdlib only."""

from __future__ import annotations

import json
import os
import threading
from array import array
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


# Transcripts already read: {path: entry}. They are append-only and total gigabytes, and the hub asks for the day and the week every two
# minutes: rereading them all kept ~0.6 of a core busy (2026-12-24). Each file is now read on from where the last scan stopped.
_transcripts: dict[str, dict] = {}
_transcripts_lock = threading.Lock()   # one scan at a time: the second window reuses what the first one has read
_MARK_BYTES = 256


def _usage_of(raw: bytes) -> Optional[tuple[float, int]]:
    """(epoch seconds, tokens) of one transcript line, None when it carries no usage."""
    if b'"usage"' not in raw or b'"assistant"' not in raw:
        return None
    try:
        rec = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(rec, dict) or not rec.get("timestamp"):
            return None
        at = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    u = (rec.get("message") or {}).get("usage") or {}
    return at, sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens"))


def _read_transcript(path: Path, size: int, mtime_ns: int, known: Optional[dict]) -> dict:
    """The file's usage records, reading only what was appended since `known`; a file that was not simply appended to is read afresh."""
    if known and known["sig"] == (mtime_ns, size):
        return known
    with path.open("rb") as f:
        entry = None
        if known and size > known["offset"]:
            f.seek(known["offset"] - len(known["mark"]))
            if f.read(len(known["mark"])) == known["mark"]:      # the bytes before the stop point are still the same
                entry = {**known, "at": known["at"][:], "tokens": known["tokens"][:]}
        if entry is None:
            f.seek(0)
            entry = {"offset": 0, "mark": b"", "at": array("d"), "tokens": array("q")}
        entry["tail"] = None
        for raw in f:
            got = _usage_of(raw)
            if not raw.endswith(b"\n"):      # still being written: counted if complete, read again next time
                entry["tail"] = got
                break
            entry["offset"] += len(raw)
            entry["mark"] = (entry["mark"] + raw[-_MARK_BYTES:])[-_MARK_BYTES:]
            if got:
                entry["at"].append(got[0])
                entry["tokens"].append(got[1])
    entry["sig"] = (mtime_ns, size)
    return entry


def claude_transcript_tokens(since: datetime, now: datetime) -> int:
    """Tokens billed to the Claude plan in [since, now) across ALL local Claude Code sessions.

    Counts input + cache creation + output (cache reads excluded); the unit only has to be
    consistent with the ceiling learned at limit hits, not identical to Anthropic's accounting.
    """
    total = 0
    if not CLAUDE_PROJECTS.exists():
        return 0
    lo, hi = since.timestamp(), now.timestamp()
    with _transcripts_lock:
        seen = set()
        for path in CLAUDE_PROJECTS.rglob("*.jsonl"):
            key = str(path)
            seen.add(key)
            try:
                st = path.stat()               # before the read: lines added meanwhile are picked up by the next scan
                if st.st_mtime < lo:
                    continue
                entry = _transcripts[key] = _read_transcript(path, st.st_size, st.st_mtime_ns, _transcripts.get(key))
            except OSError:
                continue
            total += sum(n for at, n in zip(entry["at"], entry["tokens"]) if lo <= at < hi)
            if entry["tail"] and lo <= entry["tail"][0] < hi:
                total += entry["tail"][1]
        for key in _transcripts.keys() - seen:
            del _transcripts[key]
    return total


def collect_all() -> list[dict]:
    out = []
    for key in ("codex", "codex2"):
        obs = collect_codex(key)
        if obs:
            out.append(obs)
    return out
