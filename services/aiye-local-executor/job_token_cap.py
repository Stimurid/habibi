"""Live token ceiling for one running job (2026-12-09, HELM-PROJECTB: one MiniMax author ran 173 turns, 347 316 ordinary tokens and
23.4 M cached, and ended FAILED; nothing watched its spend while it ran).

Where the hub can SEE a job's spend while it runs (the opencode family: every assistant message lands in opencode.db with its
session directory = the job's worktree), a watcher thread sums input + output since the job started; past the ceiling it drops
`token-cap.request` into the job folder. The launch loop treats that like a wall-clock limit: the process tree is stopped, the
status is TIMED_OUT and the existing snapshot path keeps the edits on the job's branch.

Two triggers (owner 2026-12-09: limits catch a STUCK job, not a big one; 300-600 K orders and 4-5 h MiniMax jobs are normal):
  * stall   - the job's spend grew by `stall_tokens` while its worktree fingerprint (HEAD + git status + diff + untracked sizes)
              did not change. Not applied to mode=audit nor to the reading roles (review/analyze/plan/classify): they write nothing.
  * ceiling - emergency stop at `max_tokens` ordinary tokens, whatever the worktree does.
Calibration (claim.6b7efc174b84): stall 400 K (300 K would have stopped 3 successful implement jobs of the last 30 days),
ceiling 1.5 M (p99 job = 661 K).

CLIs without a live meter (claude, cursor, codex) are not watched: their ceiling is BOUNDED_ESTIMATE (wall clock only), and the
receipt says so instead of pretending a token limit held.

Config `job_token_cap.json` in the hub root (all keys optional):
    {"enabled": true, "max_tokens": 1500000, "stall_tokens": 400000, "by_role": {}, "check_every_s": 30,
     "order_hold_tokens": 1000000, "order_hold_mode": "warn", "exempt_agents": ["tyumgu", "mai", ...]}
`exempt_agents` (owner 2026-12-26): free executors (the exempt list of daily_paid_token_cap.json + local + web chats) get no
ceiling, no stall rule and no order hold; time (`max_seconds`) and `max_turns` limits stay. A spec's own `max_job_tokens` is
also ignored for them.
A spec may carry its own `max_job_tokens`. Kill switch: AIYE_JOB_TOKEN_CAP=off.

`order_hold_mode` belongs to order_hold.py, not to the stall/ceiling rules below: "warn" (the default since owner
2026-12-22) only shows a HUMAN panel line, "hold" is the owner's explicit choice to pause the whole order.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import job_attribution

REQUEST = "token-cap.request"
DEFAULTS: dict[str, Any] = {"enabled": False, "max_tokens": None, "stall_tokens": None, "by_role": {}, "check_every_s": 30,
                            "stall_exempt_modes": ["audit"], "stall_exempt_roles": ["review", "analyze", "plan", "classify"],
                            "order_hold_mode": "warn",   # order_hold.py: warn (panel line only) or hold (the order waits)
                            # owner 2026-12-26: free executors are never token-capped (no ceiling, no stall, no order hold).
                            # Matched on the order's LOGICAL agent (spec["agent"]), not on the binary: tyumgu/mai run through the
                            # opencode wrapper but are not paid opencode (MiniMax).
                            "exempt_agents": ["tyumgu", "mai", "openrouter", "local", "gemini_web", "deepseek_web",
                                              "qwen_web", "zai_web"]}
METERED_AGENTS = job_attribution._OPENCODE_AGENTS


def config(root: Path) -> dict[str, Any]:
    try:
        cfg = json.loads((Path(root) / "job_token_cap.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    return {**DEFAULTS, **(cfg if isinstance(cfg, dict) else {})}


def exempt(cfg: dict[str, Any], spec: dict[str, Any]) -> bool:
    """True when the order's logical agent is a free executor listed in `exempt_agents` (read from the config on every start)."""
    agent = str(spec.get("agent") or "").strip().lower()
    return bool(agent) and agent in {str(a).strip().lower() for a in (cfg.get("exempt_agents") or ())}


def ceiling(cfg: dict[str, Any], spec: dict[str, Any]) -> int | None:
    if exempt(cfg, spec):
        return None
    if spec.get("max_job_tokens"):
        return int(spec["max_job_tokens"])
    if os.environ.get("AIYE_JOB_TOKEN_CAP", "on").lower() == "off" or not cfg.get("enabled"):
        return None
    by_role = cfg.get("by_role") or {}
    value = by_role.get(str(spec.get("role") or "")) or cfg.get("max_tokens")
    return int(value) if value else None


def stall_limit(cfg: dict[str, Any], spec: dict[str, Any]) -> int | None:
    """Tokens a writing job may spend without touching its worktree; None where the rule does not apply."""
    if os.environ.get("AIYE_JOB_TOKEN_CAP", "on").lower() == "off" or not cfg.get("enabled") or not cfg.get("stall_tokens"):
        return None
    if exempt(cfg, spec):
        return None
    if str(spec.get("mode") or "") in set(cfg.get("stall_exempt_modes") or ()):
        return None
    if str(spec.get("role") or "") in set(cfg.get("stall_exempt_roles") or ()):
        return None
    return int(cfg["stall_tokens"])


