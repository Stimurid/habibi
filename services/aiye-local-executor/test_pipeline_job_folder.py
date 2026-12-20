"""pipeline.job_folder finds a job in jobs/ or, after scripts/hub-archive-jobs.py moved it, in jobs-archive/ (orders showed every step as '?')."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import tempfile
import unittest
from pathlib import Path

import pipeline


class JobFolderTests(unittest.TestCase):
    def test_hot_then_archive_then_hot_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "jobs" / "jx-hot").mkdir(parents=True)
            (root / "jobs-archive" / "jx-old").mkdir(parents=True)
            self.assertEqual(pipeline.job_folder(root, "jx-hot"), root / "jobs" / "jx-hot")
            self.assertEqual(pipeline.job_folder(root, "jx-old"), root / "jobs-archive" / "jx-old")
            self.assertEqual(pipeline.job_folder(root, "jx-none"), root / "jobs" / "jx-none")     # unknown: the hot path, as before

    def test_a_hot_copy_wins_over_an_archived_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "jobs" / "jx-1").mkdir(parents=True)
            (root / "jobs-archive" / "jx-1").mkdir(parents=True)
            self.assertEqual(pipeline.job_folder(root, "jx-1"), root / "jobs" / "jx-1")


if __name__ == "__main__":
    unittest.main()
