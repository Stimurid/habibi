"""Crash / power-loss recovery (2026-10-12: a reboot after memory exhaustion left zero-filled state files, `doctor` and
`start` crashed on them, and the hub stopped accepting jobs)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import report as rp
from test_executor import ExecBase


def nul_fill(path: Path, size: int = 120) -> None:
    path.write_bytes(b"\x00" * size)           # what NTFS leaves after a power loss: right length, no data


class RecoveryTests(ExecBase):
    def make_job(self, **spec):
        jid = ex.submit(self.root, self.spec(**spec))
        return jid, ex.job_dir(self.root, jid)

    def test_json_write_flushes_to_disk_before_the_rename(self):
        calls = []
        real = os.fsync
        with patch.object(ex.os, "fsync", side_effect=lambda fd: (calls.append(fd), real(fd))[1]):
            ex.json_write(self.root / "x.json", {"a": 1})
        self.assertEqual(len(calls), 1)
        self.assertEqual(ex.json_read(self.root / "x.json"), {"a": 1})

    def test_json_read_safe_swallows_nul_filled_empty_and_missing_files(self):
        nul_fill(self.root / "a.json")
        (self.root / "b.json").write_text("", encoding="utf-8")
        self.assertIsNone(ex.json_read_safe(self.root / "a.json"))
        self.assertIsNone(ex.json_read_safe(self.root / "b.json"))
        self.assertEqual(ex.json_read_safe(self.root / "nope.json", {}), {})

    def test_never_launched_job_with_damaged_status_returns_to_the_queue_under_the_same_id(self):
        jid, folder = self.make_job()
        self.assertTrue(ex.job_published(folder, ex.json_read(folder / "spec.json")))
        nul_fill(folder / "status.json")
        fixed = ex.recover_state(self.root)
        st = ex.json_read(folder / "status.json")
        self.assertEqual((st["state"], st["recovered"]), ("QUEUED", True))
        self.assertTrue(any(f["job"] == jid for f in fixed))
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), 1)         # no duplicate was created

    def test_unpublished_job_is_neither_scheduled_nor_recovered(self):
        jid, folder = self.make_job()
        (folder / "published.json").unlink()  # crash after status.json, before the final marker
        with patch.object(ex.threading.Thread, "start", lambda self: None):
            self.assertEqual(ex.schedule(self.root, {}), [])
        fixed = ex.recover_state(self.root)
        self.assertFalse(folder.exists())
        self.assertTrue(any(f["job"] == jid and "discarded" in f["what"] for f in fixed))

    def test_recovery_preserves_legacy_job_without_a_publication_protocol(self):
        jid, folder = self.make_job()
        spec = ex.json_read(folder / "spec.json")
        spec.pop("publication_protocol")
        ex.json_write(folder / "spec.json", spec)
        (folder / "published.json").unlink()
        nul_fill(folder / "status.json")
        ex.recover_state(self.root)
        self.assertEqual(ex.json_read(folder / "status.json")["state"], "QUEUED")

    def test_launched_job_without_receipt_becomes_interrupted(self):
        jid, folder = self.make_job()
        ex.json_write(folder / "launch.json", {"command": ["x"]})
        nul_fill(folder / "status.json")
        ex.recover_state(self.root)
        self.assertEqual(ex.json_read(folder / "status.json")["state"], "INTERRUPTED")

    def test_damaged_status_with_a_receipt_takes_the_receipts_state(self):
        jid, folder = self.make_job()
        ex.json_write(folder / "receipt.json", {"state": "SUCCEEDED", "job_id": jid})
        ex.json_write(folder / "launch.json", {"command": ["x"]})
        nul_fill(folder / "status.json")
        ex.recover_state(self.root)
        self.assertEqual(ex.json_read(folder / "status.json")["state"], "SUCCEEDED")

    def test_damaged_receipt_is_set_aside_not_deleted(self):
        jid, folder = self.make_job()
        nul_fill(folder / "receipt.json")
        ex.recover_state(self.root)
        self.assertTrue((folder / "receipt.json.corrupt").exists())
        self.assertFalse((folder / "receipt.json").exists())

    def test_damaged_supervisor_file_reads_as_dead_and_start_does_not_crash(self):
        nul_fill(self.root / "supervisor.json", 457)
        h = ex.supervisor_health(self.root)
        self.assertEqual((h["status"], h["alive"]), ("DEAD", False))
        def fake_supervisor(*_a, **_k):                                  # start now waits for the new supervisor's own fresh heartbeat
            ex.json_write(self.root / "supervisor.json", {"pid": 4242, "status": "RUNNING", "updated_at": ex.utc(), "created_at": ex.utc()})
            return type("P", (), {"pid": 4242})()
        with patch.object(ex, "_launch_via_wmi", side_effect=OSError("no WMI in tests")),                 patch.object(ex, "_pid_alive", return_value=True),                 patch.object(ex.subprocess, "Popen", side_effect=fake_supervisor):
            self.assertEqual(ex.start_daemon(self.root), 4242)           # used to raise on the damaged file
        nul_fill(self.root / "supervisor.json", 457)                     # the fake supervisor replaced the file; damage it again for the repair half
        ex.recover_state(self.root)
        self.assertTrue((self.root / "supervisor.json.corrupt").exists())

    def test_schedule_skips_an_unreadable_status_and_still_starts_the_healthy_job(self):
        _, broken = self.make_job()
        nul_fill(broken / "status.json")
        good = ex.submit(self.root, self.spec(agent="codex"))
        with patch.object(ex.threading.Thread, "start", lambda self: None):
            self.assertEqual(ex.schedule(self.root, {}), [good])

    def test_a_thread_start_failure_leaves_the_job_queued_and_does_not_raise(self):
        jid = ex.submit(self.root, self.spec())
        def boom(self):
            raise RuntimeError("can't start new thread")
        with patch.object(ex.threading.Thread, "start", boom):
            self.assertEqual(ex.schedule(self.root, {}), [])
        self.assertEqual(ex.job_status(self.root, jid)["state"], "QUEUED")
        events = (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("THREAD_START_FAILED", events)

    def test_interrupted_job_gets_a_report_that_says_not_to_resubmit_blindly(self):
        jid, folder = self.make_job()
        spec = ex.json_read(folder / "spec.json")
        path = rp.write_interrupted_report(folder, spec, {"started_at": spec["created_at"], "reason": "reboot"}, ex.git)
        text = path.read_text(encoding="utf-8")
        self.assertIn("ЗАДАЧА ПРЕРВАНА", text)
        self.assertIn("заново вслепую", text)
        self.assertIn(jid, text)


if __name__ == "__main__":
    unittest.main()


class StaleWorktreeAndRequeueTests(ExecBase):
    def test_stale_worktree_of_a_never_launched_job_is_cleared_and_the_job_runs_under_the_same_id(self):
        repo = self.init_repo("stale-repo")
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo), prompt="Implement the change."))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        first, _ = ex.create_worktree(self.root, jid, spec)             # the crash happened right after this
        (first / "leftover.txt").write_text("x", encoding="utf-8")
        again, branch = ex.create_worktree(self.root, jid, spec)        # used to raise "existing worktree path"
        self.assertTrue(again.exists())
        self.assertFalse((again / "leftover.txt").exists())

    def test_a_launched_jobs_worktree_is_never_cleared(self):
        repo = self.init_repo("launched-repo")
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo), prompt="Implement the change."))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        ex.create_worktree(self.root, jid, spec)
        ex.json_write(ex.job_dir(self.root, jid) / "launch.json", {"command": ["x"]})
        with self.assertRaisesRegex(RuntimeError, "existing worktree path"):
            ex.create_worktree(self.root, jid, spec)

    def test_requeue_keeps_the_id_and_refuses_after_the_agent_ran(self):
        jid = ex.submit(self.root, self.spec())
        ex.set_status(self.root, jid, "FAILED", reason="existing worktree path")
        self.assertEqual(ex.requeue(self.root, jid), "QUEUED")
        self.assertEqual(ex.job_status(self.root, jid)["state"], "QUEUED")
        ex.json_write(ex.job_dir(self.root, jid) / "launch.json", {"command": ["x"]})
        ex.set_status(self.root, jid, "FAILED", reason="boom")
        with self.assertRaisesRegex(ValueError, "retry_of"):
            ex.requeue(self.root, jid)
