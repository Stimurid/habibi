"""The order freeze is gone by default (owner 2026-12-22, audit H8/K17).

Before: an order past `order_hold_tokens` (1 M ordinary tokens) had its next job stay QUEUED with wait_reason
ORDER_TOKEN_HOLD until the owner decided - a silent freeze of his own work. Now the default mode is "warn": the panel
shows a HUMAN line, the order's jobs keep running, nothing waits for the owner. The old behaviour stays selectable by the
owner alone ("order_hold_mode": "hold" in job_token_cap.json).

What this module proves:
  * the OLD limit is gone - past 1 M the job is NOT held (no wait_reason, no QUEUED freeze);
  * the neighbouring protection still works - the owner's own "hold" mode still waits, and the token stall/ceiling rules
    (job_token_cap) are not moved by the mode key.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import dashboard
import job_token_cap as cap
import order_hold

MEASURED = lambda i, o: {"tokens": {"input": i, "output": o, "cache": 10 ** 7, "source": "measured"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.oid = "od-123456789abc"

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def cap_config(self, **extra):
        self.put(self.root / "job_token_cap.json", {"enabled": True, "order_hold_tokens": 1_000_000, **extra})

    def job(self, jid, receipt=None, **spec):
        self.put(self.root / "jobs" / jid / "spec.json", {"order_id": self.oid, "agent": "opencode", **spec})
        self.put(self.root / "jobs" / jid / "status.json", {"state": "SUCCEEDED"})
        if receipt is not None:
            self.put(self.root / "jobs" / jid / "receipt.json", receipt)

    def state(self):
        return json.loads((self.root / "state" / "order_holds" / f"{self.oid}.json").read_text(encoding="utf-8"))


class DefaultModeTests(Base):
    """The default: a warning on the panel, the order keeps working."""

    def test_the_default_mode_is_warn(self):
        self.assertEqual(order_hold.DEFAULT_MODE, "warn")
        self.assertEqual(order_hold.MODES, ("warn", "hold"))
        self.assertEqual(cap.DEFAULTS["order_hold_mode"], "warn")
        self.cap_config()
        self.assertEqual(order_hold.mode(self.root), "warn")

    def test_past_the_line_the_job_is_not_held_any_more(self):
        """The OLD freeze: the next job stayed QUEUED with ORDER_TOKEN_HOLD. It must not happen any more."""
        self.cap_config()
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))     # 1.1 M ordinary tokens
        self.assertEqual(order_hold.spent(self.root, self.oid), 1_100_000)
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))

    def test_the_state_file_records_the_warning_not_a_hold(self):
        self.cap_config()
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        order_hold.check(self.root, {"order_id": self.oid})
        st = self.state()
        self.assertEqual(st["mode"], "warn")
        self.assertTrue(st.get("warned_at"))
        self.assertFalse(st.get("held_at"))

    def test_the_panel_warns_and_does_not_ask_the_owner_to_decide(self):
        self.cap_config()
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        order_hold.check(self.root, {"order_id": self.oid})
        lines = order_hold.human_lines(self.root)
        self.assertEqual(len(lines), 1)
        self.assertIn(self.oid, lines[0])
        self.assertIn("ничего не нужно", lines[0])
        self.assertNotIn("order-continue", lines[0])

    def test_the_panel_line_survives_in_the_human_pill(self):
        self.cap_config()
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        order_hold.check(self.root, {"order_id": self.oid})
        lines = dashboard._treasurer(self.root, datetime.now(timezone.utc))["human_lines"]
        self.assertTrue(any(self.oid in line for line in lines), lines)

    def test_an_unknown_mode_falls_back_to_warn(self):
        """A typo in the config must not freeze the owner's work again."""
        self.cap_config(order_hold_mode="pause")
        self.assertEqual(order_hold.mode(self.root), "warn")
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))

    def test_under_the_line_nothing_happens_at_all(self):
        self.cap_config()
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(600_000, 100_000))
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))
        self.assertEqual(order_hold.human_lines(self.root), [])
        self.assertFalse((self.root / "state" / "order_holds" / f"{self.oid}.json").exists())


class OwnerHoldModeTests(Base):
    """The old behaviour stays selectable - by the owner only."""

    def test_hold_mode_waits_with_the_old_wait_reason(self):
        self.cap_config(order_hold_mode="hold")
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        held = order_hold.check(self.root, {"order_id": self.oid})
        self.assertIsNotNone(held)
        self.assertIn("ORDER_TOKEN_HOLD", held["wait"])
        self.assertIn("order-continue", held["wait"])
        st = self.state()
        self.assertEqual(st["mode"], "hold")
        self.assertTrue(st.get("held_at"))

    def test_hold_mode_asks_the_owner_on_the_panel(self):
        self.cap_config(order_hold_mode="hold")
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        order_hold.check(self.root, {"order_id": self.oid})
        lines = order_hold.human_lines(self.root)
        self.assertEqual(len(lines), 1)
        self.assertIn("на паузе", lines[0])
        self.assertIn("продолжи заказ", lines[0])

    def test_owner_continue_gives_another_million(self):
        self.cap_config(order_hold_mode="hold")
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        self.assertIsNotNone(order_hold.check(self.root, {"order_id": self.oid}))
        rec = order_hold.release(self.root, self.oid)
        self.assertEqual(rec["allowed"], 2_100_000)
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))
        self.assertEqual(order_hold.human_lines(self.root), [])


class NeighbouringProtectionTests(Base):
    """The real protections stay: the token ceiling and the stall rule are not moved by the mode key."""

    def test_the_mode_does_not_move_the_ceiling_or_the_stall(self):
        for mode in ("warn", "hold"):
            cfg = {**cap.DEFAULTS, "enabled": True, "max_tokens": 1_500_000, "stall_tokens": 400_000,
                   "order_hold_mode": mode}
            self.assertEqual(cap.ceiling(cfg, {"role": "implement"}), 1_500_000)
            self.assertEqual(cap.stall_limit(cfg, {"mode": "code", "role": "implement"}), 400_000)
            self.assertIsNone(cap.stall_limit(cfg, {"mode": "audit", "role": "implement"}))
            self.assertIsNone(cap.stall_limit(cfg, {"mode": "code", "role": "review"}))

    def test_the_cap_is_off_means_no_hold_at_all(self):
        self.cap_config(enabled=False)
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(5_000_000, 0))
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))

    def test_a_job_without_an_order_is_never_held(self):
        self.cap_config(order_hold_mode="hold")
        self.assertIsNone(order_hold.check(self.root, {}))


if __name__ == "__main__":
    unittest.main()
