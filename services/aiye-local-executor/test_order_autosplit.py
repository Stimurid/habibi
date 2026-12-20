"""HUB-ORDER-AUTOSPLIT-001 part 1: data-driven order size estimate and auto-plan diversion."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import toobig
import pipeline
import plan
import executor as ex
from test_executor import ExecBase
from test_pipeline import GOAL


CFG = {
    "signals": {"prompt_chars": 4000, "scenarios": 8, "goal_chars": 1500},
    "unit_size_signal": ["medium", "large", "xlarge"],
    "hard": {"prompt_chars": 6000, "scenarios": 15, "unit_sizes": ["xlarge"]},
    "min_signals": 2,
}


def net01_order(repo: Path | None = None, **extra) -> dict:
    order = {
        "goal": "Ship a ten-part vertical networking stack with tests, docs and a reviewable branch",
        "ticket": "NET-01",
        "scenarios": [f"part {i}: user completes vertical slice {i} end to end" for i in range(10)],
        "author": {"prompt": "x" * 4000, "agent": "codex", "unit_size": "xlarge"},  # 2026-12-09: big = declared work, not long text
    }
    if repo is not None:
        order["repo"] = str(repo)
    order.update(extra)
    return order


def small_order(repo: Path | None = None, **extra) -> dict:
    order = {
        "goal": GOAL,
        "scenarios": ["user opens the one file", "user saves the one file"],
        "author": {"prompt": "edit one file", "agent": "codex"},
    }
    if repo is not None:
        order["repo"] = str(repo)
    order.update(extra)
    return order


class EstimateOrderSizeTests(unittest.TestCase):
    def test_net01_shape_is_oversized_and_names_the_signals(self):
        est = toobig.estimate_order_size(net01_order(), CFG)
        self.assertTrue(est["oversized"])
        self.assertEqual(est["class"], "oversized")
        self.assertIn("prompt_chars", est["signals"])
        self.assertIn("scenarios", est["signals"])
        self.assertIn("unit_size", est["signals"])
        self.assertGreaterEqual(est["prompt_chars"], 4000)
        self.assertEqual(est["scenarios"], 10)
        self.assertEqual(est["unit_size"], "xlarge")
        self.assertIn("prompt", est["reason"])
        self.assertIn("10", est["reason"])

    def test_small_order_is_not_oversized(self):
        est = toobig.estimate_order_size(small_order(), CFG)
        self.assertFalse(est["oversized"])
        self.assertEqual(est["class"], "small")
        self.assertEqual(est["signals"], [])
        self.assertEqual(est["scenarios"], 2)

    def test_thresholds_come_from_the_table_not_code_constants(self):
        tight = {**CFG, "signals": {"prompt_chars": 50, "scenarios": 1, "goal_chars": 10}, "min_signals": 1}
        est = toobig.estimate_order_size(small_order(), tight)
        self.assertTrue(est["oversized"])
        self.assertEqual(est["thresholds"]["signals"]["prompt_chars"], 50)

    def test_one_signal_alone_is_not_enough_unless_a_hard_threshold_fires(self):
        only_medium = {"goal": GOAL, "scenarios": ["one"], "author": {"prompt": "short", "unit_size": "medium"}}
        self.assertFalse(toobig.estimate_order_size(only_medium, CFG)["oversized"])
        huge_prompt = {"goal": GOAL, "author": {"prompt": "y" * 6001}}
        hard = toobig.estimate_order_size(huge_prompt, CFG)
        self.assertTrue(hard["oversized"])
        self.assertIn("prompt_chars", hard["hard_signals"])

    def test_package_table_is_the_default_and_is_data(self):
        table = toobig.order_size_config()
        self.assertIn("signals", table)
        self.assertIn("min_signals", table)
        self.assertEqual(toobig.PROMPT_CHARS, 6000)  # job-level gate stays; order table is separate

    def test_package_table_classifies_net01_without_an_injected_cfg(self):
        est = toobig.estimate_order_size(net01_order())
        self.assertTrue(est["oversized"])
        self.assertIn("prompt_chars", est["signals"])
        self.assertIn("scenarios", est["signals"])
        self.assertIn("unit_size", est["signals"])
        self.assertIn("executor_plan", est["reason"])


class OrderAutoPlanTests(ExecBase):
    def submit(self, root, spec):
        return ex.submit(root, spec)

    def read_spec(self, root, jid):
        return ex.json_read(ex.job_dir(root, jid) / "spec.json")

    def test_oversized_order_is_diverted_to_the_planner(self):
        repo = self.init_repo()
        criteria = [{"id": "c1", "description": "all vertical slices work"}]
        rec = pipeline.create_order(self.root, net01_order(
            repo, review={"prompt": "review it"}, acceptance_criteria=criteria,
            references=["README.md"], urgency="today"),
                                    self.submit, self.read_spec)
        self.assertTrue(rec.get("plan_id", "").startswith("pl-"))
        self.assertEqual(rec["diverted_to_plan"], rec["plan_id"])
        self.assertIsNone(rec["jobs"]["author"])
        self.assertIsNone(rec["jobs"]["review"])
        self.assertTrue(rec["jobs"]["planner"].startswith("jx-"))
        self.assertTrue(rec["size_estimate"]["oversized"])
        self.assertIn("order_oversized", [a["code"] for a in rec["advice"]])
        self.assertIn("executor_plan", rec["advice"][0]["message"] + rec["advice"][0].get("use", ""))
        jobs = list((self.root / "jobs").iterdir())
        self.assertEqual([p.name for p in jobs], [rec["jobs"]["planner"]])
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(st["verdict"], "DIVERTED_TO_PLAN")
        self.assertEqual(st["plan_id"], rec["plan_id"])
        plan_rec = ex.json_read(self.root / "plans" / f"{rec['plan_id']}.json")
        self.assertEqual(plan_rec["acceptance_criteria"], criteria)
        self.assertEqual(plan_rec["references"], ["README.md"])
        self.assertEqual(plan_rec["scenarios"], rec["scenarios"])
        self.assertEqual(plan_rec["ticket"], "NET-01")
        self.assertEqual(plan_rec["urgency"], "today")

    def test_diverted_order_carries_acceptance_criteria_into_the_plan(self):
        repo = self.init_repo()
        criteria = [{"id": "ac1", "description": "each slice has a test"}]
        rec = pipeline.create_order(
            self.root,
            net01_order(repo, review={"prompt": "review it"},
                        acceptance_criteria=criteria, urgency="now",
                        references=["docs/net.md"], ticket="NET-01"),
            self.submit, self.read_spec)
        self.assertTrue(rec.get("plan_id", "").startswith("pl-"))
        plan_rec = ex.json_read(self.root / "plans" / f"{rec['plan_id']}.json")
        self.assertEqual(plan_rec["acceptance_criteria"],
                         plan.normalize_acceptance_criteria(criteria))
        self.assertEqual(plan_rec["ticket"], "NET-01")
        self.assertEqual(plan_rec["urgency"], "now")
        self.assertEqual(plan_rec["references"], ["docs/net.md"])
        self.assertEqual(plan_rec["scenarios"], net01_order()["scenarios"])

    def test_small_order_still_queues_author_and_records_the_estimate(self):
        repo = self.init_repo()
        rec = pipeline.create_order(self.root, small_order(repo, review={"prompt": "review it"}),
                                    self.submit, self.read_spec)
        self.assertTrue(rec["jobs"]["author"].startswith("jx-"))
        self.assertTrue(rec["jobs"]["review"].startswith("jx-"))
        self.assertFalse(rec.get("diverted_to_plan"))
        self.assertFalse(rec["size_estimate"]["oversized"])
        self.assertEqual(rec["size_estimate"]["class"], "small")
        author = self.read_spec(self.root, rec["jobs"]["author"])
        self.assertEqual(author["order_id"], rec["order_id"])
        self.assertEqual(author["order_size_estimate"]["class"], "small")
        self.assertIn("order_size", [a["code"] for a in author["advice"]])

    def test_hub_switch_off_leaves_an_oversized_order_running_as_an_order(self):
        repo = self.init_repo()
        with patch.dict(os.environ, {"AIYE_AUTO_PLAN": "off"}):
            rec = pipeline.create_order(self.root, net01_order(repo), self.submit, self.read_spec)
        self.assertTrue(rec["jobs"]["author"].startswith("jx-"))
        self.assertFalse(rec.get("diverted_to_plan"))
        self.assertTrue(rec["size_estimate"]["oversized"])
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))

    def test_file_switch_off_leaves_an_oversized_order_running_as_an_order(self):
        repo = self.init_repo()
        toobig.set_auto_plan_mode(self.root, "off", "test")
        rec = pipeline.create_order(self.root, net01_order(repo), self.submit, self.read_spec)
        self.assertTrue(rec["jobs"]["author"].startswith("jx-"))
        self.assertFalse(rec.get("diverted_to_plan"))
        self.assertTrue(rec["size_estimate"]["oversized"])

    def test_hub_root_overlay_can_retune_the_table(self):
        repo = self.init_repo()
        (self.root / "order_size.json").write_text(
            '{"signals": {"prompt_chars": 10, "scenarios": 1}, "min_signals": 1}', encoding="utf-8")
        rec = pipeline.create_order(self.root, small_order(repo), self.submit, self.read_spec)
        self.assertTrue(rec["size_estimate"]["oversized"])
        self.assertTrue(str(rec.get("plan_id") or "").startswith("pl-"))
        self.assertIsNone(rec["jobs"]["author"])

    def test_caller_can_refuse_diversion_per_order(self):
        repo = self.init_repo()
        rec = pipeline.create_order(self.root, net01_order(repo, auto_plan_if_oversized=False),
                                    self.submit, self.read_spec)
        self.assertTrue(rec["jobs"]["author"].startswith("jx-"))
        self.assertFalse(rec.get("plan_id"))

    def test_a_caller_who_already_split_via_executor_plan_is_untouched(self):
        repo = self.init_repo()
        rec = plan.create_plan(self.root, {
            "goal": net01_order()["goal"], "repo": str(repo),
            "scenarios": net01_order()["scenarios"], "ticket": "NET-01",
            "references": ["README.md"],
        }, self.submit, pipeline.GoalRequired)
        self.assertTrue(rec["plan_id"].startswith("pl-"))
        self.assertEqual(rec["state"], "PLANNING")
        self.assertFalse(list((self.root / "orders").glob("od-*.json")))
        planner = self.read_spec(self.root, rec["planner_job"])
        self.assertEqual(planner["step_id"], "planner")
        self.assertTrue(planner["order_id"].startswith("pl-"))

    def test_standalone_submit_still_defaults_auto_plan_off(self):
        self.assertEqual(toobig.auto_plan_mode(self.root), "off")
        repo = self.init_repo()
        jid = ex.submit(self.root, self.spec(
            agent="codex", role="implement", mode="code", allow_edits=True, repo=str(repo),
            prompt="x" * 6001, max_seconds=3600, max_turns=80, ticket="HUB-AUTO-PLAN-009"))
        self.assertTrue(jid.startswith("jx-"))
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))


if __name__ == "__main__":
    unittest.main()
