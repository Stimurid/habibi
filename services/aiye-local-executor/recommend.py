"""Read-only pre-action recommendation hook for the hub (`executor_recommend_action`).

Uses the vendored planner (services/uepplan, from the Codex prototype USER-EFFORT-PREDICTIVE-PLANNING-001) to compare
different ways of getting something done BEFORE work starts or the user is asked to do something by hand. It does
not submit, schedule or execute anything and it is not a queue: the existing executor stays the only queue.

What the hub adds itself: a live `delegate_to_hub` alternative built from provider readiness, budget pressure, queue
depth, past job statistics and the model advice. What the caller adds: any other way (ask the user, a Git donor, an
existing tool, a physical path ...) in a compact form that is expanded here. Costs are RANGES with a source and a
confidence; the planner picks only by strict interval dominance or an explicit first priority and otherwise abstains.

Every decision is appended to a hash-chained ledger (logs/planner_ledger.jsonl); its `decision_id` can be passed
to `submit` so the job receipt points back to the recommendation.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "uepplan"))

from uepplan.ledger import append_event  # noqa: E402
from uepplan.planner import COST_DIMENSIONS, plan  # noqa: E402

UNITS = {"time_to_result_min": "minutes", "money": "currency_units", "user_attention_min": "minutes",
         "user_actions": "count", "user_switches": "count", "setup_min": "minutes",
         "maintenance_min": "minutes_per_horizon", "risk_points": "ordinal_0_10"}
COMPACT_TO_DIM = {"time": "time_to_result_min", "money": "money", "attention": "user_attention_min",
                  "actions": "user_actions", "switches": "user_switches", "setup": "setup_min",
                  "maintenance": "maintenance_min", "risk": "risk_points"}
DEFAULT_BUDGET = {"time_to_result_min": 120, "user_attention_min": 30, "money": 0}
FRESHNESS_SECONDS = 3600
LEDGER = "planner_ledger.jsonl"


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _range(value: Any, default: tuple[float, float]) -> tuple[float, float]:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value), float(value)
    low, high = value
    return float(low), float(high)


def expand_alternative(alt: dict[str, Any], now: str) -> dict[str, Any]:
    """Compact caller form -> planner form. Defaults are honest: unknown costs are wide and marked low confidence."""
    source = alt.get("source") or "caller_estimate"
    conf = alt.get("confidence") or "low"
    defaults = {"time": (1, 60), "money": (0, 0), "attention": (0, 5), "actions": (0, 2), "switches": (0, 2),
                "setup": (0, 5), "maintenance": (0, 5), "risk": (0, 5)}
    costs = {}
    for key, dim in COMPACT_TO_DIM.items():
        low, high = _range(alt.get(key), defaults[key])
        costs[dim] = {"low": low, "high": high, "unit": UNITS[dim], "source": source, "confidence": conf}
    qlow, qhigh = _range(alt.get("quality"), (0.5, 0.9))
    evid = lambda: {"source": alt.get("evidence_source") or "caller_declared", "observed_at": now}  # noqa: E731
    out = {
        "id": alt["id"], "mechanism": alt["mechanism"], "description": alt.get("description") or alt["id"],
        "viability": alt.get("viability", "viable"), "permission": alt.get("permission", "allowed"),
        "safety": alt.get("safety", "ok"),
        "viability_evidence": evid(), "permission_evidence": evid(), "safety_evidence": evid(),
        "quality": {"low": qlow, "high": qhigh, "source": source, "confidence": conf},
        "actor": alt.get("actor", "unspecified"), "next_move": alt.get("next_move", ""), "costs": costs,
        "user_participation": {"meaningful_roles_preserved": alt.get("roles_preserved", []),
                               "mechanical_steps": int(costs["user_actions"]["high"])},
        "verification": alt.get("verification", "acceptance_check"),
        "fallback": alt.get("fallback", "return_to_planner"),
        "evidence": [alt.get("evidence_source") or "caller_declared"],
    }
    if alt["mechanism"] == "reusable_tool":
        out["reuse"] = alt.get("reuse") or {"asset_id": None, "registered": False, "expected_uses": 0,
                                            "reuse_verified_count": 0, "horizon_costs_included": False}
    return out


def hub_alternative(root: Path, req: dict[str, Any], now: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The delegate-to-hub option, from live hub state. Returns (planner alternative, hub details)."""
    import executor as ex
    import jobstats
    import rework

    kind, mode = str(req.get("kind") or "unknown"), str(req.get("mode") or "audit")
    role, role_source = ex.resolve_role({"role": req.get("role")}, kind, mode)
    prompt_chars = int(req.get("prompt_chars") or 0)
    route_task = {"kind": kind, "fast_path": bool(req.get("fast_path")), "long_context": bool(req.get("long_context")),
                  "structured": bool(req.get("structured")), "sensitive": False, "avoid": req.get("avoid") or []}
    details: dict[str, Any] = {"role": role, "role_source": role_source}
    viability, reason = "viable", ""
    agent = model = tier = ""
    state, used = "unknown", None
    try:
        routed = ex.route(route_task, root)
        agent = routed["agent"]
        model, tier, _ = ex.resolve_model(agent, kind, {"agent": "auto", "model_tier": req.get("model_tier")},
                                          from_rule=routed["model"], role=role, role_source=role_source, mode=mode,
                                          prompt_chars=prompt_chars)
        # validate() lifts a coding job that routes below the agent's coding floor (cursor composer-2.5 -> auto); the forecast
        # must read the history of the model the hub will really launch, not of the pre-floor rule model.
        if ex.coding_floor_enabled() and ex.is_coding_work(role, kind, mode, False):
            floor_model, floor_tier = ex.coding_floor_raise(agent, model)
            if floor_model:
                model, tier = floor_model, floor_tier or tier
        b = routed["budget"].get(agent, {})
        state, used = b.get("state", "unknown"), b.get("used")
        details.update(rule=routed["rule"], budget=b, skipped_not_ready=routed["skipped_not_ready"])
    except ValueError as exc:
        viability, reason = "unavailable", str(exc)[:200]
    if viability == "viable" and state == "exhausted":
        viability, reason = "unavailable", f"{agent} is exhausted until its window resets"
    # history for this exact (agent, model, role)
    rows = jobstats.summarize(jobstats.load_records(root), include_experiments=False)
    ev = jobstats.evidence_for(rows, agent, model, role) if agent else None
    med_min = ev["median_seconds"] / 60 if ev and ev["n"] >= 2 and ev["median_seconds"] else None
    load = ex.agent_load(root).get(agent, {"running": 0, "queued": 0, "cap": 1}) if agent else {"running": 0, "queued": 0, "cap": 1}
    queued = load["queued"]
    # a new job waits only if this CLI is full; then roughly (jobs ahead / parallel slots) typical durations
    ahead = max(0, load["running"] + load["queued"] - load["cap"] + 1)
    wait = ahead * (med_min or 5.0) / max(1, load["cap"])
    fp = rework.first_pass(rows, agent, model, role) if agent else {"p": 0.75, "n": 0, "basis": "no executor"}
    rework_note = None
    if med_min:
        # the same rework factor as the plan/order forecasts: the upper end counts two extra fix-and-review cycles at this model's first-pass odds
        exp = rework.expected(med_min * 60, fp["p"], rework.review_seconds(rows))
        time_range = (0.5 * med_min + wait, max(2.0 * med_min, exp["pessimistic"] / 60) + wait)
        rework_note = {"first_pass": fp["p"], "reviewed": fp["n"], "expected_minutes_with_rework": round(exp["expected"] / 60 + wait, 1),
                       "extra_cycles": exp["cycles"], "basis": fp["basis"]}
    else:
        time_range = (2 + wait, 30 + wait)
    risk = {"green": (0, 1), "under": (0, 1), "yellow": (1, 3), "red": (3, 6)}.get(state, (1, 4))
    advice = []
    if viability == "viable":
        try:  # the same advice a real submit would return, so risk reflects model-choice warnings
            clean = ex.validate({"agent": agent, "kind": kind, "mode": mode, "allow_edits": bool(req.get("allow_edits")),
                                 "prompt": "x" * max(1, prompt_chars), "role": role, "model": model,
                                 "max_seconds": 600, "max_turns": 4}, root)
            advice = clean.get("advice") or []
        except ValueError:
            pass
        warns = sum(1 for a in advice if a.get("level") == "warn")
        risk = (risk[0] + warns, risk[1] + warns)
    warns = sum(1 for a in advice if a.get("level") == "warn")
    if fp["n"] >= 2:
        quality, qconf, qsrc = (max(0.0, fp["p"] - 0.15), min(1.0, fp["p"] + 0.1)), "medium", "reviewed first-pass odds: " + fp["basis"]
    elif ev and ev["n"] >= jobstats.MIN_EVIDENCE:
        quality, qconf, qsrc = (max(0.0, ev["ok_rate"] - 0.15), min(1.0, ev["ok_rate"])), "medium", "job statistics for this agent+model+role"
    elif viability == "viable" and not warns:
        quality, qconf, qsrc = (0.75, 0.95), "low", "prior: model fits the role per models.json, no history yet"
    else:
        quality, qconf, qsrc = (0.5, 0.9), "low", "no history and the model/role pairing drew a warning"
    permission = "allowed" if mode == "audit" or req.get("allow_edits") is True else "denied"
    src = "aiye executor: provider readiness + budget ledger + job statistics + queue depth"
    alt = expand_alternative({
        "id": "delegate_to_hub", "mechanism": "delegation", "viability": viability, "permission": permission,
        "safety": "ok", "actor": f"agent:{agent}/{model or 'cli default'}" if agent else "none",
        "next_move": "submit to the hub with the submit_hint below", "time": time_range, "money": (0, 0),
        "attention": (0, 0.5), "actions": (0, 1), "switches": (0, 1), "setup": (0, 0.2), "maintenance": (0, 0),
        "risk": risk, "quality": quality, "source": src + "; quality: " + qsrc, "confidence": qconf if med_min else "low",
        "evidence_source": "aiye-local-executor live state", "verification": "receipt quality + acceptance check",
        "fallback": "autorepair retries another provider; otherwise return to planner"}, now)
    if rework_note:
        details["rework"] = rework_note
    details.update(agent=agent, model=model or "(cli default)", model_tier=tier, queued_ahead=queued, agent_load=load,
                   history_n=ev["n"] if ev else 0, unavailable_reason=reason or None, advice=advice)
    details["submit_hint"] = ({"agent": agent, "model": model or None, "role": role, "mode": mode,
                               "kind": kind, "allow_edits": bool(req.get("allow_edits")), "decision_id": None}
                              if viability == "viable" else None)
    return alt, details


