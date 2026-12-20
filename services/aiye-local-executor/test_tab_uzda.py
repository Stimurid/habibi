"""tab_registry U1/U2: read a chat by its link and run HYDRA «Узда» through the bridge; profile choice, waiting."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import tempfile
import unittest
from pathlib import Path

import tab_registry as tr
from test_tab_registry import C1, C2, NOW_MS, SNAP, snapshot, tab

C3 = "6adb184f-e158-83ea-89f5-e829b3f94551"


class Bridge:
    """Fake bridge: records the queued command and answers its status with a given result after `delay` polls."""

    def __init__(self, result=None, outcome="DONE", delay=1, refuse=None):
        self.queued, self.polls, self.result, self.outcome, self.delay, self.refuse = [], 0, result, outcome, delay, refuse

    def __call__(self, method, url, body=None):
        if method == "POST":
            if self.refuse:
                return {"ok": False, "error": self.refuse}
            self.queued.append(body)
            return {"ok": True, "deliveryId": "dl_" + "e" * 24, "status": "PENDING"}
        self.polls += 1
        if self.polls <= self.delay:
            return {"ok": True, "delivery": {"status": "PENDING"}}
        return {"ok": True, "delivery": {"status": "DONE" if self.outcome == "DONE" else "FAILED",
                                         "outcome": self.outcome, "message": "" if self.outcome == "DONE" else self.outcome,
                                         "result": self.result}}


class UzdaHubTest(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive_calls = []
        self.archive_result = {"ok": False, "error": "NOT_IN_ARCHIVE"}

        def fake_archive(cid, turns=10):
            self.archive_calls.append((cid, turns))
            return self.archive_result
        self.patch = mock.patch.object(tr, "archive_read", fake_archive)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def kw(self, bridge, snap=SNAP, wait=5):
        return {"fetch": lambda: snap, "call": bridge, "now_s": NOW_MS / 1000, "sleep": lambda s: None, "wait_s": wait}

    def test_parse_chat_accepts_plain_links(self):
        self.assertEqual(tr.parse_chat(f"https://chatgpt.com/c/{C1}"), C1)
        self.assertEqual(tr.parse_chat(f"https://chatgpt.com/g/g-p-abc-x/c/{C1.upper()}?model=x"), C1)
        self.assertEqual(tr.parse_chat(f"chatgpt:{C1}"), C1)
        self.assertIsNone(tr.parse_chat("https://chatgpt.com/"))

    def test_read_by_link(self):
        b = Bridge(result={"ok": True, "title": "Разное", "busy": False, "totalTurns": 2,
                           "turns": [{"role": "user", "text": "q"}, {"role": "assistant", "text": "a"}]})
        r = tr.chat_read(self.root, f"https://chatgpt.com/c/{C2}", 2, **self.kw(b))
        self.assertTrue(r["ok"], r)
        self.assertEqual(b.queued[0], {"clientId": "cl_chrome0001", "kind": "uzda", "op": "read",
                                       "args": {"conversationId": C2, "turns": 2}})
        self.assertEqual([t["text"] for t in r["turns"]], ["q", "a"])

    def test_read_pending_then_result(self):
        b = Bridge(result={"ok": True, "turns": []}, delay=10**6)
        r = tr.chat_read(self.root, C2, **self.kw(b, wait=0))
        self.assertEqual((r["ok"], r["status"]), (False, "PENDING"))
        b.delay = 0
        self.assertEqual(tr.uzda_result(r["delivery_id"], call=b)["status"], "DONE")

    def test_start_conducted_in_one_profile_and_status_stop_go_there(self):
        b = Bridge(result={"ok": True, "session": {"id": "UZ1", "state": "RUNNING"}})
        r = tr.uzda_start(self.root, "conducted", [f"https://chatgpt.com/c/{C2}"], lead=f"https://chatgpt.com/c/{C1}",
                          task="Спроси у B план", max_turns=8, **self.kw(b))
        self.assertTrue(r["ok"], r)
        self.assertEqual(b.queued[0]["args"], {"mode": "conducted", "workers": [C2], "maxTurns": 8, "lead": C1,
                                               "task": "Спроси у B план"})
        self.assertEqual(b.queued[0]["clientId"], "cl_chrome0001")
        b2 = Bridge(result={"ok": True, "session": {"id": "UZ1", "state": "STOPPED"}})
        s = tr.uzda_control(self.root, "stop", "", call=b2, sleep=lambda s: None, wait_s=5)
        self.assertEqual((s["ok"], b2.queued[0]["op"], b2.queued[0]["clientId"]), (True, "stop", "cl_chrome0001"))
        self.assertTrue(tr.uzda_control(self.root, "status", "UZ1", call=b2, sleep=lambda s: None, wait_s=5)["ok"])

    def test_start_refusals(self):
        b = Bridge(result={"ok": True})
        self.assertIn("exactly two", tr.uzda_start(self.root, "zero", [C1], **self.kw(b))["error"])
        self.assertIn("lead chat", tr.uzda_start(self.root, "conducted", [C2], **self.kw(b))["error"])
        self.assertIn("differ", tr.uzda_start(self.root, "zero", [C1, C1], **self.kw(b))["error"])
        self.assertIn("not open", tr.uzda_start(self.root, "zero", [C1, C3], **self.kw(b))["error"])
        two_profiles = snapshot([
            {"clientId": "cl_chrome0001", "browser": "Chrome", "receivedAt": NOW_MS - 1000,
             "windows": [{"key": "u:1", "name": "", "unnamed": True, "tabs": [tab(C1, "A", tabId=1)]}]},
            {"clientId": "cl_brave00001", "browser": "Brave", "receivedAt": NOW_MS - 1000,
             "windows": [{"key": "u:2", "name": "", "unnamed": True, "tabs": [tab(C2, "B", tabId=2)]}]}])
        self.assertIn("different browser profiles", tr.uzda_start(self.root, "zero", [C1, C2], **self.kw(b, two_profiles))["error"])
        self.assertEqual(b.queued, [])
        self.assertIn("no «Узда» session", tr.uzda_control(self.root, "status", "", call=b)["error"])

    def test_browser_side_failure_is_reported(self):
        b = Bridge(outcome="TAB_DISCARDED", result=None)
        r = tr.chat_read(self.root, C1, archive=None, **self.kw(b))
        self.assertEqual((r["ok"], r["status"], r["error"]), (False, "FAILED", "TAB_DISCARDED"))
        r = tr.chat_read(self.root, C1, **self.kw(Bridge(outcome="TAB_DISCARDED", result=None)))
        self.assertFalse(r["ok"])
        self.assertIn("archive: NOT_IN_ARCHIVE", r["error"])

    def test_chat_not_open_is_read_from_the_archive(self):
        self.archive_result = {"ok": True, "title": "T", "total_turns": 3, "turns": [{"role": "assistant", "text": "a"}],
                               "age_seconds": 12, "refreshed": True, "note": "n"}
        b = Bridge(result={"ok": True})
        r = tr.chat_read(self.root, f"https://chatgpt.com/c/{C3}", 4, **self.kw(b))
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["source"], r["turns"][0]["text"], b.queued), ("archive", "a", []))
        self.assertEqual(self.archive_calls, [(C3, 4)])
        self.assertIn("not open", r["tab_note"])

    def test_open_tab_read_does_not_touch_the_archive(self):
        b = Bridge(result={"ok": True, "turns": [{"role": "user", "text": "q"}]})
        r = tr.chat_read(self.root, C2, **self.kw(b))
        self.assertEqual((r["ok"], r["source"], self.archive_calls), (True, "tab", []))


if __name__ == "__main__":
    unittest.main()
