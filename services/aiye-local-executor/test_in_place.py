"""in_place jobs: work in the project's own folder (owner 2026-12-02)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ecology_preflight as ep
import executor as ex
import in_place as ip
import project_registry


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True, encoding="utf-8", errors="replace").strip()


class InPlaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.projects = Path(self.tmp.name) / "projects"
        self.projects.mkdir()
        self.root = Path(self.tmp.name) / "hub"
        for p in (patch.object(project_registry, "REGISTRY_PATH", Path(self.tmp.name) / "projects.json"),
                  patch.object(ep, "PROJECTS_ROOT", self.projects),
                  patch.object(ex.budget, "BUDGET_DIR", self.root / "budget")):
            p.start()
            self.addCleanup(p.stop)
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x.invalid"}
        with patch.dict(os.environ, env):
            self.repo, _ = ep.init_repo("proj")
        self.spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True, "prompt": "Add a module.",
                     "max_seconds": 60, "max_turns": 1, "repo": str(self.repo), "ticket": "TEST-INPLACE-001", "in_place": True}

    def test_clean_project_accepts_an_in_place_job(self):
        clean = ex.validate(dict(self.spec), self.root)
        self.assertTrue(clean["in_place"])
        self.assertEqual(clean["repo"], str(self.repo))

    def test_a_dirty_tree_is_refused(self):
        (self.repo / "mine.txt").write_text("owner's own edit", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "IN_PLACE_DIRTY"):
            ex.validate(dict(self.spec), self.root)

    def test_only_agents_that_leave_nothing_in_the_folder(self):
        with self.assertRaisesRegex(ValueError, "claude, codex or codex2"):
            ex.validate({**self.spec, "agent": "opencode"}, self.root)

    def test_needs_existing_repo_code_mode_and_current_state(self):
        with self.assertRaisesRegex(ValueError, "existing project"):
            ex.validate({**{k: v for k, v in self.spec.items() if k != "repo"}, "new_repo": "other-x"}, self.root)
        with self.assertRaisesRegex(ValueError, "current state"):
            ex.validate({**self.spec, "ref": "master"}, self.root)
        with self.assertRaisesRegex(ValueError, "mode=code"):
            ex.validate({**self.spec, "mode": "audit", "allow_edits": False, "kind": "reasoning"}, self.root)

    def test_kill_switch_turns_it_into_an_ordinary_job(self):
        with patch.dict(os.environ, {"AIYE_IN_PLACE": "off"}):
            self.assertFalse(ex.validate(dict(self.spec), self.root).get("in_place"))

    def test_the_job_runs_in_the_project_folder_on_its_branch_with_no_worktree(self):
        spec = {"repo": str(self.repo), "in_place": True}
        workdir, branch = ex.create_worktree(self.root, "jx-aaaaaaaaaaaa", spec)
        self.assertEqual(workdir, self.repo)
        self.assertEqual(branch, git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"))
        self.assertFalse((self.root / "worktrees").exists())
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertTrue(ip.lock_path(self.root, str(self.repo)).exists())
        ip.release(self.root, str(self.repo), "jx-aaaaaaaaaaaa")
        self.assertFalse(ip.lock_path(self.root, str(self.repo)).exists())

    def test_one_in_place_job_per_project(self):
        ip.acquire(self.root, str(self.repo), "jx-1", ex.git, lambda r, j: "RUNNING")
        with self.assertRaisesRegex(ValueError, "IN_PLACE_BUSY"):
            ip.check(self.root, str(self.repo), ex.git, lambda r, j: "RUNNING", "jx-2")
        ip.check(self.root, str(self.repo), ex.git, lambda r, j: "SUCCEEDED", "jx-2")      # the holder finished: a stale lock
        ip.check(self.root, str(self.repo), ex.git, lambda r, j: "RUNNING", "jx-1")        # the holder itself is fine
        ip.release(self.root, str(self.repo), "jx-2")                                      # not the holder: lock stays
        self.assertTrue(ip.lock_path(self.root, str(self.repo)).exists())

    def test_layout_report_flags_root_dumps_crowds_and_scratch(self):
        quiet = ip.layout_report("?? src/new_module.py\n?? tests/test_new_module.py\n M README.md\n?? docs/notes/design.md\n")
        self.assertTrue(quiet["ok"], quiet)
        self.assertEqual(quiet["new_top_level_folders"], ["docs", "src", "tests"])
        loud = ip.layout_report("?? helper.py\n?? README.md\n" + "".join(f"?? out/f{i}.txt\n" for i in range(12)) + "?? src/util_copy.py\n?? tmp/x.py\n")
        text = " | ".join(loud["warnings"])
        self.assertFalse(loud["ok"])
        self.assertIn("new file in the project root: helper.py", text)
        self.assertNotIn("README.md", text)
        self.assertIn("12 new files directly in one folder: out", text)
        self.assertIn("scratch-looking name: src/util_copy.py", text)
        self.assertIn("scratch-looking name: tmp/x.py", text)

    def test_the_agent_is_told_the_structure_rules(self):
        for phrase in ("commits and pushes", "existing structure", "new subfolder", "project root", "one folder"):
            self.assertIn(phrase.lower(), ip.NOTE.lower())


class DefaultInPlaceTests(InPlaceTests):
    """Owner 2026-12-07: in place is the DEFAULT for claude/codex/codex2 code jobs on a clean folder; commit + push when the job ends; audits get detached worktrees."""

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"AIYE_IN_PLACE_DEFAULT": "on"})
        env.start()
        self.addCleanup(env.stop)

    def spec_default(self, **extra):
        spec = {k: v for k, v in self.spec.items() if k != "in_place"}
        spec.update(extra)
        return spec

    def test_a_plain_code_job_on_a_clean_project_runs_in_place_by_default(self):
        clean = ex.validate(self.spec_default(), self.root)
        self.assertTrue(clean["in_place"])
        self.assertTrue(clean["in_place_default"])

    def test_a_dirty_folder_falls_back_to_a_worktree_instead_of_refusing(self):
        (self.repo / "mine.txt").write_text("owner edit", encoding="utf-8")
        clean = ex.validate(self.spec_default(), self.root)
        self.assertFalse(clean.get("in_place"))

    def test_worktree_true_and_other_agents_and_pinned_refs_keep_the_old_way(self):
        self.assertFalse(ex.validate(self.spec_default(in_place=False), self.root).get("in_place"))
        self.assertFalse(ex.validate(self.spec_default(agent="opencode", model="minimax/MiniMax-M3"), self.root).get("in_place"))
        self.assertFalse(ex.validate(self.spec_default(ref="master"), self.root).get("in_place"))

    def test_audit_jobs_and_the_kill_switch_do_not_use_the_default(self):
        audit = ex.validate(self.spec_default(mode="audit", allow_edits=False, kind="reasoning", role="analyze"), self.root)
        self.assertFalse(audit.get("in_place"))
        with patch.dict(os.environ, {"AIYE_IN_PLACE_DEFAULT": "off"}):
            self.assertFalse(ex.validate(self.spec_default(), self.root).get("in_place"))

    def test_a_default_job_that_finds_the_folder_busy_at_start_takes_a_worktree(self):
        ip.acquire(self.root, str(self.repo), "jx-dddddddddddd", ex.git, lambda r, j: "RUNNING")
        other = self.root / "jobs" / "jx-dddddddddddd"
        other.mkdir(parents=True)
        (other / "status.json").write_text('{"state": "RUNNING"}', encoding="utf-8")        # the real job_status must see the holder as alive
        spec = {"repo": str(self.repo), "in_place": True, "in_place_default": True, "mode": "code", "ref": "HEAD", "base_sha": git(self.repo, "rev-parse", "HEAD")}
        workdir, branch = ex.create_worktree(self.root, "jx-bbbbbbbbbbbb", spec)
        self.assertNotEqual(workdir, self.repo)
        self.assertEqual(branch, "aiye/exec-bbbbbbbbbbbb")
        self.assertFalse(spec["in_place"])
        git(self.repo, "worktree", "remove", "--force", str(workdir))

    def test_commit_all_commits_everything_and_a_second_call_adds_nothing(self):
        (self.repo / "src").mkdir()
        (self.repo / "src" / "new.py").write_text("print(1)" + chr(10), encoding="utf-8")
        out = ip.commit_all(str(self.repo), "jx-1", "SUCCEEDED", "T-1", ex.git)
        self.assertTrue(out["commit"], out)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertIn("aiye job jx-1: T-1", git(self.repo, "log", "-1", "--format=%s"))
        self.assertIsNone(ip.commit_all(str(self.repo), "jx-2", "SUCCEEDED", "T-2", ex.git)["commit"])
        (self.repo / "wip.txt").write_text("half", encoding="utf-8")
        ip.commit_all(str(self.repo), "jx-3", "FAILED", "T-3", ex.git)
        self.assertIn("FAILED: work in progress", git(self.repo, "log", "-1", "--format=%s"))

    def test_push_is_fast_forward_only_and_reports_instead_of_raising(self):
        self.assertEqual(ip.push_current(str(self.repo))["error"], "no remote configured")
        bare = Path(self.tmp.name) / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        git(self.repo, "remote", "add", "origin", str(bare))
        (self.repo / "a.txt").write_text("a", encoding="utf-8")
        ip.commit_all(str(self.repo), "jx-4", "SUCCEEDED", "T-4", ex.git)
        ok = ip.push_current(str(self.repo))
        self.assertTrue(ok["pushed"], ok)
        # someone else pushed meanwhile: the local branch is behind/diverged -> not forced
        other = Path(self.tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
        (other / "b.txt").write_text("b", encoding="utf-8")
        git(other, "add", "-A")
        git(other, "-c", "user.name=o", "-c", "user.email=o@x.invalid", "commit", "-q", "-m", "other")
        git(other, "push", "-q", "origin", "HEAD")
        (self.repo / "c.txt").write_text("c", encoding="utf-8")
        ip.commit_all(str(self.repo), "jx-5", "SUCCEEDED", "T-5", ex.git)
        refused = ip.push_current(str(self.repo))
        self.assertFalse(refused["pushed"])
        self.assertTrue(refused["error"])

    def test_an_audit_gets_a_detached_worktree_without_a_branch_and_it_is_removed_afterwards(self):
        before = git(self.repo, "branch", "--list").splitlines()
        spec = {"repo": str(self.repo), "mode": "audit", "ref": "HEAD", "base_sha": git(self.repo, "rev-parse", "HEAD")}
        workdir, branch = ex.create_worktree(self.root, "jx-cccccccccccc", spec)
        self.assertEqual(branch, "")
        self.assertTrue(workdir.exists())
        self.assertEqual(git(self.repo, "branch", "--list").splitlines(), before)             # no aiye/exec-* branch
        self.assertTrue(ex.cleanup_audit_worktree(self.root, spec, str(workdir)))
        self.assertFalse(workdir.exists())
        self.assertFalse(ex.cleanup_audit_worktree(self.root, {**spec, "mode": "code"}, str(workdir)))


if __name__ == "__main__":
    unittest.main()
