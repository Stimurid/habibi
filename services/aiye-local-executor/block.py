"""Owner's BLOCK on executors: the opposite of the pin. A blocked executor receives no new work until the owner releases it.
Two kinds of entry: "cursor" blocks the whole executor; "cursor:named" blocks only its NAMED models (claude/gpt through the plan's API pool) while the cheap
Auto/Composer pool stays open (2026-10-13: Cursor's named-model pool was at 96% - "You've hit your usage limit" - while its Auto pool was at 6%).

Why (owner 2026-10-13): Cursor Pro+ was near 90% of its monthly plan with about 24 days to the reset, while callers kept naming it. A block is a
hard stop, set with a checkbox on the dashboard; state lives in `<root>/blocked.json`.

  - a NEW job that names a blocked agent is refused with a typed error (the caller must choose another executor);
  - auto-routing and the pin skip blocked executors;
  - a job that is already QUEUED on a blocked executor is re-routed to the best other one when the scheduler reaches it (or cancelled when the
    caller set `agent_locked`), so reviews and chained steps do not hang;
  - jobs that are already RUNNING are left to finish (they are time-bounded); cancel them by hand if that is not wanted.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FILE = "blocked.json"


def get(root: Path | None) -> dict[str, Any]:
    empty = {"agents": [], "reason": ""}
    if root is None:
        return empty
    try:
        rec = json.loads((root / FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return empty
    agents = [a for a in (rec.get("agents") or []) if isinstance(a, str)] if isinstance(rec, dict) else []
    return {**rec, "agents": agents} if agents else empty


GATED_AGENTS = {"tyumgu": "tyumgu", "anthropic": "anthropic_api", "mai": "mai"}          # hub executors that sit behind an owner gate of aorus_llm.gates: a CLOSED gate blocks them like a manual stop


def closed_gates() -> set[str]:
    try:
        from aorus_llm import gates
        return {a for a, gate in GATED_AGENTS.items() if not gates.is_open(gate)}
    except Exception:  # noqa: BLE001 - if the gates file cannot be read the safe answer is "closed"
        return set(GATED_AGENTS)


def agents(root: Path | None) -> set[str]:
    """Executors blocked as a whole: stopped by the owner on the dashboard, or behind a closed owner gate."""
    import cursor_spend
    import spendcap
    # The daily token admission cap is CLIENT-scoped (e.g. HESTIA), while
    # block.agents() is an AGENT-global stop.  Folding the HESTIA cap into
    # this set blocked independent clients like METAXY.  The scheduler
    # enforces daily_token_cap.admission(root, spec, active_specs) on each
    # matching paid job and remains fail-closed for HESTIA unknown usage.
    return ({a for a in get(root)["agents"] if ":" not in a} | closed_gates()
            | spendcap.capped_agents(root) | cursor_spend.capped_agents(root))   # cursor: its dollar spend cap is used up (live money)


def auto_agents(root: Path | None) -> set[str]:
    """Executors whose cheap Auto/Composer pool is blocked (the entry "cursor_auto" stands for the Auto pool of cursor)."""
    return {"cursor"} if "cursor_auto" in get(root)["agents"] else set()


def named_agents(root: Path | None) -> set[str]:
    """Executors whose NAMED models are blocked (entries written as "agent:named")."""
    return {a.split(":")[0] for a in get(root)["agents"] if a.endswith(":named")}


def model_blocked(root: Path | None, agent: str, model: str, cheap_model: str) -> bool:
    """True if this agent+model must get no new work: the whole agent is blocked, or only its named models are and this is one of them
    (the cheap rung, the CLI default and "auto" are the open Auto pool)."""
    if agent in agents(root):
        return True
    if agent in auto_agents(root) and (not model or model in (cheap_model, "auto")):          # the cheap rung, "auto" and the CLI default draw on the Auto pool
        return True
    return agent in named_agents(root) and bool(model) and model not in (cheap_model, "auto")


def set_blocked(root: Path, names: Any, providers: tuple[str, ...], reason: str = "") -> dict[str, Any]:
    names = [] if not names else ([names] if isinstance(names, str) else [str(n) for n in names])
    names = list(dict.fromkeys(names))
    bad = [n for n in names if n.split(":")[0] not in providers + ("cursor_auto",) or (":" in n and not n.endswith(":named"))]
    if bad:
        raise ValueError("block: agent must be one of " + ", ".join(providers))
    if len({n for n in names if ":" not in n}) >= len(providers):
        raise ValueError("block: at least one executor must stay unblocked")
    rec = {"agents": names, "reason": reason[:200], "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    tmp = root / (FILE + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(root / FILE)
    return rec
