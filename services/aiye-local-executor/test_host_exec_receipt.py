"""host_exec returns a call_id and its receipt can be recovered after a lost reply (host_exec_recent)."""
import test_support  # noqa: F401
import json, tempfile, unittest
from pathlib import Path
from unittest import mock
import host_relay_hub_tools as H


class ReceiptTests(unittest.TestCase):
    def test_done_and_started_no_result(self):
        with tempfile.TemporaryDirectory() as d:
            audit = Path(d) / "a.jsonl"
            with mock.patch.object(H, "AUDIT_PATH", audit), \
                 mock.patch.object(H, "_full_host", return_value=({"os": "windows"}, None)), \
                 mock.patch.object(H, "guard_refusal", return_value=None), \
                 mock.patch.object(H, "_exec", return_value=(0, "hello\n")):
                r = H.host_exec("aorustim", "echo hello")
                self.assertTrue(r["call_id"].startswith("hx-"))
                got = H.host_exec_recent("aorustim", 5, r["call_id"])["calls"][0]
                self.assertEqual((got["status"], got["exit"], got["output_tail"]), ("DONE", 0, "hello\n"))
                with audit.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"op": "exec_start", "host": "aorustim", "call_id": "hx-lost", "cmd": "x"}) + "\n")
                with audit.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"op": "exec_start", "host": "aorustim", "call_id": "hx-old", "cmd": "x",
                                        "t": "2020-01-01T00:00:00+0300", "timeout_s": 10}) + "\n")
                got = H.host_exec_recent("aorustim", 5, "hx-old")["calls"][0]
                self.assertEqual((got["status"], got["terminal"]), ("LOST", True))
                got = H.host_exec_recent("aorustim", 5, "hx-lost")["calls"][0]
                self.assertEqual((got["status"], got["terminal"]), ("RUNNING", False))  # fresh start: grace period


class StartIdentityTests(unittest.TestCase):
    """GIM-46 section 2: a dispatcher that fails AFTER the start must still leave the chat a way to its call."""

    def test_failure_after_start_keeps_call_id_and_command_fingerprint(self):
        with tempfile.TemporaryDirectory() as d:
            audit = Path(d) / "a.jsonl"
            with mock.patch.object(H, "AUDIT_PATH", audit), \
                 mock.patch.object(H, "_full_host", return_value=({"os": "windows"}, None)), \
                 mock.patch.object(H, "guard_refusal", return_value=None), \
                 mock.patch.dict("os.environ", {"AIYE_HOST_EXEC_DETACH": "1"}), \
                 mock.patch.object(H, "_exec_detached", side_effect=NameError("DISPATCH_BUDGET_S")):
                with self.assertRaises(NameError):
                    H.host_exec("aorustim", "echo once")
                started = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(started[-1]["op"], "exec_start")
                self.assertEqual(H.LAST_CALL_ID, started[-1]["call_id"])
                got = H.host_exec_recent("aorustim", 5)["calls"][0]
                self.assertEqual((got["call_id"], got["cmd_sha"]), (H.LAST_CALL_ID, H.cmd_sha("aorustim", "echo once")))


class DetachTests(unittest.TestCase):
    def test_slow_command_returns_running_then_receipt_done(self):
        import time

        def slow(*a, **k):
            time.sleep(2.5)
            return 0, "slow-done\n"

        with tempfile.TemporaryDirectory() as d, mock.patch.object(H, "AUDIT_PATH", Path(d) / "a.jsonl"), \
                mock.patch.object(H, "SOFT_WAIT_S", 1), \
                mock.patch.object(H, "_full_host", return_value=({"os": "windows"}, None)), \
                mock.patch.object(H, "guard_refusal", return_value=None), \
                mock.patch.object(H, "_exec", side_effect=slow):
            t0 = time.time()
            r = H.host_exec("aorustim", "slow")
            self.assertLess(time.time() - t0, 2.2)
            self.assertEqual(r["status"], "RUNNING")
            got = H.host_exec_recent("aorustim", 1, r["call_id"])["calls"][0]
            self.assertEqual((got["status"], got["terminal"]), ("RUNNING", False))
            self.assertIn("max_polls", r)
            self.assertFalse(r["terminal"])
            time.sleep(2.5)
            got = H.host_exec_recent("aorustim", 1, r["call_id"])["calls"][0]
            self.assertEqual((got["status"], got["exit"], got["output_tail"]), ("DONE", 0, "slow-done\n"))