def fingerprint(worktree: str) -> str | None:
    """One hash of what the job has produced so far: HEAD, git status, the diff of tracked files, and size+mtime of untracked
    files (status alone does not change when an already-new file is edited again). None when git cannot read the folder."""
    h = hashlib.sha256()
    try:
        for args in (["rev-parse", "HEAD"], ["status", "--porcelain=v1", "-uall"], ["diff", "HEAD", "--no-color"]):
            p = subprocess.run(["git", "-C", str(worktree), *args], capture_output=True, timeout=60,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            h.update(p.stdout)
        p = subprocess.run(["git", "-C", str(worktree), "ls-files", "--others", "--exclude-standard", "-z"], capture_output=True,
                           timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for name in sorted(p.stdout.split(b"\0")):
            if name:
                try:
                    st = (Path(worktree) / name.decode("utf-8", "replace")).stat()
                    h.update(b"%s:%d:%d" % (name, st.st_size, st.st_mtime_ns))
                except OSError:
                    h.update(name)
    except (OSError, subprocess.SubprocessError):
        return None
    return h.hexdigest()


def metering(agent: str | None) -> str:
    return "EXACT" if agent in METERED_AGENTS else "BOUNDED_ESTIMATE"


def spent(records: Iterable[dict[str, Any]], worktree: str | None) -> int:
    """input + output (cache reads apart) of the records that belong to this worktree."""
    want = job_attribution._norm(worktree) if worktree else None
    total = 0
    for r in records:
        if want and job_attribution._norm(r.get("workspace")) != want:
            continue
        total += job_attribution._tokens(r.get("input")) + job_attribution._tokens(r.get("output"))
    return total


def _opencode_db() -> Path:
    return Path(os.path.expandvars(r"%USERPROFILE%\.local\share\opencode\opencode.db"))


def watch(folder: Path, spec: dict[str, Any], worktree: str | None, started: datetime, limit: int | None,
          stop: threading.Event, *, every_s: float = 30,
          records: Callable[[datetime, datetime], Iterable[dict[str, Any]]] | None = None,
          stall: int | None = None, fingerprint: Callable[[str], str | None] | None = None) -> None:
    """Loop until `stop` is set; write the request file once the job is stuck (spend grew by `stall` with the worktree
    unchanged) or its measured spend reaches the emergency ceiling `limit`."""
    read = records or (lambda since, until: job_attribution.opencode_records(_opencode_db(), since, until))
    fp_of = fingerprint or globals()["fingerprint"]
    last_fp = fp_of(worktree) if stall and worktree else None
    baseline = 0
    while not stop.wait(every_s):
        now = datetime.now(timezone.utc)
        used = spent(read(started, now), worktree)
        hit = None
        if stall and worktree:
            fp = fp_of(worktree)
            if fp is None or fp != last_fp:     # changed (or unreadable: never stop a job on a blind spot)
                last_fp, baseline = fp, used
            elif used - baseline >= stall:
                hit = {"kind": "stall", "limit": stall, "since_change": used - baseline}
        if hit is None and limit and used >= limit:
            hit = {"kind": "ceiling", "limit": limit}
        if hit:
            (Path(folder) / REQUEST).write_text(json.dumps({"at": now.isoformat(), "used": used, **hit}), encoding="utf-8")
            return


def start(root: Path, folder: Path, spec: dict[str, Any], worktree: str | None) -> threading.Event | None:
    """Start the watcher for a metered agent with a ceiling or a stall rule; returns the event that stops it (set it when the
    job ends)."""
    cfg = config(root)
    limit, stall = ceiling(cfg, spec), stall_limit(cfg, spec)
    if not (limit or stall) or not worktree or metering(spec.get("agent")) != "EXACT":
        return None
    stop = threading.Event()
    every = float(cfg.get("check_every_s") or 30)
    threading.Thread(target=watch, args=(folder, spec, worktree, datetime.now(timezone.utc), limit, stop),
                     kwargs={"every_s": every, "stall": stall}, daemon=True, name=f"token-cap-{Path(folder).name}").start()
    return stop


def reason(folder: Path) -> str | None:
    """The TIMED_OUT reason when the watcher fired, else None."""
    try:
        d = json.loads((Path(folder) / REQUEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if d.get("kind") == "stall":
        return (f"stuck: {d.get('since_change')} ordinary tokens spent with the worktree unchanged (stall limit "
                f"{d.get('limit')}, total {d.get('used')}); partial work preserved")
    return f"token cap: {d.get('used')} ordinary tokens reached the job ceiling {d.get('limit')}; partial work preserved"
