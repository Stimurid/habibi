"""chat_follow: write into a ChatGPT chat once all the hub jobs it put in are finished; guards against repeats and floods."""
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
import remote_dispatch as rd

C1 = "6aee4f50-95b8-83ea-b94d-95aae3b13457"
A1 = f"chatgpt:{C1}"
C2 = "6adb184f-e158-83ea-89f5-e829b3f94551"
A2 = f"chatgpt:{C2}"
T0 = 1_800_000_000.0


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class Sender:
    def __init__(self, result=None):
        self.calls, self.result = [], result or {"ok": True, "run_id": "r1"}

    def __call__(self, chat, text):
        self.calls.append((chat, text))
        return self.result


class ChatFollowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        cf._spec_cache.clear()
        self.env = mock.patch.dict(os.environ, {"AIYE_CHAT_FOLLOW": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def job(self, jid, state, created, updated=None, chat=None, label="", ticket="RES-1", summary="готово"):
        d = self.root / "jobs" / jid
        d.mkdir(parents=True, exist_ok=True)
        caller = {"channel": "chatgpt"}
        if chat:
            caller["chat"] = chat
        if label:
            caller["label"] = label
        (d / "spec.json").write_text(json.dumps({"created_at": iso(created), "ticket": ticket, "caller": caller}), encoding="utf-8")
        (d / "status.json").write_text(json.dumps({"state": state, "updated_at": iso(updated or created),
                                                    "reason": "exit=1", "git_branch": f"aiye/exec-{jid[3:]}"}), encoding="utf-8")
        (d / "report.md").write_text(f"# Отчёт\n\n**Итог:** {summary}\n", encoding="utf-8")
        os.utime(d, (created, created))
        cf._spec_cache.pop(jid, None)

    def tick(self, now, sender):
        return cf.tick(self.root, now=now, send=sender)

    def test_waits_until_all_jobs_of_the_chat_finished_then_writes_once(self):
        for j in ("jx-aaaa01", "jx-aaaa02", "jx-aaaa03", "jx-aaaa04"):
            self.job(j, "RUNNING", T0, chat=A1)
        s = Sender()
        self.tick(T0 + 600, s)
        self.assertEqual(s.calls, [])
        for j in ("jx-aaaa01", "jx-aaaa02", "jx-aaaa03"):
            self.job(j, "SUCCEEDED", T0, T0 + 700, chat=A1)
        self.tick(T0 + 2000, s)
        self.assertEqual(s.calls, [], "one direction still running")
        self.job("jx-aaaa04", "FAILED", T0, T0 + 2100, chat=A1, summary="")
        self.tick(T0 + 2150, s)
        self.assertEqual(s.calls, [], "not yet quiet for SETTLE_S")
        self.tick(T0 + 2100 + cf.SETTLE_S + 1, s)
        self.assertEqual(len(s.calls), 1)
        chat, text = s.calls[0]
        self.assertEqual(chat, A1)
        for j in ("jx-aaaa01", "jx-aaaa02", "jx-aaaa03", "jx-aaaa04"):
            self.assertIn(j, text)
        self.assertIn("следующий шаг по своему плану", text)
        self.assertIn(f'chat="{A1}"', text)
        self.assertIn("exit=1", text)               # a failed job without an Итог line shows its reason
        self.tick(T0 + 9000, s)
        self.assertEqual(len(s.calls), 1, "the same batch is never reported twice")

    def proc(self, pid, started, caller, exit_code=None, ended=None):
        d = Path(os.environ["AIYE_HOST_PROCS_DIR"]) / pid
        d.mkdir(parents=True, exist_ok=True)
        (d / "meta.json").write_text(json.dumps({"proc_id": pid, "host": "local", "command": "python full_suite.py", "started": started,
                                                 "runner_pid": os.getpid(), "caller": caller}), encoding="utf-8")
        if exit_code is not None or ended:
            (d / "exit.json").write_text(json.dumps({"exit": exit_code, "ended": ended}), encoding="utf-8")

    def test_host_process_of_a_chat_wakes_it_when_it_ends_even_without_jobs(self):
        """bug-01MAAV0XNW: the chat lost its exec runtime ("You stopped"); the process it started (p-...) must come back by itself."""
        procs = self.root / "procs"
        with mock.patch.dict(os.environ, {"AIYE_HOST_PROCS_DIR": str(procs)}):
            self.proc("p-abc1234567", T0, {"chat": A1})
            self.proc("p-nocaller001", T0, {})                         # started by someone else: nobody to wake
            s = Sender()
            self.tick(T0 + 900, s)
            self.assertEqual(s.calls, [], "still running: nothing to say")
            self.proc("p-abc1234567", T0, {"chat": A1}, exit_code=0, ended=T0 + 1000)
            self.tick(T0 + 1000 + cf.SETTLE_S + 1, s)
            self.assertEqual(len(s.calls), 1)
            chat, text = s.calls[0]
            self.assertEqual(chat, A1)
            self.assertIn("p-abc1234567", text)
            self.assertIn("executor_proc_read", text)
            self.assertIn("SUCCEEDED", text)
            self.assertNotIn("p-nocaller001", text)
            self.tick(T0 + 9000, s)
            self.assertEqual(len(s.calls), 1, "reported once")

    def test_failed_host_process_is_reported_with_its_exit_code(self):
        procs = self.root / "procs"
        with mock.patch.dict(os.environ, {"AIYE_HOST_PROCS_DIR": str(procs)}):
            self.proc("p-bad9999999", T0, {"chat": A1}, exit_code=3, ended=T0 + 50)
            s = Sender()
            self.tick(T0 + 50 + cf.SETTLE_S + 1, s)
            self.assertEqual(len(s.calls), 1)
            self.assertIn("код выхода 3", s.calls[0][1])

    def test_crash_between_send_and_save_never_resends_the_batch(self):
        self.job("jx-bbbb01", "SUCCEEDED", T0, T0 + 100, chat=A1)

        # the message left, then the process died before saving the result (SystemExit is not caught by tick)
        with mock.patch.object(cf, "_save", wraps=cf._save) as save:
            try:
                cf.tick(self.root, now=T0 + 100 + cf.SETTLE_S + 1, send=lambda c, t: (_ for _ in ()).throw(SystemExit()))
            except SystemExit:
                pass
            self.assertTrue(save.called, "the batch is written ahead before send()")
        s = Sender()
        self.tick(T0 + 9000, s)
        self.assertEqual(s.calls, [], "an unconfirmed batch is not sent again")
        f = json.loads((self.root / "chat-follow" / "follows.json").read_text(encoding="utf-8"))
        rec = next(v for v in (f.get("follows", f)).values() if isinstance(v, dict) and v.get("deliveries"))
        self.assertTrue(rec["deliveries"][-1].get("unconfirmed"))

    def test_new_batch_after_a_wake_is_reported_but_not_sooner_than_min_gap(self):
        self.job("jx-bbbb01", "SUCCEEDED", T0, T0 + 10, chat=A1)
        s = Sender()
        self.tick(T0 + 400, s)
        self.assertEqual(len(s.calls), 1)
        self.job("jx-bbbb02", "SUCCEEDED", T0 + 420, T0 + 430, chat=A1)
        with mock.patch.object(cf, "MIN_GAP_S", 600):       # the gap is off by default (0); the mechanism still works when it is set
            self.tick(T0 + 700, s)
            self.assertEqual(len(s.calls), 1, "min gap between two messages")
            self.tick(T0 + 400 + 600 + 1, s)
        self.assertEqual(len(s.calls), 2)
        self.assertIn("jx-bbbb02", s.calls[1][1])
        self.assertNotIn("jx-bbbb01", s.calls[1][1])

    def test_global_stop_file_and_env_hold_everything(self):
        self.job("jx-cccc01", "SUCCEEDED", T0, T0 + 10, chat=A1)
        s = Sender()
        cf.set_global(self.root, False, "test")
        self.assertIn("skipped", self.tick(T0 + 400, s))
        with mock.patch.dict(os.environ, {"AIYE_CHAT_FOLLOW": "off"}):
            cf.set_global(self.root, True)
            self.assertIn("skipped", self.tick(T0 + 400, s))
        self.assertEqual(s.calls, [])
        self.tick(T0 + 400, s)
        self.assertEqual(len(s.calls), 1)

    def test_owner_stop_holds_the_chat_even_with_new_jobs(self):
        self.job("jx-dddd01", "RUNNING", T0, chat=A1)
        s = Sender()
        self.tick(T0 + 10, s)
        cf.stop(self.root, A1)
        self.job("jx-dddd01", "SUCCEEDED", T0, T0 + 20, chat=A1)
        self.job("jx-dddd02", "SUCCEEDED", T0 + 30, T0 + 40, chat=A1)
        self.tick(T0 + 5000, s)
        self.assertEqual(s.calls, [])

    def test_explicit_follow_and_label_pickup(self):
        self.job("jx-eeee01", "SUCCEEDED", T0, T0 + 10)                    # no chat in caller: only the explicit list finds it
        self.job("jx-eeee02", "SUCCEEDED", T0 + 100, T0 + 110, label="исследователь")
        self.job("jx-eeee03", "SUCCEEDED", T0 - 5000, T0 - 4000, label="исследователь")  # older than the follow: ignored
        r = cf.follow(self.root, f"https://chatgpt.com/c/{C2}", ["jx-eeee01"], label="исследователь", now=T0 + 50)
        self.assertTrue(r["ok"])
        s = Sender()
        self.tick(T0 + 600, s)
        self.assertEqual(len(s.calls), 1)
        self.assertEqual(s.calls[0][0], A2)
        self.assertIn("jx-eeee01", s.calls[0][1])
        self.assertIn("jx-eeee02", s.calls[0][1])
        self.assertNotIn("jx-eeee03", s.calls[0][1])

    def test_failed_send_retries_later_then_gives_up(self):
        self.job("jx-ffff01", "SUCCEEDED", T0, T0 + 10, chat=A1)
        s = Sender({"ok": False, "error": "chat is not open"})
        now = T0 + 400
        self.tick(now, s)
        self.tick(now + 60, s)
        self.assertEqual(len(s.calls), 1, "waits RETRY_S after a failure")
        for i in range(1, cf.MAX_ATTEMPTS):
            self.tick(now + i * (cf.RETRY_S + 1), s)
        self.assertEqual(len(s.calls), cf.MAX_ATTEMPTS)
        f = cf.list_follows(self.root)["follows"][0]
        self.assertIn("gave_up", f["deliveries"][-1])
        self.tick(now + 100 * cf.RETRY_S, s)
        self.assertEqual(len(s.calls), cf.MAX_ATTEMPTS)

    def test_daily_cap_and_wake_budget(self):
        s = Sender()
        with mock.patch.object(cf, "MIN_GAP_S", 0), mock.patch.object(cf, "MAX_WAKES", 2):
            for i in range(3):
                t = T0 + i * 1000
                self.job(f"jx-9999{i:02d}", "SUCCEEDED", t, t + 1, chat=A1)
                self.tick(t + 500, s)
        self.assertEqual(len(s.calls), 2)
        f = cf.list_follows(self.root)["follows"][0]
        self.assertEqual(f["status"], "STOPPED")
        self.assertIn("budget", f["stop_reason"])

    def test_the_own_caps_are_raised(self):
        """Owner 2026-12-22 (audit H22/K16): 12 wakes / 20 a day stopped the follow's work without his command."""
        self.assertEqual(cf.MAX_WAKES, 50)
        self.assertEqual(cf.DAILY_CAP, 100)

    def test_bad_chat_or_job_ids_refused(self):
        self.assertFalse(cf.follow(self.root, "https://chatgpt.com/")["ok"])
        self.assertFalse(cf.follow(self.root, A1, ["rm -rf"])["ok"])

    def test_long_batches_are_cut_to_max_text(self):
        rows = [{"job_id": f"jx-{i:06x}", "state": "SUCCEEDED", "summary": "x" * 400} for i in range(40)]
        text = cf.compose(A1, rows)
        self.assertLessEqual(len(text), cf.MAX_TEXT)
        self.assertIn("следующий шаг", text)


class CallerChatTest(unittest.TestCase):
    def test_facade_pulls_chat_link_and_puts_it_into_job_caller(self):
        cmd = {"tool": "executor_submit", "arguments": {"prompt": "x", "chat": f"https://chatgpt.com/c/{C1}", "project": "TRM"}}
        self.assertEqual(rd.pull_caller(cmd), ("TRM", ""))
        self.assertNotIn("chat", cmd["arguments"])
        self.assertEqual(rd.pull_chat(cmd), A1)
        with mock.patch.dict(os.environ, {"AIYE_CALLER_CHAT": A1, "AIYE_CALLER_CHANNEL": "chatgpt"}, clear=False):
            self.assertEqual(callerinfo.capture(cwd="C:/x")["chat"], A1)
        with mock.patch.dict(os.environ, {"AIYE_CALLER_CHAT": "evil; rm", "AIYE_CALLER_CHANNEL": "chatgpt"}, clear=False):
            self.assertNotIn("chat", callerinfo.capture(cwd="C:/x"))
        self.assertEqual(callerinfo.clean({"chat": A1, "channel": "chatgpt"})["chat"], A1)
        self.assertNotIn("chat", callerinfo.clean({"chat": "nope", "channel": "chatgpt"}) or {})

    def test_no_chat_means_nothing_changes(self):
        cmd = {"tool": "executor_submit", "arguments": {"prompt": "x"}}
        rd.pull_caller(cmd)
        self.assertEqual(rd.pull_chat(cmd), "")


if __name__ == "__main__":
    unittest.main()
