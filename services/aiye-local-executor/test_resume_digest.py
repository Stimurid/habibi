"""resume_digest: the first call after a pause lists what of THIS session finished meanwhile (bugs 01MACD92RQKZ, 01MAC12ZJ5N3)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import time
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import resume_digest as rd

S1 = "99811c4e04"
S2 = "f99f37c51c"
T0 = float(int(time.time()) - 3600)   # jobs are scanned by real file mtime


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class ResumeDigestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def job(self, jid, session, state, ended, ticket="T1"):
        d = self.root / "jobs" / jid
        d.mkdir(parents=True)
        (d / "spec.json").write_text(json.dumps({"caller": {"session": session}, "created_at": iso(T0), "ticket": ticket}), encoding="utf-8")
        (d / "status.json").write_text(json.dumps({"state": state, "updated_at": iso(ended)}), encoding="utf-8")

    def test_first_call_and_quick_followup_say_nothing(self):
        self.job("jx-aaaaaaaaaaaa", S1, "SUCCEEDED", T0 + 5)
        self.assertIsNone(rd.build(self.root, S1, now=T0 + 10))          # first call: no previous call to compare with
        self.assertIsNone(rd.build(self.root, S1, now=T0 + 20))          # 10 s later: not a pause

    def test_pause_lists_only_own_jobs_finished_in_the_pause(self):
        rd.build(self.root, S1, now=T0)
        self.job("jx-111111111111", S1, "SUCCEEDED", T0 + 40)
        self.job("jx-222222222222", S1, "FAILED", T0 + 50)
        self.job("jx-333333333333", S2, "SUCCEEDED", T0 + 45)           # another session
        self.job("jx-444444444444", S1, "RUNNING", T0 + 55)             # not final
        self.job("jx-555555555555", S1, "SUCCEEDED", T0 - 500)          # finished before the previous call
        out = rd.build(self.root, S1, now=T0 + 120)
        self.assertEqual({r["job_id"] for r in out["finished"]}, {"jx-111111111111", "jx-222222222222"})
        self.assertEqual(out["paused_s"], 120)
        self.assertIn("executor_report", out["next"])
        self.assertIsNone(rd.build(self.root, S1, now=T0 + 125))         # shown once: the next call is not a pause

    def test_pause_with_nothing_finished_and_bad_session_are_silent(self):
        rd.build(self.root, S1, now=T0)
        self.assertIsNone(rd.build(self.root, S1, now=T0 + 300))
        self.assertIsNone(rd.build(self.root, "", now=T0))
        self.assertIsNone(rd.build(self.root, "../x", now=T0))

    def test_limit_keeps_latest_and_counts_rest(self):
        rd.build(self.root, S1, now=T0)
        for i in range(11):
            self.job(f"jx-{i:012d}", S1, "SUCCEEDED", T0 + 40 + i)
        out = rd.build(self.root, S1, now=T0 + 200)
        self.assertEqual(len(out["finished"]), rd.LIMIT)
        self.assertEqual(out["more"], 3)
        self.assertEqual(out["finished"][-1]["job_id"], "jx-000000000010")


if __name__ == "__main__":
    unittest.main()
