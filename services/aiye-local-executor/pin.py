"""Owner's manual priority for ONE OR TWO executors ("pin"), set with checkboxes on the dashboard.

Why: the owner sees most providers near their limits while MiniMax (a paid plan at ~1% used) is never called, because callers name
their own agents. A pin overrides that on purpose. State lives in `<root>/pin.json`; no file / no agents = the normal algorithm.

Two executors (owner 2026-10-13): jobs go to whichever pinned executor has the MOST FREE CAPACITY (slot cap minus running and queued
jobs; a tie goes to the first one ticked). If one is not ready, exhausted, avoided by the caller or full, the other one takes the
job; if neither can, the normal algorithm runs. The dashboard greys out the other checkboxes once two are ticked.

Slider (shared by both executors; default = strict):
  all      every job goes through the pinned executors, top-tier work included (it runs on that executor's own top rung)
  not_top  the pinned executors take everything EXCEPT work that needs the top tier (role review/analyze/plan, model_tier=premium,
           or an escalation_reason); that follows the normal algorithm - it is neither queued nor forced

A pin never overrides: sensitive jobs, `agent_locked: true`, a caller's `avoid` list (reviewer independence), an executor that is
not ready or whose budget is exhausted, experiments. A caller who names a real agent (not `auto`) is locked against the pin by
default too (owner 2026-10-21, HUB-CODING-FLOOR-001): the pin exists to redirect work the caller left to the router, not to
silently rewrite a caller's own named choice onto a different agent/model. Pass `agent_locked: false` to opt back in to being
pinned over. This default is computed by the caller of `applies()` (executor.py), not here; `applies()` only sees the resolved
`locked` flag.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MODES = ("all", "not_top")
ENTRY_AGENT = {"cursor_auto": "cursor"}      # the dashboard row "Cursor Auto/Composer" pins the executor cursor on its cheap Auto pool
MAX_PINNED = 2
FILE = "pin.json"


def get(root: Path | None) -> dict[str, Any]:
    """{"agents": [...], "agent": first-or-None, "mode": ...}; reads the old single-agent file too."""
    empty = {"agents": [], "agent": None}
    if root is None:
        return empty
    try:
        rec = json.loads((root / FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return empty
    if not isinstance(rec, dict) or rec.get("mode") not in MODES:
        return empty
    agents = rec.get("agents") if isinstance(rec.get("agents"), list) else ([rec["agent"]] if rec.get("agent") else [])
    agents = [a for a in agents if isinstance(a, str)][:MAX_PINNED]
    return {**rec, "agents": agents, "agent": agents[0] if agents else None} if agents else empty


def set_pin(root: Path, agents: Any, mode: str, providers: tuple[str, ...]) -> dict[str, Any]:
    """`agents`: None / "" (clear), one name, or a list of up to two names."""
    if not agents:
        names: list[str] = []
    elif isinstance(agents, str):
        names = [agents]
    else:
        names = [str(a) for a in agents]
    names = list(dict.fromkeys(names))
    if len(names) > MAX_PINNED:
        raise ValueError(f"pin: at most {MAX_PINNED} executors")
    bad = [a for a in names if a not in providers and a not in ENTRY_AGENT]
    if bad:
        raise ValueError("pin: agent must be one of " + ", ".join(providers))
    if mode not in MODES:
        raise ValueError("pin: mode must be one of " + ", ".join(MODES))
    rec = {"agents": names, "agent": names[0] if names else None, "mode": mode,
           "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    tmp = root / (FILE + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(root / FILE)
    return rec


def applies(rec: dict[str, Any], *, agent: str, sensitive: bool, locked: bool, experiment: bool, needs_top: bool,
            avoid: set[str], not_ready: set[str], exhausted: set[str], free: dict[str, int]) -> tuple[str | None, str]:
    """(chosen pinned executor or None, reason). `agent` is what the caller asked for ('auto' or a name);
    `free[a]` = free slots of executor a (cap - running - queued)."""
    pinned = rec.get("agents") or []
    if not pinned:
        return None, "no pin"
    if agent in {ENTRY_AGENT.get(e, e) for e in pinned}:
        return None, "already a pinned executor"
    for flag, why in ((sensitive, "sensitive job"), (locked, "caller set agent_locked"), (experiment, "experiment")):
        if flag:
            return None, why
    if rec.get("mode") == "not_top" and needs_top:
        return None, "needs the top tier (slider: not_top)"
    usable = [a for a in pinned if ENTRY_AGENT.get(a, a) not in avoid and ENTRY_AGENT.get(a, a) not in not_ready and a not in exhausted]
    if not usable:
        return None, "no pinned executor is usable (avoided / not ready / exhausted)"
    roomy = [a for a in usable if free.get(a, 0) > 0] or usable            # all full: still queue behind the pinned ones
    best = max(roomy, key=lambda a: (free.get(a, 0), -pinned.index(a)))   # most free capacity; a tie goes to the first ticked
    return best, f"owner pinned {', '.join(pinned)} (slider: {rec.get('mode')}); {best} has the most free capacity"
