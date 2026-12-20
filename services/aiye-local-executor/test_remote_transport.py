import test_support  # noqa: F401  (must be the first statement: hermetic AIYE_* test environment)

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import remote_host
import remote_transport as rt
import executor as ex


class FakeSsh:
    def __init__(self, states=None, fail=False): self.states, self.fail, self.commands = list(states or []), fail, []
    def run(self, cfg, ip, command, timeout=5):
        self.commands.append(command)
        if self.fail and "status.json" in command: raise ConnectionError("gone")
        if "status.json" in command:
            state = self.states.pop(0) if self.states else {"state": "SUCCEEDED", "exit_code": 0, "pid": 42, "reason": "exit=0"}
            return subprocess.CompletedProcess([], 0, json.dumps(state), "")
        return subprocess.CompletedProcess([], 0, "", "")
    def copy_to(self, cfg, ip, local, remote, timeout=15): pass
    def copy_from(self, cfg, ip, remote, local, timeout=15): Path(local).write_text("remote output", encoding="utf-8")


class RemoteTransportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.folder = self.root / "jobs" / "jx-aaaaaaaaaaaa"; self.folder.mkdir(parents=True)
        (self.folder / "prompt.txt").write_text("hello", encoding="utf-8"); remote_host.load_hosts(self.root)
    def tearDown(self): self.tmp.cleanup()
    def launch(self, fake, reconnect=0, seconds=1):
        tr = rt.SshTransport(self.root, "lenovo", ssh=fake, reconnect_seconds=reconnect, poll_seconds=0)
        with mock.patch.object(remote_host, "status", return_value={"ready": True, "ip": "10.0.0.2", "reason": "ok"}):
            return tr.launch(argv=[], feed=b"embedded", workdir=self.root, folder=self.folder, max_seconds=seconds,
                             env={}, on_start=lambda pid: None, stop_tree=lambda pid: None, agent="codex")
    def test_success_copies_logs(self):
        result = self.launch(FakeSsh([{"state": "SUCCEEDED", "exit_code": 0, "pid": 42, "reason": "exit=0"}]))
        self.assertEqual("SUCCEEDED", result.status); self.assertEqual("remote output", (self.folder / "stdout.log").read_text())
    def test_remote_timeout(self):
        self.assertEqual("TIMED_OUT", self.launch(FakeSsh([{"state": "TIMED_OUT", "pid": 42, "reason": "limit"}])).status)
    def test_cancel_is_forwarded(self):
        (self.folder / "cancel.request").write_text("now")
        fake = FakeSsh([{"state": "CANCELLED", "pid": 42, "reason": "cancel"}])
        self.assertEqual("CANCELLED", self.launch(fake).status); self.assertTrue(any("cancel.request" in c for c in fake.commands))
    def test_disconnect_becomes_interrupted(self): self.assertEqual("INTERRUPTED", self.launch(FakeSsh(fail=True)).status)
    def test_local_transport_still_runs_popen(self):
        interpreter = r"C:\Program Files\Talon\python.exe" if sys.executable.lower().endswith(r"talon\venv\3.11\scripts\python.exe") else sys.executable
        result = rt.launch_process(rt.LocalTransport(), argv=[interpreter, "-c", "print('ok')"], feed=None,
                                   workdir=self.root, folder=self.folder, max_seconds=5, env=os.environ.copy(),
                                   on_start=lambda pid: None, stop_tree=lambda pid: None)
        self.assertEqual("SUCCEEDED", result.status); self.assertIn("ok", (self.folder / "stdout.log").read_text())
    def test_remote_commands_are_read_only(self):
        self.assertIn("read-only", rt.remote_command("codex", "", r"D:\w")[0])
        self.assertIn("plan", rt.remote_command("claude", "", r"D:\w")[0])

    def test_remote_claude_uses_stream_json_for_a_per_turn_trace(self):
        args, _, _ = rt.remote_command("claude", "", r"D:\w")
        self.assertEqual(args[args.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", args)
        self.assertNotIn("--json", rt.remote_command("codex", "", r"D:\w")[0])
    def test_remote_code_is_p3(self):
        with self.assertRaisesRegex(ValueError, "not implemented yet \(P3\)"):
            ex.validate({"prompt": "x", "agent": "codex", "mode": "code", "allow_edits": True, "host": "lenovo"}, self.root)
    def test_remote_slots_are_separate_but_provider_cap_is_global(self):
        cfg = {**ex.DEFAULT_SLOTS, "per_agent": dict(ex.DEFAULT_SLOTS["per_agent"]),
               "remote_hosts": {"lenovo": {"slots": 1}}}
        remote = {"agent": "codex", "host": "lenovo", "depth": 0, "urgency": "now"}
        local = {"agent": "cursor", "host": "local", "depth": 1, "urgency": "now"}
        self.assertFalse(ex.can_start(remote, [remote], cfg))
        self.assertTrue(ex.can_start(local, [remote], cfg))
        claude_remote = {**remote, "agent": "claude"}
        claudes = [{"agent": "claude", "host": "local", "depth": 1, "urgency": "now"} for _ in range(2)]
        self.assertFalse(ex.can_start(claude_remote, claudes, cfg))


if __name__ == "__main__": unittest.main()
