"""Offline checks for every benchmark task and its repeat/role accounting."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_bench as bench


GOOD_IMPLEMENT = """def merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged
"""
BAD_IMPLEMENT = """def merge_intervals(intervals):
    return sorted(intervals)
"""
MUTATING_IMPLEMENT = """def merge_intervals(intervals):
    intervals.sort()
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    intervals[:] = merged
    return intervals
"""
SORTING_IMPLEMENT = GOOD_IMPLEMENT.replace("sorted(intervals)", "sorted(intervals.sort() or intervals)")
GOOD_FIX = """def first_unique(s):
    for char in s:
        if s.count(char) == 1:
            return char
    return None
"""
BAD_FIX = """def first_unique(s):
    for char in s:
        if s.count(char) > 1:
            return char
    return None
"""


class CheckerTests(unittest.TestCase):
    def test_all_tasks_accept_good_and_reject_bad_answers(self):
        answers = {
            "classify": ("billing\nsales\nsupport", "billing\nsupport\nsales"),
            "json_extract": ('{"name":"Anna Petrova","date":"2026-03-14","amount":1250.5}',
                             '{"name":"Anna Petrova","date":"2026-03-14","amount":3}'),
            "code": ("def is_palindrome(s):\n    s = ''.join(c.lower() for c in s if c.isalnum())\n    return s == s[::-1]",
                     "def is_palindrome(s):\n    return False"),
            "reasoning": ("180", "205"),
            "summary": ("The hub routes jobs, tracks limits, runs tests, and requests a review before acceptance.", ""),
            "russian": ("Резервный план позволяет восстановить сервис при сбое основного сервера.", "Use a backup plan."),
            "implement": (GOOD_IMPLEMENT, BAD_IMPLEMENT),
            "fix": (GOOD_FIX, BAD_FIX),
            "review": ("Negative offsets cause slices from the end; cached.sort mutates the caller's original input list.",
                       "Negative offsets can select the wrong page."),
            "long_context": ("silver heron 47", "silver heron 48"),
            "strict_format": ('{"status":"ready","count":3,"tags":["alpha","beta"]}',
                              '{"status":"ready","count":"3","tags":["alpha","beta"]}'),
        }
        self.assertEqual(set(answers), {task["id"] for task in bench.TASKS})
        for task in bench.TASKS:
            good, bad = answers[task["id"]]
            with self.subTest(task=task["id"], answer="good"):
                self.assertTrue(task["check"](good))
            with self.subTest(task=task["id"], answer="bad"):
                self.assertFalse(task["check"](bad))

    def test_implement_and_fix_tests_are_separate_from_prompts(self):
        for task_id, secret in (("implement", "[(10, 12)"), ("fix", "'abac'")):
            task = next(task for task in bench.TASKS if task["id"] == task_id)
            self.assertNotIn(secret, task["prompt"])
        self.assertGreaterEqual(bench.words(bench.LONG_CONTEXT_PROMPT), 5900)
        self.assertLessEqual(bench.words(bench.LONG_CONTEXT_PROMPT), 6200)
        self.assertGreaterEqual(len(bench.REVIEW_DIFF.splitlines()), 20)

    def test_strict_format_rejects_extra_keys_boolean_integer_and_prose(self):
        base = {"status": "ready", "count": 3, "tags": ["alpha", "beta"]}
        for answer in (json.dumps({**base, "extra": 1}), json.dumps({**base, "count": True}),
                       json.dumps({**base, "tags": ["beta", "alpha"]}),
                       "Answer: " + json.dumps(base)):
            with self.subTest(answer=answer):
                self.assertFalse(bench.check_strict_format(answer))

    def test_review_requires_both_defects(self):
        self.assertFalse(bench.check_review("cached.sort mutates the input list"))
        self.assertFalse(bench.check_review("Negative offset causes a wrong page"))
        self.assertTrue(bench.check_review("Negative offset slices from end; cached.sort mutates input."))
        self.assertTrue(bench.check_review(
            "Negative offsets select items from the end, and cached.sort mutates the caller's original list."))
        self.assertFalse(bench.check_review(
            "Negative offsets are safe; cached.sort does not mutate original input."))

    def test_implement_requires_new_list_and_unchanged_input(self):
        self.assertTrue(bench.check_implement(GOOD_IMPLEMENT))
        self.assertFalse(bench.check_implement(MUTATING_IMPLEMENT))
        self.assertFalse(bench.check_implement(SORTING_IMPLEMENT))


class ScoringTests(unittest.TestCase):
    def test_repeat_pass_rate_latency_spread_and_roles(self):
        implement = next(task for task in bench.TASKS if task["id"] == "implement")
        fix = next(task for task in bench.TASKS if task["id"] == "fix")
        review = next(task for task in bench.TASKS if task["id"] == "review")
        results = {
            "implement": bench.summarize_runs(implement, [
                {"text": GOOD_IMPLEMENT, "seconds": 2.0, "prompt_tokens": 30, "completion_tokens": 40},
                {"text": BAD_IMPLEMENT, "seconds": 5.0, "prompt_tokens": 30, "completion_tokens": 10}]),
            "fix": bench.summarize_runs(fix, [{"text": GOOD_FIX, "seconds": 1.0}]),
            "review": bench.summarize_runs(review, [{"text": "Negative offset slices from end; cached.sort mutates input.",
                                                       "seconds": 3.0}]),
        }
        self.assertEqual(results["implement"]["pass_rate"], 0.5)
        self.assertFalse(results["implement"]["pass"])
        self.assertEqual(results["implement"]["seconds_spread"], 3.0)
        self.assertEqual(results["implement"]["seconds_median"], 3.5)
        self.assertEqual(results["implement"]["runs"][0]["prompt_tokens"], 30)
        scores = bench.role_scores(results)
        self.assertEqual(scores["implement"], {"passed_runs": 1, "total_runs": 2, "score": 0.5})
        self.assertEqual(scores["fix"]["score"], 1.0)
        self.assertEqual(scores["review"]["score"], 1.0)

    def test_errors_are_failed_runs_and_network_is_patchable(self):
        task = next(task for task in bench.TASKS if task["id"] == "strict_format")
        result = bench.summarize_runs(task, [{"error": "HTTP 429", "seconds": 4.0},
                                                  {"text": '{"status":"ready","count":3,"tags":["alpha","beta"]}',
                                                   "seconds": 2.0}])
        self.assertEqual((result["pass_rate"], result["seconds_spread"]), (0.5, 2.0))
        with patch.object(bench, "request", return_value=({"data": [{"id": "example"}]}, {})) as network:
            self.assertEqual(bench.catalogue(), {"example": {"id": "example"}})
            network.assert_called_once()
        with patch.object(bench, "request", return_value=({"choices": [{"message": {"content": "180"}}],
                                                             "usage": {"prompt_tokens": 10, "completion_tokens": 1}}, {})):
            self.assertEqual(bench.call("openrouter", "example", "prompt", "test")["text"], "180")

    def test_invalid_repeat_fails_before_any_network(self):
        with patch.object(bench, "request", side_effect=AssertionError("network called")):
            with self.assertRaises(ValueError):
                bench.run(Path("unused"), None, repeat=0)


if __name__ == "__main__":
    unittest.main()
