"""Regression for review prompts and a reviewer that mistakes review for implementation."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import loop_adapters
import loop_engine
import pipeline
import verdicts


class ReReviewTests(unittest.TestCase):
    def test_refusals_with_diff_and_no_file_line_are_invalid(self):
        answers = (
            "I have not read the diff. Please provide a writable worktree so I can implement the requested changes.",
            "I will review the diff once access is available.",
            "I could not review the diff; please provide access.",
            "Я не читал дифф. Дайте доступ к рабочему дереву, затем проверю.",
            "Я проверю diff позже, когда будет доступ.",
            "I implemented the requested changes in the diff instead of reviewing them.",
        )
        for answer in answers:
            with self.subTest(answer=answer):
                self.assertTrue(verdicts.invalid_review(answer + "\nREVIEW_VERDICT: PASS\n"))

    def test_real_file_line_finding_survives_diff_mention(self):
        self.assertFalse(verdicts.invalid_review(
            "The diff in src/parser.py:20 rejects empty input and breaks parsing.\nREVIEW_VERDICT: FAIL"))

    def test_diff_refusal_gets_fresh_review_even_with_pass(self):
        self.answer(self.first, "I have not read the diff. Please provide a writable worktree so I can implement the requested changes.\nREVIEW_VERDICT: PASS\n")
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.terminal(self.first, self.spec)
        self.assertEqual([spec["step_id"] for spec in self.submitted], ["review-retry-1"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.oid = "od-123456789abc"
        self.author = "jx-aaaaaaaaaaaa"
        self.first = "jx-bbbbbbbbbbbb"
        self.submitted = []
        self.put(self.root / "orders" / f"{self.oid}.json", {
            "order_id": self.oid, "goal": "Repair the parser without extra mechanisms",
            "references": ["src/parser.py"], "scenarios": ["malformed input is tolerated"],
            "repo": "repo", "ticket": None, "outcome": None, "publish": {"mode": "none"},
            "tests": False, "jobs": {"author": self.author, "review": self.first}})
        self.put(self.root / "jobs" / self.author / "spec.json", {"agent": "codex", "ref": "HEAD"})
        self.put(self.root / "jobs" / self.first / "spec.json", {
            "agent": "claude", "role": "review", "after": self.author,
            "prompt": "[ORDER BRIEF]\nGOAL: Repair the parser\nReview error handling and cite lines.\n"})
        self.put(self.root / "jobs" / self.first / "receipt.json", {"git_head": "a" * 40})
        self.spec = {"role": "review", "order_id": self.oid, "after": self.author, "agent": "claude"}

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def answer(self, jid, text):
        path = self.root / "jobs" / jid / "stdout.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def submit(self, root, spec):
        jid = f"jx-{len(self.submitted) + 1:012x}"
        self.submitted.append(spec)
        self.put(root / "jobs" / jid / "spec.json", spec)
        return jid

    def terminal(self, jid, spec):
        loop_adapters.review_terminal(self.root, jid, spec, "SUCCEEDED", self.submit,
                                      lambda *a, **kw: None)

    def test_rework_keeps_author_scope_and_disabled_bulk_tests(self):
        self.put(self.root / "jobs" / self.author / "spec.json",
                 {"agent":"codex","ref":"HEAD","path_scope":["test_swarm_review_wait.py"]})
        self.answer(self.first,"test_swarm_review_wait.py:20 misses author exclusion.\nREVIEW_VERDICT: FAIL\n")
        with patch.dict(os.environ, {"AIYE_LOOPS":"on"}):
            self.terminal(self.first,self.spec)
        fix,review=self.submitted
        self.assertFalse(fix["run_tests"])
        self.assertEqual(fix["path_scope"],["test_swarm_review_wait.py"])
        self.assertNotIn("path_scope",review)
        self.assertFalse(review["needs_tests_pass"])

    def test_rework_prompt_keeps_original_review_and_findings(self):
        self.answer(self.first, "src/parser.py:20 rejects empty input.\nREVIEW_VERDICT: FAIL\n")
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.terminal(self.first, self.spec)
        self.assertEqual(len(self.submitted), 2)
        prompt = self.submitted[1]["prompt"]
        self.assertIn("Review error handling and cite lines", prompt)
        self.assertIn("malformed input is tolerated", prompt)
        self.assertIn("src/parser.py:20 rejects empty input", prompt)
        self.assertIn("FIX REPORT", prompt)
        self.assertIn("do not implement or change anything", prompt)
        self.assertTrue(prompt.endswith(loop_adapters.verdicts.VERDICT_SUFFIX))
        self.assertFalse(prompt.startswith("GOAL:"))
        self.assertEqual(self.submitted[1]["after"], "jx-000000000001")
        self.assertEqual(self.submitted[0]["model_tier"], "cheap")
        self.assertEqual(self.submitted[1]["agent"], "auto")
        self.assertNotIn("model_tier", self.submitted[1])

    def test_invalid_review_gets_one_retry_without_code_fix(self):
        invalid = ("I could not complete or verify the requested work. The environment is read-only. "
                   "Can this worktree be made writable for the requested implementation?\nREVIEW_VERDICT: FAIL\n")
        self.answer(self.first, invalid)
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.terminal(self.first, self.spec)
            self.terminal(self.first, self.spec)  # duplicate terminal event
            self.assertEqual(len(self.submitted), 1)
            retry = self.submitted[0]
            self.assertEqual((retry["role"], retry["mode"], retry["allow_edits"]),
                             ("review", "audit", False))
            self.assertEqual(retry["after"], self.author)
            self.assertIn("Review error handling and cite lines", retry["prompt"])
            state = loop_engine._strict_load(self.root, self.oid, "review")
            self.assertEqual(state["invalid_reviews"], [self.first])
            self.assertNotEqual(state["phase"], "ESCALATED")
            self.answer("jx-000000000001", invalid)
            self.terminal("jx-000000000001", retry)
            state = loop_engine._strict_load(self.root, self.oid, "review")
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual((state["phase"], state["reason"]), ("ESCALATED", "REVIEW_INVALID"))
        self.assertEqual(state["round"], 0)

    def test_invalid_review_is_rejected_before_verdict(self):
        for answer in ("I cannot write to the worktree.\n",
                       "I cannot write to the worktree.\nREVIEW_VERDICT: PASS\n"):
            with self.subTest(answer=answer):
                self.tearDown()
                self.setUp()
                self.answer(self.first, answer)
                with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
                    self.terminal(self.first, self.spec)
                self.assertEqual(len(self.submitted), 1)
                self.assertEqual(self.submitted[0]["step_id"], "review-retry-1")

    def test_invalid_rereview_retry_preserves_last_real_findings(self):
        finding = "src/parser.py:20 rejects empty input; this breaks malformed input handling."
        self.answer(self.first, f"{finding}\nREVIEW_VERDICT: FAIL\n")
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.terminal(self.first, self.spec)
            rereview = self.submitted[1]
            rereview_id = "jx-000000000002"
            self.answer(rereview_id, "I cannot write to the worktree.\nREVIEW_VERDICT: FAIL\n")
            self.terminal(rereview_id, rereview)
        self.assertEqual(len(self.submitted), 3)
        self.assertIn(finding, self.submitted[2]["prompt"])
        self.assertIn("verify each one", self.submitted[2]["prompt"])

    def test_loops_off_does_not_queue_retry(self):
        self.answer(self.first, "I cannot write to the worktree.\nREVIEW_VERDICT: FAIL\n")
        with patch.dict(os.environ, {"AIYE_LOOPS": "off"}):
            self.terminal(self.first, self.spec)
        self.assertEqual(self.submitted, [])


if __name__ == "__main__":
    unittest.main()
