"""Cursor limits collector: shared weekly pool reported honestly, and the old monthly window does not outlive a plan change."""
import test_support  # noqa: F401  (isolates the hub; must be first)
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "limits-reader"))
sys.path.insert(0, str(ROOT / "packages" / "llm_shell" / "src"))
from aorus_llm import budget  # noqa: E402
import limits_collect  # noqa: E402

NOW = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc)


def ms(dt):
    return str(int(dt.timestamp() * 1000))


class CursorCollect(unittest.TestCase):
    def test_shared_pool_and_stale_monthly_window(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(budget, "BUDGET_DIR", Path(d)), mock.patch.object(budget, "_now", lambda: NOW):
            old = NOW - timedelta(days=19)
            budget.record_observation("cursor", 0.97, 43200, (NOW - timedelta(days=16)).isoformat(), "old monthly")
            budget.record_observation("cursor_auto", 0.42, 43200, (NOW - timedelta(days=16)).isoformat(), "old monthly")
            import json
            p = budget._events_path()
            rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
            for r in rows:
                r["at"] = r["observed_at"] = old.isoformat()
            p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            reply = {"billingCycleStart": ms(NOW - timedelta(days=6)), "billingCycleEnd": ms(NOW + timedelta(days=1)),
                     "planUsage": {"autoPercentUsed": 32.5, "totalPercentUsed": 32.5}}
            with mock.patch.object(limits_collect.cursor_usage_probe, "call", return_value=reply):
                limits_collect.collect_cursor()
            for prov in ("cursor", "cursor_auto"):
                wins = budget.window_assessments(prov, NOW)
                self.assertEqual([w["window_minutes"] for w in wins], [10080], prov)
                self.assertIn("shared", wins[0]["source"])
                self.assertAlmostEqual(wins[0]["used_fraction"], 0.325)


if __name__ == "__main__":
    unittest.main()
