"""jx-92a3f28a61cc: a hub test run whose timeout fires while a grandchild still holds the output pipes must return, not hang the job thread forever."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import subprocess
import sys
import time
import unittest

import pipeline

GRANDCHILD = ("import subprocess, sys, time; "
              "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); print('started', flush=True); time.sleep(60)")


class RunCapture(unittest.TestCase):
    def test_timeout_with_surviving_grandchild_returns(self):
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as cm:
            pipeline.run_capture([sys.executable, "-c", GRANDCHILD], cwd=".", env=None, timeout=2)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertIn(b"started", cm.exception.stdout or b"")

    def test_normal_run_returns_output_and_code(self):
        p = pipeline.run_capture([sys.executable, "-c", "print('ok'); import sys; sys.exit(3)"], cwd=".", env=None, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (3, "ok"))


if __name__ == "__main__":
    unittest.main()
