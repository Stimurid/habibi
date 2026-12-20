from __future__ import annotations

import json
import math
import multiprocessing
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from uepplan.adapter import AdapterDisabled, UnsafeAction, execute_planned_action, run_adapter
from uepplan.budget import BudgetExceeded, BudgetStore
from uepplan.ledger import append_event, verify_chain
from uepplan import ledger as ledger_module
from uepplan.planner import plan
from uepplan.planner import stable_hash
from uepplan.scenarios import scenario


def _reserve_worker(path: str, start: Any, results: Any, reservation_id: str) -> None:
    start.wait(5)
    try:
        receipt = BudgetStore(Path(path), lock_timeout=5).reserve(
            scope_id="race", reservation_id=reservation_id,
            original={"time_min": 60}, fraction=0.10, cost={"time_min": 4},
        )
        results.put(receipt["status"])
    except Exception as exc:  # child returns only the class name, never secrets or traceback
        results.put(type(exc).__name__)


def _crash_holding_lock(path: str) -> None:
    BudgetStore(Path(path), lock_timeout=1)._acquire()
    os._exit(0)


def _bind_source(task: dict[str, Any], content: bytes) -> None:
    selected = next(a for a in task["alternatives"] if a["id"] == "delegate_to_available_executor")
    selected["action"]["expected_source_sha256"] = __import__("hashlib").sha256(content).hexdigest()


