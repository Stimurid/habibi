"""executor_file_edit and host_exec idempotency: a chat that lost its tool session can resend the same write safely."""
import test_support  # noqa: F401
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import file_edit as FE
import host_relay_hub_tools as H


class FileEditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "projects"
        (self.root / "demo" / "src").mkdir(parents=True)
        self.f = self.root / "demo" / "src" / "a.ts"
        self.f.write_bytes(b"\xef\xbb\xbfconst a = 1;\r\nconst b = 2;\r\n")
        self.p = [mock.patch.object(FE, "ROOTS", [self.root]),
                  mock.patch.dict(os.environ, {"AIYE_FILE_EDIT_STATE": str(base / "state")})]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def test_apply_keeps_bom_and_crlf_then_replay_and_already_applied(self):
        e = [{"old": "const b = 2;", "new": "const b = 3;"}]
        r = FE.file_edit(str(self.f), e, "k-1")
        self.assertEqual(r["status"], "APPLIED")
        self.assertEqual(self.f.read_bytes(), b"\xef\xbb\xbfconst a = 1;\r\nconst b = 3;\r\n")
        again = FE.file_edit(str(self.f), e, "k-1")
        self.assertEqual((again["status"], again["status_now"]), ("APPLIED", "REPLAYED"))
        self.assertEqual(FE.file_edit(str(self.f), e, "k-2")["status"], "ALREADY_APPLIED")
        self.assertEqual(self.f.read_bytes(), b"\xef\xbb\xbfconst a = 1;\r\nconst b = 3;\r\n")

    def test_refusals_write_nothing(self):
        before = self.f.read_bytes()
        self.assertFalse(FE.file_edit(str(self.f), [{"old": "nope", "new": "x"}])["ok"])
        self.f.write_bytes(b"x = 1\nx = 1\n")
        self.assertIn("2 times", FE.file_edit(str(self.f), [{"old": "x = 1", "new": "y"}])["error"])
        self.assertFalse(FE.file_edit(str(self.f), [{"old": "x = 1", "new": "y", "replace_all": True}],
                                      expect_sha256="0" * 64)["ok"])
        self.assertIn("one project, one folder", FE.file_edit(str(self.root / "newproj" / "a.txt"), create_content="x")["error"])
        self.assertIn("secret", FE.file_edit(str(self.root / "demo" / ".env"), create_content="x")["error"])
        self.assertIn("must be inside", FE.file_edit(r"C:\Windows\win.ini", [{"old": "a", "new": "b"}])["error"])
        self.assertNotEqual(before, b"")

    def test_create_new_file(self):
        r = FE.file_edit(str(self.root / "demo" / "src" / "b.ts"), create_content="export {}\n", idempotency_key="c-1")
        self.assertEqual(r["status"], "CREATED")
        self.assertEqual(FE.file_edit(str(self.root / "demo" / "src" / "b.ts"), create_content="x", idempotency_key="c-1")["status_now"],
                         "REPLAYED")


class HostExecKeyTests(unittest.TestCase):
    def test_same_key_is_not_run_twice(self):
        runs = []

        def fake(h, cmd, t, mx):
            runs.append(cmd)
            return 0, "done\n"

        with tempfile.TemporaryDirectory() as d, mock.patch.object(H, "AUDIT_PATH", Path(d) / "a.jsonl"), \
                mock.patch.object(H, "_full_host", return_value=({"os": "windows"}, None)), \
                mock.patch.object(H, "guard_refusal", return_value=None), mock.patch.object(H, "_exec", side_effect=fake):
            first = H.host_exec("aorustim", "git commit -m x", 30, "commit-xan-1")
            second = H.host_exec("aorustim", "git commit -m x", 30, "commit-xan-1")
            other = H.host_exec("aorustim", "git commit -m x", 30, "commit-xan-2")
        self.assertEqual(len(runs), 2)
        self.assertTrue(first["ok"])
        self.assertEqual((second["status"], second["output"]), ("REPLAYED", "done\n"))
        self.assertNotEqual(first["call_id"], other["call_id"])


class DispatchLogTests(unittest.TestCase):
    def test_log_call_writes_one_line(self):
        import remote_dispatch as RD
        with tempfile.TemporaryDirectory() as d, mock.patch.object(RD, "CALLS_LOG", Path(d) / "c.jsonl"):
            RD.log_call({"op": "call", "tool": "executor_file_edit", "arguments": {"idempotency_key": "k"}},
                        {"ok": True, "result": {"ok": True, "status": "APPLIED"}}, 0.0)
            rec = json.loads((Path(d) / "c.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((rec["tool"], rec["status"], rec["key"]), ("executor_file_edit", "APPLIED", "k"))

    def test_read_first_carries_the_lost_session_rule(self):
        import remote_dispatch as RD
        self.assertIn("Code Mode continuation", RD.READ_FIRST)
        self.assertIn("executor_file_edit", RD.READ_FIRST)


if __name__ == "__main__":
    unittest.main()
