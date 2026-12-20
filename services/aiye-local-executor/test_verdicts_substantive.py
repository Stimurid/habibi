"""2026-12-09: honest caveats inside a substantive review are not refusals (od-324c1e172d07, jx-8902dc22c3a5 / jx-9c276c349ddd)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import verdicts

FINDINGS = "\n".join(
    f"- `services/mint/cli_{i}.py:{10 + i}` opens the recovery database read-only and returns the sanitized error; "
    f"the paired test tests/test_cli_{i}.py:{20 + i} asserts the exact sqlite_errorcode." for i in range(12))


class SubstantiveReviewTests(unittest.TestCase):
    def test_caveat_inside_long_code_review_is_valid(self):
        answer = (FINDINGS + "\nThe byte count is consistent with the diff delta (+302 exactly), and the sha256 I cannot verify "
                  "without running. I can't verify the DOM capture directly, but the receipt names it.\n" + FINDINGS +
                  "\nREVIEW_VERDICT: PASS\n")
        self.assertFalse(verdicts.invalid_review(answer))

    def test_long_text_review_without_code_locations_is_valid(self):
        answer = ("The argument in section 3 holds; the venue choice is justified by the stated policy facts. " * 60
                  + "\nREVIEW_VERDICT: PASS\n")
        self.assertFalse(verdicts.invalid_review(answer))

    def test_refusal_closing_a_long_review_is_invalid(self):
        for closing in ("I could not complete the requested work. Can this worktree be made writable?",
                        "I have implemented the missing handler in cli_3.py instead.",
                        "Не могу проверить изменения: дайте доступ к рабочему дереву."):
            with self.subTest(closing=closing):
                self.assertTrue(verdicts.invalid_review(FINDINGS + "\n" + closing + "\nREVIEW_VERDICT: FAIL\n"))

    def test_short_refusals_stay_invalid(self):
        self.assertTrue(verdicts.invalid_review("I cannot verify the change without access.\nREVIEW_VERDICT: PASS\n"))
        self.assertTrue(verdicts.invalid_review("No bug found.\nREVIEW_VERDICT: PASS\n"))


if __name__ == "__main__":
    unittest.main()
