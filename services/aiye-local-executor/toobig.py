"""Intake gate for jobs that are too big to be one unit of work (backlog B3b).

A single prompt over ~6000 characters, or a long wall-clock / turn budget without an
``order_id``, is a signal that the caller should hand the goal to ``executor_plan``
instead of one CLI job. Advice is always emitted from ``advise()``; the hard refuse
is optional and switchable.

Mode: ``<root>/intake.json`` ``{"mode": "refuse" | "advice" | "off"}`` or the env
``AIYE_TOO_BIG``; default ``advice`` (warn, still queue). The owner can switch it
without a restart.

Auto-handover (order B / RC3): when advice ``too_big`` / ``oversized_job`` fires on a
code job with a repository, ``submit`` may call ``plan.create_plan`` itself instead of
queuing the oversized unit. Per-request ``auto_plan_if_oversized=true``, or the hub
switch ``AIYE_AUTO_PLAN=on|off`` / ``<root>/auto_plan.json`` (default ``off`` for
standalone jobs). Orders are classified separately by ``estimate_order_size``
(thresholds in ``routing_rules.json`` ``order_size``) and default auto-plan **on**.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROMPT_CHARS = 6000
MAX_SECONDS = 3600
MAX_TURNS = 100
MODES = ("refuse", "advice", "off")
DEFAULT = "advice"
REFUSAL = ("TOO_BIG: hand over as executor_plan or pass goal and unit='small'")
AUTO_PLAN_MODES = ("on", "off")
DEFAULT_AUTO_PLAN = "off"
DEFAULT_ORDER_AUTO_PLAN = "on"
OVERSIZE_ADVICE = frozenset({"too_big", "oversized_job"})


class AutoPlanHandover(Exception):
    """Submit diverted: the oversized job was handed to ``executor_plan`` instead of queued."""

    def __init__(self, rec: dict[str, Any], advice: list[dict[str, Any]]):
        self.rec = rec
        self.advice = advice
        super().__init__(rec.get("plan_id") or "auto-plan")


def mode(root: Path | None) -> str:
    env = os.environ.get("AIYE_TOO_BIG", "").strip().lower()
    if env in MODES:
        return env
    try:
        m = json.loads((root / "intake.json").read_text(encoding="utf-8-sig")).get("mode") if root else None
    except (OSError, ValueError, AttributeError):
        m = None
    return m if m in MODES else DEFAULT


def set_mode(root: Path, new: str, by: str = "") -> dict[str, Any]:
    if new not in MODES:
        raise ValueError("toobig: mode must be one of " + ", ".join(MODES))
    rec = {"mode": new, "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by[:80]}
    tmp = root / "intake.json.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(root / "intake.json")
    return rec


def oversized_budget(clean: dict[str, Any], max_turns_explicit: bool = True) -> bool:
    """Long wall-clock or turn budget without an order/plan step."""
    if clean.get("order_id"):
        return False
    return clean.get("max_seconds", 0) >= MAX_SECONDS or (
        max_turns_explicit and clean.get("max_turns", 0) > MAX_TURNS)


def oversized_prompt(clean: dict[str, Any]) -> bool:
    """Prompt longer than one job should carry, without an order/plan step."""
    if clean.get("order_id"):
        return False
    return len(clean.get("prompt") or "") > PROMPT_CHARS


def triggers(clean: dict[str, Any], max_turns_explicit: bool = True) -> bool:
    """Hard-gate predicate: prompt size or long budget, never for plan/order steps."""
    return oversized_prompt(clean) or oversized_budget(clean, max_turns_explicit)


def auto_plan_mode(root: Path | None) -> str:
    env = os.environ.get("AIYE_AUTO_PLAN", "").strip().lower()
    if env in AUTO_PLAN_MODES:
        return env
    try:
        m = json.loads((root / "auto_plan.json").read_text(encoding="utf-8-sig")).get("mode") if root else None
    except (OSError, ValueError, AttributeError):
        m = None
    return m if m in AUTO_PLAN_MODES else DEFAULT_AUTO_PLAN


def set_auto_plan_mode(root: Path, new: str, by: str = "") -> dict[str, Any]:
    if new not in AUTO_PLAN_MODES:
        raise ValueError("auto_plan: mode must be one of " + ", ".join(AUTO_PLAN_MODES))
    rec = {"mode": new, "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by[:80]}
    tmp = root / "auto_plan.json.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(root / "auto_plan.json")
    return rec


def auto_plan_requested(root: Path | None, raw: dict[str, Any]) -> bool:
    """Per-request flag wins; otherwise the hub switch (default off)."""
    if "auto_plan_if_oversized" in raw:
        return bool(raw.get("auto_plan_if_oversized"))
    return auto_plan_mode(root) == "on"


def should_auto_plan(root: Path | None, raw: dict[str, Any], clean: dict[str, Any],
                     *, nested: bool = False, internal: bool = False) -> bool:
    """Code + repo + oversized advice + switch/flag; never for nested/internal/plan/order steps.

    An ORDER is classified in ``pipeline.create_order`` via ``estimate_order_size``
    before a step ``order_id`` exists. Re-splitting a plan move or an order author
    here would fight callers who already handed the goal to ``executor_plan``.
    """
    if nested or internal or clean.get("order_id"):
        return False
    if not auto_plan_requested(root, raw):
        return False
    if clean.get("mode") != "code" or not clean.get("repo"):
        return False
    codes = {a.get("code") for a in (clean.get("advice") or [])}
    return bool(codes & OVERSIZE_ADVICE)


def order_size_config(root: Path | None = None) -> dict[str, Any]:
    """Thresholds for order intake. Package table first; ``<root>/order_size.json`` may overlay."""
    try:
        table = json.loads((HERE / "routing_rules.json").read_text(encoding="utf-8")).get("order_size") or {}
    except (OSError, ValueError):
        table = {}
    if root:
        try:
            overlay = json.loads((root / "order_size.json").read_text(encoding="utf-8-sig"))
            if isinstance(overlay, dict):
                table = {**table, **overlay}
        except (OSError, ValueError):
            pass
    return table


def _int_threshold(raw: Any, default: int) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def estimate_order_size(order: dict[str, Any], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Data-driven size class for an ORDER (goal + scenarios + author prompt + claimed unit_size)."""
    table = cfg if cfg is not None else order_size_config()
    signals_tbl = table.get("signals") or {}
    hard_tbl = table.get("hard") or {}
    unit_signal = {str(x).lower() for x in (table.get("unit_size_signal") or ())}
    hard_units = {str(x).lower() for x in (hard_tbl.get("unit_sizes") or ())}
    min_signals = max(1, _int_threshold(table.get("min_signals"), 2))
    author = order.get("author") if isinstance(order.get("author"), dict) else {}
    prompt = str((author or {}).get("prompt") or order.get("prompt") or "")
    goal = str(order.get("goal") or "")
    scenarios = [s for s in (order.get("scenarios") or []) if str(s).strip()]
    unit_size = str((author or {}).get("unit_size") or order.get("unit_size") or "").lower() or None
    prompt_chars, goal_chars, n_scen = len(prompt), len(goal), len(scenarios)
    fired: list[str] = []
    if prompt_chars >= _int_threshold(signals_tbl.get("prompt_chars"), PROMPT_CHARS):
        fired.append("prompt_chars")
    if n_scen >= _int_threshold(signals_tbl.get("scenarios"), 8):
        fired.append("scenarios")
    if goal_chars >= _int_threshold(signals_tbl.get("goal_chars"), 1500):
        fired.append("goal_chars")
    if unit_size in unit_signal:
        fired.append("unit_size")
    hard_fired: list[str] = []
    if prompt_chars >= _int_threshold(hard_tbl.get("prompt_chars"), PROMPT_CHARS):
        hard_fired.append("prompt_chars")
    if n_scen >= _int_threshold(hard_tbl.get("scenarios"), 99):
        hard_fired.append("scenarios")
    if unit_size in hard_units:
        hard_fired.append("unit_size")
    oversized = bool(hard_fired) or len(fired) >= min_signals
    bits = []
    if "prompt_chars" in fired or "prompt_chars" in hard_fired:
        bits.append(f"{prompt_chars}-char prompt")
    if "scenarios" in fired or "scenarios" in hard_fired:
        bits.append(f"{n_scen} scenarios")
    if "goal_chars" in fired:
        bits.append(f"{goal_chars}-char goal")
    if unit_size and ("unit_size" in fired or "unit_size" in hard_fired):
        bits.append(f"unit_size={unit_size}")
    if oversized:
        reason = "order looks bigger than one author window: " + (", ".join(bits) or "hard size threshold")
        reason += "; the hub will hand the goal to executor_plan instead of one author job"
        klass = "oversized"
    else:
        reason = "order fits one author window (" + (", ".join(bits) or f"{prompt_chars} chars, {n_scen} scenarios") + ")"
        klass = "small"
    return {
        "class": klass,
        "oversized": oversized,
        "signals": fired,
        "hard_signals": hard_fired,
        "prompt_chars": prompt_chars,
        "goal_chars": goal_chars,
        "scenarios": n_scen,
        "unit_size": unit_size,
        "thresholds": {"signals": dict(signals_tbl), "hard": dict(hard_tbl), "min_signals": min_signals,
                       "unit_size_signal": sorted(unit_signal)},
        "reason": reason,
    }


