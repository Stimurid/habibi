"""session -> chat: the OpenAI session hash of a facade call is kept, mapped to a chat only on proof, and wakes that chat once."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import callerinfo
import chat_follow as cf
import mcp_server as m  # before mcp_remote: that one puts drive-fetch (its own mcp_server.py) first on sys.path
import mcp_remote

A1 = "chatgpt:6aee4f50-95b8-83ea-b94d-95aae3b13457"
A2 = "chatgpt:6adb184f-e158-83ea-89f5-e829b3f94551"
S1, S2 = "eb7f6149ee", "272087f0fb"
T0 = 1_800_000_000.0


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class Sender:
    def __init__(self):
        self.calls = []

    def __call__(self, chat, text):
        self.calls.append((chat, text))
        return {"ok": True, "run_id": "r1"}


class SessionFollowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        cf._spec_cache.clear()
        cf._unbound_until.clear()
        self.env = mock.patch.dict(os.environ, {"AIYE_CHAT_FOLLOW": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def job(self, jid, session, state="SUCCEEDED", created=T0, order=""):
        d = self.root / "jobs" / jid
        d.mkdir(parents=True, exist_ok=True)
        spec = {"created_at": iso(created), "ticket": "", "client": "CHATGPT", "order_id": order,
                "caller": {"channel": "chatgpt", "session": session}}
        (d / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        (d / "status.json").write_text(json.dumps({"state": state, "updated_at": iso(created + 30)}), encoding="utf-8")
        os.utime(d, (created, created))

    def reader(self, mentions):
        """Fake tab reader: chat address -> text of its recent turns."""
        return lambda a: {"ok": True, "turns": [mentions.get(a, "nothing here")]}

    # ---- hash plumbing
    def test_session_hash_is_short_and_stable(self):
        h = mcp_remote.session_hash("sess_abc")
        self.assertEqual(h, mcp_remote.session_hash("sess_abc"))
        self.assertRegex(h, r"^[0-9a-f]{10}$")
        self.assertEqual(mcp_remote.session_hash(""), "")

    def test_caller_block_keeps_the_session(self):
        c = callerinfo.capture({"AIYE_CALLER_SESSIONHASH": S1, "AIYE_CALLER_CHANNEL": "chatgpt"}, cwd="C:/w")
        self.assertEqual(c["session"], S1)
        self.assertEqual(callerinfo.clean({"session": S1})["session"], S1)
        self.assertIsNone(callerinfo.clean({"session": "not a hash; rm"}))

    def test_dispatch_adds_the_session_of_the_request(self):
        seen = {}
        tok = mcp_remote.CALLER_SESSION.set(S1)
        try:
            with mock.patch.object(mcp_remote, "_dispatch_warm", side_effect=lambda cmd: seen.update(cmd) or {"ok": True}):
                mcp_remote._dispatch({"op": "call", "tool": "executor_status"})
        finally:
            mcp_remote.CALLER_SESSION.reset(tok)
        self.assertEqual(seen["session"], S1)

    # ---- map
    def test_explicit_link_beats_inferred(self):
        self.assertTrue(cf.learn_session(self.root, S1, A1, "inferred-content")["ok"])
        self.assertTrue(cf.learn_session(self.root, S1, A2, "explicit")["ok"])
        self.assertEqual(cf.chat_for_session(self.root, S1), A2)
        self.assertFalse(cf.learn_session(self.root, S1, A1, "inferred-content")["ok"])
        self.assertEqual(cf.chat_for_session(self.root, S1), A2)
        self.assertFalse(cf.learn_session(self.root, "bad", A1, "explicit")["ok"])

    # ---- locating by timing (windows of "Used Habibi Hub" in a chat vs the call times of a session)
    W1 = [[T0, T0 + 120], [T0 + 200, T0 + 400]]

    def test_coverage_is_the_share_of_calls_inside_windows(self):
        calls = [T0 + 5, T0 + 60, T0 + 210, T0 + 399]
        self.assertEqual(cf.window_coverage(calls, self.W1), 1.0)
        self.assertEqual(cf.window_coverage([T0 + 5, T0 + 150], self.W1), 0.5)       # one call falls in the gap between two windows
        self.assertEqual(cf.window_coverage(calls, []), 0.0)

    def fetcher(self, table):
        return lambda a, **k: {"ok": True, "age_seconds": 1, "windows": table.get(a, [])}

    def test_unique_timing_match_places_the_session(self):
        chats = [{"address": A1}, {"address": A2}]
        calls = [T0 + 5, T0 + 60, T0 + 210]
        addr, how, retry = cf.locate_by_timing(self.root, S1, chats, T0 + 999,
                                               self.fetcher({A1: [[T0 + 500, T0 + 600]], A2: self.W1}), calls)
        self.assertEqual((addr, how, retry), (A2, "timing", False))

    def test_two_chats_fitting_the_same_calls_are_not_guessed(self):
        chats = [{"address": A1}, {"address": A2}]
        addr, why, retry = cf.locate_by_timing(self.root, S1, chats, T0 + 999, self.fetcher({A1: self.W1, A2: self.W1}), [T0 + 5, T0 + 60, T0 + 210])
        self.assertIsNone(addr)
        self.assertIn("not guessed", why)

    def test_no_calls_or_no_fit_gives_a_reason(self):
        chats = [{"address": A1}]
        self.assertIn("no logged", cf.locate_by_timing(self.root, S1, chats, T0, self.fetcher({}), [])[1])
        addr, why, retry = cf.locate_by_timing(self.root, S1, chats, T0 + 999, self.fetcher({A1: [[T0 + 900, T0 + 950]]}), [T0 + 5, T0 + 6, T0 + 7])
        self.assertIsNone(addr)
        self.assertFalse(retry)

    def test_refresh_budget_spreads_over_passes(self):
        chats = [{"address": f"chatgpt:6aee4f50-95b8-83ea-b94d-95aae3b1345{i}"} for i in range(5)]
        seen = []
        def fetch(a, **k):
            seen.append(a)
            return {"ok": True, "age_seconds": 0, "windows": []}
        addr, why, retry = cf.locate_by_timing(self.root, S1, chats, T0 + 999, fetch, [T0 + 5], budget=3)
        self.assertEqual((addr, retry, len(seen)), (None, True, 3))
        cf.locate_by_timing(self.root, S1, chats, T0 + 1000, fetch, [T0 + 5], budget=3)
        self.assertEqual(len(seen), 5)                                                    # the cache kept the first three

    def test_chat_of_the_named_project_is_read_first_and_may_decide_alone(self):
        log = self.root / "remote" / "calls.jsonl"
        log.parent.mkdir()
        log.write_text("\n".join(json.dumps({"session": S1, "t0": T0 + i, "project": "ПроКам"}) for i in (5, 10, 15)), encoding="utf-8")
        self.assertEqual(cf.project_slugs(self.root, S1), {"prokam"})
        chats = [{"address": A1, "url": "https://chatgpt.com/g/g-p-1-other/c/x"}, {"address": A2, "url": "https://chatgpt.com/g/g-p-2-prokam/c/y"}]
        seen = []
        def fetch(a, **k):
            seen.append(a)
            return {"ok": True, "age_seconds": 0, "windows": [[T0, T0 + 60]]}
        with mock.patch.dict(os.environ, {"AIYE_REMOTE_CALLS_LOG": ""}):
            addr, how, retry = cf.locate_by_timing(self.root, S1, chats, T0 + 999, fetch, None, budget=1)
        self.assertEqual((addr, seen), (A2, [A2]))

    def test_alike_chats_are_told_apart_by_a_longer_history(self):
        chats = [{"address": A1}, {"address": A2}]
        short = [T0 + 10, T0 + 20, T0 + 30]
        windows = {A1: [[T0, T0 + 100]], A2: [[T0, T0 + 100], [T0 + 500, T0 + 600]]}
        self.assertIsNone(cf.locate_by_timing(self.root, S1, chats, T0 + 999, self.fetcher(windows), short)[0])
        longer = short + [T0 + 510, T0 + 520, T0 + 530]
        self.assertEqual(cf.locate_by_timing(self.root, S1, chats, T0 + 1999, self.fetcher(windows), longer)[0], A2)

    def test_a_neighbour_that_only_overlaps_is_dominated(self):
        calls = [T0 + i * 10 for i in range(1, 11)]                              # 10 calls over 100 s
        real = [[T0, T0 + 120]]
        neighbour = [[T0, T0 + 50]]                                              # busy at the same time, but only for the first half
        self.assertTrue(cf.dominates(calls, real, neighbour))
        self.assertFalse(cf.dominates(calls, neighbour, real))
        self.assertFalse(cf.dominates(calls, real, real))
        chats = [{"address": A1}, {"address": A2}]
        addr, how, retry = cf.locate_by_timing(self.root, S1, chats, T0 + 999, self.fetcher({A1: neighbour, A2: real}), calls)
        self.assertEqual(addr, A2)

    def test_chats_of_other_sessions_are_not_candidates(self):
        cf.learn_session(self.root, S2, A1, "explicit")
        seen = []
        cf.locate_by_timing(self.root, S1, [{"address": A1}, {"address": A2}], T0 + 999,
                            lambda a, **k: seen.append(a) or {"ok": True, "age_seconds": 0, "windows": []}, [T0 + 5, T0 + 6, T0 + 7])
        self.assertEqual(seen, [A2])

    def test_session_calls_are_read_from_the_facade_log(self):
        log = self.root / "remote" / "calls.jsonl"
        log.parent.mkdir()
        log.write_text("\n".join(json.dumps(r) for r in [
            {"session": S1, "t0": T0 + 2}, {"session": S2, "t0": T0 + 3}, {"session": S1, "t0": T0 + 1}, {"tool": "x"}]), encoding="utf-8")
        with mock.patch.dict(os.environ, {"AIYE_REMOTE_CALLS_LOG": ""}):
            self.assertEqual(cf.session_calls(self.root, S1), [T0 + 1, T0 + 2])

    def test_calls_through_the_ru_entrance_count_too(self):
        for d, t in (("remote", T0 + 1), ("remote-ru", T0 + 5)):
            (self.root / d).mkdir()
            (self.root / d / "calls.jsonl").write_text(json.dumps({"session": S1, "t0": t}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"AIYE_REMOTE_CALLS_LOG": ""}):
            self.assertEqual(cf.session_calls(self.root, S1), [T0 + 1, T0 + 5])

    def test_all_three_connector_names_are_the_hub(self):
        import chat_tool_windows as tw
        for name in ("Habibi Hub2", "Хабиби2", "Habibi RU"):
            for ascii_ in (True, False):
                body = {"mapping": {"a": {"message": {"author": {"role": "assistant"}, "create_time": 1, "update_time": 2, "content": {
                    "content_type": "code", "text": json.dumps({"path": f"/{name}/link_1/hub_call"}, ensure_ascii=ascii_)}}}}}
                self.assertEqual(tw.windows_of(body), [[1.0, 2.0]], name)

    def test_windows_of_a_conversation_body(self):
        import chat_tool_windows as tw
        node = lambda summary, t0, t1, role="assistant": {"message": {"author": {"role": role}, "create_time": t0, "update_time": t1,
                                                                    "content": {"content_type": "thoughts", "thoughts": [{"summary": summary}]}}}
        body = {"mapping": {"a": node("\u2068Used\u2069 \u2068Habibi Hub2\u2069", 10, 30), "b": node("Used Google Drive", 40, 50),
                            "c": node("Used Habibi Hub2", 5, 6), "d": node("Used Habibi Hub2", 70, 80, "tool")}}
        self.assertEqual(tw.windows_of(body), [[5.0, 6.0], [10.0, 30.0]])

    def test_windows_survive_a_renamed_connector(self):
        import chat_tool_windows as tw
        call = {"message": {"author": {"role": "assistant"}, "create_time": 10, "update_time": 12, "recipient": "api_tool.call_tool",
                            "content": {"content_type": "code", "text": json.dumps({"path": "/Хабиби2/link_1/hub_catalog", "args": {}})}}}
        drive = {"message": {"author": {"role": "assistant"}, "create_time": 20, "update_time": 22,
                             "content": {"content_type": "code", "text": json.dumps({"path": "/Google Drive/link_2/fetch"})}}}
        thought = {"message": {"author": {"role": "assistant"}, "create_time": 30, "update_time": 40, "content": {
            "content_type": "thoughts", "thoughts": [{"summary": "Running", "items": [{"toolName": "2.hub_host_exec"}]}]}}}
        self.assertEqual(tw.windows_of({"mapping": {"a": call, "b": drive, "c": thought}}), [[10.0, 12.0], [30.0, 40.0]])

    def test_ids_come_from_the_chat_not_from_the_owners_paste(self):
        import chat_tool_windows as tw
        node = lambda role, text: {"message": {"author": {"role": role}, "create_time": 1, "update_time": 2,
                                               "content": {"content_type": "text", "parts": [text]}}}
        self.assertEqual(tw.ids_of({"mapping": {"a": node("assistant", "Заказ `od-55d51a5e2b4b`"), "b": node("user", "jx-fb05bae4f797")}}),
                         {"od-55d51a5e2b4b": [[1.0, 2.0]]})

    # ---- the id of the order in the chat is proof by itself (2026-12-26: orders of all chats stayed unreported for a day)
    def order(self, jid, session, oid):
        self.job(jid, session, order=oid)
        p = self.root / "jobs" / jid / "spec.json"
        spec = json.loads(p.read_text("utf-8"))
        spec.update(client="ORDER", order_source="order")
        p.write_text(json.dumps(spec), encoding="utf-8")
        os.utime(p.parent, (T0, T0))

    def test_an_order_wakes_the_chat_that_got_its_id(self):
        self.order("jx-aaaaaa000005", S1, "od-aaaaaa000005")
        cf.learn_session(self.root, S2, A2, "explicit")                       # the chat had another session before: still found
        tabs = mock.Mock()
        tabs.list_tabs.return_value = {"chats": [{"address": A1}, {"address": A2}]}
        got = {A2: {"ok": True, "age_seconds": 0, "windows": [], "ids": {"od-aaaaaa000005": [[T0 - 20, T0 + 10]]}}}
        cf.auto_bind(self.root, T0 + 3600, tabs, fetch=lambda a, **k: got.get(a))          # A1 cannot be read: does not matter
        self.assertEqual(cf.chat_for_session(self.root, S1), A2)
        send = Sender()
        cf.tick(self.root, now=T0 + 3601, send=send)
        self.assertEqual([c for c, _ in send.calls], [A2])
        self.assertIn("od-aaaaaa000005", send.calls[0][1])

    def test_a_found_chat_does_not_wait_for_the_downloads_of_another_session(self):
        self.order("jx-aaaaaa000008", S1, "od-aaaaaa000008")                  # its id is nowhere
        self.order("jx-aaaaaa000009", S2, "od-aaaaaa000009")
        tabs = mock.Mock()
        tabs.list_tabs.return_value = {"chats": [{"address": A1}, {"address": A2}]}
        asked = []
        def fetch(a, max_age_s):
            asked.append(max_age_s)
            return {"ok": True, "age_seconds": 0, "windows": [], "ids": {"od-aaaaaa000009": [[T0, T0 + 5]]} if a == A2 else {}}
        bound = cf.auto_bind(self.root, T0 + 3600, tabs, fetch=fetch)
        self.assertEqual([(b["job"], b["chat"]) for b in bound], [("jx-aaaaaa000009", A2)])
        self.assertEqual(set(asked), {cf.ANY_AGE_S})

    def test_the_copy_on_disk_is_enough_no_chat_is_downloaded(self):
        group = [{"job": "jx-aaaaaa000007", "order_id": "", "created_at": iso(T0)}]
        asked = []
        def fetch(a, max_age_s):
            asked.append(max_age_s)
            return {"ok": True, "age_seconds": 5000, "windows": [], "ids": {"jx-aaaaaa000007": [[T0, T0 + 5]]} if a == A2 else {}}
        self.assertEqual(cf.locate_by_id(self.root, group, [{"address": A1}, {"address": A2}], T0 + 9999, fetch), A2)
        self.assertEqual(asked, [cf.ANY_AGE_S] * 2)

    def test_id_read_later_or_in_two_chats_is_not_proof(self):
        group = [{"job": "jx-aaaaaa000006", "order_id": "", "created_at": iso(T0)}]
        chats = [{"address": A1}, {"address": A2}]
        at = lambda t: {"ok": True, "age_seconds": 0, "ids": {"jx-aaaaaa000006": [[t, t + 5]]}}
        self.assertIsNone(cf.locate_by_id(self.root, group, chats[:1], T0 + 9999, lambda a, **k: at(T0 + 7200)))
        cf._dir(self.root).joinpath("windows.json").write_text(json.dumps(
            {a: {"at": T0 + 9000, "windows": [], "ids": at(T0)["ids"]} for a in (A1, A2)}), encoding="utf-8")
        self.assertIsNone(cf.locate_by_id(self.root, group, chats, T0 + 9999, lambda a, **k: None))

    # ---- end to end: aborted chat, job finished, chat woken once
    def test_finished_work_of_an_unnamed_chat_wakes_that_chat_once(self):
        self.job("jx-aaaaaa000001", S1)
        tabs = mock.Mock()
        tabs.list_tabs.return_value = {"chats": [{"address": A1, "title": "one"}, {"address": A2, "title": "two"}]}
        send = Sender()
        now = T0 + 3600
        cf.auto_bind(self.root, now, tabs, fetch=self.fetcher({A1: [], A2: [[T0 - 10, T0 + 100]]}), calls_for={S1: [T0 + 5, T0 + 30, T0 + 60]})
        self.assertEqual(cf.chat_for_session(self.root, S1), A2)
        r = cf.tick(self.root, now=now + 1, send=send)
        self.assertEqual([c for c, _ in send.calls], [A2])
        self.assertEqual(len(r["sent"]), 1)
        cf.tick(self.root, now=now + 700, send=send)                                      # nothing new: no second message
        self.assertEqual(len(send.calls), 1)

    def test_a_busy_send_slot_is_waited_out_not_given_up(self):
        cf.learn_session(self.root, S1, A1, "explicit", now=T0)
        self.job("jx-aaaaaa00000a", S1)
        for i in range(cf.MAX_ATTEMPTS + 3):
            busy = lambda chat, text, e=cf.WAIT_ERRORS[i % 2]: {"ok": False, "error": e, "sent": False}
            cf.tick(self.root, now=T0 + 3600 + i * (cf.SLOT_WAIT_RETRY_S + 1), send=busy)
        send = Sender()
        cf.tick(self.root, now=T0 + 9000, send=send)
        self.assertEqual([c for c, _ in send.calls], [A1])

    def test_a_result_left_in_the_input_box_is_delivered_once(self):
        cf.learn_session(self.root, S1, A1, "explicit", now=T0)
        self.job("jx-aaaaaa00000c", S1)
        calls = []
        def send(chat, text):
            calls.append(chat)
            return {"ok": True, "sent": False, "left_in_composer": True}
        for t in (3600, 9000):
            cf.tick(self.root, now=T0 + t, send=send)
        self.assertEqual(calls, [A1])
        self.assertTrue(cf._load(self.root)["follows"][A1]["deliveries"][-1]["left_in_composer"])

    def test_a_clicked_send_without_proof_is_never_repeated(self):
        cf.learn_session(self.root, S1, A1, "explicit", now=T0)
        self.job("jx-aaaaaa00000b", S1)
        calls = []
        def send(chat, text):
            calls.append(chat)
            return {"ok": False, "error": "OWNER_NEW_TURN", "sent": "UNKNOWN"}
        for t in (3600, 4300, 9000):
            cf.tick(self.root, now=T0 + t, send=send)
        self.assertEqual(calls, [A1])

    def test_a_hub_that_handed_over_during_the_search_sends_nothing(self):
        import threading
        cf.learn_session(self.root, S1, A1, "explicit", now=T0)
        self.job("jx-aaaaaa00000c", S1)
        gone, send = threading.Event(), Sender()
        with mock.patch.object(cf, "auto_bind", side_effect=lambda *a, **k: gone.set() or []):
            cf.tick(self.root, now=T0 + 3600, send=send, stop=gone)
        self.assertEqual(send.calls, [])

    def test_known_session_needs_no_tab_search(self):
        cf.learn_session(self.root, S1, A1, "explicit", now=T0)
        self.job("jx-aaaaaa000002", S1)
        send = Sender()
        with mock.patch.object(cf, "locate_by_timing", side_effect=AssertionError("must not search")):
            cf.tick(self.root, now=T0 + 3600, send=send)
        self.assertEqual([c for c, _ in send.calls], [A1])

    def test_unplaceable_session_is_left_alone_with_a_reason(self):
        self.job("jx-aaaaaa000003", S2)
        tabs = mock.Mock()
        tabs.list_tabs.return_value = {"chats": [{"address": A1}, {"address": A2}]}
        send = Sender()
        import chat_binding
        with mock.patch.object(cf, "locate_by_timing", return_value=(None, "no open chat's tool windows fit", False)) as loc, \
                mock.patch.object(cf, "locate_by_id", return_value=None), \
                mock.patch.object(chat_binding, "open_chats", return_value=[{"address": A1}, {"address": A2}]):
            cf.tick(self.root, now=T0 + 3600, send=send)
            cf.tick(self.root, now=T0 + 3700, send=send)                                  # within the backoff: not searched again
        self.assertEqual(send.calls, [])
        self.assertEqual(loc.call_count, 1)
        self.assertIn("fit", json.loads((self.root / "chat-follow" / "sessions.json").read_text("utf-8"))[S2]["unplaced"]["reason"])

    def test_running_work_is_not_searched_for(self):
        self.job("jx-aaaaaa000004", S1, state="RUNNING")
        import chat_binding
        with mock.patch.object(cf, "locate_by_timing", side_effect=AssertionError("too early")), \
                mock.patch.object(chat_binding, "open_chats", return_value=[{"address": A1}]):
            cf.auto_bind(self.root, T0 + 3600)

    # ---- hint
    def test_hint_says_whether_the_hub_can_wake_this_chat(self):
        with mock.patch.dict(os.environ, {"AIYE_CALLER_SESSIONHASH": S1}), mock.patch.object(m, "ROOT", self.root):
            self.assertIn("попробует", m._with_wait_hint({}, True)["caller_hint"])
            cf.learn_session(self.root, S1, A1, "explicit")
            self.assertIn("сам напишет", m._with_wait_hint({}, True)["caller_hint"])
        self.assertNotIn("caller_hint", m._with_wait_hint({}, False))


if __name__ == "__main__":
    unittest.main()
