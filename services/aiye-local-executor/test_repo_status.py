import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import repo_status as R


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)


class RepoStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(R, "ROOTS", (self.root,))
        p.start()
        self.addCleanup(p.stop)
        self.repo = self.root / "r"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "t@t")
        _git(self.repo, "config", "user.name", "t")
        (self.repo / "a.txt").write_text("1")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "first")

    def test_clean_repo(self):
        r = R.repo_status([str(self.repo)])
        self.assertTrue(r["ok"])
        x = r["repos"][0]
        self.assertTrue(x["ok"] and x["clean"])
        self.assertEqual(x["branch"], "main")
        self.assertEqual(len(x["head"]), 40)
        self.assertEqual(x["upstream"], "none")
        self.assertTrue(x["last_commits"][0].endswith("first"))

    def test_dirty_repo(self):
        (self.repo / "b.txt").write_text("2")
        x = R.repo_status([str(self.repo)])["repos"][0]
        self.assertFalse(x["clean"])
        self.assertEqual(x["changed_count"], 1)

    def test_refusals(self):
        self.assertEqual(R.one("C:/Windows")["error"], "outside allowed roots (C:/projects, D:/projects, hub runtime)")
        self.assertEqual(R.one(str(self.root / "nope"))["error"], "not found")
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual(R.one(str(plain))["error"], "not a git repository")
        self.assertFalse(R.repo_status([])["ok"])
        self.assertFalse(R.repo_status(["x"] * 9)["ok"])


if __name__ == "__main__":
    unittest.main()
