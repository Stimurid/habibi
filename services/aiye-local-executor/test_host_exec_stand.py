"""Acceptance stand for the detached host_exec worker (GIM-46 handoff, section 6 item 2; 2026-12-18).

Real processes, real PowerShell on the local host, an isolated audit and spool (AIYE_HOST_RELAY_AUDIT):
1. the caller (stand-in for the facade's dispatcher) is killed right after the worker started and before it answered;
   a NEW caller with the same idempotency_key gets RUNNING (not run again), then REPLAYED; the side effect counter is 1;
2. the same with the caller inside a kill-on-close job object that is TERMINATED (a facade restart that kills its whole
   job): the worker left the job (CREATE_BREAKAWAY_FROM_JOB, the live path) or, in a job that forbids breakaway, was
   started through WMI outside it (the fallback), and in both cases still writes its receipt;
3. a command that outlives timeout_s ends with exit 124 and leaves no process of its tree behind;
4. the spool is empty afterwards (the worker removes its spec; stale .done markers are swept).
Cancellation (before start, while running, after the result) is NOT supported by host_exec: see CANCEL_GAP below.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import host_relay_hub_tools as H

HERE = Path(__file__).resolve().parent
HOST = "aorustim"
# The real interpreter, not the venv launcher: the launcher puts its child in a job of its own, which would hide the job
# of this stand from the caller.
PY = getattr(sys, "_base_executable", "") or sys.executable
CANCEL_GAP = ("host_exec has no cancel: a started call runs to its own timeout_s (tree kill, exit 124); a caller that must stop "
              "it early uses executor_proc_start/executor_proc_stop instead")

CALLER = r"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
go = Path(sys.argv[2])
while not go.exists():
    time.sleep(0.05)
import host_relay_hub_tools as H
r = H.host_exec(sys.argv[3], sys.argv[4], int(sys.argv[5]), sys.argv[6])
time.sleep(float(sys.argv[7]) if len(sys.argv) > 7 else 0)   # > 0: the answer is ready but not delivered yet
print(json.dumps(r))
"""


def _local_host_ok() -> bool:
    h = H._host(HOST)
    return os.name == "nt" and bool(h) and h.get("transport") == "local"


def _job_kill_on_close(breakaway_ok: bool):
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = w.HANDLE
    k.CreateJobObjectW.argtypes = (ctypes.c_void_p, w.LPCWSTR)
    k.SetInformationJobObject.argtypes = (w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD)
    k.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    k.TerminateJobObject.argtypes = (w.HANDLE, w.UINT)
    k.OpenProcess.restype = w.HANDLE
    k.CloseHandle.argtypes = (w.HANDLE,)

    class BASIC(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", w.DWORD), ("c", ctypes.c_size_t),
                    ("d", ctypes.c_size_t), ("e", w.DWORD), ("f", ctypes.c_size_t), ("g", w.DWORD), ("h", w.DWORD)]

    class EXT(ctypes.Structure):
        _fields_ = [("Basic", BASIC), ("Io", ctypes.c_uint64 * 6)] + [(n, ctypes.c_size_t) for n in "ijkl"]
    job = k.CreateJobObjectW(None, None)
    info = EXT()
    info.Basic.LimitFlags = 0x2000 | (0x800 if breakaway_ok else 0)   # KILL_ON_JOB_CLOSE [+ BREAKAWAY_OK]
    assert k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    return k, job


def _pid_alive(pid: int) -> bool:
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
    k.CloseHandle(ctypes.c_void_p(h))
    return code.value == 259                              # STILL_ACTIVE


