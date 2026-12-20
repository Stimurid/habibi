"""tab_registry.chat_send: the caller learns what actually happened (confirmed / refused / unknown), never 'sent' from STARTED/DONE."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import send_ops
import tab_registry as tr
from test_tab_registry import C1, NOW_MS, SNAP
from test_tab_uzda import Bridge


class ChatSendLevelsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, bridge, wait=5, text="Привет\nмир — **тест**"):
        return tr.chat_send(self.root, C1, text, fetch=lambda: SNAP, call=bridge, now_s=NOW_MS / 1000,
                            sleep=lambda s: None, wait_s=wait)

    def traces(self):
        rows = []
        for f in (self.root / "chat-send-trace").glob("*.jsonl"):
            rows += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]
        return rows

    def test_confirmed_only_when_the_tab_saw_the_new_user_turn(self):
        b = Bridge(result={"ok": True, "status": "SENT_CONFIRMED", "sent": True, "stage": "SENT_CONFIRMED", "runId": "HY-1",
                           "trace": [{"ev": "INSERTED"}, {"ev": "CLICKED"}, {"ev": "SENT_OBSERVED"}], "build": "B"})
        r = self.send(b)
        self.assertEqual((r["ok"], r["sent"], r["stage"], r["confirmed"], r["run_id"]), (True, True, "SENT_CONFIRMED", True, "HY-1"))
        t = self.traces()[-1]
        self.assertEqual((t["stage"], t["sent"], t["run_id"], t["chat"]), ("SENT_CONFIRMED", True, "HY-1", f"chatgpt:{C1}"))
        self.assertEqual(len(t["ext"]), 3)
        self.assertNotIn("мир", json.dumps(t, ensure_ascii=False))          # the text itself is never traced
        self.assertEqual(t["text_len"], len("Привет\nмир — **тест**"))

    def test_legacy_started_done_is_not_reported_as_sent(self):
        b = Bridge(result={"ok": True, "status": "STARTED", "runId": "HY-2", "sent": False})
        r = self.send(b)
        self.assertEqual((r["ok"], r["sent"], r["confirmed"], r["error"]), (True, "UNKNOWN", False, "LEGACY_EXTENSION_NO_CONFIRMATION"))
        self.assertEqual(self.traces()[-1]["sent"], "UNKNOWN")

    def test_pending_is_undecided_not_sent_and_says_do_not_resend(self):
        r = self.send(Bridge(result={"ok": True}, delay=10**6), wait=0)
        self.assertEqual((r["ok"], r["queued"], r["sent"], r["stage"]), (True, True, None, "HUB_ACCEPTED"))
        self.assertIn("Do not resend", r["note"])

    def test_send_never_activated_is_a_machine_readable_failure(self):
        b = Bridge(outcome="FAILED", result={"ok": False, "error": "SEND_BUTTON_NOT_READY", "sent": False, "stage": "TEXT_INSERTED",
                                             "trace": [{"ev": "INSERTED"}, {"ev": "SEND_NOT_READY", "disabled": True}]})
        r = self.send(b)
        self.assertEqual((r["ok"], r["sent"], r["error"], r["stage"], r["retryable"]), (False, False, "SEND_BUTTON_NOT_READY", "TEXT_INSERTED", True))
        self.assertEqual(r["trace"][1]["ev"], "SEND_NOT_READY")

    def test_click_without_the_message_appearing_is_unknown_and_not_retryable(self):
        b = Bridge(outcome="FAILED", result={"ok": False, "error": "SEND_NOT_OBSERVED", "sent": "UNKNOWN", "stage": "SEND_ACTION_DONE"})
        r = self.send(b)
        self.assertEqual((r["ok"], r["sent"], r["retryable"]), (False, "UNKNOWN", False))
        self.assertIn("executor_chat_read", r["note"])

    def test_owner_draft_is_a_refusal_with_a_reason_not_a_retry(self):
        b = Bridge(outcome="FAILED", result={"ok": False, "error": "OWNER_DRAFT_PRESENT", "sent": False, "stage": "COMMAND_REFUSED"})
        r = self.send(b)
        self.assertEqual((r["ok"], r["error"], r["retryable"]), (False, "OWNER_DRAFT_PRESENT", False))

    def test_redelivery_of_the_same_text_is_idempotent(self):
        b = Bridge(outcome="FAILED", result={"ok": False, "error": "DUPLICATE_RECENT_SEND", "sent": True, "stage": "SENT_CONFIRMED", "runId": "HY-1"})
        r = self.send(b)
        self.assertEqual((r["ok"], r["sent"], r["duplicate_suppressed"]), (True, True, True))

    def test_no_target_tab_is_reported_before_anything_is_queued(self):
        b = Bridge(result={"ok": True})
        r = tr.chat_send(self.root, "6aaaaaaa-0000-83ea-aaaa-000000000000", "x", fetch=lambda: SNAP, call=b, now_s=NOW_MS / 1000,
                         sleep=lambda s: None)
        self.assertEqual((r["ok"], r["sent"]), (False, False))
        self.assertEqual(b.queued, [])
        self.assertEqual(self.traces()[-1]["error"], "NO_TARGET_TAB")


class OpBridge:
    """A fake HYDRA bridge for the operation key: one delivery per POST, the status the test sets, and every
    command that reached the queue (a 'send' command is a user turn)."""

    def __init__(self, results=None, post_error=None, status="DONE", lose_send_reply_once=False):
        self.results = results or {}
        self.post_error = post_error
        self.status = status
        self.attempts = []        # every POST, taken or refused
        self.queued = []          # the commands the queue took
        self.deliveries = {}
        self.lose_send_reply_once = lose_send_reply_once
        self.last_send_id = None
        self.lock = threading.Lock()

    def _result(self, op):
        value = self.results.get(op)
        if isinstance(value, list):
            return value.pop(0) if value else None
        return value

    def __call__(self, method, url, body=None):
        if method == "POST":
            with self.lock:
                self.attempts.append(body)
                if self.post_error and body.get("op") == "send":
                    return {"ok": False, "error": self.post_error}
                self.queued.append(body)
                did = "dl_" + ("%024x" % len(self.queued))
                self.deliveries[did] = {"deliveryId": did, "status": self.status, "outcome": self.status, "message": "",
                                        "result": self._result(body.get("op"))}
                if body.get("op") == "send":
                    self.last_send_id = did
                    if self.lose_send_reply_once:
                        self.lose_send_reply_once = False
                        return {"ok": False, "error": "BRIDGE_UNREACHABLE"}
            return {"ok": True, "deliveryId": did, "status": "PENDING"}
        did = url.split("id=")[-1]
        d = self.deliveries.get(did)
        if not d:
            return {"ok": False, "error": "DELIVERY_UNKNOWN"}
        return {"ok": True, "delivery": d}

    def sends(self):
        """Only the send commands: one of them is one user turn in that chat."""
        return [b for b in self.queued if b.get("op") == "send"]

    def finish(self, did, result=None, status="DONE", outcome="DONE", message="", handed_at=None):
        d = self.deliveries[did]
        d["status"] = status
        d["outcome"] = outcome
        d["message"] = message
        if handed_at is not None:
            d["handedAt"] = handed_at
        if result is not None:
            d["result"] = result
        return d


class ChatSendOpKeyTest(unittest.TestCase):
    """HUB-RELAY-DELIVERY-001: one stable key per operation. A repeat returns the same delivery_id and never
    queues a second command; the same key with another chat or another text is a conflict; without a key
    nothing is remembered (the old behaviour)."""

    TEXT = "Привет\nмир — **тест**"
    SENT = {"ok": True, "sent": True, "stage": "SENT_CONFIRMED", "runId": "HY-1",
            "trace": [{"ev": "INSERTED"}, {"ev": "CLICKED"}, {"ev": "SENT_OBSERVED"}], "build": "B"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, bridge, text=None, key="op-1", chat=None, wait=5):
        return tr.chat_send(self.root, chat or ("chatgpt:" + C1), self.TEXT if text is None else text,
                            fetch=lambda: SNAP, call=bridge, now_s=NOW_MS / 1000, sleep=lambda s: None,
                            wait_s=wait, op_key=key)

    def record(self, key="op-1"):
        return send_ops.load(self.root, key)

    def test_repeat_after_a_lost_answer_returns_the_same_delivery_and_queues_no_second_command(self):
        b = OpBridge(results={"send": self.SENT})
        first = self.send(b)
        self.assertEqual((first["ok"], first["sent"], first["op_status"]), (True, True, "NEW"))
        again = self.send(b)                      # the caller lost the answer and repeats the same operation
        self.assertEqual((again["ok"], again["sent"], again["confirmed"], again["op_status"]), (True, True, True, "REPLAYED"))
        self.assertEqual(again["delivery_id"], first["delivery_id"])
        self.assertEqual(len(b.sends()), 1, "one command, at most one new user turn")

    def test_the_same_key_with_another_text_is_a_conflict_and_nothing_is_sent(self):
        b = OpBridge(results={"send": self.SENT})
        first = self.send(b)
        other = self.send(b, text="другой текст")
        self.assertEqual((other["ok"], other["error"], other["op_status"]), (False, "OP_KEY_CONFLICT", "CONFLICT"))
        self.assertEqual(other["conflict"]["text_sha"]["recorded"], self.record()["text_sha"])
        self.assertNotEqual(other["conflict"]["text_sha"]["given"], other["conflict"]["text_sha"]["recorded"])
        self.assertEqual(other["delivery_id"], first["delivery_id"], "the old operation keeps its delivery")
        self.assertEqual(len(b.sends()), 1)

    def test_the_same_key_with_another_chat_is_a_conflict_and_nothing_is_sent(self):
        b = OpBridge(results={"send": self.SENT})
        self.send(b)
        other = self.send(b, chat="chatgpt:6ada6ef0-f70c-83ea-b553-ddc9d2251c3c")
        self.assertEqual((other["ok"], other["error"]), (False, "OP_KEY_CONFLICT"))
        self.assertEqual(other["conflict"]["chat"]["given"], "chatgpt:6ada6ef0-f70c-83ea-b553-ddc9d2251c3c")
        self.assertEqual(len(b.sends()), 1)

    def test_file_names_do_not_collapse_colon_and_underscore_keys(self):
        b = OpBridge(results={"send": self.SENT})
        colon = self.send(b, key="a:b")
        underscore = self.send(b, key="a_b")
        self.assertNotEqual(colon["delivery_id"], underscore["delivery_id"])
        self.assertNotEqual(send_ops.path_for(self.root, "a:b"), send_ops.path_for(self.root, "a_b"))
        self.assertEqual((send_ops.load(self.root, "a:b")["op_key"], send_ops.load(self.root, "a_b")["op_key"]),
                         ("a:b", "a_b"))
        self.assertEqual(len(b.sends()), 2)

    def test_concurrent_calls_claim_one_operation_before_enqueue(self):
        b = OpBridge(results={"send": self.SENT})
        with patch.object(tr, "_profile_for", return_value=({"client_id": "c1", "host": "aorus"}, "")), \
                ThreadPoolExecutor(max_workers=12) as pool:
            calls = list(pool.map(lambda _: self.send(b, key="race:one", wait=0), range(12)))
        final = self.send(b, key="race:one")
        ids = {r.get("delivery_id") for r in calls + [final] if r.get("delivery_id")}
        self.assertEqual(len(b.sends()), 1, "the atomic key claim is before the queue boundary")
        self.assertEqual(ids, {final["delivery_id"]})

    def test_without_a_key_every_call_is_a_new_operation(self):
        b = OpBridge(results={"send": self.SENT})
        first = self.send(b, key="")
        second = self.send(b, key="")
        self.assertNotEqual(first["delivery_id"], second["delivery_id"])
        self.assertEqual(len(b.sends()), 2, "without a key nothing is remembered: two calls, two commands")
        self.assertFalse((self.root / "chat-send-ops").exists(), "no receipt is written without a key")

    def test_a_lost_ack_after_send_the_repeat_reports_the_confirmed_outcome_without_a_new_command(self):
        b = OpBridge(results={"send": self.SENT}, status="PENDING")
        first = self.send(b, wait=0)
        self.assertEqual((first["ok"], first["queued"], first["sent"]), (True, True, None))
        b.finish(first["delivery_id"], result=self.SENT)          # the browser's answer was lost on the way back
        again = self.send(b)
        self.assertEqual((again["ok"], again["sent"], again["confirmed"], again["op_status"]), (True, True, True, "REPLAYED"))
        self.assertEqual(again["delivery_id"], first["delivery_id"])
        self.assertEqual(len(b.sends()), 1)

    def test_an_unknown_outcome_is_checked_against_the_visible_turn_before_anything_is_sent_again(self):
        unknown = {"ok": False, "error": "SEND_NOT_OBSERVED", "sent": "UNKNOWN", "stage": "SEND_ACTION_DONE"}
        old = {"role": "user", "text": "older message"}
        new = {"role": "user", "text": self.TEXT}
        b = OpBridge(results={"send": unknown, "read": [
            {"ok": True, "totalTurns": 2, "turns": [old]},
            {"ok": True, "totalTurns": 3, "turns": [old, new]},
        ]})
        first = self.send(b)
        self.assertEqual((first["sent"], first["retryable"]), ("UNKNOWN", False))
        again = self.send(b)                       # the outcome is unknown: first compare the visible turn
        self.assertEqual((again["ok"], again["sent"], again["confirmed"]), (True, True, True))
        self.assertTrue(again["observed"]["observed"])
        self.assertEqual(again["observed"]["correlation"], "new_turn_after_baseline")
        self.assertEqual(len(b.sends()), 1, "the check is a read; no second send")
        self.assertEqual(len([q for q in b.queued if q.get("op") == "read"]), 2)

    def test_old_matching_user_text_does_not_confirm_this_send(self):
        unknown = {"ok": False, "error": "SEND_NOT_OBSERVED", "sent": "UNKNOWN", "stage": "SEND_ACTION_DONE"}
        old = {"role": "user", "text": self.TEXT}
        b = OpBridge(results={"send": unknown, "read": [
            {"ok": True, "totalTurns": 4, "turns": [old]},
            {"ok": True, "totalTurns": 4, "turns": [old]},
        ]})
        self.send(b)
        again = self.send(b)
        self.assertEqual(again["sent"], "UNKNOWN")
        self.assertFalse(again["observed"]["observed"])
        self.assertIn("predates", again["observed"]["why"])
        self.assertEqual(len(b.sends()), 1)

    def test_an_unknown_outcome_that_is_not_visible_is_not_sent_again(self):
        unknown = {"ok": False, "error": "SEND_NOT_OBSERVED", "sent": "UNKNOWN", "stage": "SEND_ACTION_DONE"}
        other = {"role": "user", "text": "что-то другое"}
        b = OpBridge(results={"send": unknown, "read": [
            {"ok": True, "totalTurns": 1, "turns": [other]},
            {"ok": True, "totalTurns": 1, "turns": [other]},
        ]})
        self.send(b)
        again = self.send(b)
        self.assertEqual(again["sent"], "UNKNOWN")
        self.assertFalse(again.get("confirmed", False))
        self.assertFalse(again["observed"]["observed"])
        self.assertEqual(len(b.sends()), 1)

    def test_an_expired_delivery_keeps_its_id_and_its_outcome(self):
        b = OpBridge(results={"send": self.SENT}, status="PENDING")
        first = self.send(b, wait=0)
        rec = self.record()
        rec["expires_at"] = NOW_MS / 1000 - 1          # the queue's own TTL passed
        send_ops.save(self.root, rec)
        again = self.send(b)
        self.assertEqual((again["ok"], again["delivery_id"], again["expired"], again["error"]),
                         (False, first["delivery_id"], True, "NOT_PICKED_UP"))
        self.assertFalse(again["retryable"], "the operation is over: a new send needs a new key")
        self.assertIn("NEW op_key", again["note"])
        self.assertEqual(len(b.sends()), 1)

    def test_an_expired_delivery_in_the_bridge_is_reported_as_expired(self):
        b = OpBridge(results={"send": self.SENT}, status="PENDING")
        first = self.send(b, wait=0)
        b.finish(first["delivery_id"], status="EXPIRED", outcome="NOT_PICKED_UP")
        again = self.send(b)
        self.assertEqual((again["ok"], again["delivery_id"], again["expired"], again["stage"]),
                         (False, first["delivery_id"], True, "DELIVERY_EXPIRED"))
        self.assertEqual(len(b.sends()), 1)

    def test_expiry_after_browser_handoff_remains_unknown(self):
        b = OpBridge(results={"send": self.SENT}, status="PENDING")
        first = self.send(b, wait=0)
        b.finish(first["delivery_id"], status="EXPIRED", outcome="ACK_TIMEOUT", handed_at=NOW_MS + 1)
        b.deliveries[first["delivery_id"]]["result"] = None
        again = self.send(b)
        self.assertEqual((again["ok"], again["sent"], again["expired"], again["stage"]),
                         (False, "UNKNOWN", True, "BROWSER_PICKED"))
        self.assertFalse(again["retryable"])
        self.assertEqual(len(b.sends()), 1)
        status = tr.uzda_result("", call=b, op_key="op-1", root=self.root)
        self.assertEqual((status["sent"], status["stage"], status["retryable"]),
                         ("UNKNOWN", "BROWSER_PICKED", False))

    def test_the_operation_stays_bound_to_one_command_when_the_queue_answer_is_lost(self):
        b = OpBridge(results={"send": self.SENT}, post_error="BRIDGE_UNREACHABLE")
        first = self.send(b)
        self.assertFalse(first["ok"])
        self.assertIn("may have taken the command", first["note"])
        self.assertIsNone(self.record()["delivery_id"])
        again = self.send(b)
        self.assertEqual((again["ok"], again["error"]), (False, "OP_DELIVERY_ID_UNKNOWN"))
        self.assertEqual(len([q for q in b.attempts if q.get("op") == "send"]), 1,
                         "no second send command while the first one may be in the queue")

    def test_lost_enqueue_reply_recovers_the_same_delivery_id(self):
        b = OpBridge(results={"send": self.SENT}, lose_send_reply_once=True)
        first = self.send(b)
        self.assertFalse(first["ok"])
        self.assertEqual(first["sent"], "UNKNOWN")
        self.assertFalse(first["retryable"])
        self.assertIsNone(self.record()["delivery_id"])
        queue_file = self.root / "tab-deliveries.v1.json"
        accepted = next(q for q in b.queued if q.get("op") == "send")
        queue_file.write_text(json.dumps({"schema": "hydra.tab_deliveries.v1", "deliveries": [
            {**accepted, "deliveryId": b.last_send_id, "createdAt": NOW_MS}]}), encoding="utf-8")
        with patch.object(tr, "_bridge_deliveries_file", return_value=queue_file):
            again = self.send(b)
        self.assertEqual((again["ok"], again["sent"], again["delivery_id"]), (True, True, b.last_send_id))
        self.assertEqual(self.record()["delivery_id"], b.last_send_id)
        self.assertEqual(len(b.sends()), 1)

    def test_a_queue_refusal_frees_the_key_again(self):
        b = OpBridge(results={"send": self.SENT}, post_error="UZDA_OP")
        first = self.send(b)
        self.assertFalse(first["ok"])
        self.assertIsNone(self.record(), "the queue refused it: the operation never started")
        b.post_error = None
        again = self.send(b)
        self.assertEqual((again["ok"], again["op_status"]), (True, "NEW"))
        self.assertEqual(len([q for q in b.attempts if q.get("op") == "send"]), 2)
        self.assertEqual(len(b.sends()), 1)

    def test_uzda_result_finds_the_delivery_by_the_key(self):
        b = OpBridge(results={"send": self.SENT}, status="PENDING")
        first = self.send(b, wait=0)
        b.finish(first["delivery_id"], result=self.SENT)
        r = tr.uzda_result("", call=b, op_key="op-1", root=self.root)
        self.assertEqual((r["status"], r["sent"], r["delivery_id"]), ("DONE", True, first["delivery_id"]))
        self.assertEqual(tr.uzda_result("", call=b, op_key="op-none", root=self.root)["error"], "no operation with this op_key")

    def test_the_receipt_never_holds_the_text(self):
        b = OpBridge(results={"send": self.SENT})
        self.send(b)
        raw = send_ops.path_for(self.root, "op-1").read_text(encoding="utf-8")
        self.assertNotIn("Привет", raw)
        self.assertNotIn("мир", raw)
        self.assertEqual(self.record()["text_len"], len(self.TEXT))


if __name__ == "__main__":
    unittest.main()
