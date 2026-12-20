"""B20: loop results summary and stall detection."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

import loop_results as lr


class LoopResultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_view_counts_phases_and_ignores_garbage(self):
        d = self.root / "state" / "loops"
        d.mkdir(parents=True)
        (d / "review-od-aaaaaaaaaaaa.json").write_text(json.dumps({"kind": "review", "order_id": "od-aaaaaaaaaaaa", "phase": "ESCALATED", "reason": "X", "round": 2}), encoding="utf-8")
        (d / "review-od-bbbbbbbbbbbb.json").write_text(json.dumps({"kind": "review", "order_id": "od-bbbbbbbbbbbb", "phase": "ACTIVE"}), encoding="utf-8")
        (d / "review-od-cccccccccccc.json").write_text("{broken", encoding="utf-8")
        v = lr.view(self.root)
        self.assertEqual(v["total"], 2)
        self.assertEqual(v["counts"], {"ESCALATED": 1, "ACTIVE": 1})
        self.assertEqual(lr.view(self.root / "nowhere")["total"], 0)

    def test_stall_by_log_silence(self):
        job = self.root / "jx-1"
        job.mkdir()
        log = job / "stdout.log"
        log.write_text("x", encoding="utf-8")
        old = time.time() - 3600
        os.utime(log, (old, old))
        s = lr.silence_seconds(job)
        self.assertGreater(s, 3000)
        self.assertTrue(lr.is_stalled(s, 600))
        self.assertFalse(lr.is_stalled(5.0, 600))
        self.assertIsNone(lr.silence_seconds(self.root / "jx-none"))
        self.assertFalse(lr.is_stalled(None))


if __name__ == "__main__":
    unittest.main()
