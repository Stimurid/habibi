"""Gemini browser tabs: estimated tokens reach direct_usage.jsonl, the ledger and the panel; nothing is limited."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
from test_executor import ExecBase  # noqa: E402,F401  (puts aorus_llm on the path)
import dashboard
import direct_usage as du
import executor as ex
import gemini_tabs_usage as gt

CHAT = "gemini:abc123"


class GeminiTabsUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir()
        (self.root / "budget").mkdir()      # never write test rows into the live budget ledger
        patcher = patch.object(ex.budget, "BUDGET_DIR", self.root / "budget")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_send_and_reply_are_estimated_once_and_marked(self):
        CHAT = f"gemini:t{time.time_ns()}"
        self.assertTrue(gt.record_send(self.root, CHAT, "x" * 40))                       # 10 tokens in
        self.assertFalse(gt.record_send(self.root, CHAT, "x" * 40))                      # replay adds nothing
        turns = [{"role": "user", "text": "q"}, {"role": "assistant", "text": "y" * 81}]  # 21 tokens out
        self.assertFalse(gt.record_reply(self.root, CHAT, turns, busy=True))             # still writing: skipped
        self.assertTrue(gt.record_reply(self.root, CHAT, turns, busy=False))
        self.assertFalse(gt.record_reply(self.root, CHAT, turns, busy=False))            # repeated read adds nothing
        rows = du.read_rows(self.root)
        self.assertEqual([(r["agent"], r["input"], r["output"], r["estimated"]) for r in rows],
                         [("gemini_tabs", 10, 0, True), ("gemini_tabs", 0, 21, True)])
        refs = {r["job"] for r in rows}
        mine = [e for e in ex.budget.events("gemini_tabs") if e["type"] == "usage" and e.get("ref") in refs]
        self.assertEqual(sorted(e["tokens"] for e in mine), [10, 21])

    def test_user_last_turn_is_not_counted_as_a_reply(self):
        self.assertFalse(gt.record_reply(self.root, CHAT, [{"role": "user", "text": "hello"}]))
        self.assertEqual(du.read_rows(self.root), [])

    def test_panel_row_shows_tabs_and_does_not_change_other_providers(self):
        now = datetime.now(timezone.utc)
        web = {"at_ms": int((now - timedelta(hours=1)).timestamp() * 1000), "agent": "gemini_web", "model": "gemini-web/gemini",
               "job": "jx-web-1", "seconds": 5, "cost_usd": 0.0, "input": 100, "output": 900, "cache_read": 0, "cache_write": 0}
        (self.root / "direct_usage.jsonl").write_text(json.dumps(web) + "\n", encoding="utf-8")
        du.backfill(self.root)
        before = dashboard.data(self.root)["tokens"]
        chat = f"{CHAT}-{time.time_ns()}"       # the budget ledger outlives a test run and dedupes by ref: use a fresh chat
        gt.record_send(self.root, chat, "z" * 400)                                       # 100 tokens in
        gt.record_reply(self.root, chat, [{"role": "assistant", "text": "w" * 800}])     # 200 tokens out
        after = dashboard.data(self.root)
        tabs = after["tokens"]["gemini_tabs"]
        self.assertEqual((tabs["day"] - before["gemini_tabs"]["day"], tabs["week"] - before["gemini_tabs"]["week"]), (300, 300))  # the test ledger is shared by the process
        self.assertIn("1 отправок", tabs["note_day"])
        self.assertIn("ввод 100 / вывод 200", tabs["note_day"])
        self.assertTrue(tabs["note_day"].endswith("оценка"))
        self.assertEqual(after["names"]["gemini_tabs"], "Gemini WEB · вкладки")
        webrow = after["tokens"]["gemini_web"]
        self.assertEqual(webrow["day"] - before["gemini_web"]["day"], 0)
        self.assertGreaterEqual(webrow["day"], 1000)
        self.assertIn("ввод 100 / вывод 900", webrow["note_day"])
        for p, t in before.items():
            if p != "gemini_tabs":
                self.assertEqual(after["tokens"][p]["day"], t["day"], p)
                self.assertEqual(after["tokens"][p]["week"], t["week"], p)


if __name__ == "__main__":
    unittest.main()
