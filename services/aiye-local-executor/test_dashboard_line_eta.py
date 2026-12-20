"""A.7: per-work-line ETA on the dashboard (pure function, no filesystem)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest
from datetime import datetime, timedelta, timezone

from test_executor import ExecBase  # noqa: F401  (puts aorus_llm on the path before dashboard imports it)
import dashboard

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)


def job(ticket, agent="cursor", role="implement", eta=None):
    return {"ticket": ticket, "client": "c", "agent": agent, "model": "m", "role": role,
            "eta": eta.isoformat() if eta else None}


class LineEtaTests(unittest.TestCase):
    med = {("cursor", "m", "implement"): 300.0}

    def test_nothing_for_line_gives_none(self):
        self.assertIsNone(dashboard.line_eta("HUB-1", [job("HUB-2")], [], self.med, NOW))

    def test_running_remaining_plus_queue_by_median(self):
        r = [job("HUB-1", eta=NOW + timedelta(seconds=120)), job("HUB-1", eta=NOW + timedelta(seconds=60)), job("HUB-2", eta=NOW + timedelta(hours=1))]
        q = [job("HUB-1"), job("HUB-1")]
        e = dashboard.line_eta("HUB-1", r, q, self.med, NOW)
        self.assertEqual(e["eta_s"], 120 + 600)
        self.assertEqual((e["running"], e["queued"], e["unknown"]), (2, 2, 0))

    def test_unknown_history_is_counted_not_guessed_and_overdue_is_zero(self):
        e = dashboard.line_eta("HUB-1", [job("HUB-1", eta=NOW - timedelta(seconds=5)), job("HUB-1")],
                               [job("HUB-1", agent="codex")], self.med, NOW)
        self.assertEqual((e["eta_s"], e["unknown"]), (0, 2))


if __name__ == "__main__":
    unittest.main()