def build_task(root: Path, req: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    now = _iso()
    task_id = str(req.get("task_id") or req.get("ticket") or "task-" + now.replace(":", "")[-8:])
    alts = [expand_alternative(a, now) for a in req.get("alternatives") or []]
    details: dict[str, Any] = {}
    if req.get("include_hub", True):
        alt, details = hub_alternative(root, req, now)
        alts.append(alt)
    budget = dict(req.get("budget") or DEFAULT_BUDGET)
    task = {
        "task_id": task_id, "outcome": str(req.get("outcome") or req.get("purpose") or task_id),
        "acceptance": {"minimum_quality": float(req.get("minimum_quality", 0.7)),
                       "priorities": req.get("priorities") or [],
                       "required_user_roles": req.get("required_user_roles") or [],
                       "required_mechanisms": req.get("required_mechanisms") or [],
                       "hard_limits": {k: {"high": float(v), "unit": UNITS[k]}
                                       for k, v in (req.get("hard_limits") or {}).items()},
                       "evidence_max_age_seconds": FRESHNESS_SECONDS},
        "planning_time": now, "current_plan": "compare mechanisms before action", "progress": "not_started",
        "confirmed_capabilities": [], "permissions": {}, "executors_tools_donors": [], "dependencies": [],
        "unit_contract": dict(UNITS),
        "budget_remaining": budget,
        "budget_context": {"scope_id": str(req.get("scope_id") or "scope-" + task_id),
                           "original": dict(budget), "research_spent": {k: 0 for k in budget},
                           "units": {k: UNITS[k] for k in budget}},
        "research_reserve": {"fraction": float(req.get("research_fraction", 0.10))},
        "baseline_alternative_id": req.get("baseline_alternative_id"),
        "research_actions": req.get("research_actions") or [],
        "alternatives": alts,
    }
    return task, details


def recommend(root: Path, req: dict[str, Any], record: bool = True) -> dict[str, Any]:
    task, details = build_task(root, req)
    result = plan(task, hook=str(req.get("hook") or "before_user_assignment"))
    out: dict[str, Any] = {"decision_id": result["invocation_id"], "status": result["status"],
                           "selected": result.get("selected"), "material_rejected": result.get("material_rejected"),
                           "uncertainties": result.get("uncertainties"), "research": result.get("research"),
                           "errors": result.get("errors"), "approvals_needed": result.get("approvals_needed"),
                           "hub": details or None, "planner": result}
    sel = result.get("selected") or {}
    if details.get("submit_hint") and sel.get("id") == "delegate_to_hub":
        out["submit_hint"] = {**details["submit_hint"], "decision_id": result["invocation_id"]}
    else:
        out["submit_hint"] = None
    out["note"] = ("recommendation only: nothing was submitted or executed; pass decision_id to submit to link the receipt; "
                   "forecasts are ranges with sources, not measurements")
    if record:
        with_root = root / "logs" / LEDGER
        append_event(with_root, "DECISION_RECORDED", {k: result.get(k) for k in
                     ("invocation_id", "task_id", "status", "selected", "input_hash", "decision_hash", "hook")})
        out["ledger"] = str(with_root)
    return out


def template() -> dict[str, Any]:
    """What a caller sends. Everything except task/outcome is optional; alternatives use the compact form."""
    return {
        "task_id": "HYDRA-...-001", "outcome": "what must be true when this is done",
        "kind": "code|code-review|reasoning|classification|extraction|structured|unknown",
        "mode": "audit|code", "allow_edits": False, "role": "implement|fix|review|analyze|plan|classify (optional)",
        "prompt_chars": 4000, "minimum_quality": 0.7, "priorities": ["time_to_result_min"],
        "budget": dict(DEFAULT_BUDGET), "hard_limits": {"user_attention_min": 10},
        "required_user_roles": [], "include_hub": True,
        "alternatives": [{
            "id": "ask_user_to_run_it", "mechanism": "communication",
            "time": [10, 60], "attention": [5, 15], "actions": [3, 8], "switches": [2, 4], "money": 0,
            "risk": [1, 3], "quality": [0.7, 0.9], "setup": [0, 2], "maintenance": [0, 0],
            "actor": "user", "next_move": "what exactly the user would have to do",
            "permission": "allowed", "viability": "viable", "safety": "ok",
            "source": "where the numbers come from", "confidence": "low|medium|high"}],
        "_units": dict(UNITS),
        "_mechanisms": ["communication", "delegation", "git_reuse", "existing_tool", "reusable_tool", "physical_path"],
        "_note": "all cost keys: " + ", ".join(COMPACT_TO_DIM) + "; a range is [low, high]",
    }
