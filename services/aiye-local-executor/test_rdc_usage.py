"""RDC (Remote Desktop Commander) monthly call counter: last reading + forecast, reported manually or by a chat."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
import rdc_usage  # noqa: E402
from aorus_llm import budget  # noqa: E402


class RdcUsageTests(ExecBase):
    def test_a_reading_becomes_a_monthly_observation_once(self):
        rdc_usage.save(8393, 10000, "usage page")
        obs = rdc_usage.observation()
        self.assertAlmostEqual(obs["used_fraction"], 0.8393)
        self.assertEqual(obs["window"], 43200)
        self.assertIsNone(rdc_usage.observation())                         # the same reading is not recorded twice
        self.assertEqual(budget.assess("rdc").state in ("yellow", "red", "green", "exhausted"), True)

    def test_the_reset_is_the_first_of_the_next_month_including_december(self):
        self.assertEqual(rdc_usage.next_month_start(datetime(2026, 10, 13, tzinfo=timezone.utc)).isoformat(), "2026-11-01T00:00:00+00:00")
        self.assertEqual(rdc_usage.next_month_start(datetime(2026, 12, 31, tzinfo=timezone.utc)).isoformat(), "2027-01-01T00:00:00+00:00")

    def test_nonsense_readings_are_refused_and_nothing_is_written(self):
        with self.assertRaises(ValueError):
            rdc_usage.save(-1, 10000)
        with self.assertRaises(ValueError):
            rdc_usage.save(5, 0)
        self.assertEqual(rdc_usage.load(), {})
        self.assertIsNone(rdc_usage.observation())

    def test_a_new_reading_replaces_the_old_one(self):
        rdc_usage.save(100, 10000, "a")
        rdc_usage.observation()
        rdc_usage.save(9900, 10000, "b")
        self.assertEqual(rdc_usage.load()["used"], 9900)
        self.assertAlmostEqual(rdc_usage.observation()["used_fraction"], 0.99)


if __name__ == "__main__":
    unittest.main()
