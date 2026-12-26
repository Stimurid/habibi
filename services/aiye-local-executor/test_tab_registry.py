"""tab_registry: merge of HYDRA bridge snapshots into chats with presences; filters; freshness; failures."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import tab_registry as tr

C1 = "6aee4f50-95b8-83ea-b94d-95aae3b13457"
C2 = "6ada6ef0-f70c-83ea-b553-ddc9d2251c3c"
NOW_MS = 1_800_000_000_000


def tab(conv, title, **kw):
    return {"lineIndex": 0, "tabId": kw.get("tabId", 1), "provider": "chatgpt", "conversationId": conv,
            "nativeProjectId": kw.get("project"), "title": title,
            "url": "https://chatgpt.com/c/" + (conv or ""), "active": kw.get("active", False),
            "discarded": False, "browserLastAccessedAt": kw.get("last", NOW_MS - 1000)}


def snapshot(clients):
    return {"ok": True, "schema": tr.SCHEMA, "host": "AORUS", "serverNow": NOW_MS, "clients": clients}


SNAP = snapshot([
    {"clientId": "cl_chrome0001", "browser": "Chrome", "receivedAt": NOW_MS - 5000, "windows": [
        {"key": "w:tok12345", "name": "Сеченовка", "unnamed": False, "tabs": [
            tab(C1, "Контракты", project="g-p-abc", active=True, tabId=11), tab(None, "New chat", tabId=12)]},
        {"key": "u:77", "name": "", "unnamed": True, "tabs": [tab(C2, "Разное", tabId=13, last=NOW_MS - 9000)]}]},
    {"clientId": "cl_brave00001", "browser": "Brave", "receivedAt": NOW_MS - 20 * 60 * 1000, "windows": [
        {"key": "u:5", "name": "", "unnamed": True, "tabs": [tab(C1, "Контракты", tabId=99, last=NOW_MS - 50_000)]}]},
])


class TabRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = NOW_MS / 1000

    def tearDown(self):
        self.tmp.cleanup()

    def list(self, snap=SNAP, **kw):
        return tr.list_tabs(self.root, fetch=lambda: snap, now_s=self.now, **kw)

    def test_merge_presences_and_freshness(self):
        res = self.list()
        self.assertEqual(res["counts"]["chats"], 2)
        self.assertEqual(res["counts"]["unaddressed_tabs"], 1)
        self.assertEqual(res["hosts"], ["aorus"])
        c1 = next(c for c in res["chats"] if c["conversation_id"] == C1)
        self.assertEqual(c1["address"], "chatgpt:" + C1)
        self.assertEqual([p["browser"] for p in c1["presences"]], ["Chrome", "Brave"])  # fresh first
        self.assertFalse(c1["presences"][0]["stale"])
        self.assertTrue(c1["presences"][1]["stale"])   # Brave reported 20 min ago
        self.assertFalse(c1["stale"])
        self.assertEqual(c1["native_project_id"], "g-p-abc")
        self.assertEqual(len(res["windows"]), 3)
        self.assertTrue((self.root / "tab-registry" / "aorus.json").is_file())

    def test_filters(self):
        self.assertEqual([c["conversation_id"] for c in self.list(window="сечен")["chats"]], [C1])
        self.assertEqual([c["conversation_id"] for c in self.list(q="разное")["chats"]], [C2])
        self.assertEqual([c["conversation_id"] for c in self.list(project="g-p-abc")["chats"]], [C1])
        self.assertEqual(self.list(host="lenovo")["chats"], [])
        only_stale = snapshot([SNAP["clients"][1]])
        self.assertEqual(self.list(snap=only_stale, include_stale=False)["chats"], [])

    def test_bridge_down_is_explained_in_words_and_nothing_is_sent(self):
        """2026-12-02: the bridge was down and the chat got a bare code. The error now says what is wrong, what to start, and that a repeat cannot duplicate."""
        down = lambda *a, **k: {"ok": False, "error": "BRIDGE_UNREACHABLE"}  # noqa: E731
        sent = []
        r = tr.chat_send(self.root, "chatgpt:" + C1, "привет", fetch=down, call=lambda *a, **k: sent.append(a) or {"ok": False, "error": "BRIDGE_UNREACHABLE"})
        self.assertFalse(r["ok"]); self.assertIs(r["sent"], False)
        self.assertIn("BRIDGE_UNREACHABLE", r["error"])
        self.assertIn("127.0.0.1:8792", r["error"]); self.assertIn("HYDRA-Intent-Bridge-8792", r["error"])
        self.assertIn("cannot duplicate", r["error"])
        self.assertEqual(sent, [], "nothing was handed to the browser")
        self.assertEqual(tr.bridge_why("SOMETHING_ELSE"), "SOMETHING_ELSE")

    def test_old_profiles_dropped(self):
        old = snapshot([{**SNAP["clients"][0], "receivedAt": NOW_MS - 2 * 86400 * 1000}])
        self.assertEqual(self.list(snap=old)["counts"]["chats"], 0)

    def test_bridge_failure_keeps_last_snapshot_and_says_so(self):
        self.list()
        res = self.list(snap={"ok": False, "error": "BRIDGE_UNREACHABLE"})
        self.assertEqual(res["refresh"][0]["error"], "BRIDGE_UNREACHABLE")
        self.assertEqual(res["counts"]["chats"], 2)

    def test_get(self):
        r = tr.get_tab(self.root, "chatgpt:" + C2, fetch=lambda: SNAP, now_s=self.now)
        self.assertTrue(r["open"])
        self.assertTrue(r["chat"]["presences"][0]["window_unnamed"])
        r = tr.get_tab(self.root, "chatgpt:" + "0" * 8 + "-0000-0000-0000-" + "0" * 12, fetch=lambda: SNAP, now_s=self.now)
        self.assertFalse(r["open"])
        self.assertFalse(tr.get_tab(self.root, "../etc", fetch=lambda: SNAP)["ok"])

    def test_table_text(self):
        text = tr.table(self.list())
        self.assertIn("без имени u:77", text)
        self.assertIn("Сеченовка +1", text)

    def test_fetch_local_uses_token_and_checks_schema(self):
        seen = {}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen["token"] = self.headers.get("X-Hydra-Hub-Token")
                body = json.dumps(SNAP if seen["token"] == "t" * 40 else {"ok": False}).encode()
                self.send_response(200 if seen["token"] == "t" * 40 else 401)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/daily-focus/v1/tabs"
            tok = self.root / "tok"
            self.assertEqual(tr.fetch_local(url, tok)["error"], "HUB_TOKEN_MISSING")
            tok.write_text("t" * 40, encoding="utf-8")
            self.assertTrue(tr.fetch_local(url, tok)["ok"])
            tok.write_text("x" * 40, encoding="utf-8")
            self.assertEqual(tr.fetch_local(url, tok)["error"], "BRIDGE_HTTP_401")
        finally:
            srv.shutdown()
        self.assertEqual(tr.fetch_local("http://127.0.0.1:1/x", tok, timeout=0.5)["error"], "BRIDGE_UNREACHABLE")


class SendOrderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = NOW_MS / 1000
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, method, url, body=None):
        self.calls.append((method, url, body))
        if method == "POST":
            return {"ok": True, "deliveryId": "dl_" + "b" * 24, "status": "PENDING"}
        return {"ok": True, "delivery": {"deliveryId": "dl_" + "b" * 24, "status": "DONE", "outcome": "DONE",
                                         "message": "", "result": {"ok": True, "status": "STARTED", "runId": "HY-1"}}}

    def send(self, address, status="READY", snap=SNAP):
        from unittest import mock
        rec = {"order_id": "WO-20261126-001", "ticket": "T-1", "status": status}
        with mock.patch("web_order.get", return_value=rec):
            return tr.send_order(self.root, "WO-20261126-001", address, fetch=lambda: snap, call=self.call,
                                 now_s=self.now, wait_s=5, sleep=lambda s: None)

    def test_order_line_is_sent_with_send_no_confirmation(self):
        r = self.send(f"https://chatgpt.com/c/{C1}")
        self.assertTrue(r["ok"], r)
        method, url, body = self.calls[0]
        self.assertEqual((method, url.endswith("/tabs/deliver")), ("POST", True))
        self.assertEqual((body["clientId"], body["kind"], body["op"]), ("cl_chrome0001", "uzda", "send"))
        self.assertEqual(body["args"]["conversationId"], C1)
        self.assertTrue(body["args"]["text"].startswith("Возьми ордер WO-20261126-001 из хаба"))
        self.assertEqual((r["order_id"], r["run_id"]), ("WO-20261126-001", "HY-1"))

    def test_refusals(self):
        self.assertIn("only READY", self.send("chatgpt:" + C1, status="DELIVERED")["error"])
        self.assertIn("not open", self.send("chatgpt:" + "0" * 8 + "-0000-0000-0000-" + "0" * 12)["error"])
        only_stale = snapshot([SNAP["clients"][1]])
        self.assertIn("not open", self.send("chatgpt:" + C1, snap=only_stale)["error"])
        discarded = json.loads(json.dumps(SNAP))
        discarded["clients"] = [discarded["clients"][0]]
        discarded["clients"][0]["windows"][0]["tabs"][0]["discarded"] = True
        self.assertIn("unloaded", self.send("chatgpt:" + C1, snap=discarded)["error"])
        self.assertEqual(self.calls, [])

    def test_chat_send_free_text_and_browser_refusal(self):
        r = tr.chat_send(self.root, f"https://chatgpt.com/c/{C2}", "Привет, это хаб", fetch=lambda: SNAP,
                         call=self.call, now_s=self.now, wait_s=5, sleep=lambda s: None)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.calls[0][2]["args"], {"conversationId": C2, "text": "Привет, это хаб"})
        self.assertFalse(tr.chat_send(self.root, C2, "", fetch=lambda: SNAP, call=self.call)["ok"])
        refused = lambda m, u, b=None: ({"ok": True, "deliveryId": "dl_" + "c" * 24} if m == "POST" else
                                        {"ok": True, "delivery": {"status": "FAILED", "outcome": "FAILED",
                                                                  "message": "DRAFT_NOT_EMPTY", "result": {"ok": False}}})
        r = tr.chat_send(self.root, C2, "x", fetch=lambda: SNAP, call=refused, now_s=self.now, wait_s=5, sleep=lambda s: None)
        self.assertEqual((r["ok"], r["error"]), (False, "DRAFT_NOT_EMPTY"))
        waiting = lambda m, u, b=None: ({"ok": True, "deliveryId": "dl_" + "d" * 24} if m == "POST" else
                                        {"ok": True, "delivery": {"status": "PENDING"}})
        r = tr.chat_send(self.root, C2, "x", fetch=lambda: SNAP, call=waiting, now_s=self.now, wait_s=0, sleep=lambda s: None)
        self.assertEqual((r["ok"], r["queued"], r["delivery_id"]), (True, True, "dl_" + "d" * 24))

    def test_status(self):
        self.assertFalse(tr.send_status("../x", call=self.call)["ok"])
        r = tr.send_status("dl_" + "b" * 24, call=self.call)
        self.assertEqual(r["status"], "DONE")


class UzdaTurnBudgetTest(unittest.TestCase):
    """Owner 2026-12-22 (audit K3): the hub refused more than 40 turns for a «Узда» session; the range is 1..200 now."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = NOW_MS / 1000
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, method, url, body=None):
        if method == "POST":
            self.sent.append(body)
            return {"ok": True, "deliveryId": "dl_" + "e" * 24, "status": "PENDING"}
        return {"ok": True, "delivery": {"deliveryId": "dl_" + "e" * 24, "status": "DONE", "outcome": "DONE",
                                         "message": "", "result": {"ok": True, "session": {"id": "UZ1", "state": "RUNNING"}}}}

    def start(self, max_turns):
        return tr.uzda_start(self.root, "conducted", [f"https://chatgpt.com/c/{C2}"], lead=f"https://chatgpt.com/c/{C1}",
                            task="Спроси у B план", max_turns=max_turns, fetch=lambda: SNAP, call=self.call,
                            now_s=self.now, sleep=lambda s: None, wait_s=5)

    def test_the_old_limit_of_40_turns_is_gone(self):
        r = self.start(200)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.sent[0]["args"]["maxTurns"], 200)

    def test_the_range_is_1_to_200(self):
        self.assertIn("max_turns must be 1..200", self.start(201)["error"])
        self.assertIn("max_turns must be 1..200", self.start(0)["error"])
        self.assertEqual(self.sent, [])

    def test_the_default_is_still_six(self):
        import inspect
        self.assertEqual(inspect.signature(tr.uzda_start).parameters["max_turns"].default, 6)


if __name__ == "__main__":
    unittest.main()
