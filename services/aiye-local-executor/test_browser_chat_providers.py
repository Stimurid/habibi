"""Real Hub entry functions preserve provider identity across queue, replay and reads."""
from __future__ import annotations
import test_support  # noqa: F401

import copy
import tempfile
import unittest
from pathlib import Path

import browser_chat_refs as refs
import tab_registry as tr
from test_tab_registry import C1, NOW_MS, SNAP
from test_tab_uzda import Bridge

GID = "a1b2c3d4e5f67890"
GREF = "gemini:" + GID


class BrowserProvidersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.snap = copy.deepcopy(SNAP)
        self.snap["clients"][0]["windows"][0]["tabs"].append({
            "provider": "gemini", "conversationId": GID, "tabId": 80,
            "url": "https://gemini.google.com/u/1/app/" + GID,
            "title": "Gemini browser", "discarded": False})

    def kw(self, bridge):
        return dict(fetch=lambda: self.snap, call=bridge, now_s=NOW_MS / 1000,
                    sleep=lambda _: None, wait_s=0)

    def test_provider_urls_and_accounts_are_browser_identities(self):
        for value in (GREF, "https://gemini.google.com/app/" + GID,
                      "https://gemini.google.com/u/1/app/" + GID + "?x=y"):
            self.assertEqual(tr.parse_chat(value), GREF)
        self.assertEqual(refs.target("https://claude.ai/chat/" + C1), ("claude", C1))
        self.assertEqual(tr.parse_chat(C1), C1)

    def test_foreign_hosts_credentials_and_paths_are_rejected(self):
        for value in ("https://evil.test/c/" + C1, "https://gemini.google.com.evil.test/app/" + GID,
                      "https://user:pass@gemini.google.com/app/" + GID,
                      "https://gemini.google.com:123/app/" + GID,
                      "http://gemini.google.com/app/" + GID, "gemini:" + C1,
                      "https://gemini.google.com/app/" + GID + "/extra"):
            self.assertIsNone(refs.target(value), value)

    def test_read_routes_provider_and_never_uses_chatgpt_archive(self):
        b = Bridge(result={"ok": True, "busy": False, "turns": []}, delay=0)
        archive_calls = []
        r = tr.chat_read(self.root, GREF, archive=lambda *a: archive_calls.append(a), **self.kw(b))
        self.assertEqual(r["chat"], GREF)
        self.assertEqual(b.queued[0]["args"], {"provider": "gemini", "conversationId": GID, "turns": 10})
        self.assertEqual(archive_calls, [])

    def test_closed_gemini_does_not_fall_back_to_nisaba(self):
        self.snap["clients"][0]["windows"][0]["tabs"].pop()
        archive_calls = []
        r = tr.chat_read(self.root, GREF, archive=lambda *a: archive_calls.append(a), **self.kw(Bridge()))
        self.assertFalse(r["ok"])
        self.assertEqual(archive_calls, [])

    def test_send_uses_provider_queue_and_replay_is_one_command(self):
        b = Bridge(result={"ok": True, "sent": True, "stage": "SENT_CONFIRMED"}, delay=0)
        r = tr.chat_send(self.root, GREF, "browser prompt", op_key="gemini-replay", **self.kw(b))
        self.assertTrue(r["sent"])
        args = [x["args"] for x in b.queued if x["op"] == "send"]
        self.assertEqual(len(args), 1)
        self.assertEqual((args[0]["provider"], args[0]["conversationId"]), ("gemini", GID))
        again = tr.chat_send(self.root, GREF, "browser prompt", op_key="gemini-replay", **self.kw(b))
        self.assertEqual(again["delivery_id"], r["delivery_id"])
        self.assertEqual(len([x for x in b.queued if x["op"] == "send"]), 1)
        conflict = tr.chat_send(self.root, C1, "browser prompt", op_key="gemini-replay", **self.kw(b))
        self.assertEqual(conflict["error"], "OP_KEY_CONFLICT")

    def test_same_uuid_claude_and_chatgpt_never_share_a_profile_lookup(self):
        self.snap["clients"][0]["windows"][0]["tabs"][0]["discarded"] = True
        self.snap["clients"][0]["windows"][0]["tabs"].append({
            "provider": "claude", "conversationId": C1, "tabId": 81,
            "url": "https://claude.ai/chat/" + C1, "title": "Claude", "discarded": False})
        profile, _ = tr._profile_for(self.root, [C1], lambda: self.snap, NOW_MS / 1000)
        self.assertIsNone(profile)
        profile, _ = tr._profile_for(self.root, ["claude:" + C1], lambda: self.snap, NOW_MS / 1000)
        self.assertIsNotNone(profile)

    def test_status_and_stop_target_one_chat(self):
        for op in ("status", "stop"):
            b = Bridge(result={"ok": True}, delay=0)
            r = tr.chat_control(self.root, GREF, op, **self.kw(b))
            self.assertTrue(r["ok"])
            self.assertEqual((b.queued[0]["op"], b.queued[0]["args"]),
                             (op, {"provider": "gemini", "conversationId": GID}))

    def test_control_done_with_inner_refusal_is_not_a_success(self):
        b = Bridge(result={"ok": False, "error": "CHAT_NOT_FOUND"}, delay=0)
        result = tr.chat_control(self.root, GREF, "stop", **self.kw(b))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "CHAT_NOT_FOUND")

    def test_multiple_fresh_profiles_refuse_before_any_send(self):
        other = copy.deepcopy(self.snap["clients"][0])
        other["clientId"] = "cl_other0001"
        self.snap["clients"].append(other)
        b = Bridge()
        result = tr.chat_send(self.root, GREF, "x", **self.kw(b))
        self.assertFalse(result["sent"])
        self.assertIn("AMBIGUOUS_BROWSER_PROFILE", result["error"])
        self.assertEqual(b.queued, [])

    def test_cross_provider_scenario_preserves_qualified_participant(self):
        b = Bridge(result={"ok": True, "session": {"id": "test"}}, delay=0)
        r = tr.uzda_start(self.root, "zero", [C1, GREF], **self.kw(b))
        self.assertTrue(r["ok"])
        self.assertEqual(b.queued[0]["args"]["workers"], [C1, GREF])

    def test_text_files_travel_in_queue_and_change_operation_identity(self):
        b = Bridge(result={"ok": True, "sent": True, "stage": "SENT_CONFIRMED"}, delay=0)
        files = [{"name": "report.txt", "content": "private file bytes"}]
        r = tr.chat_send(self.root, GREF, "Read attachment", attachments=files, op_key="file-send", **self.kw(b))
        self.assertTrue(r["sent"])
        sent = [q for q in b.queued if q["op"] == "send"]
        self.assertEqual(sent[0]["args"]["attachments"][0]["content"], "private file bytes")
        changed = tr.chat_send(self.root, GREF, "Read attachment", attachments=[{"name": "report.txt", "content": "changed"}],
                               op_key="file-send", **self.kw(b))
        self.assertEqual(changed["error"], "OP_KEY_CONFLICT")
        self.assertEqual(len([q for q in b.queued if q["op"] == "send"]), 1)
        trace = "".join(p.read_text(encoding="utf-8") for p in (self.root / "chat-send-trace").glob("*.jsonl"))
        self.assertNotIn("private file bytes", trace)
        self.assertNotIn("report.txt", trace)

    def test_invalid_or_oversize_files_refuse_before_any_queue_command(self):
        for files in ([{"name": "../escape.txt", "content": "x"}], [{"name": "x.txt", "content": "x" * 70000}],
                      [{"name": "x.txt", "content": "ю" * 20000}]):
            b = Bridge()
            r = tr.chat_send(self.root, GREF, "Read", attachments=files, **self.kw(b))
            self.assertFalse(r["ok"])
            self.assertFalse(r["sent"])
            self.assertEqual(b.queued, [])


if __name__ == "__main__":
    unittest.main()
