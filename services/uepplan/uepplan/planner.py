from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VERSION = "USER_EFFORT_PREDICTIVE_PLANNING_v0.1"
REQUIRED_MECHANISMS = {
    "communication",
    "delegation",
    "git_reuse",
    "existing_tool",
    "reusable_tool",
    "physical_path",
}
COST_DIMENSIONS = (
    "time_to_result_min",
    "money",
    "user_attention_min",
    "user_actions",
    "user_switches",
    "setup_min",
    "maintenance_min",
    "risk_points",
)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def stable_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class GateResult:
    eligible: bool
    reasons: tuple[str, ...]
    unknowns: tuple[str, ...]


def _estimate(alt: dict[str, Any], dimension: str) -> dict[str, Any] | None:
    value = (alt.get("costs") or {}).get(dimension)
    if not isinstance(value, dict):
        return None
    if not all(k in value for k in ("low", "high", "unit", "source", "confidence")):
        return None
    low, high = value["low"], value["high"]
    if (not isinstance(low, (int, float)) or isinstance(low, bool)
            or not isinstance(high, (int, float)) or isinstance(high, bool)
            or not math.isfinite(float(low)) or not math.isfinite(float(high))
            or float(low) < 0 or float(high) < 0 or float(low) > float(high)):
        return None
    if not all(isinstance(value[k], str) and value[k].strip() for k in ("unit", "source", "confidence")):
        return None
    return value


