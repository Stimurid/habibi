"""Branch guard and master delivery on temporary git repositories (no network, no real checkout)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

import branch_guard
import master_delivery

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(cwd, *a):
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, env=ENV)
    assert r.returncode == 0, (a, r.stderr)
    return r.stdout.strip()


class Repo(unittest.TestCase):
    MAIN = "master"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.origin, self.live = base / "origin.git", base / "live"
        subprocess.run(["git", "init", "-q", "--bare", "-b", self.MAIN, str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.live)], check=True, capture_output=True)
        git(self.live, "checkout", "-q", "-B", self.MAIN)
        self.commit(self.live, "a.txt", "1")
        git(self.live, "push", "-q", "-u", "origin", self.MAIN)
        subprocess.run(["git", "-C", str(self.live), "remote", "set-head", "origin", self.MAIN], capture_output=True)
        self.now = datetime.now(timezone.utc)

    def commit(self, repo, name, text):
        Path(repo, name).write_text(text, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", name)

    def check(self, **kw):
        kw.setdefault("fetch", False)
        return branch_guard.check(self.live, self.now, **kw)

    def kinds(self, anoms):
        return sorted(a["kind"] for a in anoms)


class GuardTests(Repo):
    def test_clean_master_is_green(self):
        state, anoms = self.check()
        self.assertEqual(anoms, [])
        self.assertTrue(state["ok"])

    def test_live_tree_on_other_branch(self):
        git(self.live, "checkout", "-q", "-b", "feat/x")
        self.assertIn("branch_guard_live_branch", self.kinds(self.check()[1]))

    def test_behind_origin(self):
        other = Path(self._tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(other)], check=True, capture_output=True)
        self.commit(other, "b.txt", "2")
        git(other, "push", "-q", "origin", self.MAIN)
        git(self.live, "fetch", "-q")
        self.assertEqual(self.kinds(self.check()[1]), ["branch_guard_behind"])

    def test_unpushed_only_after_the_threshold(self):
        self.commit(self.live, "c.txt", "3")
        self.assertEqual(self.check()[1], [])
        later = branch_guard.check(self.live, datetime.fromtimestamp(time.time() + 7 * 3600, tz=timezone.utc), fetch=False)[1]
        self.assertEqual(self.kinds(later), ["branch_guard_unpushed"])

    def test_unmerged_branch_and_worktree_age(self):
        wt = Path(self._tmp.name) / "wt"
        git(self.live, "worktree", "add", "-q", "-b", "aiye/exec-abc", str(wt))
        self.commit(wt, "d.txt", "4")
        self.assertEqual(self.check()[1], [])                                  # fresh work is not an anomaly
        later = datetime.fromtimestamp(time.time() + 13 * 3600, tz=timezone.utc)
        self.assertEqual(self.kinds(branch_guard.check(self.live, later, fetch=False)[1]),
                         ["branch_guard_unmerged", "branch_guard_worktrees"])

    def test_watch_collect_includes_guard(self):
        import watch
        self.commit(self.live, "e.txt", "5")
        git(self.live, "checkout", "-q", "-b", "feat/y")
        root = Path(self._tmp.name) / "hub"
        (root / "jobs").mkdir(parents=True)
        (root / "supervisor.json").write_text(json.dumps({"status": "RUNNING", "pid": 1, "updated_at": self.now.isoformat()}))
        s = watch.collect(root, self.now, pid_alive=lambda _p: True, port_open=lambda _p: True, limits=False, branch_repo=self.live)
        self.assertIn("branch_guard_live_branch", [a["kind"] for a in s["anomalies"]])
        self.assertEqual(s["branch_guard"]["live_branch"], "feat/y")


class DeliveryTests(Repo):
    def worktree(self, name):
        wt = Path(self._tmp.name) / name
        git(self.live, "worktree", "add", "-q", "-b", f"aiye/exec-{name}", str(wt))
        return wt

    def test_fast_forward_pushes_and_cleans_up(self):
        wt = self.worktree("aa11")
        self.commit(wt, "f.txt", "6")
        r = master_delivery.deliver_branch(self.live, "aiye/exec-aa11")
        self.assertEqual(r["status"], "DELIVERED", r)
        self.assertEqual(r["how"], "ff")
        self.assertEqual(git(self.live, "rev-parse", self.MAIN), git(self.origin, "rev-parse", self.MAIN))
        self.assertEqual(git(self.live, "branch", "--list", "aiye/exec-aa11"), "")
        self.assertFalse(wt.exists())

    def test_diverged_branch_becomes_merge_commit_and_keeps_original_sha(self):
        wt = self.worktree("bb22")
        self.commit(wt, "g.txt", "7")
        sha = git(wt, "rev-parse", "HEAD")
        self.commit(self.live, "h.txt", "8")                                   # master moved on
        r = master_delivery.deliver_branch(self.live, "aiye/exec-bb22")
        self.assertEqual(r["how"], "merge-commit", r)
        git(self.live, "merge-base", "--is-ancestor", sha, self.MAIN)           # the author's commit is still in master

    def test_conflict_keeps_both_sides(self):
        wt = self.worktree("cc33")
        self.commit(wt, "a.txt", "from-job")
        self.commit(self.live, "a.txt", "from-master")
        r = master_delivery.deliver_branch(self.live, "aiye/exec-cc33")
        self.assertEqual(r["status"], "CONFLICT_KEPT_BOTH")
        self.assertTrue(wt.exists())
        self.assertIn("aiye/exec-cc33", git(self.live, "branch", "--list", "aiye/exec-cc33"))
        self.assertEqual(Path(self.live, "a.txt").read_text(encoding="utf-8"), "from-master")
        self.assertEqual(git(self.live, "status", "--porcelain"), "")           # merge aborted cleanly

    def test_not_on_master_and_foreign_branch_are_refused(self):
        wt = self.worktree("dd44")
        self.commit(wt, "i.txt", "9")
        git(self.live, "checkout", "-q", "-b", "feat/z")
        self.assertEqual(master_delivery.deliver_branch(self.live, "aiye/exec-dd44")["status"], "BLOCKED_LIVE_NOT_ON_MASTER")
        self.assertEqual(master_delivery.deliver_branch(self.live, "feat/z")["status"], "SKIPPED_NOT_HUB_BRANCH")

    def test_deliver_job_reads_receipt(self):
        wt = self.worktree("ee55")
        self.commit(wt, "j.txt", "10")
        folder = Path(self._tmp.name) / "job"
        folder.mkdir()
        (folder / "receipt.json").write_text(json.dumps({"mode": "code", "repo": str(self.live), "git_branch": "aiye/exec-ee55",
                                                         "git_evidence": {"committed_delta": True}}))
        self.assertEqual(master_delivery.deliver_job(folder)["status"], "DELIVERED")
        (folder / "receipt.json").write_text(json.dumps({"mode": "audit"}))
        self.assertEqual(master_delivery.deliver_job(folder)["status"], "SKIPPED_NOT_CODE_JOB")


class MainBranchTests(DeliveryTests):
    """The whole delivery + guard suite again on a repository whose main branch is `main`."""
    MAIN = "main"

    def test_main_branch_resolved_per_repo(self):
        self.assertEqual(master_delivery.main_branch(self.live), "main")

    def test_guard_names_the_repo_main_and_checks_all(self):
        git(self.live, "checkout", "-q", "-b", "feat/x")
        state, anoms = branch_guard.check_all([self.live], self.now, fetch=False)
        self.assertEqual(state["main"], "main")
        self.assertIn("branch_guard_live_branch", self.kinds(anoms))
        base = Path(self._tmp.name) / "o2"
        subprocess.run(["git", "init", "-q", str(base)], check=True)
        git(base, "checkout", "-q", "-b", "master")
        self.commit(base, "z.txt", "z")
        git(base, "checkout", "-q", "-b", "feat/q")
        st, an = branch_guard.check_all([self.live, base], self.now, fetch=False)
        self.assertTrue(any(a["key"].endswith(":o2") for a in an))

    def test_no_origin_head_falls_back_to_existing_branch(self):
        git(self.live, "remote", "set-head", "origin", "-d")
        self.assertEqual(master_delivery.main_branch(self.live), "main")


class DirtyTests(Repo):
    def test_dirty_overlap_blocks_but_unrelated_dirt_does_not(self):
        wt = Path(self._tmp.name) / "wtd"
        git(self.live, "worktree", "add", "-q", "-b", "aiye/exec-ff66", str(wt))
        self.commit(wt, "a.txt", "job")
        Path(self.live, "a.txt").write_text("my uncommitted", encoding="utf-8")
        r = master_delivery.deliver_branch(self.live, "aiye/exec-ff66")
        self.assertEqual(r["status"], "BLOCKED_DIRTY_OVERLAP", r)
        self.assertEqual(Path(self.live, "a.txt").read_text(encoding="utf-8"), "my uncommitted")
        git(self.live, "checkout", "--", "a.txt")
        Path(self.live, "other.txt").write_text("x", encoding="utf-8")
        self.assertEqual(master_delivery.deliver_branch(self.live, "aiye/exec-ff66", push=False)["status"], "DELIVERED")


if __name__ == "__main__":
    unittest.main()
