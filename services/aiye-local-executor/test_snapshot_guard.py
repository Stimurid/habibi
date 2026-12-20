"""Hub snapshot guard (issue #60): private paths and secrets are never committed by the auto-snapshot."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import snapshot_guard as sg


def run(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()


class SnapshotGuardTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        run(self.repo, "init", "-q")
        run(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "base")

    def write(self, rel, text="x"):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def committed(self):
        return set(run(self.repo, "show", "--name-only", "--format=", "HEAD").splitlines())

    def test_replay_acceptance_without_gitignore_is_not_snapshotted(self):
        self.write("src/app.py", "print(1)\n")
        for i in range(5):
            self.write(f".replay_acceptance/r{i}.json", '{"source":"drive-id"}')
        sha = ex.snapshot_commit(self.repo, "jx-t")
        self.assertTrue(sha)
        self.assertEqual(self.committed(), {"src/app.py"})
        self.assertTrue((self.repo / ".replay_acceptance" / "r0.json").exists())      # left in the worktree, not erased
        q = Path(run(self.repo, "rev-parse", "--absolute-git-dir")) / "aiye-quarantine.json"
        self.assertIn("QUARANTINED_NO_PUSH", q.read_text(encoding="utf-8"))

    def test_only_private_files_means_no_snapshot(self):
        self.write(".replay_acceptance/a.json")
        self.assertEqual(ex.snapshot_commit(self.repo, "jx-t"), "")

    def test_secret_content_is_unstaged_and_not_logged(self):
        self.write("ok.py", "a = 1\n")
        self.write("conf.py", 'API_KEY = "' + "A1b2" * 8 + '"\n')
        self.write("k.txt", "-----BEGIN RSA PRIVATE KEY-----\nabc\n")
        ex.snapshot_commit(self.repo, "jx-t")
        self.assertEqual(self.committed(), {"ok.py"})

    def test_legitimate_tests_and_docs_pass(self):
        self.write("tests/test_a.py", "assert True\n")
        self.write("docs/readme.md", "hello\n")
        ex.snapshot_commit(self.repo, "jx-t")
        self.assertEqual(self.committed(), {"tests/test_a.py", "docs/readme.md"})

    def test_rules_report_paths_not_content(self):
        self.write("s.env", "")
        self.write(".env", "TOKEN=1")
        r = sg.blocked_among(self.repo, [".env", "s.env"])
        self.assertEqual(r, {".env": "glob:.env"})


if __name__ == "__main__":
    unittest.main()
