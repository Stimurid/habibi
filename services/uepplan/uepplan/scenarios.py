from __future__ import annotations

from copy import deepcopy
from typing import Any

MECHANISMS = ("communication", "delegation", "git_reuse", "existing_tool", "reusable_tool", "physical_path")


def estimate(low: float, high: float, unit: str, source: str = "scenario_observation",
             confidence: str = "medium") -> dict[str, Any]:
    return {"low": low, "high": high, "unit": unit, "source": source, "confidence": confidence}


def costs(time: tuple[float, float], attention: tuple[float, float] = (0, 1),
          actions: tuple[float, float] = (0, 1), switches: tuple[float, float] = (0, 1),
          setup: tuple[float, float] = (0, 1), maintenance: tuple[float, float] = (0, 1),
          money: tuple[float, float] = (0, 0), risk: tuple[float, float] = (0, 1),
          source: str = "scenario_observation") -> dict[str, Any]:
    return {
        "time_to_result_min": estimate(*time, "minutes", source),
        "money": estimate(*money, "currency_units", source),
        "user_attention_min": estimate(*attention, "minutes", source),
        "user_actions": estimate(*actions, "count", source),
        "user_switches": estimate(*switches, "count", source),
        "setup_min": estimate(*setup, "minutes", source),
        "maintenance_min": estimate(*maintenance, "minutes_per_horizon", source),
        "risk_points": estimate(*risk, "ordinal_0_10", source),
    }


def alternative(aid: str, mechanism: str, time: tuple[float, float], *,
                viability: str = "viable", permission: str = "allowed", safety: str = "ok",
                quality: tuple[float, float] = (0.95, 1.0), actor: str = "agent",
                next_move: str = "execute", roles: list[str] | None = None,
                cost_overrides: dict[str, Any] | None = None, reuse: dict[str, Any] | None = None,
                action: dict[str, Any] | None = None, verification: str = "acceptance_check",
                fallback: str = "return_to_planner") -> dict[str, Any]:
    c = costs(time)
    c.update(cost_overrides or {})
    out = {
        "id": aid, "mechanism": mechanism, "description": aid.replace("_", " "),
        "viability": viability, "permission": permission, "safety": safety,
        "viability_evidence": {"source": "scenario_fixture", "observed_at": "2026-10-11T00:00:00+00:00"},
        "permission_evidence": {"source": "scenario_fixture", "observed_at": "2026-10-11T00:00:00+00:00"},
        "safety_evidence": {"source": "scenario_fixture", "observed_at": "2026-10-11T00:00:00+00:00"},
        "quality": {"low": quality[0], "high": quality[1], "source": "acceptance_analysis",
                    "confidence": "medium"},
        "actor": actor, "next_move": next_move, "costs": c,
        "user_participation": {"meaningful_roles_preserved": roles or [], "mechanical_steps": int(c["user_actions"]["high"])},
        "verification": verification, "fallback": fallback,
        "evidence": ["scenario fixture; replace with live observation in integration"],
    }
    if mechanism == "reusable_tool":
        out["reuse"] = reuse or {"asset_id": None, "registered": False, "expected_uses": 0,
                                 "reuse_verified_count": 0, "horizon_costs_included": False}
    if action is not None:
        out["action"] = action
    return out


def unavailable_set() -> list[dict[str, Any]]:
    return [alternative(f"{m}_not_applicable", m, (999, 999), viability="not_applicable") for m in MECHANISMS]


def replace(alts: list[dict[str, Any]], candidate: dict[str, Any]) -> None:
    alts[:] = [a for a in alts if a["mechanism"] != candidate["mechanism"]]
    alts.append(candidate)


