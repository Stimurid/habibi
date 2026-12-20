"""A reading older than the collector cadence must be flagged stale (Claude 5h bar stuck at 0 after the CLI logged out, 2026-12-07)."""
import unittest
from datetime import datetime, timedelta, timezone

from aorus_llm import budget


class StaleTests(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(budget._stale_after_minutes(300), 60)
        self.assertEqual(budget._stale_after_minutes(10080), 360)

    def test_old_observation_is_stale_and_fresh_is_not(self):
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        def rec(age_min):
            at = (now - timedelta(minutes=age_min)).isoformat()
            return {"type": "observation", "provider": "claude", "at": at, "window": 300, "used_fraction": 0.0,
                    "resets_at": (now + timedelta(hours=3)).isoformat(), "source": "t"}
        for age, stale in ((5, False), (4745, True)):
            rows = budget.window_assessments("claude", now, [rec(age)])
            self.assertTrue(rows, age)
            self.assertEqual(rows[0]["stale"], stale, age)


if __name__ == "__main__":
    unittest.main()
