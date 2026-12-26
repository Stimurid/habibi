"""Offline acceptance for Codex app-server quota polling."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import io
import os
import sys
import shutil
import subprocess
import uuid
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "limits-reader"))
sys.path.insert(0, str(HERE.parents[1] / "packages" / "llm_shell" / "src"))
import codex_usage_probe as probe
import limits_collect
from aorus_llm import budget, collectors


class CodexFreshTests(unittest.TestCase):
    def setUp(self):
        self.root = HERE / ("codex-fresh-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.clock = datetime(2026, 10, 16, 0, tzinfo=timezone.utc)
        self.reset = int((self.clock + timedelta(hours=6)).timestamp())
        self.ledger = patch.object(budget, "BUDGET_DIR", self.root / "ledger")
        self.ledger.start()
        self.addCleanup(self.ledger.stop)

    def payload(self, used=12):
        return {"rateLimits": {"primary": {"usedPercent": used, "windowDurationMins": 300,
                                          "resetsAt": self.reset},
                               "secondary": {"usedPercent": 8, "windowDurationMins": 10080,
                                             "resetsAt": self.reset}}}

    def test_two_accounts_get_separate_fresh_windows(self):
        seen = []
        def fake_read(key):
            seen.append(key)
            return self.payload(12 if key == "codex" else 27), self.clock.isoformat()
        with patch.object(probe, "read", side_effect=fake_read):
            first = limits_collect.collect_codex_accounts("codex")()
            second = limits_collect.collect_codex_accounts("codex2")()
        self.assertEqual(seen, ["codex", "codex2"])
        self.assertEqual([x["window"] for x in first], [300, 10080])
        self.assertEqual([x["window"] for x in second], [300, 10080])
        self.assertEqual(first[0]["used_fraction"], .12)
        self.assertEqual(second[0]["used_fraction"], .27)
        self.assertTrue(all(x["observed_at"] == self.clock.isoformat() for x in first + second))
        self.assertEqual(len(budget.events("codex")), 2)
        self.assertEqual(len(budget.events("codex2")), 2)

    def test_home_selection_never_uses_inherited_codex_home(self):
        one, two = self.root / "first" / "sessions", self.root / "second" / "sessions"
        with patch.object(collectors, "CODEX_SESSIONS", one), patch.object(collectors, "CODEX2_SESSIONS", two):
            with patch.dict("os.environ", {"CODEX_HOME": str(two.parent)}):
                self.assertEqual(probe.home_for("codex"), one.parent)
                self.assertEqual(probe.home_for("codex2"), two.parent)
        with self.assertRaises(ValueError):
            probe.home_for("other")

    def test_app_server_sends_only_read_requests_with_explicit_home(self):
        one, two = self.root / "first", self.root / "second"
        one.mkdir()
        two.mkdir()
        calls = []
        class Input(io.StringIO):
            def close(self):
                pass
        class Process:
            pid = 1234
            def __init__(self):
                self.stdin = Input()
                self.stdout = io.StringIO(json.dumps({"id": 2, "result": self_result}) + "\n")
            def poll(self):
                return 0
            def wait(self, timeout=None):
                return 0
        self_result = self.payload()
        def start(argv, **kwargs):
            proc = Process()
            calls.append((argv, kwargs["env"]["CODEX_HOME"], proc))
            return proc
        with patch.object(collectors, "CODEX_SESSIONS", one / "sessions"), \
             patch.object(collectors, "CODEX2_SESSIONS", two / "sessions"), \
             patch.object(probe.shutil, "which", return_value="codex.cmd"), \
             patch.object(probe, "_WindowsJob"), \
             patch.object(probe, "_resume_primary_thread"), \
             patch.object(probe.subprocess, "Popen", side_effect=start):
            probe.read("codex")
            probe.read("codex2")
        self.assertEqual([c[1] for c in calls], [str(one), str(two)])
        for argv, _, proc in calls:
            self.assertEqual(argv[1:], ["app-server", "--stdio"])
            methods = [json.loads(line)["method"] for line in proc.stdin.getvalue().splitlines()]
            self.assertEqual(methods, ["initialize", "initialized", "account/rateLimits/read"])

    def test_expired_token_is_classified_without_copying_remote_body(self):
        home = self.root / "home"
        home.mkdir()
        class Input(io.StringIO):
            def close(self):
                pass
        class Process:
            pid = 1234
            stdin = Input()
            stdout = io.StringIO(json.dumps({"id": 2, "error": {"code": -32603,
                "message": "GET usage failed: 401 Unauthorized; token_expired; secret response body"}}) + "\n")
            def poll(self): return 0
            def wait(self, timeout=None): return 0
        with patch.object(probe, "home_for", return_value=home), \
             patch.object(probe.shutil, "which", return_value="codex.cmd"), \
             patch.object(probe.subprocess, "Popen", return_value=Process()), \
             patch.object(probe, "_WindowsJob"), patch.object(probe, "_resume_primary_thread"):
            with self.assertRaises(probe.CodexUsageError) as caught:
                probe.read("codex")
        self.assertEqual(caught.exception.code, "AUTH_EXPIRED")
        self.assertNotIn("secret response body", str(caught.exception))

    def test_expired_token_is_refreshed_by_the_cli_once_and_read_again(self):
        home = self.root / "home"
        home.mkdir()
        sent = []
        class Input(io.StringIO):
            def write(self, text):
                sent.append(json.loads(text))
                return len(text)
            def close(self):
                pass
        def process(lines):
            class Process:
                pid = 1234
                stdin = Input()
                stdout = io.StringIO("".join(json.dumps(x) + "\n" for x in lines))
                def poll(self): return 0
                def wait(self, timeout=None): return 0
            return Process()
        first = process([{"id": 2, "error": {"message": "401 Unauthorized; token_expired"}}])
        second = process([{"id": 3, "result": {}}, {"id": 2, "result": self.payload()}])
        with patch.object(probe, "home_for", return_value=home), \
             patch.object(probe.shutil, "which", return_value="codex.cmd"), \
             patch.object(probe.subprocess, "Popen", side_effect=[first, second]), \
             patch.object(probe, "_WindowsJob"), patch.object(probe, "_resume_primary_thread"):
            result, _ = probe.read("codex")
        self.assertEqual(result, self.payload())
        refresh = [m for m in sent if m.get("method") == "account/read"]
        self.assertEqual(refresh, [{"id": 3, "method": "account/read", "params": {"refreshToken": True}}])

    def test_failed_probe_records_panel_reason_and_keeps_log_fallback(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        with patch.object(probe, "read", side_effect=probe.CodexUsageError("AUTH_EXPIRED", "sign-in expired")), \
             patch.object(collectors, "CODEX_SESSIONS", sessions):
            self.assertEqual(limits_collect.collect_codex_accounts("codex")(), [])
        status = json.loads((budget.BUDGET_DIR / "collector_status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["providers"]["codex"]["code"], "AUTH_EXPIRED")
        self.assertFalse(status["providers"]["codex"]["ok"])

    def test_bucket_and_incomplete_windows_do_not_fake_freshness(self):
        response = self.payload()
        response["rateLimitsByLimitId"] = {"other": self.payload(99)["rateLimits"],
                                           "codex": self.payload(21)["rateLimits"]}
        self.assertEqual(probe.windows(response)[0][1], .21)
        bad = self.payload()
        del bad["rateLimits"]["primary"]["resetsAt"]
        with patch.object(probe, "read", return_value=(bad, self.clock.isoformat())), \
             patch.object(collectors, "collect_codex", return_value=None):
            self.assertEqual(limits_collect.collect_codex_accounts("codex")(), [])
        events = budget.events("codex")
        self.assertEqual([(e["type"], e["reason"]) for e in events],
                         [("observation_void", "incomplete Codex app-server quota snapshot")])
        self.assertEqual(budget._live_observations(events), [])

    def test_missing_weekly_voids_previous_snapshot_before_log_fallback(self):
        earlier = (self.clock - timedelta(minutes=5)).isoformat()
        for minutes in (300, 10080):
            budget.record_observation("codex2", .08, minutes,
                                      datetime.fromtimestamp(self.reset, timezone.utc).isoformat(),
                                      "earlier snapshot", observed_at=earlier)
        partial = self.payload()
        del partial["rateLimits"]["secondary"]
        with patch.object(probe, "read", return_value=(partial, self.clock.isoformat())), \
             patch.object(collectors, "collect_codex", return_value=None):
            self.assertEqual(limits_collect.collect_codex_accounts("codex2")(), [])
        self.assertEqual([e["type"] for e in budget.events("codex2")],
                         ["observation", "observation", "observation_void"])
        self.assertEqual(budget._live_observations(budget.events("codex2")), [])
        self.assertFalse(budget.surplus("codex2", now=self.clock)["eligible"])

    def test_partial_response_cannot_reimport_recent_pre_void_log(self):
        now = datetime.now(timezone.utc)
        old = now - timedelta(minutes=5)
        reset = int((now + timedelta(hours=6)).timestamp())
        sessions = self.root / "sessions"
        sessions.mkdir()
        row = {"timestamp": old.isoformat(), "payload": {"rate_limits": {
            "primary": {"used_percent": 8, "window_minutes": 300, "resets_at": reset},
            "secondary": {"used_percent": 8, "window_minutes": 10080, "resets_at": reset}}}}
        (sessions / "recent.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        partial = self.payload()
        del partial["rateLimits"]["secondary"]
        with patch.object(probe, "read", return_value=(partial, now.isoformat())), \
             patch.object(collectors, "CODEX2_SESSIONS", sessions):
            self.assertEqual(limits_collect.collect_codex_accounts("codex2")(), [])
        self.assertEqual([e["type"] for e in budget.events("codex2")], ["observation_void"])
        self.assertFalse(budget.surplus("codex2", now=now)["eligible"])

    def test_later_failed_poll_keeps_persisted_void_cutoff(self):
        now = datetime.now(timezone.utc)
        old = now - timedelta(minutes=5)
        reset = int((now + timedelta(hours=6)).timestamp())
        sessions = self.root / "sessions"
        sessions.mkdir()
        partial = self.payload()
        del partial["rateLimits"]["secondary"]
        with patch.object(probe, "read", return_value=(partial, now.isoformat())), \
             patch.object(collectors, "CODEX2_SESSIONS", sessions):
            self.assertEqual(limits_collect.collect_codex_accounts("codex2")(), [])
        row = {"timestamp": old.isoformat(), "payload": {"rate_limits": {
            "primary": {"used_percent": 8, "window_minutes": 300, "resets_at": reset},
            "secondary": {"used_percent": 8, "window_minutes": 10080, "resets_at": reset}}}}
        (sessions / "late.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        with patch.object(probe, "read", side_effect=TimeoutError()), \
             patch.object(collectors, "CODEX2_SESSIONS", sessions):
            self.assertEqual(limits_collect.collect_codex_accounts("codex2")(), [])
        self.assertEqual([e["type"] for e in budget.events("codex2")], ["observation_void"])
        self.assertFalse(budget.surplus("codex2", now=now)["eligible"])

    def test_weekly_only_primary_is_valid(self):
        weekly = {"rateLimits": {"primary": {"usedPercent": 12,
                   "windowDurationMins": 10080, "resetsAt": self.reset}}}
        self.assertEqual([w[0] for w in probe.windows(weekly)], [10080])
        with patch.object(probe, "read", return_value=(weekly, self.clock.isoformat())):
            result = limits_collect.collect_codex_accounts("codex")()
        self.assertEqual([w["window"] for w in result], [10080])
        self.assertEqual([e["type"] for e in budget.events("codex")],
                         ["observation_void", "observation"])

    def test_weekly_only_response_retires_earlier_five_hour_window(self):
        earlier = (self.clock - timedelta(minutes=5)).isoformat()
        weekly = {"rateLimits": {"primary": {"usedPercent": 8,
                   "windowDurationMins": 10080, "resetsAt": self.reset}}}
        with patch.dict(os.environ, {"AIYE_SURPLUS": "on", "AIYE_SURPLUS_PROVIDERS": "codex2"}), \
             patch.object(probe, "read", side_effect=[
                 (self.payload(8), earlier), (weekly, self.clock.isoformat())]):
            first = limits_collect.collect_codex_accounts("codex2")()
            self.assertEqual([w["window"] for w in first], [300, 10080])
            self.assertTrue(budget.surplus("codex2", now=self.clock)["eligible"])
            second = limits_collect.collect_codex_accounts("codex2")()
            self.assertEqual([w["window"] for w in second], [10080])
            self.assertFalse(budget.surplus("codex2", now=self.clock)["eligible"])
        events = budget.events("codex2")
        self.assertEqual([e["type"] for e in events],
                         ["observation", "observation", "observation_void", "observation"])
        self.assertEqual([e["window"] for e in budget._live_observations(events)], [10080])

    def test_taskkill_timeout_does_not_hide_response_and_retries_tree(self):
        home = self.root / "home"
        home.mkdir()
        class Input(io.StringIO):
            def close(self):
                pass
        class Process:
            pid = 1234
            stdin = Input()
            stdout = io.StringIO(json.dumps({"id": 2, "result": self.payload()}) + "\n")
            def poll(self):
                return None
            def wait(self, timeout=None):
                return 0
            def kill(self):
                self.killed = True
        proc = Process()
        child = type("Child", (), {"alive": True})()
        class Job:
            def __init__(self, launcher):
                self.launcher = launcher
            def close(self):
                # Model KILL_ON_JOB_CLOSE: the child dies even though the
                # launcher remains visible and both taskkill calls hang.
                child.alive = False
        attempts = [subprocess.TimeoutExpired("taskkill", 5),
                    subprocess.TimeoutExpired("taskkill", 5)]
        with patch.object(probe, "home_for", return_value=home), \
             patch.object(probe.shutil, "which", return_value="codex.cmd"), \
             patch.object(probe.subprocess, "Popen", return_value=proc), \
             patch.object(probe, "_WindowsJob", Job), \
             patch.object(probe, "_resume_primary_thread"), \
             patch.object(probe.os, "name", "nt"), \
             patch.object(probe.subprocess, "run", side_effect=attempts) as taskkill:
            result, _ = probe.read("codex2")
        self.assertEqual(result, self.payload())
        self.assertEqual(taskkill.call_count, 2)
        self.assertEqual(taskkill.call_args.args[0], ["taskkill", "/PID", "1234", "/T", "/F"])
        self.assertTrue(proc.killed)
        self.assertFalse(child.alive)

    def test_failed_job_assignment_always_kills_and_waits_after_taskkill_timeout(self):
        home = self.root / "home"
        home.mkdir()
        proc = type("Process", (), {"pid": 1234, "stdin": io.StringIO(),
                   "poll": lambda self: None, "kill": lambda self: setattr(self, "killed", True),
                   "wait": lambda self, timeout=None: setattr(self, "waited", True)})()
        with patch.object(probe, "home_for", return_value=home), \
             patch.object(probe.shutil, "which", return_value="codex.cmd"), \
             patch.object(probe.subprocess, "Popen", return_value=proc) as start, \
             patch.object(probe, "_WindowsJob", side_effect=OSError("assignment failed")), \
             patch.object(probe, "_resume_primary_thread") as resume, \
             patch.object(probe.os, "name", "nt"), \
             patch.object(probe.subprocess, "run", side_effect=subprocess.TimeoutExpired("taskkill", 5)) as taskkill:
            with self.assertRaisesRegex(OSError, "assignment failed"):
                probe.read("codex")
        self.assertTrue(start.call_args.kwargs["creationflags"] & probe.CREATE_SUSPENDED)
        resume.assert_not_called()
        self.assertEqual(taskkill.call_count, 2)
        self.assertTrue(proc.killed)
        self.assertTrue(proc.waited)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object integration")
    def test_job_close_terminates_real_descendant_after_launcher_survives(self):
        import ctypes
        marker = self.root / "launcher-started"
        launcher_code = (
            "import pathlib,subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(15)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); "
            "print(p.pid,flush=True); time.sleep(15)"
        )
        launcher = subprocess.Popen([sys.executable, "-c", launcher_code, str(marker)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    text=True, creationflags=probe.NO_WINDOW | probe.CREATE_SUSPENDED)
        job = None
        child_handle = None
        try:
            self.assertFalse(marker.exists())  # No instruction ran before job assignment.
            job = probe._WindowsJob(launcher)
            probe._resume_primary_thread(launcher.pid)
            child_pid = int(launcher.stdout.readline().strip())
            self.assertEqual(marker.read_text(), str(child_pid))
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = ctypes.c_void_p
            kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            child_handle = kernel.OpenProcess(0x00100000, False, child_pid)  # SYNCHRONIZE
            self.assertTrue(child_handle)
            job.close()
            job = None
            self.assertEqual(kernel.WaitForSingleObject(child_handle, 5000), 0)
        finally:
            if child_handle:
                kernel.CloseHandle(child_handle)
            if job is not None:
                job.close()
            if launcher.poll() is None:
                launcher.kill()
            launcher.wait(timeout=5)

    def test_failed_probe_keeps_old_log_timestamp(self):
        old = self.clock - timedelta(hours=3)
        sessions = self.root / "sessions"
        sessions.mkdir()
        row = {"timestamp": old.isoformat(), "payload": {"rate_limits": {
            "primary": {"used_percent": 10, "window_minutes": 10080, "resets_at": self.reset}}}}
        (sessions / "old.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        with patch.object(probe, "read", side_effect=TimeoutError()), \
             patch.object(collectors, "CODEX_SESSIONS", sessions):
            result = limits_collect.collect_codex_accounts("codex")()
        self.assertEqual(result[0]["observed_at"], old.isoformat(timespec="seconds"))


if __name__ == "__main__":
    unittest.main()