class ScenarioTests(unittest.TestCase):
    def selected(self, name: str) -> str | None:
        return (plan(scenario(name)).get("selected") or {}).get("id")

    def test_flash_drive_beats_hours_download(self):
        self.assertEqual(self.selected("flash_drive"), "copy_from_flash_drive")

    def test_unavailable_flash_changes_choice(self):
        self.assertEqual(self.selected("flash_drive_unavailable"), "download_for_hours")

    def test_valid_git_donor_beats_scratch(self):
        self.assertEqual(self.selected("git_reuse"), "adapt_existing_git_project")

    def test_bad_git_donor_is_rejected(self):
        self.assertEqual(self.selected("git_bad_donor"), "build_from_scratch")

    def test_delegation_avoids_user_shell_runner(self):
        self.assertEqual(self.selected("delegation"), "delegate_to_available_executor")

    def test_missing_delegation_permission_changes_choice(self):
        self.assertEqual(self.selected("delegation_no_permission"), "use_existing_local_tool")

    def test_reusable_shovel_only_when_payback_exists(self):
        self.assertEqual(self.selected("shovel_repeat"), "build_registered_reusable_shovel")
        self.assertEqual(self.selected("shovel_second_use"), "build_registered_reusable_shovel")
        self.assertEqual(self.selected("shovel_oneoff"), "repeat_manual_transform")

    def test_meaningful_user_role_is_preserved(self):
        result = plan(scenario("meaningful_participation"))
        self.assertEqual(result["selected"]["id"], "assisted_human_decision")
        rejected = next(x for x in result["material_rejected"] if x["id"] == "full_automation")
        self.assertTrue(any("meaningful_user_participation_lost" in r for r in rejected["gate_reasons"]))

    def test_insufficient_data_abstains(self):
        result = plan(scenario("insufficient_data"))
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertIsNone(result["selected"])

    def test_optional_research_fits_single_shared_reserve(self):
        result = plan(scenario("research_reserve"))
        self.assertEqual(result["status"], "RESEARCH")
        self.assertTrue(all(v == 0 for v in result["budget"]["research_spent"].values()))
        self.assertEqual(result["research"]["action"]["id"], "probe_tool_permission")
        self.assertFalse(result["research"]["executed"])
        self.assertTrue(result["research"]["reservation_required_before_execution"])

    def test_restart_cannot_recreate_spent_research_reserve(self):
        value = scenario("research_reserve")
        value["budget_context"]["research_spent"]["time_to_result_min"] = 4
        result = plan(value)
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertIsNone(result["research"])

    def test_quality_is_a_hard_gate(self):
        value = scenario("delegation")
        selected = next(a for a in value["alternatives"] if a["id"] == "delegate_to_available_executor")
        selected["quality"]["low"] = 0.50
        self.assertEqual((plan(value)["selected"] or {})["id"], "use_existing_local_tool")

    def test_availability_without_evidence_is_invalid(self):
        value = scenario("delegation")
        value["alternatives"][0].pop("permission_evidence")
        result = plan(value)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(any(x.startswith("permission_evidence_invalid") for x in result["errors"]))

    def test_invalid_intervals_are_rejected(self):
        bad_ranges = [(-1, 1), (2, 1), (math.nan, 1), (0, math.inf)]
        for low, high in bad_ranges:
            with self.subTest(low=low, high=high):
                value = scenario("delegation")
                value["alternatives"][0]["costs"]["money"]["low"] = low
                value["alternatives"][0]["costs"]["money"]["high"] = high
                result = plan(value)
                self.assertEqual(result["status"], "INVALID_INPUT")
                self.assertTrue(any(x.startswith("estimate_invalid") for x in result["errors"]))

    def test_unknown_cost_does_not_become_zero(self):
        value = scenario("delegation")
        del value["alternatives"][0]["costs"]["money"]
        self.assertEqual(plan(value)["status"], "INVALID_INPUT")

    def test_invalid_acceptance_budget_and_reuse_values_are_rejected(self):
        cases = []
        quality = scenario("delegation")
        quality["acceptance"]["minimum_quality"] = math.nan
        cases.append(quality)
        priority = scenario("delegation")
        priority["acceptance"]["priorities"] = ["invented_score"]
        cases.append(priority)
        remaining = scenario("delegation")
        remaining["budget_remaining"]["time_to_result_min"] = math.inf
        cases.append(remaining)
        reuse = scenario("shovel_repeat")
        shovel = next(a for a in reuse["alternatives"] if a["mechanism"] == "reusable_tool")
        shovel["reuse"]["expected_uses"] = "many"
        cases.append(reuse)
        for value in cases:
            with self.subTest(task_id=value["task_id"]):
                self.assertEqual(plan(value)["status"], "INVALID_INPUT")

    def test_fast_path_does_not_require_fixture_alternatives(self):
        value = scenario("delegation")
        value["alternatives"] = [a for a in value["alternatives"]
                                 if a["id"] in ("delegate_to_available_executor", "use_existing_local_tool")]
        value["acceptance"]["required_mechanisms"] = []
        result = plan(value)
        self.assertEqual(result["status"], "RECOMMEND")
        self.assertEqual(result["selected"]["id"], "delegate_to_available_executor")
        self.assertEqual(result["coverage"]["missing"], [])

    def test_explicit_mechanism_contract_still_blocks_missing_coverage(self):
        value = scenario("delegation")
        value["alternatives"] = [a for a in value["alternatives"]
                                 if a["id"] in ("delegate_to_available_executor", "use_existing_local_tool")]
        result = plan(value)
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertIn("git_reuse", result["coverage"]["missing"])

    def test_incompatible_units_are_invalid_not_compared(self):
        value = scenario("delegation")
        selected = next(a for a in value["alternatives"] if a["id"] == "delegate_to_available_executor")
        selected["costs"]["money"]["unit"] = "USD"
        value["unit_contract"]["money"] = "RUB"
        value["budget_context"]["units"]["money"] = "RUB"
        result = plan(value)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(any(x.startswith("estimate_unit_mismatch") for x in result["errors"]))

    def test_hard_limit_applies_to_main_route(self):
        value = scenario("flash_drive")
        value["acceptance"]["hard_limits"] = {
            "time_to_result_min": {"high": 5, "unit": "minutes"}
        }
        result = plan(value)
        self.assertEqual(result["status"], "ABSTAIN")
        physical = next(x for x in result["material_rejected"] if x["id"] == "copy_from_flash_drive")
        self.assertTrue(any(x.startswith("hard_limit_exceeded") for x in physical["gate_reasons"]))

    def test_hard_limit_unit_must_match_contract(self):
        value = scenario("flash_drive")
        value["acceptance"]["hard_limits"] = {
            "time_to_result_min": {"high": 1, "unit": "hours"}
        }
        self.assertEqual(plan(value)["status"], "INVALID_INPUT")

    def test_invalid_evidence_timestamp_is_rejected(self):
        value = scenario("delegation")
        value["alternatives"][0]["permission_evidence"]["observed_at"] = "yesterday"
        self.assertEqual(plan(value)["status"], "INVALID_INPUT")

    def test_stale_permission_becomes_unknown_and_changes_choice(self):
        value = scenario("delegation")
        value["planning_time"] = "2026-10-11T01:00:00+00:00"
        value["acceptance"]["evidence_max_age_seconds"] = 120
        for alt in value["alternatives"]:
            for field in ("viability_evidence", "permission_evidence", "safety_evidence"):
                alt[field]["observed_at"] = value["planning_time"]
        delegated = next(a for a in value["alternatives"] if a["id"] == "delegate_to_available_executor")
        delegated["permission_evidence"]["observed_at"] = "2026-10-11T00:00:00+00:00"
        result = plan(value)
        self.assertEqual(result["selected"]["id"], "use_existing_local_tool")
        uncertainty = next(x for x in result["uncertainties"] if x["id"] == delegated["id"])
        self.assertIn("permission_evidence_stale", uncertainty["fields"])

    def test_no_freshness_window_is_explicitly_snapshot_only(self):
        result = plan(scenario("delegation"))
        self.assertEqual(result["evidence_freshness_contract"]["mode"],
                         "snapshot_only_not_runtime_freshness")


