"""Regression for a review rework job whose hub tests fail before re-review."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import loop_engine
import loop_adapters
import pipeline
import verdicts


class ReviewFixTestGap(unittest.TestCase):
    def test_unknown_failure_evidence_escalates_immediately(self):
        empty = {"verdict": "FAIL", "commands": [{"name": "unit", "exit": 1, "output_tail": ""}]}
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, empty))
        self.assertEqual(self.submitted, [])
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "UNKNOWN_EVIDENCE")

    def test_unknown_evidence_takes_priority_over_round_cap(self):
        rec_path = self.root / "orders" / f"{self.oid}.json"
        rec = self.read(rec_path)
        rec["fix_cycles"] = 1
        self.write(rec_path, rec)
        empty = {"verdict": "FAIL", "commands": [{"name": "unit", "exit": 1, "output_tail": ""}]}
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, empty))
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "UNKNOWN_EVIDENCE")

    def test_review_test_repair_obeys_strict_limits_and_accounts_for_fix(self):
        rec_path = self.root / "orders" / f"{self.oid}.json"
        rec = self.read(rec_path)
        rec["fix_cycles"] = 3
        rec["budget"] = {"max_seconds": 1200, "max_tokens": 16000, "max_rounds": 3}
        self.write(rec_path, rec)
        state = loop_engine._strict_load(self.root, self.oid, "review")
        state.update(round=1, budget_jobs=[self.author, self.next_review], last_signature="prior-review")
        loop_engine.strict_record(self.root, state)
        self.write(self.root / "jobs" / self.author / "receipt.json", {"usage_tokens": 2000})
        (self.root / "jobs" / self.next_review / "receipt.json").unlink()
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, self.failed_tests))
        self.assertEqual(self.submitted, [])
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "BUDGET_CAP")

        # A permitted repair is charged to the same review budget on the next round.
        rec["budget"]["max_tokens"] = 1_000_000   # owner 2026-12-09: reservation 200 K/job, so a repair round needs > 400 K left
        self.write(rec_path, rec)
        state = loop_engine._strict_load(self.root, self.oid, "review")
        state.update(phase="ACTIVE", reason=None, sources={}, last_signature="prior-review")
        loop_engine.strict_record(self.root, state)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            fix = self.spawn(self.spec, self.rework, self.failed_tests)
        self.assertIsNotNone(fix)
        state = loop_engine._strict_load(self.root, self.oid, "review")
        self.assertIn(fix, state["budget_jobs"])
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["used_tokens"], 2000)

    def test_review_refusals_and_promises_are_invalid_even_with_code_locations(self):
        invalid = (
            "I cannot review src/parser.py:20; please provide access.",
            "I will implement src/parser.py:20 tomorrow.",
            "Я не читал parser.py:20.",
            "I am unable to review parser.py without access.",
            "Я не могу прочитать parser.py.",
            "No bug found.",
            "parser.py",
            "src/parser.py:20",
        )
        for answer in invalid:
            with self.subTest(answer=answer):
                self.assertTrue(verdicts.invalid_review(answer))
        self.assertFalse(verdicts.invalid_review(
            "The diff in src/parser.py:20 rejects empty input..."))
        self.assertFalse(verdicts.invalid_review(
            "The diff in src/parser.py:20 handles empty input correctly."))

    def test_review_test_repair_honors_phase_unknown_usage_and_round_cap(self):
        rec_path = self.root / "orders" / f"{self.oid}.json"
        rec = self.read(rec_path)
        rec["fix_cycles"] = 3
        rec["budget"] = {"max_seconds": 1200, "max_tokens": 90000, "max_rounds": 1}
        self.write(rec_path, rec)
        state = loop_engine._strict_load(self.root, self.oid, "review")
        state.update(round=1, budget_jobs=[self.author])
        loop_engine.strict_record(self.root, state)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, self.failed_tests))
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "UNKNOWN_TOKEN_USAGE")
        self.write(self.root / "jobs" / self.author / "receipt.json", {"usage_tokens": 100})
        state = loop_engine._strict_load(self.root, self.oid, "review")
        state.update(phase="ACTIVE", reason=None, sources={}, last_signature="prior-review")
        loop_engine.strict_record(self.root, state)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, self.failed_tests))
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "ROUND_CAP")
        state = loop_engine._strict_load(self.root, self.oid, "review")
        state.update(phase="ESCALATED", reason="MANUAL_STOP", sources={})
        loop_engine.strict_record(self.root, state)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, self.failed_tests))
        self.assertEqual(self.submitted, [])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.oid = "od-123456789abc"
        self.author = "jx-aaaaaaaaaaaa"
        self.review = "jx-bbbbbbbbbbbb"
        self.rework = "jx-cccccccccccc"
        self.next_review = "jx-dddddddddddd"
        self.submitted = []
        self.write(self.root / "orders" / f"{self.oid}.json", {
            "order_id": self.oid, "goal": "Fix parser", "ticket": None, "repo": "repo",
            "outcome": None, "publish": {"mode": "none"}, "tests": ["unit"],
            "fix_cycles": 2, "jobs": {"author": self.author, "review-before-1": self.review,
                                      "review-fix-1": self.rework, "review": self.next_review},
            "last_code_step": "review-fix-1"})
        for jid, state, verdict in ((self.author, "SUCCEEDED", "PASS"),
                                    (self.review, "SUCCEEDED", None),
                                    (self.rework, "QUEUED", None),
                                    (self.next_review, "QUEUED", None)):
            self.write(self.root / "jobs" / jid / "status.json", {"state": state})
            self.write(self.root / "jobs" / jid / "receipt.json",
                       {"tests": {"verdict": verdict}, "outcome": {"evidence": "COMMITTED_BY_HUB"}})
        self.write(self.root / "jobs" / self.next_review / "spec.json",
                   {"after": self.rework, "role": "review"})
        self.spec = {"order_id": self.oid, "step_id": "review-fix-1", "agent": "codex",
                     "repo": "repo", "client": "test", "kind": "code", "fix_cycles_left": 1,
                     "review_rework_fix": True}
        self.failed_tests = {"verdict": "FAIL", "commands": [{"name": "unit", "exit": 1,
                                                     "output_tail": "test_surplus.py: one error"}]}

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def read(self, path):
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def submit(self, root, spec):
        jid = f"jx-{len(self.submitted) + 1:012x}"
        self.submitted.append(spec)
        self.write(root / "jobs" / jid / "spec.json", spec)
        self.write(root / "jobs" / jid / "status.json", {"state": "QUEUED"})
        return jid

    def spawn(self, spec, jid, tests):
        return pipeline.spawn_fix(self.root, spec, jid, tests, self.submit, self.read, self.write)

    def test_review_fix_failure_repairs_on_its_branch_then_review_runs(self):
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            fix = self.spawn(self.spec, self.rework, self.failed_tests)
            self.assertIsNotNone(fix)
            self.assertEqual(self.submitted[0]["after"], self.rework)
            self.assertEqual(self.submitted[0]["ref"], "@after")
            self.assertEqual(self.read(self.root / "jobs" / self.next_review / "spec.json")["after"], fix)
            self.write(self.root / "jobs" / fix / "status.json", {"state": "SUCCEEDED"})
            self.write(self.root / "jobs" / fix / "receipt.json", {
                "tests": {"verdict": "PASS"}, "outcome": {"evidence": "COMMITTED_BY_HUB"}})
            self.write(self.root / "jobs" / self.rework / "status.json", {"state": "SUCCEEDED"})
            self.write(self.root / "jobs" / self.rework / "receipt.json", {
                "tests": self.failed_tests, "outcome": {"evidence": "COMMITTED_BY_HUB"}})
            self.write(self.root / "jobs" / self.next_review / "status.json", {"state": "SUCCEEDED"})
            (self.root / "jobs" / self.next_review / "stdout.log").write_text(
                "REVIEW_VERDICT: PASS\n", encoding="utf-8")
            status = pipeline.order_status(self.root, self.oid, self.read)
        self.assertEqual((status["verdict"], status["fix_rounds_used"]),
                         ("READY_FOR_HUMAN_ACCEPTANCE", 2))
        self.assertEqual(status["steps"]["fix-1"]["job_id"], fix)

    def test_hub_test_repair_reroutes_review_without_cheap_rung(self):
        import time
        import loop_adapters
        self.spec.update(model="gpt-6-sol", owner_approved="Approval belongs only to the prior repair")
        state = {"round": 2, "rung": "cheap", "deadline_at": time.time() + 300,
                 "sources": {}, "budget_jobs": []}
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}), \
                patch.object(loop_adapters.loop_engine, "_strict_load", return_value=state), \
                patch.object(loop_adapters.loop_engine, "strict_decide", return_value=(state, "ENQUEUE")), \
                patch.object(loop_adapters.loop_engine, "strict_record"), \
                patch.object(loop_adapters, "_review_prompt", return_value="Review repair"):
            loop_adapters.rework_tests_terminal(self.root, self.rework, self.spec, self.failed_tests,
                                                self.submit, lambda *a, **kw: None)
        self.assertEqual(self.submitted[0]["model_tier"], "cheap")
        self.assertNotIn("owner_approved", self.submitted[0])
        self.assertNotIn("model", self.submitted[0])
        self.assertEqual(self.submitted[1]["agent"], "auto")
        self.assertNotIn("model_tier", self.submitted[1])

    def test_shared_cap_escalates_without_another_model_job(self):
        rec_path = self.root / "orders" / f"{self.oid}.json"
        rec = self.read(rec_path)
        rec["fix_cycles"] = 1
        self.write(rec_path, rec)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, self.failed_tests))
            self.write(self.root / "jobs" / self.rework / "status.json", {"state": "SUCCEEDED"})
            self.write(self.root / "jobs" / self.next_review / "status.json", {"state": "CANCELLED"})
            status = pipeline.order_status(self.root, self.oid, self.read)
        self.assertEqual(status["verdict"], "ESCALATED")
        self.assertEqual(self.submitted, [])
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "ROUND_CAP")

    def test_prior_author_fix_also_spends_the_shared_cap(self):
        rec_path = self.root / "orders" / f"{self.oid}.json"
        rec = self.read(rec_path)
        rec["jobs"]["fix-1"] = "jx-eeeeeeeeeeee"
        self.write(rec_path, rec)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, self.failed_tests))
        self.assertEqual(self.submitted, [])
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "ROUND_CAP")

    def test_later_review_rework_cannot_exceed_the_shared_cap(self):
        rec_path = self.root / "orders" / f"{self.oid}.json"
        rec = self.read(rec_path)
        rec["jobs"]["fix-1"] = "jx-eeeeeeeeeeee"
        self.write(rec_path, rec)
        self.write(self.root / "jobs" / self.next_review / "receipt.json",
                   {"git_head": "a" * 40})
        (self.root / "jobs" / self.next_review / "stdout.log").write_text(
            "Parser still broken\nREVIEW_VERDICT: rework\n", encoding="utf-8")
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            loop_adapters.review_terminal(self.root, self.next_review,
                {"order_id": self.oid, "role": "review", "after": self.rework, "agent": "claude"},
                "SUCCEEDED", self.submit, lambda *args, **kwargs: None)
        self.assertEqual(self.submitted, [])
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "ROUND_CAP")

    def test_identical_second_failure_stops_before_third_model_job(self):
        rec_path = self.root / "orders" / f"{self.oid}.json"
        rec = self.read(rec_path)
        rec["fix_cycles"] = 3
        self.write(rec_path, rec)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            fix = self.spawn(self.spec, self.rework, self.failed_tests)
            self.assertIsNone(self.spawn(self.submitted[0], fix, self.failed_tests))
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(loop_engine._strict_load(self.root, self.oid, "review")["reason"], "NO_PROGRESS")

    def test_loops_off_keeps_review_fix_out_of_until_green(self):
        with patch.dict(os.environ, {"AIYE_LOOPS": "off"}):
            self.assertIsNone(self.spawn(self.spec, self.rework, self.failed_tests))
        self.assertEqual(self.submitted, [])


if __name__ == "__main__":
    unittest.main()