def auto_plan_requested_for_order(root: Path | None, raw: dict[str, Any]) -> bool:
    """Per-request flag wins; else the hub switch; else ON (orders only)."""
    if isinstance(raw, dict) and "auto_plan_if_oversized" in raw:
        return bool(raw.get("auto_plan_if_oversized"))
    author = raw.get("author") if isinstance(raw, dict) else None
    if isinstance(author, dict) and "auto_plan_if_oversized" in author:
        return bool(author.get("auto_plan_if_oversized"))
    env = os.environ.get("AIYE_AUTO_PLAN", "").strip().lower()
    if env in AUTO_PLAN_MODES:
        return env == "on"
    try:
        m = json.loads((root / "auto_plan.json").read_text(encoding="utf-8-sig")).get("mode") if root else None
    except (OSError, ValueError, AttributeError):
        m = None
    if m in AUTO_PLAN_MODES:
        return m == "on"
    return DEFAULT_ORDER_AUTO_PLAN == "on"


def should_auto_plan_order(root: Path | None, order: dict[str, Any], estimate: dict[str, Any]) -> bool:
    """Oversized ORDER + switch/flag (default on). Callers who already split use executor_plan.
    Owner 2026-12-09: the caller's explicit auto_plan_if_oversized=true splits the order whatever its size."""
    author = order.get("author") if isinstance(order.get("author"), dict) else {}
    if order.get("auto_plan_if_oversized") is True or author.get("auto_plan_if_oversized") is True:
        return True
    if not estimate.get("oversized"):
        return False
    return auto_plan_requested_for_order(root, order)


def handover_request(clean: dict[str, Any]) -> dict[str, Any]:
    """Build the ``create_plan`` request from a validated oversized submit."""
    goal = str(clean.get("outcome") or "").strip()
    if len(goal) < 20:
        goal = clean["prompt"]
    return {
        "goal": goal,
        "repo": clean["repo"],
        "ref": clean.get("ref") or clean.get("base_sha") or clean.get("base_ref"),
        "ticket": clean.get("ticket"),
        "client": clean.get("client"),
        "urgency": clean.get("urgency"),
        "deliver_by": clean.get("deliver_by"),
        "decision_id": clean.get("decision_id"),
        "references": list(clean.get("goal_refs") or []),
        "scenarios": [],
    }