class AdapterTests(unittest.TestCase):
    def test_disabled_adapter(self):
        with self.assertRaises(AdapterDisabled):
            run_adapter(scenario("delegation"), {"enabled": False})

    def test_recommendation_only_does_not_execute(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            result = run_adapter(scenario("delegation"), config)
            self.assertEqual(result["adapter_mode"], "recommendation_only")
            self.assertIsNone(result["execution"])
            self.assertTrue(verify_chain(root / "ledger.jsonl"))

    def test_explicit_safe_copy_is_executed_and_verified(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "input" / "payload.txt").write_text("verified payload\n", encoding="utf-8")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            value = scenario("delegation")
            _bind_source(value, (root / "input" / "payload.txt").read_bytes())
            result = run_adapter(value, config, execute_safe=True)
            self.assertEqual(result["execution"]["status"], "VERIFIED")
            self.assertEqual(result["execution"]["source_sha256"], result["execution"]["destination_sha256"])
            self.assertEqual((root / "output" / "payload.txt").read_text(encoding="utf-8"), "verified payload\n")
            self.assertTrue(verify_chain(root / "ledger.jsonl"))

    def test_copy_cannot_escape_sandbox(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            bad = scenario("delegation")
            chosen = next(a for a in bad["alternatives"] if a["id"] == "delegate_to_available_executor")
            chosen["action"]["destination"] = "../escape.txt"
            (root / "input").mkdir()
            (root / "input" / "payload.txt").write_text("x", encoding="utf-8")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            with self.assertRaises(UnsafeAction):
                run_adapter(bad, config, execute_safe=True)

    def test_absolute_paths_are_forbidden(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            source = root / "input" / "payload.txt"
            source.write_text("x", encoding="utf-8")
            bad = scenario("delegation")
            chosen = next(a for a in bad["alternatives"] if a["id"] == "delegate_to_available_executor")
            chosen["action"]["source"] = str(source)
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            with self.assertRaises(UnsafeAction):
                run_adapter(bad, config, execute_safe=True)

    def test_symlink_component_is_forbidden(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            real = root / "real"
            real.mkdir()
            (real / "payload.txt").write_text("x", encoding="utf-8")
            try:
                (root / "input").symlink_to(real, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            with self.assertRaises(UnsafeAction):
                run_adapter(scenario("delegation"), config, execute_safe=True)

    @unittest.skipUnless(os.name == "nt", "Windows junction test")
    def test_windows_junction_component_is_forbidden(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            real = root / "real"
            real.mkdir()
            (real / "payload.txt").write_text("x", encoding="utf-8")
            junction = root / "input"
            command = f"New-Item -ItemType Junction -Path '{junction}' -Target '{real}' | Out-Null"
            created = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                                     capture_output=True, text=True, check=False)
            if created.returncode != 0:
                self.skipTest("junction creation unavailable")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            with self.assertRaises(UnsafeAction):
                run_adapter(scenario("delegation"), config, execute_safe=True)

    def test_existing_destination_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "output").mkdir()
            (root / "input" / "payload.txt").write_text("new", encoding="utf-8")
            destination = root / "output" / "payload.txt"
            destination.write_text("keep", encoding="utf-8")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            with self.assertRaises(UnsafeAction):
                run_adapter(scenario("delegation"), config, execute_safe=True)
            self.assertEqual(destination.read_text(encoding="utf-8"), "keep")

    def test_dangling_destination_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "output").mkdir()
            (root / "input" / "payload.txt").write_text("x", encoding="utf-8")
            target = root / "output" / "missing-target.txt"
            link = root / "output" / "payload.txt"
            try:
                link.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            with self.assertRaises(UnsafeAction):
                run_adapter(scenario("delegation"), config, execute_safe=True)
            self.assertFalse(target.exists())
            self.assertTrue(link.is_symlink())

    def test_competing_writer_cannot_be_clobbered(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "input" / "payload.txt").write_text("planned", encoding="utf-8")
            destination = root / "output" / "payload.txt"
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            real_open = os.open
            inserted = False

            def racing_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
                nonlocal inserted
                if Path(path) == destination and flags & os.O_CREAT and not inserted:
                    inserted = True
                    competitor = real_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    os.write(competitor, b"competitor")
                    os.close(competitor)
                return real_open(path, flags, mode, **kwargs)

            value = scenario("delegation")
            _bind_source(value, b"planned")
            with mock.patch("uepplan.adapter.os.open", side_effect=racing_open):
                with self.assertRaises(UnsafeAction):
                    run_adapter(value, config, execute_safe=True)
            self.assertEqual(destination.read_bytes(), b"competitor")

    def test_post_copy_receipt_failure_leaves_uncertain_trace_and_blocks_replay(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            content = b"trace-me"
            (root / "input" / "payload.txt").write_bytes(content)
            value = scenario("delegation")
            _bind_source(value, content)
            decision = plan(value)
            ledger = root / "ledger.jsonl"
            config = {"sandbox_root": str(root)}
            real_append = ledger_module.append_event

            def flaky_append(path: Path, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
                if event_type == "ACTION_EXECUTED":
                    raise OSError("simulated receipt failure")
                return real_append(path, event_type, payload)

            with mock.patch("uepplan.adapter.append_event", side_effect=flaky_append):
                with self.assertRaises(OSError):
                    execute_planned_action(value, decision, config, ledger)
            event_types = [json.loads(line)["event_type"] for line in ledger.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(event_types, ["ACTION_STARTED", "ACTION_UNCERTAIN"])
            with self.assertRaisesRegex(UnsafeAction, "already has a trace"):
                execute_planned_action(value, decision, config, ledger)

    def test_action_substitution_after_planning_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "input" / "payload.txt").write_text("x", encoding="utf-8")
            value = scenario("delegation")
            decision = plan(value)
            chosen = next(a for a in value["alternatives"] if a["id"] == "delegate_to_available_executor")
            chosen["action"]["destination"] = "output/substituted.txt"
            config = {"sandbox_root": str(root)}
            with self.assertRaises(UnsafeAction):
                execute_planned_action(value, decision, config, root / "ledger.jsonl")

    def test_denied_permission_cannot_execute_delegation_action(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "input" / "payload.txt").write_text("x", encoding="utf-8")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            with self.assertRaises(UnsafeAction):
                run_adapter(scenario("delegation_no_permission"), config, execute_safe=True)

    def test_forged_decision_cannot_bypass_denied_permission(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "input" / "payload.txt").write_text("x", encoding="utf-8")
            value = scenario("delegation_no_permission")
            denied = next(a for a in value["alternatives"] if a["id"] == "delegate_to_available_executor")
            forged = {"status": "RECOMMEND", "input_hash": stable_hash(value),
                      "selected": {"id": denied["id"], "alternative_hash": stable_hash(denied)}}
            with self.assertRaises(UnsafeAction):
                execute_planned_action(value, forged, {"sandbox_root": str(root)}, root / "ledger.jsonl")

    def test_execute_safe_is_disabled_without_explicit_capability(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "input").mkdir()
            (root / "input" / "payload.txt").write_text("x", encoding="utf-8")
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": False}
            with self.assertRaises(UnsafeAction):
                run_adapter(scenario("delegation"), config, execute_safe=True)

    def test_research_recommendation_does_not_emit_execution(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            config = {"enabled": True, "ledger_path": str(root / "ledger.jsonl"),
                      "sandbox_root": str(root), "allow_explicit_safe_execution": True}
            result = run_adapter(scenario("research_reserve"), config)
            self.assertEqual(result["decision"]["status"], "RESEARCH")
            self.assertIsNone(result["execution"])
            events = [json.loads(line)["event_type"] for line in (root / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertNotIn("ACTION_EXECUTED", events)


class LedgerTests(unittest.TestCase):
    def test_tamper_evident_chain(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "ledger.jsonl"
            append_event(path, "A", {"n": 1})
            append_event(path, "B", {"n": 2})
            self.assertTrue(verify_chain(path))
            rows = path.read_text(encoding="utf-8").splitlines()
            event = json.loads(rows[0])
            event["payload"]["n"] = 9
            rows[0] = json.dumps(event)
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
            self.assertFalse(verify_chain(path))


class SharedBudgetTests(unittest.TestCase):
    def test_children_share_cap_and_restart_is_idempotent(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "reservations.json"
            first = BudgetStore(path)
            receipt = first.reserve(scope_id="root-task", reservation_id="child-a-probe",
                                    original={"time_min": 60}, fraction=0.10, cost={"time_min": 3})
            self.assertEqual(receipt["status"], "RESERVED")
            restarted = BudgetStore(path)
            replay = restarted.reserve(scope_id="root-task", reservation_id="child-a-probe",
                                       original={"time_min": 60}, fraction=0.10, cost={"time_min": 3})
            self.assertEqual(replay["status"], "ALREADY_RESERVED")
            with self.assertRaises(BudgetExceeded):
                restarted.reserve(scope_id="root-task", reservation_id="child-b-probe",
                                  original={"time_min": 60}, fraction=0.10, cost={"time_min": 4})
            consumed = restarted.consume(scope_id="root-task", reservation_id="child-a-probe")
            self.assertEqual(consumed["status"], "CONSUMED")
            after_consumed = restarted.reserve(scope_id="root-task", reservation_id="child-a-probe",
                                               original={"time_min": 60}, fraction=0.10,
                                               cost={"time_min": 3})
            self.assertEqual(after_consumed["status"], "ALREADY_CONSUMED")

    def test_reservation_id_cannot_change_cost(self):
        with tempfile.TemporaryDirectory() as raw:
            store = BudgetStore(Path(raw) / "reservations.json")
            store.reserve(scope_id="root", reservation_id="same", original={"time_min": 100},
                          fraction=0.10, cost={"time_min": 2})
            with self.assertRaises(ValueError):
                store.reserve(scope_id="root", reservation_id="same", original={"time_min": 100},
                              fraction=0.10, cost={"time_min": 3})

    def test_two_processes_compete_for_one_shared_cap(self):
        with tempfile.TemporaryDirectory() as raw:
            path = str(Path(raw) / "reservations.json")
            context = multiprocessing.get_context("spawn")
            start = context.Event()
            results = context.Queue()
            children = [context.Process(target=_reserve_worker, args=(path, start, results, f"child-{n}"))
                        for n in range(2)]
            for child in children:
                child.start()
            start.set()
            observed = sorted(results.get(timeout=10) for _ in children)
            for child in children:
                child.join(10)
                self.assertEqual(child.exitcode, 0)
            self.assertEqual(observed, ["BudgetExceeded", "RESERVED"])

    def test_crashed_owner_lock_is_recovered_only_after_owner_dies(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "reservations.json"
            context = multiprocessing.get_context("spawn")
            crashed = context.Process(target=_crash_holding_lock, args=(str(path),))
            crashed.start()
            crashed.join(10)
            self.assertEqual(crashed.exitcode, 0)
            self.assertTrue(path.with_suffix(".json.lock").exists())
            time.sleep(0.05)
            receipt = BudgetStore(path, lock_timeout=2, stale_after=0.01).reserve(
                scope_id="root", reservation_id="after-crash", original={"time_min": 60},
                fraction=0.10, cost={"time_min": 1})
            self.assertEqual(receipt["status"], "RESERVED")


if __name__ == "__main__":
    unittest.main()