def task(task_id: str, alternatives: list[dict[str, Any]], *, priorities: list[str] | None = None,
         roles: list[str] | None = None, baseline: str | None = None) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "outcome": "verified scenario outcome",
        "acceptance": {"minimum_quality": 0.90, "priorities": priorities or [],
                       "required_user_roles": roles or [], "required_mechanisms": list(MECHANISMS),
                       "hard_limits": {}},
        "current_plan": "compare mechanisms before action",
        "progress": "not_started",
        "confirmed_capabilities": ["local_stdlib_python"],
        "permissions": {"local_sandbox": "allowed"},
        "executors_tools_donors": [],
        "dependencies": [],
        "unit_contract": {"time_to_result_min": "minutes", "money": "currency_units",
                          "user_attention_min": "minutes", "user_actions": "count",
                          "user_switches": "count", "setup_min": "minutes",
                          "maintenance_min": "minutes_per_horizon", "risk_points": "ordinal_0_10"},
        "budget_remaining": {"time_to_result_min": 60, "money": 10, "user_attention_min": 20},
        "budget_context": {"scope_id": "scope-" + task_id,
                           "original": {"time_to_result_min": 60, "money": 10, "user_attention_min": 20},
                           "research_spent": {"time_to_result_min": 0, "money": 0, "user_attention_min": 0},
                           "units": {"time_to_result_min": "minutes", "money": "currency_units",
                                     "user_attention_min": "minutes"}},
        "research_reserve": {"fraction": 0.10},
        "baseline_alternative_id": baseline,
        "alternatives": alternatives,
    }