class DetachedWorkerTests(unittest.TestCase):
    """2026-12-18 (second cause): the ChatGPT facade answers from a short-lived process; a host_exec thread died with it."""

    def test_worker_writes_receipt_after_caller_returned_running(self):
        import os, time, sys
        with tempfile.TemporaryDirectory() as d, mock.patch.object(H, "AUDIT_PATH", Path(d) / "a.jsonl"), \
                mock.patch.object(H, "SOFT_WAIT_S", 1), \
                mock.patch.object(H, "_full_host", return_value=({"os": "windows"}, None)), \
                mock.patch.object(H, "guard_refusal", return_value=None), \
                mock.patch.dict(os.environ, {"AIYE_HOST_EXEC_DETACH": "1"}):
            spawned = []

            class FakePopen:  # runs the worker body in a thread of this process, detached from host_exec's own wait
                def __init__(self, argv, **kw):
                    import threading, host_exec_worker
                    spawned.append(argv)

                    def go():
                        with mock.patch.object(H, "_host", return_value={"os": "windows", "transport": "local"}), \
                                mock.patch.object(H, "_exec", side_effect=lambda *a, **k: (time.sleep(2.5), (0, "from-worker\n"))[1]):
                            host_exec_worker.run(Path(argv[-1]))
                    threading.Thread(target=go).start()

            with mock.patch.object(H.subprocess, "Popen", FakePopen):
                t0 = time.time()
                r = H.host_exec("aorustim", "slow", 30)
            self.assertLess(time.time() - t0, 2.2)
            self.assertEqual((r["status"], r["terminal"]), ("RUNNING", False))
            self.assertEqual(len(spawned), 1)
            self.assertIn("host_exec_worker.py", spawned[0][1])
            time.sleep(3)
            got = H.host_exec_recent("aorustim", 1, r["call_id"])["calls"][0]
            self.assertEqual((got["status"], got["exit"], got["output_tail"]), ("DONE", 0, "from-worker\n"))

    def test_worker_start_failure_is_a_terminal_receipt(self):
        import os
        with tempfile.TemporaryDirectory() as d, mock.patch.object(H, "AUDIT_PATH", Path(d) / "a.jsonl"), \
                mock.patch.object(H, "_full_host", return_value=({"os": "windows"}, None)), \
                mock.patch.object(H, "guard_refusal", return_value=None), \
                mock.patch.dict(os.environ, {"AIYE_HOST_EXEC_DETACH": "1"}), \
                mock.patch.object(H.subprocess, "Popen", side_effect=OSError("nope")):
            r = H.host_exec("aorustim", "x")
            self.assertEqual(r["exit"], 70)
            got = H.host_exec_recent("aorustim", 1, r["call_id"])["calls"][0]
            self.assertEqual((got["status"], got["terminal"]), ("DONE", True))


class NeverLoseResultTests(unittest.TestCase):
    """2026-12-18: host_exec stayed STARTED_NO_RESULT for hours: after the timeout the PowerShell parent was killed but a
    grandchild kept the pipe open, subprocess.run blocked, the thread never wrote its receipt."""

    def test_exec_thread_crash_still_writes_terminal_receipt(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(H, "AUDIT_PATH", Path(d) / "a.jsonl"), \
                mock.patch.object(H, "_full_host", return_value=({"os": "windows"}, None)), \
                mock.patch.object(H, "guard_refusal", return_value=None), \
                mock.patch.object(H, "_exec", side_effect=RuntimeError("boom")):
            r = H.host_exec("aorustim", "x")
            got = H.host_exec_recent("aorustim", 1, r["call_id"])["calls"][0]
            self.assertEqual((got["status"], got["terminal"]), ("DONE", True))
            self.assertNotEqual(got["exit"], 0)
            self.assertIn("boom", got["output_tail"])

    def test_timeout_kills_tree_and_returns_in_time(self):
        import sys, time
        code = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);print('child-started',flush=True);time.sleep(30)"
        t0 = time.time()
        c, o = H._run_capture([sys.executable, "-c", code], None, 3, 5000)
        self.assertEqual(c, 124)
        self.assertLess(time.time() - t0, 15)  # old code: blocked ~30 s on the grandchild's pipe
        self.assertIn("timeout after 3s", o)
        self.assertIn("child-started", o)

    def test_normal_run_and_exit_code_and_stdin(self):
        import sys
        self.assertEqual(H._run_capture([sys.executable, "-c", "print('ok')"], None, 20, 100), (0, "ok\n"))
        c, o = H._run_capture([sys.executable, "-c", "import sys;print('o');sys.stderr.write('e');sys.exit(3)"], None, 20, 100)
        self.assertEqual(c, 3)
        self.assertIn("[stderr] e", o)
        self.assertEqual(H._run_capture([sys.executable, "-c", "import sys;print(sys.stdin.read().upper())"], b"abc", 20, 100)[1].strip(), "ABC")
        self.assertEqual(H._run_capture(["definitely-not-a-binary-xyz"], None, 5, 100)[0], 127)

    def test_unknown_call_id_is_terminal_and_long_timeout_allowed(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(H, "AUDIT_PATH", Path(d) / "a.jsonl"):
            got = H.host_exec_recent("aorustim", 1, "hx-nope")["calls"][0]
            self.assertEqual((got["status"], got["terminal"]), ("UNKNOWN", True))
        self.assertGreaterEqual(H.FULL_MAX_TIMEOUT, 300)

    def test_recent_finds_old_call_beyond_4000_lines(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(H, "AUDIT_PATH", Path(d) / "a.jsonl"):
            H._audit({"host": "aorustim", "op": "exec_start", "call_id": "hx-old1", "cmd": "c", "timeout_s": 5})
            H._audit({"host": "aorustim", "op": "exec", "call_id": "hx-old1", "cmd": "c", "code": 0, "s": 1, "tail": "T"})
            for i in range(6000):
                H._audit({"host": "aorustim", "op": "read", "path": "p"})
            got = H.host_exec_recent("aorustim", 1, "hx-old1")["calls"][0]
            self.assertEqual((got["status"], got["output_tail"]), ("DONE", "T"))


if __name__ == "__main__":
    unittest.main()