def validate_input(task: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for key in ("task_id", "outcome", "acceptance", "alternatives", "budget_remaining", "budget_context"):
        if key not in task:
            errors.append(f"missing:{key}")
    if not isinstance(task.get("alternatives"), list) or not task.get("alternatives"):
        errors.append("alternatives:non_empty_list_required")
        return errors
    acceptance = task.get("acceptance") or {}
    minimum_quality = acceptance.get("minimum_quality")
    if (not isinstance(minimum_quality, (int, float)) or isinstance(minimum_quality, bool)
            or not math.isfinite(float(minimum_quality)) or not 0 <= float(minimum_quality) <= 1):
        errors.append("acceptance.minimum_quality:must_be_finite_0_to_1")
    priorities = acceptance.get("priorities") or []
    if not isinstance(priorities, list) or any(p not in COST_DIMENSIONS for p in priorities):
        errors.append("acceptance.priorities:unknown_cost_dimension")
    required_mechanisms = acceptance.get("required_mechanisms") or []
    if (not isinstance(required_mechanisms, list)
            or any(m not in REQUIRED_MECHANISMS for m in required_mechanisms)):
        errors.append("acceptance.required_mechanisms:unknown_mechanism")
    unit_contract = task.get("unit_contract")
    if (not isinstance(unit_contract, dict) or set(unit_contract) != set(COST_DIMENSIONS)
            or any(not isinstance(unit, str) or not unit.strip() for unit in (unit_contract or {}).values())):
        errors.append("unit_contract:all_cost_dimensions_required")
        unit_contract = {}
    hard_limits = acceptance.get("hard_limits") or {}
    if not isinstance(hard_limits, dict):
        errors.append("acceptance.hard_limits:object_required")
        hard_limits = {}
    else:
        for dim, limit in hard_limits.items():
            if (dim not in COST_DIMENSIONS or not isinstance(limit, dict)
                    or not isinstance(limit.get("high"), (int, float)) or isinstance(limit.get("high"), bool)
                    or not math.isfinite(float(limit.get("high", math.nan))) or float(limit["high"]) < 0
                    or limit.get("unit") != unit_contract.get(dim)):
                errors.append(f"hard_limit_invalid:{dim}")
    max_age = acceptance.get("evidence_max_age_seconds")
    planning_time = _parse_timestamp(task.get("planning_time"))
    if max_age is not None:
        if (not isinstance(max_age, (int, float)) or isinstance(max_age, bool)
                or not math.isfinite(float(max_age)) or float(max_age) < 0):
            errors.append("acceptance.evidence_max_age_seconds:finite_non_negative_required")
        if planning_time is None:
            errors.append("planning_time:timezone_aware_required_for_freshness")
    ids: set[str] = set()
    for alt in task["alternatives"]:
        aid = alt.get("id")
        if not aid or aid in ids:
            errors.append(f"alternative_id:missing_or_duplicate:{aid}")
        ids.add(aid)
        for field in ("viability", "permission", "safety"):
            evidence = alt.get(f"{field}_evidence")
            observed_at = _parse_timestamp((evidence or {}).get("observed_at"))
            if (not isinstance(evidence, dict) or not evidence.get("source") or observed_at is None):
                errors.append(f"{field}_evidence_invalid:{aid}")
            elif planning_time is not None and observed_at > planning_time:
                errors.append(f"{field}_evidence_from_future:{aid}")
        for dim in COST_DIMENSIONS:
            estimate = _estimate(alt, dim)
            if estimate is None:
                errors.append(f"estimate_invalid:{aid}:{dim}")
            elif estimate["unit"] != unit_contract.get(dim):
                errors.append(f"estimate_unit_mismatch:{aid}:{dim}")
        quality = alt.get("quality") or {}
        qlow, qhigh = quality.get("low"), quality.get("high")
        if (not all(k in quality for k in ("low", "high", "source", "confidence"))
                or not isinstance(qlow, (int, float)) or isinstance(qlow, bool)
                or not isinstance(qhigh, (int, float)) or isinstance(qhigh, bool)
                or not math.isfinite(float(qlow)) or not math.isfinite(float(qhigh))
                or not 0 <= float(qlow) <= float(qhigh) <= 1
                or not all(isinstance(quality[k], str) and quality[k].strip()
                           for k in ("source", "confidence"))):
            errors.append(f"quality_invalid:{aid}")
        if alt.get("mechanism") == "reusable_tool":
            reuse = alt.get("reuse") or {}
            expected_uses = reuse.get("expected_uses")
            if (not isinstance(expected_uses, int) or isinstance(expected_uses, bool)
                    or expected_uses < 0 or not isinstance(reuse.get("registered"), bool)
                    or not isinstance(reuse.get("horizon_costs_included"), bool)):
                errors.append(f"reuse_invalid:{aid}")
    fraction = ((task.get("research_reserve") or {}).get("fraction", 0.10))
    if (not isinstance(fraction, (int, float)) or isinstance(fraction, bool)
            or not math.isfinite(float(fraction)) or not 0 <= fraction <= 1):
        errors.append("research_reserve.fraction:must_be_0_to_1")
    context = task.get("budget_context") or {}
    if (not context.get("scope_id") or not isinstance(context.get("original"), dict)
            or not isinstance(context.get("research_spent"), dict) or not isinstance(context.get("units"), dict)):
        errors.append("budget_context:scope_id_original_research_spent_units_required")
    else:
        for section in ("original", "research_spent"):
            for unit, amount in context[section].items():
                if (not isinstance(amount, (int, float)) or isinstance(amount, bool)
                        or not math.isfinite(float(amount)) or float(amount) < 0):
                    errors.append(f"budget_context.{section}:invalid:{unit}")
        budget_keys = set(context["original"]) | set(context["research_spent"])
        if (set(context["original"]) != set(context["research_spent"])
                or set(context["units"]) != budget_keys
                or any(key not in COST_DIMENSIONS or context["units"][key] != unit_contract.get(key)
                       for key in budget_keys)):
            errors.append("budget_context:dimension_or_unit_mismatch")
    remaining = task.get("budget_remaining") or {}
    if (not isinstance(remaining, dict) or any(
            not isinstance(amount, (int, float)) or isinstance(amount, bool)
            or not math.isfinite(float(amount)) or float(amount) < 0
            for amount in remaining.values())):
        errors.append("budget_remaining:finite_non_negative_values_required")
    elif isinstance(context.get("original"), dict) and set(remaining) != set(context["original"]):
        errors.append("budget_remaining:dimensions_must_match_budget_context")
    for action in task.get("research_actions") or []:
        for dim, cost in (action.get("cost") or {}).items():
            if (dim not in COST_DIMENSIONS or not isinstance(cost, dict)
                    or not isinstance(cost.get("amount"), (int, float)) or isinstance(cost.get("amount"), bool)
                    or not math.isfinite(float(cost.get("amount", math.nan))) or float(cost["amount"]) < 0
                    or cost.get("unit") != unit_contract.get(dim)):
                errors.append(f"research_cost_invalid:{action.get('id')}:{dim}")
    return errors


def gate(alt: dict[str, Any], task: dict[str, Any]) -> GateResult:
    reasons: list[str] = []
    unknowns: list[str] = []
    for field, wanted in (("viability", "viable"), ("permission", "allowed"), ("safety", "ok")):
        actual = alt.get(field, "unknown")
        if actual == "unknown":
            unknowns.append(field)
        elif actual != wanted:
            reasons.append(f"{field}:{actual}")
        max_age = (task.get("acceptance") or {}).get("evidence_max_age_seconds")
        if max_age is not None:
            observed_at = _parse_timestamp((alt.get(f"{field}_evidence") or {}).get("observed_at"))
            planning_time = _parse_timestamp(task.get("planning_time"))
            if observed_at is None or planning_time is None or (planning_time - observed_at).total_seconds() > float(max_age):
                unknowns.append(f"{field}_evidence_stale")
    quality = alt.get("quality") or {}
    minimum = float((task.get("acceptance") or {}).get("minimum_quality", 0))
    if "low" not in quality:
        unknowns.append("quality")
    elif float(quality["low"]) < minimum:
        reasons.append(f"quality_floor:{quality['low']}<{minimum}")
    required_roles = set((task.get("acceptance") or {}).get("required_user_roles") or [])
    participation = alt.get("user_participation") or {}
    preserved = set(participation.get("meaningful_roles_preserved") or [])
    if required_roles - preserved:
        reasons.append("meaningful_user_participation_lost:" + ",".join(sorted(required_roles - preserved)))
    if alt.get("mechanism") == "reusable_tool":
        reuse = alt.get("reuse") or {}
        if not reuse.get("registered"):
            reasons.append("reusable_asset_not_registered")
        if int(reuse.get("expected_uses") or 0) < 2:
            reasons.append("reuse_payback_not_established")
        if not reuse.get("horizon_costs_included"):
            unknowns.append("reuse_horizon_costs")
    for dim, limit in ((task.get("acceptance") or {}).get("hard_limits") or {}).items():
        estimate = _estimate(alt, dim)
        if estimate is None:
            unknowns.append(f"hard_limit_cost_unknown:{dim}")
        elif float(estimate["high"]) > float(limit["high"]):
            reasons.append(f"hard_limit_exceeded:{dim}:{estimate['high']}>{limit['high']}")
    return GateResult(not reasons and not unknowns, tuple(reasons), tuple(unknowns))


def _robustly_better(a: dict[str, Any], b: dict[str, Any], dimension: str) -> bool:
    ea, eb = _estimate(a, dimension), _estimate(b, dimension)
    return bool(ea and eb and float(ea["high"]) < float(eb["low"]))


def robustly_dominates(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Strict evidence-bounded Pareto dominance; overlapping intervals do not count."""
    strict = False
    for dim in COST_DIMENSIONS:
        ea, eb = _estimate(a, dim), _estimate(b, dim)
        if ea is None or eb is None:
            return False
        if float(ea["high"]) > float(eb["low"]):
            return False
        strict = strict or float(ea["high"]) < float(eb["low"])
    qa, qb = a["quality"], b["quality"]
    if float(qa["low"]) < float(qb["high"]):
        return False
    return strict or float(qa["low"]) > float(qb["high"])


def _research_offer(task: dict[str, Any], unknown_alts: list[dict[str, Any]]) -> dict[str, Any] | None:
    reserve = task.get("research_reserve") or {"fraction": 0.10}
    fraction = float(reserve.get("fraction", 0.10))
    if fraction <= 0:
        return None
    remaining = task.get("budget_remaining") or {}
    context = task["budget_context"]
    original = context["original"]
    already_spent = context["research_spent"]
    actions = task.get("research_actions") or []
    for action in actions:
        cost = action.get("cost") or {}
        fits = True
        for dimension, cost_spec in cost.items():
            amount = float(cost_spec["amount"])
            reserve_left = float(original.get(dimension, 0)) * fraction - float(already_spent.get(dimension, 0))
            if (dimension not in remaining or amount > float(remaining[dimension]) or amount > reserve_left):
                fits = False
                break
        if fits:
            return {
                "action": action,
                "reserve_fraction": fraction,
                "note": "optional shared reserve; not pre-spent and not multiplied per child",
                "targets": [a["id"] for a in unknown_alts],
                "scope_id": context["scope_id"],
                "executed": False,
                "reservation_required_before_execution": True,
            }
    return None


def plan(task: dict[str, Any], *, hook: str = "before_expensive_step") -> dict[str, Any]:
    errors = validate_input(task)
    invocation_id = "uep-" + stable_hash({"task": task, "at": utc_now()})[:12]
    if errors:
        return {
            "schema": VERSION,
            "invocation_id": invocation_id,
            "task_id": task.get("task_id"),
            "status": "INVALID_INPUT",
            "errors": errors,
            "selected": None,
        }

    mechanisms = {a.get("mechanism") for a in task["alternatives"]}
    required = set((task.get("acceptance") or {}).get("required_mechanisms") or [])
    coverage_gaps = sorted(required - mechanisms)
    gated: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    unknown_alts: list[dict[str, Any]] = []
    for alt in task["alternatives"]:
        result = gate(alt, task)
        row = {"id": alt["id"], "eligible": result.eligible,
               "reasons": list(result.reasons), "unknowns": list(result.unknowns)}
        gated.append(row)
        if result.eligible:
            eligible.append(alt)
        elif result.unknowns:
            unknown_alts.append(alt)

    selected: dict[str, Any] | None = None
    basis = ""
    if not coverage_gaps and eligible:
        dominators = [a for a in eligible if all(a is b or robustly_dominates(a, b) for b in eligible)]
        if len(dominators) == 1:
            selected, basis = dominators[0], "robust_interval_pareto_dominance"
        elif len(eligible) == 1:
            selected, basis = eligible[0], "only_safety_quality_permission_eligible_option"
        else:
            priorities = (task.get("acceptance") or {}).get("priorities") or []
            if priorities:
                dim = priorities[0]
                winners = [a for a in eligible if all(a is b or _robustly_better(a, b, dim) for b in eligible)]
                if len(winners) == 1:
                    selected, basis = winners[0], f"explicit_priority_robust_separation:{dim}"

    research = None if selected else _research_offer(task, unknown_alts)
    status = "RECOMMEND" if selected else ("RESEARCH" if research else "ABSTAIN")
    baseline_id = task.get("baseline_alternative_id")
    baseline = next((a for a in task["alternatives"] if a["id"] == baseline_id), None)
    material_rejected = []
    for alt in task["alternatives"]:
        if selected and alt["id"] == selected["id"]:
            continue
        gate_row = next(g for g in gated if g["id"] == alt["id"])
        material_rejected.append({
            "id": alt["id"],
            "mechanism": alt["mechanism"],
            "gate_reasons": gate_row["reasons"],
            "unknowns": gate_row["unknowns"],
            "comparison": "not_robustly_worse" if selected and not robustly_dominates(selected, alt)
            else "robustly_worse_or_ineligible",
        })
    result = {
        "schema": VERSION,
        "invocation_id": invocation_id,
        "task_id": task["task_id"],
        "hook": hook,
        "status": status,
        "selected": ({"id": selected["id"], "mechanism": selected["mechanism"],
                       "alternative_hash": stable_hash(selected),
                       "actor": selected.get("actor"), "next_move": selected.get("next_move"),
                       "basis": basis, "forecast": {"costs": selected["costs"], "quality": selected["quality"]},
                       "verification": selected.get("verification"), "fallback": selected.get("fallback")}
                      if selected else None),
        "material_rejected": material_rejected,
        "coverage": {"known_catalog": sorted(REQUIRED_MECHANISMS), "required": sorted(required),
                     "considered": sorted(m for m in mechanisms if m), "missing": coverage_gaps},
        "uncertainties": [{"id": g["id"], "fields": g["unknowns"]} for g in gated if g["unknowns"]],
        "approvals_needed": [a["id"] for a in task["alternatives"] if a.get("permission") != "allowed"],
        "research": research,
        "budget": {"remaining": task["budget_remaining"],
                   "scope_id": task["budget_context"]["scope_id"],
                   "original": task["budget_context"]["original"],
                   "research_reserve_fraction": float((task.get("research_reserve") or {}).get("fraction", 0.10)),
                   "research_spent": task["budget_context"]["research_spent"],
                   "research_executed_this_call": False},
        "baseline": ({"id": baseline["id"], "forecast": {"costs": baseline["costs"],
                                                             "quality": baseline["quality"]},
                      "comparison_status": "forecast_only_not_measured_savings"} if baseline else None),
        "unwired_surfaces": ["academy_officer", "fresh_gpt_mount", "global_queue"],
        "created_at": utc_now(),
        "input_hash": stable_hash(task),
        "evidence_freshness_contract": (
            {"mode": "bounded", "planning_time": task.get("planning_time"),
             "max_age_seconds": (task.get("acceptance") or {}).get("evidence_max_age_seconds")}
            if (task.get("acceptance") or {}).get("evidence_max_age_seconds") is not None
            else {"mode": "snapshot_only_not_runtime_freshness"}),
    }
    result["decision_hash"] = stable_hash(result)
    return result

