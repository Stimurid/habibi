"""Owner 2026-10-14: an agent that stops with questions nobody can answer has DELIVERED questions, it did not fail."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import tempfile
import unittest
from pathlib import Path

import diagnose
import evolution_cycle
import report


class NeedsInputTests(unittest.TestCase):
    spec = {"agent": "opencode", "model": "m", "mode": "audit"}
    asked = ("Plan drafted.\n**One clarification before I write the file** (please answer inline, or tell me to proceed with my defaults):\n\n"
             "1. `m1` is not in this workspace: proceed from the brief only? *(default: yes)*\n\nApprove as-is and I'll write the draft.")

    def test_questions_at_the_end_are_a_result_not_a_failure(self):
        d = diagnose.classify(self.spec, "SUCCEEDED", 0, "x" * 300 + "\n" + self.asked, "", 60, 5000)
        self.assertEqual((d["class"], d["outcome"], d["quality"], d["autorepair"]), ("needs_input", "answered_with_questions", "NEEDS_INPUT", "none"))

    def test_a_draft_that_says_not_approved_is_not_a_blocked_command(self):
        self.assertIsNone(diagnose.classify(self.spec, "SUCCEEDED", 0, "x" * 400 + "\nStatus: DRAFT, not approved; audience Hestia.\n", "", 60, 3000))
        blocked = diagnose.classify(self.spec, "SUCCEEDED", 0, "x" * 400 + "\nThe shell command was not approved, tests not run.\n", "", 60, 3000)
        self.assertEqual(blocked["class"], "needs_approval")

    def test_a_question_mark_alone_or_a_mid_text_phrase_is_not_a_request_for_input(self):
        self.assertIsNone(diagnose.asks_for_input("Done. Should we worry? Maybe, but the work is complete and tests pass."))
        self.assertIsNone(diagnose.asks_for_input("no question marks here, only: one clarification before the end"))

    def test_input_cases_are_never_opened_as_repair_cases(self):
        with tempfile.TemporaryDirectory() as t:
            got = evolution_cycle.observe(Path(t), "jx-q", {"agent": "opencode", "client": "AIYE"},
                                          {"class": "needs_input", "outcome": "answered_with_questions"})
            self.assertIsNone(got)

    def test_the_report_names_it_a_result_with_open_questions(self):
        self.assertIn("NEEDS_INPUT", report.VERDICT)
        self.assertIn("NEEDS_INPUT", report.NEXT)
        self.assertIn("РЕЗУЛЬТАТ", report.VERDICT["NEEDS_INPUT"])


if __name__ == "__main__":
    unittest.main()
