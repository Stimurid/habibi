"""Hub economy limits, owner decisions 2026-12-09 (claim.6b7efc174b84): catch the STUCK, not the big.

* strict repair<->review loop: 1 M ordinary tokens per order, 200 K reserved per job, spend read from the receipts' token
  counts (opencode-family receipts have no usage_tokens and were 'unknown' to both gates);
* a whole order past 1 M ordinary tokens is only a WARNING on the panel since owner 2026-12-22 (in the owner's own 'hold' mode it is
  PAUSED for him: its next job waits in the queue), never cancelled;
* the hub's paid day past 10 M is a warning on the panel, not a block, for every client.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import cost_line
import daily_token_cap
import executor
import loop_engine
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

    def job(self, jid, state="SUCCEEDED", receipt=None, **spec):
        self.put(self.root / "jobs" / jid / "spec.json", {"order_id": self.oid, "agent": "opencode", **spec})
        self.put(self.root / "jobs" / jid / "status.json", {"state": state})
        if receipt is not None:
            self.put(self.root / "jobs" / jid / "receipt.json", receipt)


class StrictLoopNumbers(Base):
    def test_owner_numbers(self):
        self.assertEqual(loop_engine.STRICT_TOKENS, 1_000_000)
        self.assertEqual(loop_engine.TOKEN_RESERVATION, 200_000)

    def test_ordinary_tokens_of_a_receipt(self):
        self.assertEqual(cost_line.ordinary_tokens(MEASURED(1000, 500)), 1500)
        self.assertEqual(cost_line.ordinary_tokens({"usage_tokens": 0}), 0)
        self.assertEqual(cost_line.ordinary_tokens({"usage_tokens": 7, **MEASURED(1, 2)}), 3)
        self.assertIsNone(cost_line.ordinary_tokens({}))
        self.assertIsNone(cost_line.ordinary_tokens({"tokens": {"source": "unknown"}}))

    def test_strict_decide_reads_opencode_receipts(self):
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(300_000, 100_000))
        state = loop_engine._strict_load(self.root, self.oid, "review")
        state["budget_jobs"] = ["jx-aaaaaaaaaaaa"]
        loop_engine.strict_record(self.root, state)
        state, decision = loop_engine.strict_decide(self.root, self.oid, "review", "jx-bbbbbbbbbbbb",
                                                    [{"id": "review", "diagnostic": "broken"}])
        self.assertEqual((decision, state["used_tokens"]), ("ENQUEUE", 400_000))

    def test_loop_gate_reads_opencode_receipts(self):
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(300_000, 100_000))
        spec = {"order_id": self.oid, "loop_token_budget": 1_000_000, "loop_deadline_at": 9999999999}
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            self.assertIsNone(executor.loop_budget_refusal(self.root, "jx-cccccccccccc", spec, []))
            self.assertEqual(executor.loop_budget_refusal(self.root, "jx-cccccccccccc", {**spec, "loop_token_budget": 500_000}, []),
                             "loop token reservation exceeds remaining budget")


class OrderHold(Base):
    """The order freeze in its 'hold' mode (the owner's own choice since 2026-12-22); the default is a warning, see test_order_hold.py."""

    def setUp(self):
        super().setUp()
        self.put(self.root / "job_token_cap.json", {"enabled": True, "order_hold_tokens": 1_000_000, "order_hold_mode": "hold"})

    def test_order_under_the_line_runs(self):
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(600_000, 100_000))
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))

    def test_the_default_mode_is_a_warning_and_nothing_is_held(self):
        self.put(self.root / "job_token_cap.json", {"enabled": True, "order_hold_tokens": 1_000_000})
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        self.assertEqual(order_hold.mode(self.root), "warn")
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))

    def test_order_past_the_line_is_held_not_cancelled(self):
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        self.job("jx-bbbbbbbbbbbb", state="QUEUED", agent="codex")
        executor.schedule(self.root, {})
        st = json.loads((self.root / "jobs" / "jx-bbbbbbbbbbbb" / "status.json").read_text())
        self.assertEqual(st["state"], "QUEUED")
        self.assertIn("ORDER_TOKEN_HOLD", st["wait_reason"])
        self.assertIn("order-continue", st["wait_reason"])
        lines = order_hold.human_lines(self.root)
        self.assertEqual(len(lines), 1)
        self.assertIn(self.oid, lines[0])

    def test_owner_continue_gives_another_million(self):
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        self.assertIsNotNone(order_hold.check(self.root, {"order_id": self.oid}))
        rec = order_hold.release(self.root, self.oid)
        self.assertEqual(rec["allowed"], 2_100_000)
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))
        self.assertEqual(order_hold.human_lines(self.root), [])
        self.job("jx-dddddddddddd", receipt=MEASURED(1_000_000, 0))
        self.assertIsNotNone(order_hold.check(self.root, {"order_id": self.oid}))

    def test_panel_pill_shows_the_paused_order(self):
        import dashboard
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(800_000, 300_000))
        order_hold.check(self.root, {"order_id": self.oid})
        lines = dashboard._treasurer(self.root, datetime.now(timezone.utc))["human_lines"]
        self.assertTrue(any(self.oid in line for line in lines), lines)

    def test_switched_off(self):
        self.put(self.root / "job_token_cap.json", {"enabled": False, "order_hold_tokens": 1_000_000})
        self.job("jx-aaaaaaaaaaaa", receipt=MEASURED(5_000_000, 0))
        self.assertIsNone(order_hold.check(self.root, {"order_id": self.oid}))

    def test_job_without_order_is_never_held(self):
        self.assertIsNone(order_hold.check(self.root, {}))


class DailyWarning(Base):
    def setUp(self):
        super().setUp()
        (self.root / "jobs").mkdir(exist_ok=True)
        self.put(self.root / daily_token_cap.FILE, {"enabled": True, "mode": "warn", "limit_tokens": 10_000_000, "clients": []})

    def test_every_client_counts_and_nothing_is_blocked(self):
        now = datetime.now(timezone.utc)
        for n, client in enumerate(("chatgpt:Helm", "HESTIA", None)):
            self.job(f"jx-00000000000{n}", receipt={**MEASURED(4_000_000, 0), "ended_at": now.isoformat()},
                     client=client, agent="codex")
        st = daily_token_cap.status(self.root, refresh=True)
        self.assertEqual(st["spent_tokens"], 12_000_000)
        self.assertTrue(st["over_limit"])
        self.assertIsNone(daily_token_cap.admission(self.root, {"agent": "codex", "client": "chatgpt:Helm"}, []))
        self.assertEqual(daily_token_cap.capped_agents(self.root), set())
        lines = daily_token_cap.human_lines(self.root)
        self.assertEqual(len(lines), 1)
        self.assertIn("10", lines[0])

    def test_quiet_under_the_line(self):
        self.assertEqual(daily_token_cap.human_lines(self.root), [])


if __name__ == "__main__":
    unittest.main()
