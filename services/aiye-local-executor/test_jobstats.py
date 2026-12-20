"""HUB-DELIVERED-STATUS-001: DELIVERED_UNVERIFIED is its own stats bucket, never counted as a plain first-pass ok."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import jobstats


def record(**overrides):
    base = {"agent": "codex", "model": "m", "tier": "standard", "role": "implement", "kind": "code",
            "mode": "code", "size": "S", "state": "SUCCEEDED", "quality": None, "diag": None,
            "seconds": 10, "attempt": 1, "retry_of": None, "experiment": False, "ticket": "T-1",
            "rating": None, "rated_by": None, "client": "TEST", "fail_cats": [], "ticket_ts": None}
    base.update(overrides)
    return base


class DeliveredUnverifiedBucketTests(unittest.TestCase):
    def test_delivered_unverified_is_not_counted_as_ok(self):
        self.assertFalse(jobstats._ok(record(quality="DELIVERED_UNVERIFIED")))

    def test_delivered_unverified_is_not_counted_as_bad_empty(self):
        rows = jobstats.summarize([record(quality="DELIVERED_UNVERIFIED")])
        self.assertEqual(rows[0]["empty_rate"], 0.0)
        self.assertEqual(rows[0]["delivered_unverified_rate"], 1.0)
        self.assertEqual(rows[0]["ok_rate"], 0.0)

    def test_plain_success_is_unaffected(self):
        rows = jobstats.summarize([record(quality="UNREVIEWED")])
        self.assertEqual(rows[0]["ok_rate"], 1.0)
        self.assertEqual(rows[0]["delivered_unverified_rate"], 0.0)


class CostPerAcceptedTests(unittest.TestCase):
    def rows(self, rework_rate, rated=10):
        return [{"agent": "codex", "model": "m", "role": "implement", "experiment": False, "rated": rated,
                 "rework_rate": rework_rate, "n": rated, "ok_rate": 1.0, "median_seconds": 300}]

    def test_no_confirmed_price_is_honestly_none_not_zero(self):
        with mock.patch.object(ex, "price_out", return_value=None):
            self.assertIsNone(jobstats.cost_per_accepted(self.rows(0.0), "codex", "m", "implement"))

    def test_a_confirmed_zero_price_is_not_mistaken_for_missing(self):
        with mock.patch.object(ex, "price_out", return_value=0.0):
            out = jobstats.cost_per_accepted(self.rows(0.0), "codex", "m", "implement")
            self.assertEqual(out["usd_per_mtok_accepted"], 0.0)

    def test_a_poor_first_pass_rate_raises_the_cost_per_accepted_result(self):
        with mock.patch.object(ex, "price_out", return_value=10.0):
            strong = jobstats.cost_per_accepted(self.rows(0.0), "codex", "m", "implement")    # 100% first-pass
            weak = jobstats.cost_per_accepted(self.rows(1.0), "codex", "m", "implement")      # 0% first-pass
            self.assertGreater(weak["usd_per_mtok_accepted"], strong["usd_per_mtok_accepted"])
            self.assertEqual(strong["price_out_usd_per_mtok"], 10.0)


if __name__ == "__main__":
    unittest.main()
