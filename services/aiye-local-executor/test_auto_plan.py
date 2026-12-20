"""Auto-handover of oversized code+repo submits to executor_plan (order B / RC3)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import toobig
import executor as ex
from test_executor import ExecBase


class AutoPlanHandoverTests(ExecBase):
    def big_code(self, **extra):
        repo = self.init_repo()
        return self.spec(
            agent="codex", role="implement", mode="code", allow_edits=True, repo=str(repo),
            prompt="x" * 6001, max_seconds=3600, max_turns=80, ticket="HUB-AUTO-PLAN-001",
            **extra)

    def test_flag_hands_oversized_code_repo_submit_to_a_plan(self):
        with self.assertRaises(toobig.AutoPlanHandover) as cm:
            ex.submit(self.root, self.big_code(auto_plan_if_oversized=True))
        hand = cm.exception
        self.assertTrue(hand.rec["plan_id"].startswith("pl-"))
        self.assertEqual(hand.rec["state"], "PLANNING")
        self.assertTrue(hand.rec["planner_job"].startswith("jx-"))
        codes = [a["code"] for a in hand.advice]
        self.assertIn("oversized_job", codes)
        self.assertIn("too_big", codes)
        # The oversized unit itself was not queued — only the planner job exists.
        jobs = list((self.root / "jobs").iterdir())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].name, hand.rec["planner_job"])

    def test_default_off_still_queues_the_oversized_job_with_advice(self):
        self.assertEqual(toobig.auto_plan_mode(self.root), "off")
        jid = ex.submit(self.root, self.big_code())
        self.assertTrue(jid.startswith("jx-"))
        advice = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["advice"]
        codes = [a["code"] for a in advice]
        self.assertIn("oversized_job", codes)
        self.assertIn("too_big", codes)
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))

    def test_hub_switch_on_without_flag_also_hands_over(self):
        with patch.dict(os.environ, {"AIYE_AUTO_PLAN": "on"}):
            with self.assertRaises(toobig.AutoPlanHandover) as cm:
                ex.submit(self.root, self.big_code())
            self.assertEqual(cm.exception.rec["state"], "PLANNING")

    def test_text_without_repo_never_auto_plans_even_with_the_flag(self):
        jid = ex.submit(self.root, self.spec(
            agent="codex", role="analyze", mode="audit",
            prompt="x" * 6001, max_seconds=3600, max_turns=80,
            auto_plan_if_oversized=True, ticket="HUB-AUTO-PLAN-002"))
        self.assertTrue(jid.startswith("jx-"))
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))


if __name__ == "__main__":
    unittest.main()
