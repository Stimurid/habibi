"""Cursor dollar-cap guard and the collector rule that decides when it fires."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import block  # noqa: E402
import cursor_spend  # noqa: E402


def reading(root: Path, remaining: float, limit: float = 100.0, cycle: str = "1796129656529"):
    rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "cycle_end": cycle, "limit_usd": limit,
           "remaining_usd": remaining, "used_usd": limit - remaining, "exhausted": remaining <= 0,
           "individual": {"limit": limit, "remaining": remaining}, "pooled": {"limit": 300.0, "remaining": 300.0, "used": 0.0}}
    (root / cursor_spend.FILE).write_text(json.dumps(rec), encoding="utf-8")


class CursorSpend(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)

    def tearDown(self):
        self._t.cleanup()

    def test_no_reading_means_no_block(self):
        self.assertIsNone(cursor_spend.status(self.root))
        self.assertEqual(cursor_spend.capped_agents(self.root), set())

    def test_money_left_is_not_blocked(self):
        reading(self.root, 40)
        self.assertFalse(cursor_spend.status(self.root)["capped"])
        self.assertNotIn("cursor", block.agents(self.root))

    def test_exhausted_blocks_cursor_through_block_agents(self):
        reading(self.root, 0)
        self.assertTrue(cursor_spend.status(self.root)["capped"])
        self.assertIn("cursor", block.agents(self.root))

    def test_release_lets_work_through_for_the_same_cycle(self):
        reading(self.root, 0)
        cursor_spend.release(self.root)
        st = cursor_spend.status(self.root)
        self.assertTrue(st["exhausted"] and st["released"] and not st["capped"])
        self.assertNotIn("cursor", block.agents(self.root))

    def test_release_ends_with_the_cycle(self):
        reading(self.root, 0, cycle="A")
        cursor_spend.release(self.root)
        reading(self.root, 0, cycle="B")              # next billing cycle, exhausted again
        self.assertTrue(cursor_spend.status(self.root)["capped"])

    def test_rearm_blocks_again(self):
        reading(self.root, 0)
        cursor_spend.release(self.root)
        cursor_spend.rearm(self.root)
        self.assertTrue(cursor_spend.status(self.root)["capped"])
        cursor_spend.rearm(self.root)                  # idempotent

    def test_stale_exhausted_reading_still_blocks(self):
        reading(self.root, 0)
        rec = json.loads((self.root / cursor_spend.FILE).read_text())
        rec["at"] = "2026-01-01T00:00:00+00:00"
        (self.root / cursor_spend.FILE).write_text(json.dumps(rec))
        st = cursor_spend.status(self.root)
        self.assertTrue(st["stale"] and st["capped"])   # money safety: old "exhausted" is not forgotten, it is flagged

    def test_release_without_reading_is_an_error(self):
        with self.assertRaises(ValueError):
            cursor_spend.release(self.root)


class Collector(unittest.TestCase):
    """The collector decides WHEN cursor is exhausted (owner 2026-11-24: as soon as the included budget hits 100% or money starts to flow)."""

    def setUp(self):
        import os
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self._old = os.environ.get("AIYE_EXECUTOR_ROOT")
        os.environ["AIYE_EXECUTOR_ROOT"] = str(self.root)
        import limits_collect
        self.lc = limits_collect

    def tearDown(self):
        import os
        if self._old is None:
            os.environ.pop("AIYE_EXECUTOR_ROOT", None)
        else:
            os.environ["AIYE_EXECUTOR_ROOT"] = self._old
        self._t.cleanup()

    def run_case(self, pct, ind_rem=100, ind_lim=100, pool_used=0, pool_rem=300):
        spend = {"individualLimit": ind_lim, "individualRemaining": ind_rem, "pooledLimit": "300", "pooledUsed": pool_used,
                 "pooledRemaining": str(pool_rem), "limitType": "team"}
        self.lc._write_cursor_spend(spend, "123", pct)
        return json.loads((self.root / "cursor_spend.json").read_text())

    def test_included_budget_left_no_money_not_blocked(self):
        r = self.run_case(51.2)
        self.assertFalse(r["exhausted"])

    def test_included_budget_at_100_blocks_before_any_money(self):
        r = self.run_case(100.0)
        self.assertTrue(r["exhausted"])
        self.assertEqual(r["reason"], "included_used_up")

    def test_any_dollar_spent_blocks(self):
        r = self.run_case(100.0, ind_rem=99.5)
        self.assertTrue(r["exhausted"])
        self.assertEqual(r["reason"], "money_spent")

    def test_cap_reached_blocks(self):
        r = self.run_case(100.0, ind_rem=0)
        self.assertEqual(r["reason"], "cap_reached")

    def test_other_members_team_spend_does_not_block_us(self):
        r = self.run_case(40.0, pool_used=25, pool_rem=275)      # own cap untouched, a colleague spent from the pool
        self.assertFalse(r["exhausted"])


if __name__ == "__main__":
    unittest.main()
