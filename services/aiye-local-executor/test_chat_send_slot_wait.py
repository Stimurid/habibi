"""bug-01MAC0JC9S7JTM24RTV0QS2NMQ: SEND_SLOT_WAIT is a definite non-send. The hub retries once by itself, and an op_key stays usable (it used to replay the refusal forever)."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import tempfile
import unittest
from pathlib import Path

import send_ops
import tab_registry as tr
from test_tab_registry import C1, NOW_MS, SNAP

BUSY = {"ok": False, "error": "SEND_SLOT_WAIT", "sent": False, "stage": "COMMAND_REFUSED"}
OK = {"ok": True, "status": "SENT_CONFIRMED", "sent": True, "stage": "SENT_CONFIRMED", "runId": "HY-1", "trace": []}


def test_handed_command_pending_is_not_unsent():
    pending = {"status": "PENDING", "handedAt": NOW_MS}
    result = tr._await("dl_test", lambda *_: {"ok": True, "delivery": pending}, 0)
    assert result["status"] == "PENDING"
    assert result["handed_at"] == NOW_MS
    assert result.get("sent") is None


class SlotBridge:
    """Answers the n-th queued command with results[n-1] (the last one repeats)."""

    def __init__(self, *results):
        self.results, self.queued = results, []

    def __call__(self, method, url, body=None):
        if method == "POST":
            self.queued.append(body)
            return {"ok": True, "deliveryId": f"dl_{len(self.queued):024d}", "status": "PENDING"}
        n = int(url.rsplit("dl_", 1)[1][:24]) if "dl_" in url else len(self.queued)
        res = self.results[min(n, len(self.results)) - 1]
        return {"ok": True, "delivery": {"status": "DONE" if res.get("ok") else "FAILED", "outcome": "DONE" if res.get("ok") else "FAILED",
                                         "message": "", "result": res}}


class SlotWait(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sleeps: list[float] = []

    def test_late_slot_refusal_reuses_key_only_once(self):
        bridge = SlotBridge(BUSY, OK)
        from unittest.mock import patch
        with patch.object(tr, "_await", return_value={"status":"PENDING"}):
            self.assertTrue(self.send(bridge, "late")["queued"])
        self.assertTrue(self.send(bridge, "late")["sent"])
        self.assertTrue(self.send(bridge, "late")["sent"])
        self.assertEqual(len(bridge.queued), 2)

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, bridge, key=""):
        return tr.chat_send(self.root, C1, "отчёт", fetch=lambda: SNAP, call=bridge, now_s=NOW_MS / 1000,
                            sleep=self.sleeps.append, wait_s=5, op_key=key)

    def test_one_own_retry_delivers_once_the_slot_is_free(self):
        b = SlotBridge(BUSY, OK)
        r = self.send(b)
        self.assertEqual((r["ok"], r["sent"], len(b.queued)), (True, True, 2))
        self.assertIn(tr.SLOT_RETRY_S, self.sleeps)

    def test_still_busy_returns_the_retry_advice_after_exactly_two_tries(self):
        b = SlotBridge(BUSY)
        r = self.send(b)
        self.assertEqual((r["ok"], r["sent"], r["error"], r["retryable"], len(b.queued)), (False, False, "SEND_SLOT_WAIT", True, 2))

    def test_op_key_is_not_burned_by_a_slot_wait(self):
        b = SlotBridge(BUSY)
        r = self.send(b, key="arena-s01-007")
        self.assertEqual(r["error"], "SEND_SLOT_WAIT")
        self.assertIsNone(send_ops.load(self.root, "arena-s01-007"))
        b2 = SlotBridge(OK)                      # the caller repeats the same call later: it is a fresh attempt, not a replayed refusal
        r2 = self.send(b2, key="arena-s01-007")
        self.assertEqual((r2["ok"], r2["sent"]), (True, True))
        self.assertEqual(sum(1 for q in b2.queued if q.get("op") == "send" or "text" in q), 1)

    def test_hub_result_marker_left_in_box_and_draft_keeps_the_key(self):
        def go(bridge, key="", hub=True):
            return tr.chat_send(self.root, C1, "отчёт", fetch=lambda: SNAP, call=bridge, now_s=NOW_MS / 1000,
                                sleep=self.sleeps.append, wait_s=5, op_key=key, hub_result=hub)
        b = SlotBridge({"ok": True, "status": "LEFT_IN_COMPOSER", "sent": False, "stage": "TEXT_INSERTED"})
        r = go(b)
        self.assertEqual((r["ok"], r["sent"], r["left_in_composer"], b.queued[0]["args"]["hubResult"]), (True, False, True, True))
        b = SlotBridge(OK)
        go(b, hub=False)
        self.assertNotIn("hubResult", b.queued[0]["args"])
        go(SlotBridge({"ok": False, "error": "OWNER_DRAFT_PRESENT", "sent": False}), key="tw-1")
        self.assertIsNone(send_ops.load(self.root, "tw-1"))


if __name__ == "__main__":
    unittest.main()
