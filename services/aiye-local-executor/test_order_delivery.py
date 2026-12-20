import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import order_delivery as od
import pipeline


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout.strip()


class OrderDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "hub"
        self.repo = self.base / "repo"
        self.remote = self.base / "remote.git"
        self.root.mkdir()
        self.repo.mkdir()
        subprocess.run(["git", "init", "--bare", str(self.remote)], check=True, capture_output=True)
        git(self.repo, "init")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        git(self.repo, "add", "base.txt")
        git(self.repo, "commit", "-m", "base")
        git(self.repo, "branch", "-M", "catalog")
        git(self.repo, "remote", "add", "origin", str(self.remote))
        git(self.repo, "push", "-u", "origin", "catalog")
        self.base_sha = git(self.repo, "rev-parse", "HEAD")

        self.workspace = self.root / "worktrees" / "jx-author"
        self.workspace.parent.mkdir()
        git(self.repo, "worktree", "add", "-b", "aiye/exec-author", str(self.workspace), self.base_sha)
        git(self.workspace, "config", "user.name", "test")
        git(self.workspace, "config", "user.email", "test@example.invalid")
        (self.workspace / "feature.txt").write_text("done\n", encoding="utf-8")
        git(self.workspace, "add", "feature.txt")
        git(self.workspace, "commit", "-m", "feature")
        self.commit = git(self.workspace, "rev-parse", "HEAD")

        job = self.root / "jobs" / "jx-author"
        job.mkdir(parents=True)
        (job / "spec.json").write_text(json.dumps({"mode": "code", "repo": str(self.repo),
                                                   "base_sha": self.base_sha}), encoding="utf-8")
        (job / "receipt.json").write_text(json.dumps({
            "state": "SUCCEEDED", "git_branch": "aiye/exec-author", "workspace": str(self.workspace),
            "outcome": {"evidence": "COMMITTED", "head_start": self.base_sha, "head_end": self.commit},
        }), encoding="utf-8")
        orders = self.root / "orders"
        orders.mkdir()
        (orders / "od-123456789abc.json").write_text(json.dumps({
            "order_id": "od-123456789abc", "jobs": {"author": "jx-author"},
        }), encoding="utf-8")
        (self.repo / "owner-draft.txt").write_text("preserve me\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_checked_delivery_fast_forwards_remote_and_preserves_dirty_checkout(self):
        with patch.object(pipeline, "order_status", return_value={"verdict": "READY_FOR_HUMAN_ACCEPTANCE"}):
            result = od.deliver(
                self.root, "od-123456789abc", "catalog", "owner", "accepted after Hub review",
                cleanup=True, order_status=pipeline.order_status,
            )
            replay = od.deliver(
                self.root, "od-123456789abc", "catalog", "owner", "accepted after Hub review",
                cleanup=True, order_status=pipeline.order_status,
            )
        self.assertEqual(self.commit, git(self.remote, "rev-parse", "refs/heads/catalog"))
        self.assertEqual(self.base_sha, git(self.repo, "rev-parse", "refs/heads/catalog"))
        self.assertTrue((self.repo / "owner-draft.txt").exists())
        self.assertFalse(self.workspace.exists())
        self.assertTrue(result["canonical_checkout_untouched"])
        self.assertTrue(replay["duplicate_reused"])

    def test_pr_only_project_cannot_push_directly_even_with_approval_label(self):
        spec_path = self.root / "jobs" / "jx-author" / "spec.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec.update(project_work_ticket_prefix="PROJECTA", project_pr_base="master")
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        with patch.object(pipeline, "order_status", return_value={"verdict": "READY_FOR_HUMAN_ACCEPTANCE"}):
            with patch.object(od, "_git", side_effect=AssertionError("no git invocation expected")):
                with self.assertRaises(od.DeliveryError) as caught:
                    od.deliver(self.root, "od-123456789abc", "catalog", "owner", "accepted after Hub review",
                               cleanup=False, order_status=pipeline.order_status)
        self.assertEqual("PROJECT_PR_ONLY", caught.exception.code)
        self.assertEqual(self.base_sha, git(self.remote, "rev-parse", "refs/heads/catalog"))

    def test_refuses_before_independent_acceptance(self):
        with patch.object(pipeline, "order_status", return_value={"verdict": "RUNNING"}):
            with self.assertRaises(od.DeliveryError) as caught:
                od.deliver(
                    self.root, "od-123456789abc", "catalog", "owner", "not ready for delivery",
                    cleanup=False, order_status=pipeline.order_status,
                )
        self.assertEqual("ORDER_NOT_ACCEPTABLE", caught.exception.code)


if __name__ == "__main__":
    unittest.main()
