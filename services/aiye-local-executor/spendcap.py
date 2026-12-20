"""Hub-side spend cap for PAID API agents (owner 2026-10-15: a trial of Claude Sonnet 5.5 through the hub, up to 10 USD).

The Anthropic API agent is the opencode CLI with a provider config that carries the model's price, so every assistant message in opencode's own database
records an exact USD `cost`. After each job of a capped agent the hub re-adds those costs since the cap was set (a read-only query, cached in
`<root>/spend_caps.json`) and, when the sum reaches the cap, the agent is blocked like a manual stop (block.agents): no new work is routed to it, queued
jobs are re-routed, running jobs finish. The numbers are the hub's estimate from the price table, NOT the vendor's invoice; the owner's Console shows the truth
(Billing). A running job can overshoot the cap by its own cost, so the agent runs one job at a time.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FILE = "spend_caps.json"
OPENCODE_DB = Path(os.environ.get("AIYE_OPENCODE_DB", os.path.expandvars(r"%USERPROFILE%\.local\share\opencode\opencode.db")))
PROVIDER_ID = {"anthropic": "anthropic"}          # hub agent -> opencode providerID of its messages


def _load(root: Path) -> dict[str, Any]:
    try:
        d = json.loads((root / FILE).read_text(encoding="utf-8-sig"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(root: Path, state: dict[str, Any]) -> None:
    tmp = root / (FILE + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(root / FILE)


def set_cap(root: Path, agent: str, usd: float, by: str = "") -> dict[str, Any]:
    if agent not in PROVIDER_ID:
        raise ValueError("spendcap: agent must be one of " + ", ".join(PROVIDER_ID))
    if not 0 < float(usd) <= 1000:
        raise ValueError("spendcap: cap must be in (0, 1000] USD")
    state = _load(root)
    state[agent] = {"cap_usd": float(usd), "since_ms": int(time.time() * 1000), "spent_usd": 0.0, "requests": 0, "tokens": 0,
                    "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by[:80]}
    _save(root, state)
    return state[agent]


def set_credit(root: Path, agent: str, usd: float, expires_at: str) -> dict[str, Any]:
    """Record the credit the owner's Billing page shows (amount and the day it burns off) next to the cap, so the dashboard can show the estimated rest of it."""
    state = _load(root)
    if agent not in state:
        raise ValueError("spendcap: set a cap first")
    state[agent].update(credit_usd=float(usd), credit_expires_at=expires_at)
    _save(root, state)
    return state[agent]


def clear_cap(root: Path, agent: str) -> None:
    state = _load(root)
    state.pop(agent, None)
    _save(root, state)


def _query(db: Path, provider_id: str, since_ms: int) -> tuple[float, int, int]:
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=20)
    try:
        cost, n, tokens = 0.0, 0, 0
        for (data,) in con.execute("select data from message where time_created >= ? and data like ?", (since_ms, f'%"providerID":"{provider_id}"%')):
            try:
                j = json.loads(data)
            except ValueError:
                continue
            if j.get("role") != "assistant" or j.get("providerID") != provider_id:
                continue
            t = j.get("tokens") or {}
            cost += float(j.get("cost") or 0)
            n += 1
            tokens += int(t.get("input") or 0) + int(t.get("output") or 0) + int(t.get("reasoning") or 0) + int((t.get("cache") or {}).get("write") or 0)
        return cost, n, tokens
    finally:
        con.close()


def _ledger(root: Path, agent: str, since_ms: int) -> tuple[float, int, int]:
    """Direct API runs (direct_run.py) write their own usage lines; add them to what opencode's database knows."""
    cost, n, tokens = 0.0, 0, 0
    try:
        lines = (root / "direct_usage.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return cost, n, tokens
    for line in lines:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("agent") == agent and int(j.get("at_ms") or 0) >= since_ms:
            cost += float(j.get("cost_usd") or 0)
            n += 1
            tokens += int(j.get("input") or 0) + int(j.get("output") or 0) + int(j.get("cache_write") or 0)
    return cost, n, tokens


def refresh(root: Path, agent: str, db: Path | None = None) -> dict[str, Any] | None:
    """Re-add the cost since the cap was set; keeps the old numbers when the database cannot be read. None = no cap for this agent."""
    state = _load(root)
    rec = state.get(agent)
    if not rec:
        return None
    try:
        cost, n, tokens = _query(db or OPENCODE_DB, PROVIDER_ID[agent], int(rec["since_ms"]))
    except (sqlite3.Error, OSError):
        return rec
    lc, ln, lt = _ledger(root, agent, int(rec["since_ms"]))
    cost, n, tokens = cost + lc, n + ln, tokens + lt
    rec.update(spent_usd=round(cost, 4), requests=n, tokens=tokens, updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    state[agent] = rec
    _save(root, state)
    return rec


def exceeded(root: Path | None, agent: str) -> bool:
    rec = _load(root).get(agent) if root else None
    return bool(rec) and float(rec.get("spent_usd") or 0) >= float(rec.get("cap_usd") or 0)


def capped_agents(root: Path | None) -> set[str]:
    return {a for a in _load(root) if exceeded(root, a)} if root else set()


def status(root: Path) -> dict[str, Any]:
    return {a: {**rec, "exceeded": exceeded(root, a)} for a, rec in _load(root).items()}
