"""host_procs: start -> read since -> exit; interactive stdin; stop; ttl; guard; limits. Real detached runners on AORUS (host aorustim)."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import os
import shutil
import tempfile
import time
import unittest

import host_procs as hp
import host_relay_hub_tools as hr


def wait_for(pred, timeout=40.0, step=0.4):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


class HostProcsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hostprocs-test-")
        os.environ["AIYE_HOST_PROCS_DIR"] = self.tmp
        self._audit = hr.AUDIT_PATH
        hr.AUDIT_PATH = hp.Path(self.tmp) / "audit.jsonl"
        self.started: list[str] = []
        # Production lanes are 32/8 (owner raised them); tests that start REAL processes to fill a lane use 4/2, otherwise
        # they spawn 32 sleeping PowerShells and the module hits the 300 s runner limit (sleepwalk FIX_FAILED 2026-12-20).
        self._limits = (hp.MAX_CONCURRENT, hp.MAX_DIAG)
        hp.MAX_CONCURRENT, hp.MAX_DIAG = 4, 2

    def tearDown(self):
        hp.MAX_CONCURRENT, hp.MAX_DIAG = self._limits
        for pid in self.started:
            hp.proc_stop(pid)
        hr.AUDIT_PATH = self._audit
        os.environ.pop("AIYE_HOST_PROCS_DIR", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, command, **kw):
        r = hp.proc_start("aorustim", command, **kw)
        self.assertTrue(r["ok"], r)
        self.started.append(r["proc_id"])
        return r["proc_id"]

    def test_native_runner_liveness(self):
        import subprocess
        self.assertTrue(hp._alive(os.getpid()))
        with subprocess.Popen([hp.sys.executable, "-c", "pass"]) as proc:
            proc.wait(timeout=15)
            self.assertFalse(hp._alive(proc.pid))

    def test_observe_outside_saturated_lanes(self):
        from unittest.mock import patch
        self.assertEqual(self._limits, (32, 8))
        with patch.object(hp, "_launch") as launch, patch.object(hp, "_alive", return_value=True), \
                patch.object(hp, "MAX_CONCURRENT", 32), patch.object(hp, "MAX_DIAG", 8):
            for lane, limit in (("work", 32), ("diag", 8)):
                for _ in range(limit):
                    item = hp.proc_start("aorustim", "'noop'", lane=lane, queue=False)
                    self.assertEqual(item["state"], "running")
                denied = hp.proc_start("aorustim", "'noop'", lane=lane, queue=False)
                self.assertEqual(denied["reason"], "lane_full")
            pid = item["proc_id"]
            (hp._pdir(pid) / "out.log").write_bytes(b"hello")
            w = hp.proc_start("aorustim", pid, lane="observe")
            self.assertEqual(w["quota_cost"], 0)
            watch = w["proc_id"]
            self.assertEqual(hp.proc_read(watch, 2)["output"], "llo")
            self.assertEqual(hp.proc_list()["running"], 40)
            self.assertEqual(launch.call_count, 40)
            self.assertFalse(hp.proc_start("aorustim", "'noop'", lane="observe")["ok"])
            self.assertFalse(hp.proc_start("aorustim", pid, lane="observe", interactive=True)["ok"])
            self.assertFalse(hp.proc_stop(watch)["ok"])
            self.assertFalse(hp.proc_extend(watch)["ok"])
            self.assertFalse(hp.proc_send(watch, "hello")["ok"])

    def test_start_read_since_exit(self):
        pid = self.start("'one'; Start-Sleep 2; 'two'; exit 3")
        first = wait_for(lambda: (r := hp.proc_read(pid, 0))["output"] and r)
        self.assertIn("one", first["output"])
        nxt = first["next_offset"]
        done = wait_for(lambda: not (r := hp.proc_read(pid, nxt))["running"] and r)
        self.assertIsNotNone(done)
        self.assertIn("two", done["output"])
        self.assertNotIn("one", done["output"])              # `since` really skips what was already read
        self.assertEqual(done["exit"], 3)
        self.assertEqual(done["reason"], "finished")

    def test_interactive_echo(self):
        pid = self.start("while(($l=[Console]::In.ReadLine()) -ne $null){ 'echo:'+$l }", interactive=True)
        self.assertTrue(hp.proc_send(pid, "hello")["ok"])
        r = wait_for(lambda: "echo:hello" in (x := hp.proc_read(pid, 0))["output"] and x)
        self.assertIsNotNone(r)
        self.assertTrue(r["running"])
        self.assertTrue(hp.proc_send(pid, "second")["ok"])
        self.assertTrue(wait_for(lambda: "echo:second" in hp.proc_read(pid, 0)["output"]))

    def test_send_needs_interactive(self):
        pid = self.start("Start-Sleep 30")
        self.assertFalse(hp.proc_send(pid, "x")["ok"])

    def test_stop(self):
        pid = self.start("Start-Sleep 300")
        self.assertTrue(wait_for(lambda: hp.proc_read(pid, 0)["running"]))
        r = hp.proc_stop(pid)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["state"], "exited")
        self.assertEqual(r["reason"], "stopped")

    def test_ttl_expires(self):
        pid = self.start("Start-Sleep 300")
        d = hp.state_dir() / pid
        (d / "deadline").write_text(str(time.time() + 1))
        r = wait_for(lambda: not (x := hp.proc_read(pid, 0))["running"] and x)
        self.assertIsNotNone(r)
        self.assertEqual(r["reason"], "ttl expired")

    def test_extend(self):
        pid = self.start("Start-Sleep 300", ttl_s=60)
        r = hp.proc_extend(pid, 3600)
        self.assertTrue(r["ok"])
        self.assertGreater(r["expires_in_s"], 3000)

    def test_guard_refuses_new_project_dir(self):
        r = hp.proc_start("aorustim", r"mkdir C:\projects\hostprocs-guard-test-newproj")
        self.assertFalse(r.get("ok"))
        self.assertEqual(r.get("rule"), "ONE_PROJECT_ONE_DIR")
        self.assertEqual(hp.proc_list()["processes"], [])

    def test_guard_on_stdin(self):
        pid = self.start("while(($l=[Console]::In.ReadLine()) -ne $null){ 'echo:'+$l }", interactive=True)
        r = hp.proc_send(pid, r"mkdir C:\projects\hostprocs-guard-test-newproj")
        self.assertFalse(r.get("ok"))
        self.assertEqual(r.get("rule"), "ONE_PROJECT_ONE_DIR")

    def test_unknown_host_and_proc(self):
        self.assertFalse(hp.proc_start("nohost", "x")["ok"])
        self.assertFalse(hp.proc_read("p-nonexistent")["ok"])
        self.assertFalse(hp.proc_read("../x")["ok"])

    def test_concurrency_limit_without_queue(self):
        for _ in range(hp.MAX_CONCURRENT):
            self.start("Start-Sleep 60")
        r = hp.proc_start("aorustim", "Start-Sleep 60", queue=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "lane_full")
        self.assertIn("too many", r["error"])

    def test_full_work_lane_queues_then_admits_once_and_diag_is_not_blocked(self):
        # ГИМ-46 acceptance: four places held (as by runs waiting for the GPU), a fifth start must not be refused,
        # a short diagnostic must still run, and the queued one starts exactly once when a place frees
        held = [self.start("Start-Sleep 120") for _ in range(hp.MAX_CONCURRENT)]
        q = hp.proc_start("aorustim", "'queued-ran'", queue_wait_s=120)
        self.assertTrue(q["ok"], q)
        self.started.append(q["proc_id"])
        self.assertEqual((q["state"], q["queue_position"]), ("queued", 1))
        r = hp.proc_read(q["proc_id"], 0)
        self.assertTrue(r["running"])                       # not finished: a client polling until running=false keeps polling
        self.assertEqual(r["state"], "queued")
        diag = hp.proc_start("aorustim", "'diag-ok'", lane="diag", ttl_s=3600)
        self.assertTrue(diag["ok"], diag)
        self.started.append(diag["proc_id"])
        self.assertEqual(diag["state"], "running")
        self.assertEqual(diag["expires_in_s"], hp.DIAG_MAX_TTL)
        self.assertTrue(wait_for(lambda: "diag-ok" in hp.proc_read(diag["proc_id"], 0)["output"]))
        self.assertTrue(hp.proc_stop(held[0])["ok"])        # stopping is never blocked by the queue
        done = wait_for(lambda: (x := hp.proc_read(q["proc_id"], 0))["state"] == "exited" and x)
        self.assertIsNotNone(done)
        self.assertEqual(done["output"].count("queued-ran"), 1)
        self.assertEqual(done["exit"], 0)
        admits = [l for l in hr.AUDIT_PATH.read_text(encoding="utf-8").splitlines() if '"proc_admit"' in l and q["proc_id"] in l]
        self.assertEqual(len(admits), 1)

    def test_fifo_no_overtaking(self):
        for _ in range(hp.MAX_CONCURRENT):
            self.start("Start-Sleep 120")
        a = hp.proc_start("aorustim", "'a'"); self.started.append(a["proc_id"])
        time.sleep(0.05)
        b = hp.proc_start("aorustim", "'b'"); self.started.append(b["proc_id"])
        self.assertEqual((a["queue_position"], b["queue_position"]), (1, 2))

    def test_cancel_queued_never_runs(self):
        for _ in range(hp.MAX_CONCURRENT):
            self.start("Start-Sleep 120")
        q = hp.proc_start("aorustim", "'must-not-run'")
        self.started.append(q["proc_id"])
        r = hp.proc_stop(q["proc_id"])
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["state"], r["reason"]), ("exited", "cancelled before start"))
        self.assertNotIn("runner_pid", hp._jread(hp.state_dir() / q["proc_id"] / "meta.json"))

    def test_queue_timeout_is_terminal(self):
        for _ in range(hp.MAX_CONCURRENT):
            self.start("Start-Sleep 120")
        q = hp.proc_start("aorustim", "'late'", queue_wait_s=0)
        self.started.append(q["proc_id"])
        time.sleep(0.1)
        r = hp.proc_read(q["proc_id"], 0)
        self.assertEqual((r["state"], r["running"], r["reason"]), ("exited", False, "queue timeout"))

    def test_diag_lane_refuses_interactive(self):
        self.assertFalse(hp.proc_start("aorustim", "x", interactive=True, lane="diag")["ok"])

    def test_gc_removes_old_finished_only(self):
        done = self.start("'x'")
        run = self.start("Start-Sleep 60")
        wait_for(lambda: not hp.proc_read(done, 0)["running"])
        ex = hp.state_dir() / done / "exit.json"
        data = hp._jread(ex)
        data["ended"] = time.time() - hp.KEEP_FINISHED_S - 10
        hp._jwrite(ex, data)
        removed = hp.gc()
        self.assertIn(done, removed)
        self.assertNotIn(run, removed)

    def test_no_text_in_audit(self):
        pid = self.start("while(($l=[Console]::In.ReadLine()) -ne $null){ 'echo:'+$l }", interactive=True)
        hp.proc_send(pid, "TOPSECRETWORD")
        self.assertNotIn("TOPSECRETWORD", hr.AUDIT_PATH.read_text(encoding="utf-8"))

    def test_the_default_ttl_is_six_hours(self):
        """Owner 2026-12-22 (audit H6/K15): the default TTL was 2 h and killed long commands without his command."""
        self.assertEqual(hp.DEFAULT_TTL, 21600)
        self.assertEqual(hp.MAX_TTL, 21600)
        self.assertEqual(hp.MAX_TOTAL_LIFETIME, 86400)

    def test_a_process_started_without_a_ttl_lives_six_hours(self):
        r = hp.proc_start("aorustim", "Start-Sleep 300")
        self.assertTrue(r["ok"], r)
        self.started.append(r["proc_id"])
        self.assertEqual(r["expires_in_s"], hp.DEFAULT_TTL)

    def test_the_docstring_agrees_with_the_limits(self):
        doc = hp.__doc__ or ""
        self.assertIn("ttl 6 h by default", doc)
        self.assertIn("32 concurrent processes", doc)
        self.assertNotIn("ttl 2 h by default", doc)


if __name__ == "__main__":
    unittest.main()
