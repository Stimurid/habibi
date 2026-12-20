"""Tests for the default base rule and doctor command."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import re
import tempfile
from pathlib import Path
import sys
import unittest
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
def isolate_budget(test: unittest.TestCase, root: Path, *, seed: bool = True) -> None:
    """Keep budget assessments and transcript scans inside this test's scratch root."""
    for obj, name, value in (
        (ex.budget, "BUDGET_DIR", root / "budget"),
        (ex.collectors, "CLAUDE_PROJECTS", root / "no-claude"),
        (ex.collectors, "CODEX_SESSIONS", root / "no-codex"),
    ):
        p = patch.object(obj, name, value)
        p.start()
        test.addCleanup(p.stop)
    # Tests exercising missing observations opt out of this healthy baseline.
    if seed:
        for provider, config in ex.budget.WINDOWS.items():
            ex.budget.record_observation(provider, 0.1, config["windows"][0], None, "test fixture")
class ExecBase(unittest.TestCase):
    """Shared fixtures only; the test classes below hold the tests."""

    def setUp(self):
        test_support.use_git_identity(self)    # fixtures commit in throwaway repos: no global git identity needed
        spawn_env = patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""})
        spawn_env.start()
        self.addCleanup(spawn_env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ex.root_init(self.root)
        self.projects = Path(self.tmp.name) / "projects"
        self.projects.mkdir()
        self._saved_projects = ex.ecology_preflight.PROJECTS_ROOT
        ex.ecology_preflight.PROJECTS_ROOT = self.projects
        isolate_budget(self, self.root, seed=getattr(self, "seed_budget", True))
        # scheduling tests must not depend on how much RAM the machine has right now
        self._mem = patch.object(ex, "memory_status", return_value={"free_gb": 16.0, "commit_free_gb": 50.0})
        self._mem.start()
        # owner gates (tyumgu...) are closed by default in tests and never read the real state file of the machine
        from aorus_llm import gates as _gates
        self._gates = patch.object(_gates, "GATES_FILE", self.root / "provider-gates.json")
        self._gates.start()

    def tearDown(self):
        self._gates.stop()
        self._mem.stop()
        ex.ecology_preflight.PROJECTS_ROOT = self._saved_projects
        self.tmp.cleanup()

    def init_repo(self, name: str = "exec-test-repo") -> Path:
        import subprocess
        repo = self.projects / name
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
        (repo / "AGENTS.md").write_text(f"# {name}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "AGENTS.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        return repo

    def spec(self, **changes):
        spec = {"agent": "claude", "mode": "audit", "prompt": "Reply with CHECK.",
                "max_seconds": 50, "max_turns": 1, "client": "TEST"}
        spec.update(changes)
        return spec


class DefaultBaseRuleTests(ExecBase):
    """Tests for the default base rule and doctor command."""

    def test_resolve_default_base_with_configured_ref(self):
        """Test resolve_default_base when a configured ref exists in default_ref.json."""
        repo = self.init_repo()
        
        # Create default_ref.json with configured ref
        config = {"ref": "feature-branch"}
        ex.json_write(self.root / "default_ref.json", config)
        
        # Add feature-branch to the repo
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "test.txt").write_text("test", encoding="utf-8")
        ex.git(repo, "add", "test.txt")
        ex.git(repo, "commit", "-m", "add test file")
        ex.git(repo, "checkout", "master")
        
        # Test resolve_default_base
        resolved_ref, resolved_sha, resolved_source = ex.resolve_default_base(repo, self.root)
        
        self.assertEqual(resolved_ref, "feature-branch")
        self.assertTrue(resolved_sha)
        self.assertEqual(resolved_source, "configured_default")

    def test_resolve_default_base_with_env_ref(self):
        """Test resolve_default_base when an env ref is set."""
        repo = self.init_repo()
        
        # Set AIYE_DEFAULT_REF environment variable
        with patch.dict(os.environ, {"AIYE_DEFAULT_REF": "env-branch"}):
            # Add env-branch to the repo
            ex.git(repo, "checkout", "-b", "env-branch")
            (repo / "test.txt").write_text("test", encoding="utf-8")
            ex.git(repo, "add", "test.txt")
            ex.git(repo, "commit", "-m", "add test file")
            
            # Test resolve_default_base
            resolved_ref, resolved_sha, resolved_source = ex.resolve_default_base(repo, self.root)
            
            self.assertEqual(resolved_ref, "env-branch")
            self.assertTrue(resolved_sha)
            self.assertEqual(resolved_source, "env_default")

    def test_resolve_default_base_with_local_branch(self):
        """Test resolve_default_base when a local branch exists (origin/HEAD)."""
        repo = self.init_repo()
        
        # Add a local branch
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "test.txt").write_text("test", encoding="utf-8")
        ex.git(repo, "add", "test.txt")
        ex.git(repo, "commit", "-m", "add test file")
        ex.git(repo, "checkout", "master")
        
        # The remote default points to an older feature-branch commit.
        master_sha = ex.git(repo, "rev-parse", "master")
        ex.git(repo, "update-ref", "refs/remotes/origin/feature-branch", master_sha)
        ex.git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature-branch")
        
        # Test resolve_default_base
        resolved_ref, resolved_sha, resolved_source = ex.resolve_default_base(repo, self.root)
        
        self.assertEqual(resolved_ref, "feature-branch")
        self.assertTrue(resolved_sha)
        self.assertEqual(resolved_source, "local_default_branch")

    def test_resolve_default_base_with_legacy_branch(self):
        """Test resolve_default_base when a legacy branch (master/main) exists."""
        repo = self.init_repo()
        
        # Add a master branch
        (repo / "test.txt").write_text("test", encoding="utf-8")
        ex.git(repo, "add", "test.txt")
        ex.git(repo, "commit", "-m", "add test file")
        
        # Test resolve_default_base
        resolved_ref, resolved_sha, resolved_source = ex.resolve_default_base(repo, self.root)
        
        self.assertEqual(resolved_ref, "master")
        self.assertTrue(resolved_sha)
        self.assertEqual(resolved_source, "legacy_default_branch")

    def test_remote_legacy_default_wins_when_local_branch_is_stale(self):
        repo = self.init_repo()
        local_sha = ex.git(repo, "rev-parse", "master")
        ex.git(repo, "checkout", "-b", "remote-advance")
        (repo / "advance.txt").write_text("advance", encoding="utf-8")
        ex.git(repo, "add", "advance.txt")
        ex.git(repo, "commit", "-m", "remote advance")
        remote_sha = ex.git(repo, "rev-parse", "HEAD")
        ex.git(repo, "update-ref", "refs/remotes/origin/master", remote_sha)
        ex.git(repo, "checkout", "master")
        resolved_ref, resolved_sha, source = ex.resolve_default_base(repo, self.root)
        self.assertEqual((resolved_ref, resolved_sha), ("origin/master", remote_sha))
        self.assertNotEqual(local_sha, remote_sha)
        self.assertEqual(source, "origin_legacy_default_branch")

    def test_registered_origin_default_is_pinned_from_all_canonical_inputs(self):
        repo = self.init_repo("projecta")
        ex.git(repo, "remote", "add", "origin", "https://github.com/OWNER/projecta.git")
        sha = ex.git(repo, "rev-parse", "HEAD")
        ex.git(repo, "update-ref", "refs/remotes/origin/master", sha)
        entry = {"name": "projecta", "work_ticket_prefix": "PROJECTA", "aliases": ["frontier"], "path": str(repo),
                 "slug": "OWNER/projecta", "default_ref": "master", "origin_default": True}
        with patch.object(ex.project_registry, "load", return_value={"projects": [entry], "duplicates": []}):
            for value in ("projecta", "frontier", str(repo), "OWNER/PROJECTA", "https://github.com/OWNER/projecta.git"):
                checked = ex.validate(self.spec(repo=value), self.root)
                self.assertEqual(sha, checked["base_sha"])
                self.assertEqual("refs/remotes/origin/master", checked["ref"])
            job = ex.submit(self.root, self.spec(repo="OWNER/projecta", mode="code", allow_edits=True,
                                                order_id="od-fixture", ticket="PROJECTA-023"))
            spec = ex.json_read(ex.job_dir(self.root, job) / "spec.json")
            self.assertEqual("master", spec["project_pr_base"])
            self.assertEqual(sha, spec["ref_sha"])
            self.assertEqual("OBSERVE", spec["branch_policy"]["decision"])
            dest, branch = ex.create_worktree(self.root, job, spec)
            self.assertRegex(branch, r"^work/PROJECTA-023-hub-[a-f0-9]+$")
            self.assertEqual(sha, ex.git(dest, "rev-parse", "HEAD"))
            with self.assertRaisesRegex(RuntimeError, "project worktree already exists"):
                ex.create_worktree(self.root, job, spec)
            self.assertTrue(dest.exists())
            ex.git(repo, "checkout", "-b", "legacy")
            (repo / "legacy.txt").write_text("legacy", encoding="utf-8")
            ex.git(repo, "add", "legacy.txt")
            ex.git(repo, "commit", "-m", "legacy")
            with self.assertRaisesRegex(ValueError, "PROJECT_BASE_NOT_CANONICAL"):
                ex.validate(self.spec(repo="projecta", mode="code", allow_edits=True, ref="legacy", ticket="PROJECTA-023"), self.root)
            with self.assertRaisesRegex(ValueError, "PROJECT_REF_STALE"):
                ex.validate(self.spec(repo="projecta", ref="master", ref_sha="f" * 40), self.root)
            with self.assertRaisesRegex(ValueError, "UNKNOWN_PROJECT"):
                ex.validate(self.spec(repo="Unrelated/projecta"), self.root)
            ex.git(repo, "remote", "set-url", "origin", "https://github.com/Unrelated/projecta.git")
            with self.assertRaisesRegex(ValueError, "PROJECT_ORIGIN_MISMATCH"):
                ex.validate(self.spec(repo="projecta"), self.root)
            ex.git(repo, "remote", "set-url", "origin", "git@github.com:OWNER/projecta.git")
            ex.git(repo, "update-ref", "-d", "refs/remotes/origin/master")
            with self.assertRaisesRegex(ValueError, "PROJECT_DEFAULT_UNAVAILABLE"):
                ex.validate(self.spec(repo="projecta"), self.root)

    def test_resolve_default_base_with_no_repo(self):
        """Test resolve_default_base when no repository exists."""
        resolved_ref, resolved_sha, resolved_source = ex.resolve_default_base(None, self.root)
        
        self.assertEqual(resolved_ref, "HEAD")
        self.assertEqual(resolved_sha, "")
        self.assertEqual(resolved_source, "no_repo")

    def test_create_default_ref_file_with_repo(self):
        """Test create_default_ref_file when a repository exists."""
        repo = self.init_repo()
        
        # Add a feature branch
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "test.txt").write_text("test", encoding="utf-8")
        ex.git(repo, "add", "test.txt")
        ex.git(repo, "commit", "-m", "add test file")
        ex.git(repo, "checkout", "master")
        
        # Create default_ref.json
        ex.create_default_ref_file(self.root, repo)
        
        # Verify the file was created
        config_path = self.root / "default_ref.json"
        self.assertTrue(config_path.exists())
        
        config = ex.json_read(config_path)
        self.assertEqual(config["ref"], "master")
        self.assertEqual(config["repo"], str(repo.resolve()))

    def test_validate_with_default_base_rule(self):
        """Test validate with default base rule when no explicit ref is provided."""
        repo = self.init_repo()
        
        # Add a feature branch
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "test.txt").write_text("test", encoding="utf-8")
        ex.git(repo, "add", "test.txt")
        ex.git(repo, "commit", "-m", "add test file")
        ex.git(repo, "checkout", "master")
        
        # Create default_ref.json
        config = {"ref": "feature-branch"}
        ex.json_write(self.root / "default_ref.json", config)
        
        # Test validate with no explicit ref
        spec = self.spec(repo=str(repo))
        clean = ex.validate(spec, self.root)
        
        # Should use the default base rule
        self.assertEqual(clean["base_ref"], "feature-branch")
        self.assertTrue(clean["base_sha"])
        self.assertEqual(clean["base_ref_source"], "configured_default")
        self.assertEqual(clean["ref"], "HEAD")  # Original ref remains HEAD

    def test_shared_checkout_uses_master_base_for_worktree(self):
        repo = self.init_repo()
        master_sha = ex.git(repo, "rev-parse", "HEAD")
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "feature.txt").write_text("feature", encoding="utf-8")
        ex.git(repo, "add", "feature.txt")
        ex.git(repo, "commit", "-m", "feature")

        clean = ex.validate(self.spec(repo=str(repo), mode="code", allow_edits=True), self.root)
        self.assertEqual((clean["base_ref"], clean["base_sha"]), ("master", master_sha))
        self.assertEqual(clean["ecology_preflight"]["sources"]["git"]["ref_resolved_sha"], master_sha)
        self.assertIn("shared_tree_not_on_base", {item["code"] for item in clean["advice"]})
        worktree, _ = ex.create_worktree(self.root, "jx-123456789abc", clean)
        self.assertEqual(ex.git(worktree, "rev-parse", "HEAD"), master_sha)

    def test_receipt_records_the_base_used_by_the_job(self):
        repo = self.init_repo()
        master_sha = ex.git(repo, "rev-parse", "HEAD")
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "feature.txt").write_text("feature", encoding="utf-8")
        ex.git(repo, "add", "feature.txt")
        ex.git(repo, "commit", "-m", "feature")

        jid = ex.submit(self.root, self.spec(repo=str(repo)))
        saved_spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual((saved_spec["base_ref"], saved_spec["base_sha"]), ("master", master_sha))
        self.assertFalse((self.root / "default_ref.json").exists())
        with patch.object(ex, "agent_args", return_value=([sys.executable, "-c", "print('CHECK')"], None)):
            ex.execute(self.root, jid)
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual((receipt["base_ref"], receipt["base_sha"]), ("master", master_sha))
        self.assertEqual(receipt["git_head"], master_sha)

    def test_validate_with_explicit_ref(self):
        """Test validate when an explicit ref is provided."""
        repo = self.init_repo()
        
        # Add a feature branch
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "test.txt").write_text("test", encoding="utf-8")
        ex.git(repo, "add", "test.txt")
        ex.git(repo, "commit", "-m", "add test file")
        ex.git(repo, "checkout", "master")
        
        # Create default_ref.json with a different ref
        config = {"ref": "other-branch"}
        ex.json_write(self.root / "default_ref.json", config)
        
        # Test validate with explicit ref
        spec = self.spec(repo=str(repo), ref="feature-branch")
        clean = ex.validate(spec, self.root)
        
        # Should use the explicit ref, not the default base rule
        self.assertEqual(clean["base_ref"], "feature-branch")
        self.assertEqual(clean["base_sha"], ex.git(repo, "rev-parse", "feature-branch"))
        self.assertEqual(clean["base_ref_source"], "explicit")
        self.assertEqual(clean["ref"], "feature-branch")  # Explicit ref is preserved

    def test_explicit_head_keeps_git_head_semantics(self):
        repo = self.init_repo()
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "feature.txt").write_text("feature", encoding="utf-8")
        ex.git(repo, "add", "feature.txt")
        ex.git(repo, "commit", "-m", "feature")
        head_sha = ex.git(repo, "rev-parse", "HEAD")

        clean = ex.validate(self.spec(repo=str(repo), ref="HEAD"), self.root)
        self.assertEqual((clean["base_ref"], clean["base_sha"]), ("HEAD", head_sha))
        self.assertEqual(clean["base_ref_source"], "explicit")

    def test_doctor_command(self):
        """Test the doctor command."""
        # Create a mock repo for testing
        repo = self.init_repo()
        
        # Add a feature branch
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "test.txt").write_text("test", encoding="utf-8")
        ex.git(repo, "add", "test.txt")
        ex.git(repo, "commit", "-m", "add test file")
        ex.git(repo, "checkout", "master")
        
        # Capture the output of the doctor command
        with patch("sys.argv", ["executor.py", "--root", str(self.root), "doctor"]):
            captured_output = []
            with patch("builtins.print") as mock_print:
                def capture_print(*args, **kwargs):
                    if args:
                        captured_output.append(args[0])
                mock_print.side_effect = capture_print
                try:
                    with patch.object(ex, "SOURCE", repo / "services" / "aiye-local-executor" / "executor.py"):
                        ex.main(["--root", str(self.root), "doctor"])
                except SystemExit:
                    pass
        
        # Verify the doctor output contains expected information
        output = "\n".join(captured_output)
        
        # Check that the output is JSON and contains the expected fields
        try:
            doctor_data = json.loads(output)
            
            # Check for expected fields
            self.assertIn("root", doctor_data)
            self.assertIn("tools", doctor_data)
            self.assertIn("supervisor", doctor_data)
            self.assertIn("provider_readiness", doctor_data)
            self.assertIn("shared_tree", doctor_data)
            self.assertIn("default_base", doctor_data)
            self.assertIn("ancestor_check", doctor_data)
            
            # Check shared_tree fields
            self.assertIn("branch", doctor_data["shared_tree"])
            self.assertIn("sha", doctor_data["shared_tree"])
            
            # Check default_base fields
            self.assertIn("default_ref", doctor_data["default_base"])
            self.assertIn("default_ref_source", doctor_data["default_base"])
            self.assertEqual(doctor_data["default_base"]["default_ref"], "master")
            self.assertTrue(doctor_data["default_base"]["default_base_sha"])
            
            # Check ancestor_check
            self.assertIn(doctor_data["ancestor_check"], ["is_ancestor", "not_ancestor", "unknown", "error"])
            
        except json.JSONDecodeError:
            self.fail(f"Doctor output is not valid JSON: {output}")

    def test_child_passing_same_repo_inherits_parent_base_sha(self):
        """Spawn child that names the same repo (and omits ref) must pin the parent's base_sha,
        not re-resolve the default branch."""
        repo = self.init_repo()
        master_sha = ex.git(repo, "rev-parse", "HEAD")
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "feature.txt").write_text("feature", encoding="utf-8")
        ex.git(repo, "add", "feature.txt")
        ex.git(repo, "commit", "-m", "feature")
        feature_sha = ex.git(repo, "rev-parse", "HEAD")
        ex.git(repo, "checkout", "master")

        parent = ex.submit(self.root, self.spec(repo=str(repo), ref="feature-branch",
                                                mode="code", allow_edits=True, max_seconds=600))
        parent_spec = ex.json_read(ex.job_dir(self.root, parent) / "spec.json")
        self.assertEqual(parent_spec["base_sha"], feature_sha)
        ex.set_status(self.root, parent, "RUNNING", pid=1, started_at=ex.utc())

        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": parent}):
            child = ex.submit(self.root, self.spec(agent="cursor", repo=str(repo),
                                                   mode="code", allow_edits=True, max_seconds=300))
        child_spec = ex.json_read(ex.job_dir(self.root, child) / "spec.json")
        self.assertEqual(child_spec["base_sha"], feature_sha)
        self.assertNotEqual(child_spec["base_sha"], master_sha)
        self.assertEqual(child_spec["base_ref_source"], "explicit")

    def test_worktree_uses_recorded_base_sha_not_moved_branch(self):
        """While queued, a named branch may advance; worktree must still start at submit's base_sha."""
        repo = self.init_repo()
        ex.git(repo, "checkout", "-b", "moving-branch")
        (repo / "a.txt").write_text("a", encoding="utf-8")
        ex.git(repo, "add", "a.txt")
        ex.git(repo, "commit", "-m", "first")
        recorded = ex.git(repo, "rev-parse", "HEAD")

        clean = ex.validate(self.spec(repo=str(repo), ref="moving-branch",
                                      mode="code", allow_edits=True), self.root)
        self.assertEqual(clean["base_sha"], recorded)

        (repo / "b.txt").write_text("b", encoding="utf-8")
        ex.git(repo, "add", "b.txt")
        ex.git(repo, "commit", "-m", "second-while-queued")
        moved = ex.git(repo, "rev-parse", "moving-branch")
        self.assertNotEqual(moved, recorded)

        worktree, _ = ex.create_worktree(self.root, "jx-basefix000001", clean)
        self.assertEqual(ex.git(worktree, "rev-parse", "HEAD"), recorded)
        self.assertNotEqual(ex.git(worktree, "rev-parse", "HEAD"), moved)

    def test_invalid_configured_default_ref_fails_submission(self):
        """A stale default_ref.json must fail submit/validate, not silently pick another base."""
        repo = self.init_repo()
        ex.json_write(self.root / "default_ref.json", {"ref": "missing-branch"})
        with self.assertRaisesRegex(ValueError, r"default_ref\.json ref 'missing-branch' does not resolve"):
            ex.validate(self.spec(repo=str(repo)), self.root)

    def test_invalid_env_default_ref_fails_submission(self):
        """An unresolvable AIYE_DEFAULT_REF must fail submit/validate, not fall through."""
        repo = self.init_repo()
        with patch.dict(os.environ, {"AIYE_DEFAULT_REF": "missing-env-branch"}):
            with self.assertRaisesRegex(ValueError, r"AIYE_DEFAULT_REF ref 'missing-env-branch' does not resolve"):
                ex.validate(self.spec(repo=str(repo)), self.root)

    def test_empty_configured_default_ref_fails_submission(self):
        """Present default_ref.json with an empty ref must fail, not fall through."""
        repo = self.init_repo()
        head_sha = ex.git(repo, "rev-parse", "HEAD")
        for bad in ({"ref": ""}, {"ref": "   "}, {}, {"ref": None}, {"ref": 12}):
            ex.json_write(self.root / "default_ref.json", bad)
            with self.assertRaisesRegex(ValueError, r"default_ref\.json ref"):
                ex.validate(self.spec(repo=str(repo)), self.root)
        # Control: an explicit HEAD config resolves the shared checkout HEAD.
        ex.json_write(self.root / "default_ref.json", {"ref": "HEAD"})
        clean = ex.validate(self.spec(repo=str(repo)), self.root)
        self.assertEqual((clean["base_ref"], clean["base_sha"]), ("HEAD", head_sha))
        self.assertEqual(clean["base_ref_source"], "configured_default")

    def test_empty_env_default_ref_fails_submission(self):
        """Present but empty AIYE_DEFAULT_REF must fail, not fall through."""
        repo = self.init_repo()
        with patch.dict(os.environ, {"AIYE_DEFAULT_REF": ""}):
            with self.assertRaisesRegex(ValueError, r"AIYE_DEFAULT_REF ref is empty"):
                ex.validate(self.spec(repo=str(repo)), self.root)

    def test_configured_head_resolves_shared_checkout_head(self):
        """{"ref":"HEAD"} means the repo tree HEAD at submit, recorded as its sha."""
        repo = self.init_repo()
        ex.git(repo, "checkout", "-b", "feature-branch")
        (repo / "feature.txt").write_text("feature", encoding="utf-8")
        ex.git(repo, "add", "feature.txt")
        ex.git(repo, "commit", "-m", "feature")
        head_sha = ex.git(repo, "rev-parse", "HEAD")
        ex.json_write(self.root / "default_ref.json", {"ref": "HEAD"})
        resolved_ref, resolved_sha, source = ex.resolve_default_base(repo, self.root)
        self.assertEqual((resolved_ref, resolved_sha, source), ("HEAD", head_sha, "configured_default"))
        clean = ex.validate(self.spec(repo=str(repo)), self.root)
        self.assertEqual((clean["base_ref"], clean["base_sha"]), ("HEAD", head_sha))
        self.assertEqual(clean["base_ref_source"], "configured_default")

    def test_ambiguous_master_and_main_fails_without_origin_head(self):
        """Without origin/HEAD, both master and main present must fail clearly."""
        repo = self.init_repo()
        master_sha = ex.git(repo, "rev-parse", "master")
        ex.git(repo, "branch", "main", master_sha)
        with self.assertRaisesRegex(
            ValueError,
            r"origin/HEAD is absent and both 'master' and 'main' exist; set default_ref\.json",
        ):
            ex.validate(self.spec(repo=str(repo)), self.root)
        # Owner pins the default explicitly — submission proceeds.
        ex.json_write(self.root / "default_ref.json", {"ref": "main"})
        clean = ex.validate(self.spec(repo=str(repo)), self.root)
        self.assertEqual((clean["base_ref"], clean["base_sha"]), ("main", master_sha))
        self.assertEqual(clean["base_ref_source"], "configured_default")

    def test_legacy_main_alone_is_used_when_master_absent(self):
        """A sole main branch (no master, no origin/HEAD) remains a valid legacy default."""
        import subprocess
        repo = self.projects / "main-only-repo"
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
        (repo / "AGENTS.md").write_text("# main-only\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "AGENTS.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        main_sha = ex.git(repo, "rev-parse", "main")
        resolved_ref, resolved_sha, source = ex.resolve_default_base(repo, self.root)
        self.assertEqual((resolved_ref, resolved_sha, source), ("main", main_sha, "legacy_default_branch"))

    def test_ordinary_after_pins_predecessor_git_head_and_records_base(self):
        """@after worktree starts at the predecessor's git_head even if that job branch tip moved; receipt records the base."""
        from test_code_deliverable import UNCOMMITTED_BODY
        from test_executor import patch_agent_args

        repo = self.init_repo("after-pin-repo")
        author = ex.submit(self.root, self.spec(
            mode="code", allow_edits=True, repo=str(repo), ticket="T-AFTER-PIN",
            prompt="Implement the bounded change.", purpose="after pin"))
        with patch_agent_args([sys.executable, "-c", UNCOMMITTED_BODY]):
            ex.execute(self.root, author)
        author_rec = ex.json_read(ex.job_dir(self.root, author) / "receipt.json")
        pinned = author_rec["git_head"]
        self.assertTrue(re.fullmatch(r"[0-9a-f]{40,64}", pinned), pinned)
        branch = author_rec["git_branch"]
        # Advance the author job branch tip after the predecessor finished.
        wt = Path(author_rec["workspace"])
        (wt / "extra.txt").write_text("moved", encoding="utf-8")
        ex.git(wt, "add", "extra.txt")
        ex.git(wt, "-c", "user.name=test", "-c", "user.email=test@localhost",
               "commit", "-m", "branch moved after predecessor finished")
        moved = ex.git(repo, "rev-parse", branch)
        self.assertNotEqual(moved, pinned)

        follower = ex.submit(self.root, self.spec(
            agent="codex", mode="audit", repo=str(repo), ref="@after", after=author, role="review"))
        follower_spec = ex.json_read(ex.job_dir(self.root, follower) / "spec.json")
        self.assertEqual(follower_spec["ref"], "@after")
        # base_sha is filled when the worktree is created (predecessor may not be done at submit).
        with patch.object(ex, "agent_args", return_value=([sys.executable, "-c", "print('REVIEW_VERDICT: PASS')"], None)):
            ex.execute(self.root, follower)
        saved = ex.json_read(ex.job_dir(self.root, follower) / "spec.json")
        receipt = ex.json_read(ex.job_dir(self.root, follower) / "receipt.json")
        self.assertEqual(saved["base_sha"], pinned)
        self.assertEqual(saved["base_ref"], pinned)
        self.assertEqual(saved["base_ref_source"], "after_git_head")
        self.assertEqual((receipt["base_ref"], receipt["base_sha"]), (pinned, pinned))
        self.assertEqual(receipt["base_ref_source"], "after_git_head")
        self.assertEqual(receipt["git_head"], pinned)  # started (and stayed) on the pinned artifact
        self.assertFalse((Path(receipt["workspace"]) / "extra.txt").exists())


if __name__ == "__main__":
    unittest.main()