@unittest.skipUnless(_local_host_ok(), "needs Windows and a local-transport host 'aorustim' in host_relay.json")
class DetachedWorkerStandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.audit = self.dir / "audit.jsonl"
        self.spool = self.dir / "host-exec-spool"
        self.env = {**os.environ, "AIYE_HOST_RELAY_AUDIT": str(self.audit), "AIYE_HOST_EXEC_DETACH": "1",
                    "PYTHONUTF8": "1"}
        p = mock.patch.object(H, "AUDIT_PATH", self.audit)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def caller(self, command: str, timeout_s: int, key: str, hold_s: float = 0,
               who: dict | None = None) -> tuple[subprocess.Popen, Path]:
        go = self.dir / f"go-{uuid.uuid4().hex[:6]}"
        proc = subprocess.Popen([PY, "-c", CALLER, str(HERE), str(go), HOST, command, str(timeout_s), key, str(hold_s)],
                                env={**self.env, **(who or {})}, cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return proc, go

    def records(self, op: str, call_id: str = "") -> list[dict]:
        if not self.audit.exists():
            return []
        rows = [json.loads(x) for x in self.audit.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [r for r in rows if r.get("op") == op and (not call_id or r.get("call_id") == call_id)]

    def wait_for(self, op: str, call_id: str = "", timeout: float = 30) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            got = self.records(op, call_id)
            if got:
                return got[-1]
            time.sleep(0.05)
        self.fail(f"no {op} record for {call_id or 'any call'} within {timeout}s")

    def wait_done(self, call_id: str, timeout: float = 60) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            c = H.host_exec_recent(HOST, 1, call_id)["calls"][0]
            if c["status"] in ("DONE", "LOST"):
                return c
            time.sleep(0.25)
        self.fail(f"{call_id} did not end within {timeout}s")

    def run_again(self, command: str, key: str, timeout_s: int = 30) -> dict:
        proc, go = self.caller(command, timeout_s, key)
        go.touch()
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
        return json.loads(out.decode("utf-8").strip().splitlines()[-1])

    def counter_command(self, counter: Path, seconds: int) -> str:
        return f"Add-Content -LiteralPath '{counter}' -Value x; Start-Sleep -Seconds {seconds}; 'stand-done'"

    def assert_spool_clean(self):
        with mock.patch.object(H, "DONE_MARKER_TTL_S", -1):
            H._sweep_spool(self.spool)
        self.assertEqual(sorted(p.name for p in self.spool.iterdir()) if self.spool.exists() else [], [])

    def test_caller_killed_after_spawn_same_key_never_runs_twice(self):
        counter = self.dir / "counter.txt"
        key = "stand-" + uuid.uuid4().hex[:8]
        command = self.counter_command(counter, 4)
        proc, go = self.caller(command, 30, key)
        go.touch()
        spawn = self.wait_for("exec_spawn")
        proc.kill()                                   # the dispatcher dies after the start and before its answer
        proc.communicate(timeout=10)
        call_id = spawn["call_id"]
        self.assertEqual(call_id, "hk-" + __import__("hashlib").sha1(f"{HOST}|{key}".encode()).hexdigest()[:12])
        again = self.run_again(command, key)           # a new facade process, same key, while the first still runs
        self.assertEqual((again["status"], again["call_id"]), ("RUNNING", call_id))
        done = self.wait_done(call_id)
        self.assertEqual((done["status"], done["exit"]), ("DONE", 0))
        self.assertIn("stand-done", done["output_tail"])
        replay = self.run_again(command, key)
        self.assertEqual((replay["status"], replay["call_id"]), ("REPLAYED", call_id))
        self.assertEqual(counter.read_text(encoding="utf-8").split(), ["x"])     # the side effect happened exactly once
        self.assertEqual(len(self.records("exec_start", call_id)), 1)
        self.assertEqual(self.records("exec_start", call_id)[0]["cmd_sha"], H.cmd_sha(HOST, command))
        self.assert_spool_clean()

    def test_connection_lost_after_done_before_delivery_recovers_by_key_without_rerun(self):
        # GIM-46 21:03 (hx-ec4afb4d13): the receipt was DONE in 3.6 s, the chat aborted the call at 7.6 s and showed nothing
        counter = self.dir / "counter.txt"
        key = "stand-deliver-" + uuid.uuid4().hex[:8]
        command = self.counter_command(counter, 0)
        proc, go = self.caller(command, 30, key, hold_s=60)
        go.touch()
        done_rec = self.wait_for("exec", H.key_call_id(HOST, key))     # result written ...
        proc.kill()                                                     # ... and the delivery never happens
        out, _ = proc.communicate(timeout=10)
        self.assertEqual(out, b"")
        got = H.host_exec_recent(HOST, 1, key)["calls"][0]              # reconnect: look up by the key known in advance
        self.assertEqual((got["call_id"], got["status"], got["exit"]), (done_rec["call_id"], "DONE", 0))
        self.assertIn("stand-done", got["output_tail"])
        replay = self.run_again(command, key)
        self.assertEqual(replay["status"], "REPLAYED")
        self.assertEqual(counter.read_text(encoding="utf-8").split(), ["x"])
        self.assertEqual(len(self.records("exec", got["call_id"])), 1)  # one stored result
        self.assert_spool_clean()

    def test_client_abort_before_done_does_not_cancel_and_the_key_finds_the_result(self):
        # host_exec has no cancel (CANCEL_GAP): a client that goes away before DONE does not stop the command; it ends once
        counter = self.dir / "counter.txt"
        key = "stand-abort-" + uuid.uuid4().hex[:8]
        proc, go = self.caller(self.counter_command(counter, 3), 30, key)
        go.touch()
        self.wait_for("exec_worker", H.key_call_id(HOST, key))
        proc.kill()
        proc.communicate(timeout=10)
        self.assertEqual(self.records("exec", H.key_call_id(HOST, key)), [])     # aborted before the result was written
        first = H.host_exec_recent(HOST, 1, key)["calls"][0]
        self.assertEqual((first["status"], first["terminal"]), ("RUNNING", False))
        done = self.wait_done(first["call_id"])
        self.assertEqual((done["status"], done["exit"]), ("DONE", 0))
        self.assertEqual(counter.read_text(encoding="utf-8").split(), ["x"])
        self.assert_spool_clean()

    # GIM-46 21:08 Projectc (hx-093d4031c0): no idempotency_key, DONE in 1.3 s, the chat dropped the call before the facade
    # answered, so it never learnt the call_id. The chat's own name (hub_call(chat_label=..., project=..., chat=...), or the
    # same keys inside arguments) is written into exec_start before the command runs; recent() then lists this chat's calls.
    PROJECTC = {"AIYE_CALLER_LABEL": "projectc stand", "AIYE_CALLER_PROJECT": "PROJECTC",
                "AIYE_CALLER_CHAT": "chatgpt:stand-projectc"}
    OTHER = {"AIYE_CALLER_LABEL": "other chat", "AIYE_CALLER_PROJECT": "HELM", "AIYE_CALLER_CHAT": "chatgpt:stand-other"}

    def recent_as(self, who: dict, limit: int = 5) -> dict:
        with mock.patch.dict(os.environ, who):
            return H.host_exec_recent(HOST, limit)

    def test_break_after_done_without_key_this_chat_finds_its_one_receipt(self):
        counter = self.dir / "counter.txt"
        noise, ngo = self.caller("'other-chat'", 30, "", who=self.OTHER)       # another chat's call, after ours in time
        proc, go = self.caller(self.counter_command(counter, 0), 30, "", hold_s=60, who=self.PROJECTC)
        go.touch()
        done_rec = self.wait_for("exec")                                       # DONE written, the answer is held ...
        proc.kill()                                                            # ... and never delivered
        self.assertEqual(proc.communicate(timeout=10)[0], b"")
        ngo.touch()
        noise.communicate(timeout=60)
        got = self.recent_as(self.PROJECTC)
        self.assertTrue(got["scope"].startswith("this chat"), got["scope"])
        self.assertEqual([c["call_id"] for c in got["calls"]], [done_rec["call_id"]])
        c = got["calls"][0]
        self.assertEqual((c["status"], c["exit"], c["chat_label"], c["project"]), ("DONE", 0, "projectc stand", "PROJECTC"))
        self.assertIn("stand-done", c["output_tail"])
        self.assertEqual(len(self.records("exec_start", c["call_id"])), 1)    # no second start
        self.assertEqual(len(self.records("exec", c["call_id"])), 1)          # one receipt
        self.assertEqual(counter.read_text(encoding="utf-8").split(), ["x"])
        self.assertNotIn(c["call_id"], [x["call_id"] for x in self.recent_as(self.OTHER)["calls"]])
        self.assert_spool_clean()

    def test_break_before_done_without_key_worker_stays_alive_and_this_chat_finds_it(self):
        counter = self.dir / "counter.txt"
        proc, go = self.caller(self.counter_command(counter, 4), 30, "", who=self.PROJECTC)
        go.touch()
        worker = self.wait_for("exec_worker")
        proc.kill()                                                            # the chat's turn is cut before DONE
        proc.communicate(timeout=10)
        call_id = worker["call_id"]
        self.assertEqual(self.records("exec", call_id), [])
        self.assertTrue(_pid_alive(worker["pid"]), "the worker died with its caller")
        first = self.recent_as(self.PROJECTC)["calls"][0]
        self.assertEqual((first["call_id"], first["status"], first["terminal"]), (call_id, "RUNNING", False))
        done = self.wait_done(call_id)
        self.assertEqual((done["status"], done["exit"]), ("DONE", 0))
        again = self.recent_as(self.PROJECTC)["calls"]
        self.assertEqual([(c["call_id"], c["status"]) for c in again], [(call_id, "DONE")])
        self.assertEqual(len(self.records("exec_start")), 1)                   # nothing started a second time
        self.assertEqual(counter.read_text(encoding="utf-8").split(), ["x"])
        self.assert_spool_clean()

    def test_worker_outlives_a_terminated_kill_on_close_job_of_its_caller(self):
        self.job_case(breakaway_ok=True, spawn_prefix="breakaway")

    def test_job_without_breakaway_starts_the_worker_through_wmi_and_it_survives(self):
        # the fallback path: CREATE_BREAKAWAY_FROM_JOB is refused (winerror 5); before 2026-12-18 the worker then stayed in
        # the caller's job and died with it, leaving the call RUNNING -> LOST with its side effect done and no receipt
        self.job_case(breakaway_ok=False, spawn_prefix="wmi(")

    def job_case(self, breakaway_ok: bool, spawn_prefix: str):
        counter = self.dir / "counter.txt"
        key = "stand-job-" + uuid.uuid4().hex[:8]
        k, job = _job_kill_on_close(breakaway_ok=breakaway_ok)
        try:
            proc, go = self.caller(self.counter_command(counter, 3), 30, key)
            self.assertTrue(k.AssignProcessToJobObject(job, int(proc._handle)))
            go.touch()
            spawn = self.wait_for("exec_spawn")
            self.assertTrue(spawn["spawn"].startswith(spawn_prefix), spawn["spawn"])
            k.TerminateJobObject(job, 1)               # the whole job of the caller goes, as with a facade restart
            proc.communicate(timeout=10)
        finally:
            k.CloseHandle(job)
        done = self.wait_done(spawn["call_id"])
        self.assertEqual((done["status"], done["exit"]), ("DONE", 0))
        self.assertEqual(counter.read_text(encoding="utf-8").split(), ["x"])
        self.assert_spool_clean()

    def test_timeout_124_leaves_no_process_of_the_tree(self):
        marker = "stand-orphan-" + uuid.uuid4().hex[:8]
        # a grandchild that would outlive the command if only the top process were killed
        command = (f"$p = Start-Process -PassThru -WindowStyle Hidden powershell -ArgumentList "
                   f"'-NoProfile','-Command','Start-Sleep -Seconds 120 # {marker}'; Start-Sleep -Seconds 120")
        r = self.run_again(command, "", timeout_s=4)   # no key: hx- id, answered RUNNING within the budget
        call_id = r["call_id"]
        self.assertTrue(call_id.startswith("hx-"))
        done = self.wait_done(call_id, timeout=60) if r.get("status") == "RUNNING" else {"status": "DONE", "exit": r["exit"]}
        self.assertEqual((done["status"], done["exit"]), ("DONE", 124))
        time.sleep(1)
        left = subprocess.run(["powershell", "-NoProfile", "-Command",
                               f"@(Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{marker}*' -and "
                               f"$_.Name -eq 'powershell.exe' -and $_.CommandLine -notlike '*Get-CimInstance*' }}).Count"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(left.stdout.strip(), "0", "a process of the timed-out tree is still alive")
        self.assert_spool_clean()


if __name__ == "__main__":
    unittest.main()
