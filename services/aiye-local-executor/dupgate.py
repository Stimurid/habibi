"""Intake gate against duplicate work (owner 2026-10-14, backlog B22): two Claude Code sessions built the same loop feature in parallel for hours (about 30 jobs
each) and nobody saw it. The cheapest place to stop that is the moment of submission: a job that is the same (or almost the same) as one already queued, running or
finished in the last day for ANOTHER caller is refused with the other job's number, so the caller can read its report instead of paying for a second run.

A hit needs: the same repository, and either the same ticket + role with a similar prompt, or a very similar prompt of real length (short prompts are only duplicates
when equal after normalisation: a batch of one-line classification jobs differs in a few words and must not collide). Never a duplicate: hub-made jobs (internal
submit, retries, fixes, nested spawns), steps of the same order/plan, jobs chained with `after`, experiments, jobs of the SAME session. Failed, cancelled, timed-out
and interrupted jobs do not count (running the job again is legitimate). One line gets past the gate: `duplicate_ok="why this is different"` or `supersedes=<job id>`.

Mode: `<root>/dupgate.json` {"mode": "refuse" | "advice" | "off"} or the env AIYE_DUPLICATE_GATE; default refuse. The owner can switch it without a restart.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WINDOW_HOURS = 24
LONG_PROMPT = 400            # chars: below this only an exact (normalised) match counts
SIMILAR = 0.85               # word-set similarity of two prompts that makes them the same job
SAME_TICKET_SIMILAR = 0.6    # ... when ticket, role and repository are also the same
COUNTED = ("QUEUED", "RUNNING", "SUCCEEDED")
MODES = ("refuse", "advice", "off")
WORD = re.compile(r"[\w]{4,}", re.UNICODE)


def mode(root: Path | None) -> str:
    env = os.environ.get("AIYE_DUPLICATE_GATE", "").strip().lower()
    if env in MODES:
        return env
    try:
        m = json.loads((root / "dupgate.json").read_text(encoding="utf-8-sig")).get("mode") if root else None
    except (OSError, ValueError, AttributeError):
        m = None
    return m if m in MODES else "refuse"


def set_mode(root: Path, new: str, by: str = "") -> dict[str, Any]:
    if new not in MODES:
        raise ValueError("dupgate: mode must be one of " + ", ".join(MODES))
    rec = {"mode": new, "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by[:80]}
    tmp = root / "dupgate.json.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(root / "dupgate.json")
    return rec


def _norm(text: str) -> str:
    return " ".join(WORD.findall(str(text or "").lower()))


def _words(text: str) -> set[str]:
    return set(WORD.findall(str(text or "").lower()))


def similarity(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def _session(spec: dict[str, Any]) -> str | None:
    c = spec.get("caller") or {}
    return c.get("session_id") or None


def other_caller(new: dict[str, Any], old: dict[str, Any]) -> bool:
    """Only work of ANOTHER caller can be a duplicate. Two known sessions decide by themselves; when one is unknown the client name decides
    (two chats through the same client name with no session id cannot be told apart, and a false refusal costs more than a duplicate)."""
    a, b = _session(new), _session(old)
    if a and b:
        return a != b
    return str(new.get("client") or "") != str(old.get("client") or "")


def exempt(spec: dict[str, Any], internal: bool, nested: bool) -> str | None:
    """Why this job is never checked (None = it is)."""
    if internal or nested:
        return "hub-made or nested"
    for key, why in (("duplicate_ok", "duplicate_ok given"), ("supersedes", "supersedes given"), ("experiment", "experiment"), ("after", "chained with after"),
                     ("retry_of", "retry"), ("fix_for", "fix round")):
        if spec.get(key):
            return why
    return None


def _age_hours(spec: dict[str, Any]) -> float:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(spec["created_at"])).total_seconds() / 3600
    except (KeyError, ValueError, TypeError):
        return 1e9


def find_duplicate(root: Path, new: dict[str, Any], prompt: str, read_json) -> dict[str, Any] | None:
    """The first existing job that counts as the same work as `new`, or None. `new` is a validated spec (with caller), `prompt` its text."""
    repo = str(new.get("repo") or "").lower().rstrip("\\/")
    my_norm = _norm(prompt)
    cutoff = time.time() - WINDOW_HOURS * 3600
    jobs = root / "jobs"
    for folder in sorted(jobs.glob("jx-*"), key=lambda p: p.stat().st_mtime, reverse=True):
        if folder.stat().st_mtime < cutoff:
            break                                                    # newest first: everything after is older than the window
        spec = read_json(folder / "spec.json") or {}
        if not spec or _age_hours(spec) > WINDOW_HOURS:
            continue
        if spec.get("synthetic_web_order_completion"):
            continue                                                 # self-reported completion is not a provider job
        state = (read_json(folder / "status.json") or {}).get("state")
        if state not in COUNTED:
            continue
        if new.get("order_id") and spec.get("order_id") == new["order_id"]:
            continue                                                 # steps of the same order or plan
        if not other_caller(new, spec):
            continue                                                 # the same session / client follows its own work
        if spec.get("depth") or (spec.get("caller") or {}).get("kind") == "hub_internal" or spec.get("experiment"):
            continue
        if str(spec.get("repo") or "").lower().rstrip("\\/") != repo:
            continue
        other = (folder / "prompt.txt").read_text(encoding="utf-8", errors="replace") if (folder / "prompt.txt").exists() else ""
        sim = similarity(prompt, other)
        same_line = bool(new.get("ticket")) and new.get("ticket") == spec.get("ticket") and new.get("role") == spec.get("role")
        if len(my_norm) < LONG_PROMPT or len(_norm(other)) < LONG_PROMPT:
            hit = bool(my_norm) and my_norm == _norm(other)
        else:
            hit = sim >= SIMILAR or (same_line and sim >= SAME_TICKET_SIMILAR)
        if hit:
            return {"job_id": spec.get("job_id") or folder.name, "ticket": spec.get("ticket"), "agent": spec.get("agent"), "role": spec.get("role"), "state": state,
                    "client": spec.get("client"), "session": _session(spec), "age_minutes": round(_age_hours(spec) * 60), "similarity": round(sim, 2),
                    "purpose": str(spec.get("purpose") or "")[:120]}
    return None


def refusal(hit: dict[str, Any]) -> str:
    return (f"DUPLICATE_JOB: this is the same work as job {hit['job_id']} (ticket {hit.get('ticket') or '-'}, {hit.get('agent')}/{hit.get('role')}, {hit['state']}, "
            f"submitted {hit['age_minutes']} min ago by {hit.get('client') or '?'}, similarity {hit['similarity']}). Nothing was queued. Read its result instead "
            f"(executor_report {hit['job_id']}) or wait for it. If your job really differs, repeat the call with duplicate_ok=\"why it differs\" "
            f"(or supersedes=\"{hit['job_id']}\" if it is meant to replace that one).")


def stopped_count(root: Path | None, hours: float = WINDOW_HOURS, now: datetime | None = None) -> int:
    """Number of DUPLICATE_REFUSED events in the last ``hours`` (B22 panel counter, 2026-11-21).
    Reads only the tail of the events log; never raises."""
    if root is None:
        return 0
    path = root / "logs" / "events.jsonl"
    cutoff = (now or datetime.now(timezone.utc)).timestamp() - hours * 3600
    n = 0
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - 4_000_000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    for line in lines:
        if "DUPLICATE_REFUSED" not in line:
            continue
        try:
            rec = json.loads(line)
            at = datetime.fromisoformat(str(rec["at"]).replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
        except (ValueError, KeyError, TypeError):
            continue
        if rec.get("kind") == "DUPLICATE_REFUSED" and at.timestamp() >= cutoff:
            n += 1
    return n
