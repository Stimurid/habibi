"""The scheduler does not look at finished jobs again (owner 2026-12-26, audit 2 group 1): the memo is emptied by requeue and once a day."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import executor


class FinishedMemo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir()
        executor._FINISHED.clear()
        for i in range(5):
            self.job(f"jx-{i:012x}", "SUCCEEDED")

    def tearDown(self):
        executor._FINISHED.clear()
        self.tmp.cleanup()

    def job(self, name, state):
        d = self.root / "jobs" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "status.json").write_text(json.dumps({"job_id": name, "state": state}), encoding="utf-8")

    def status_reads(self):
        calls = []
        real = executor.json_read_safe
        def spy(path, default=None):
            if Path(path).name == "status.json":
                calls.append(Path(path).parent.name)
            return real(path, default)
        with patch.object(executor, "json_read_safe", spy):
            executor.schedule(self.root, {})
        return calls

    def test_finished_jobs_are_read_once(self):
        self.assertEqual(len(self.status_reads()), 5)
        for _ in range(10):
            self.assertEqual(self.status_reads(), [])

    def test_new_and_unfinished_jobs_are_still_read_every_pass(self):
        self.status_reads()
        self.job("jx-aaaaaaaaaaaa", "RUNNING")                 # e.g. another supervisor's job
        self.assertEqual(self.status_reads(), ["jx-aaaaaaaaaaaa"])
        self.assertEqual(self.status_reads(), ["jx-aaaaaaaaaaaa"])

    def test_requeue_marker_makes_the_scheduler_look_again(self):
        self.status_reads()
        (self.root / executor.RESCAN_MARKER).write_text("x", encoding="utf-8")
        self.assertEqual(len(self.status_reads()), 5)
        self.assertEqual(self.status_reads(), [])

    def test_requeue_touches_the_marker_and_the_job_is_seen_queued(self):
        self.job("jx-bbbbbbbbbbbb", "FAILED")
        self.status_reads()
        executor.requeue(self.root, "jx-bbbbbbbbbbbb")
        self.assertTrue((self.root / executor.RESCAN_MARKER).exists())
        self.assertIn("jx-bbbbbbbbbbbb", self.status_reads())

    def test_everything_is_looked_at_again_after_a_day(self):
        self.status_reads()
        executor._FINISHED[str(self.root)]["stamp"] -= executor.TERMINAL_RECHECK_SECONDS + 5
        self.assertEqual(len(self.status_reads()), 5)


if __name__ == "__main__":
    unittest.main()