def scenario(name: str) -> dict[str, Any]:
    alts = unavailable_set()
    if name in ("flash_drive", "flash_drive_unavailable"):
        replace(alts, alternative("download_for_hours", "existing_tool", (120, 240),
                                  cost_overrides=costs((120, 240), attention=(0, 1), actions=(0, 0), switches=(0, 0),
                                                       setup=(0, 0), maintenance=(0, 0), risk=(0.1, 0.3),
                                                       source="measured_link_throughput_range"),
                                  next_move="download unattended and verify checksum", verification="sha256"))
        replace(alts, alternative("copy_from_flash_drive", "physical_path", (4, 7),
                                  viability="unavailable" if name.endswith("unavailable") else "viable",
                                  actor="user+agent", next_move="confirm media, copy, verify checksum and sensitivity",
                                  cost_overrides=costs((4, 7), attention=(2, 4), actions=(1, 2), switches=(1, 1),
                                                       setup=(1, 2), maintenance=(0, 0), risk=(0.1, 0.4),
                                                       source="observed_local_copy_envelope"), verification="sha256_and_sensitivity_check"))
        return task("F-FLASH" if name == "flash_drive" else "F-NO-MEDIA", alts,
                    priorities=["time_to_result_min"], baseline="download_for_hours")
    if name in ("git_reuse", "git_bad_donor"):
        replace(alts, alternative("adapt_existing_git_project", "git_reuse", (25, 45),
                                  safety="blocked" if name == "git_bad_donor" else "ok",
                                  next_move="audit license trust dependencies fit and maintenance, then adapt",
                                  cost_overrides=costs((25, 45), attention=(2, 5), actions=(0, 1), switches=(0, 1),
                                                       setup=(10, 20), maintenance=(5, 15), risk=(0.5, 1.5),
                                                       source="repository_audit_estimate"),
                                  fallback="implement minimal local slice if donor fails audit"))
        alts.append(alternative("build_from_scratch", "direct_manual", (180, 360),
                                next_move="implement minimal local slice",
                                cost_overrides=costs((180, 360), attention=(5, 15), actions=(0, 2), switches=(1, 3),
                                                     setup=(20, 40), maintenance=(20, 60), risk=(1, 3),
                                                     source="bounded_work_breakdown")))
        return task("G-GIT" if name == "git_reuse" else "G-BAD-DONOR", alts,
                    priorities=["time_to_result_min"], baseline="build_from_scratch")
    if name in ("delegation", "delegation_no_permission"):
        replace(alts, alternative("delegate_to_available_executor", "delegation", (0.1, 1),
                                  permission="denied" if name.endswith("no_permission") else "allowed",
                                  next_move="executor performs sandbox copy",
                                  cost_overrides=costs((0.1, 1), attention=(0, 0.1), actions=(0, 0), switches=(0, 0),
                                                       setup=(0, 0.2), maintenance=(0, 0), risk=(0, 0.2),
                                                       source="local_adapter_probe"),
                                  action={"kind": "local_copy", "source": "input/payload.txt",
                                          "destination": "output/payload.txt",
                                          "expected_source_sha256": "e1f0583129b18fd8f481892172dc3004f5a67ed1caf5a5ca9c6ea81602c31b70"},
                                  verification="sha256 equality"))
        replace(alts, alternative("use_existing_local_tool", "existing_tool", (1, 2),
                                  next_move="agent invokes existing local copy tool",
                                  cost_overrides=costs((1, 2), attention=(0.3, 0.5), actions=(0, 0), switches=(0, 0),
                                                       setup=(0, 0), maintenance=(0, 0), risk=(0, 0.2))))
        alts.append(alternative("ask_user_to_run_shell", "direct_manual", (5, 10), actor="user",
                                next_move="user runs copy command",
                                cost_overrides=costs((5, 10), attention=(5, 10), actions=(3, 6), switches=(2, 4),
                                                     setup=(1, 3), maintenance=(0, 0), risk=(0.5, 2),
                                                     source="manual_step_count")))
        return task("H-DELEGATE" if name == "delegation" else "H-NO-PERMISSION", alts,
                    priorities=["user_attention_min"], baseline="ask_user_to_run_shell")
    if name in ("shovel_repeat", "shovel_second_use", "shovel_oneoff"):
        uses = 1 if name == "shovel_oneoff" else 10
        replace(alts, alternative("build_registered_reusable_shovel", "reusable_tool", (30, 45),
                                  next_move="use registered transformer for the task horizon",
                                  cost_overrides=costs((30, 45), attention=(2, 4), actions=(0, 1), switches=(0, 1),
                                                       setup=(20, 30), maintenance=(5, 10), risk=(0.5, 1),
                                                       source="horizon_work_breakdown"),
                                  reuse={"asset_id": "tool.payload-transformer.v1", "registered": True,
                                         "expected_uses": uses, "reuse_verified_count": 1 if name == "shovel_second_use" else 0,
                                         "horizon_costs_included": True}))
        alts.append(alternative("repeat_manual_transform", "direct_manual", (70, 110) if uses > 1 else (3, 5),
                                next_move="perform bounded direct operation",
                                cost_overrides=costs((70, 110) if uses > 1 else (3, 5),
                                                     attention=(10, 25) if uses > 1 else (1, 2),
                                                     actions=(20, 40) if uses > 1 else (1, 2), switches=(5, 10) if uses > 1 else (0, 1),
                                                     setup=(0, 0), maintenance=(0, 0), risk=(1, 2),
                                                     source="horizon_manual_step_count")))
        return task("I-SHOVEL-" + name.upper(), alts, priorities=["time_to_result_min"],
                    baseline="repeat_manual_transform")
    if name == "meaningful_participation":
        replace(alts, alternative("full_automation", "delegation", (5, 10), roles=[],
                                  next_move="agent decides and executes everything"))
        replace(alts, alternative("assisted_human_decision", "existing_tool", (10, 20), actor="user+agent",
                                  roles=["domain_decision"], next_move="agent prepares evidence; user makes domain decision",
                                  cost_overrides=costs((10, 20), attention=(5, 10), actions=(1, 2), switches=(0, 1),
                                                       setup=(0, 2), maintenance=(0, 0), risk=(0.2, 0.5))))
        return task("J-PARTICIPATION", alts, priorities=["time_to_result_min"], roles=["domain_decision"])
    if name == "insufficient_data":
        replace(alts, alternative("unknown_permission_delegate", "delegation", (5, 20), permission="unknown"))
        replace(alts, alternative("unknown_safety_tool", "existing_tool", (5, 20), safety="unknown"))
        return task("M-INSUFFICIENT", alts)
    if name == "research_reserve":
        base = scenario("insufficient_data")
        base["task_id"] = "L-RESEARCH"
        base["research_actions"] = [{"id": "probe_tool_permission",
                                     "cost": {"time_to_result_min": {"amount": 3, "unit": "minutes"}},
                                     "exit_condition": "permission and safety become observed",
                                     "fallback": "abstain and ask owner"}]
        return base
    raise KeyError(name)


def names() -> list[str]:
    return ["flash_drive", "flash_drive_unavailable", "git_reuse", "git_bad_donor", "delegation",
            "delegation_no_permission", "shovel_repeat", "shovel_second_use", "shovel_oneoff",
            "meaningful_participation", "insufficient_data", "research_reserve"]

