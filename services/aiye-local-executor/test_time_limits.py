"""Time limits per model, idle kill, continue-from-snapshot (owner 2026-12-02: MiniMax code jobs need hours, hung ones must die early)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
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
import project_registry
import remote_transport as rt


def kill_tree(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def run(code, idle, max_seconds=40):
    folder = Path(tempfile.mkdtemp())
    res = rt.LocalTransport().launch(argv=[sys.executable, "-u", "-c", code], feed=None, workdir=folder, folder=folder, max_seconds=max_seconds,
                                     env=dict(os.environ), on_start=lambda pid: None, stop_tree=kill_tree, idle_seconds=idle)
    return res


class IdleKillTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(rt, "IDLE_CHECK_EVERY", 2)       # look at the logs every second
        p.start()
        self.addCleanup(p.stop)

    def test_a_silent_job_is_killed_as_idle_long_before_the_wall_clock(self):
        res = run("import time; time.sleep(60)", idle=2)
        self.assertEqual(res.status, "TIMED_OUT")
        self.assertIn("idle limit", res.reason)

    def test_a_job_that_keeps_writing_is_not_killed(self):
        res = run("import time\nfor i in range(7):\n    print('step', i)\n    time.sleep(1)", idle=3)
        self.assertEqual((res.status, res.exit_code), ("SUCCEEDED", 0))

    def test_idle_zero_means_off(self):
        res = run("import time; time.sleep(4)", idle=0, max_seconds=30)
        self.assertEqual(res.status, "SUCCEEDED")


class TimeLimitConfigTests(unittest.TestCase):
    def test_minimax_code_gets_hours_but_audit_and_others_are_untouched(self):
        self.assertEqual(ex.time_floor("opencode", "code", {}), 10800)
        self.assertEqual(ex.time_floor("opencode", "audit", {}), 0)
        self.assertEqual(ex.time_floor("codex", "code", {}), 0)
        self.assertEqual(ex.time_floor("opencode", "code", {"experiment": "why"}), 0)
        with patch.dict(os.environ, {"AIYE_TIME_FLOORS": "off"}):
            self.assertEqual(ex.time_floor("opencode", "code", {}), 0)

    def test_idle_limit_only_for_the_configured_agent(self):
        # owner 2026-12-22 (K12): the blind 600 s window is gone; the window is 1800 s and the kill needs
        # a live-work signal (no log growth AND no CPU progress), not a timer.
        self.assertEqual(ex.idle_limit({"agent": "opencode"}), 1800.0)
        self.assertEqual(ex.idle_limit({"agent": "claude"}), 0.0)
        with patch.dict(os.environ, {"AIYE_IDLE_KILL": "off"}):
            self.assertEqual(ex.idle_limit({"agent": "opencode"}), 0.0)

    def test_a_job_can_opt_out_of_the_idle_kill(self):
        self.assertEqual(ex.idle_limit({"agent": "opencode", "idle_kill": False}), 0.0)
        self.assertEqual(ex.idle_limit({"agent": "opencode", "idle_kill": True}), 1800.0)
        with patch.dict(os.environ, {"AIYE_IDLE_KILL": "off"}):
            self.assertEqual(ex.idle_limit({"agent": "opencode", "idle_kill": True}), 0.0)

    def test_the_ceiling_allows_four_hours(self):
        self.assertEqual(ex.MAX_SECONDS, 14400)

    def test_validate_raises_a_short_limit_and_remembers_the_request(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        projects = Path(tmp.name) / "projects"
        projects.mkdir()
        root = Path(tmp.name) / "hub"
        for p in (patch.object(project_registry, "REGISTRY_PATH", Path(tmp.name) / "projects.json"),
                  patch.object(ep, "PROJECTS_ROOT", projects), patch.object(ex.budget, "BUDGET_DIR", root / "budget")):
            p.start()
            self.addCleanup(p.stop)
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x.invalid"}
        with patch.dict(os.environ, env):
            repo, _ = ep.init_repo("proj")
        spec = {"agent": "opencode", "kind": "code", "mode": "code", "allow_edits": True, "prompt": "Add a module.", "max_seconds": 900,
                "max_turns": 10, "repo": str(repo), "ticket": "TEST-TIME-001", "model": "minimax/MiniMax-M3", "role": "implement"}
        clean = ex.validate(dict(spec), root)
        self.assertEqual((clean["max_seconds"], clean["max_seconds_requested"]), (10800, 900))
        audit = ex.validate({**spec, "mode": "audit", "allow_edits": False, "kind": "reasoning", "role": "analyze"}, root)
        self.assertEqual(audit["max_seconds"], 900)
        self.assertNotIn("max_seconds_requested", audit)

        long = ex.validate({**spec, "max_seconds": 21600, "path_scope": ["src"]}, root)
        self.assertEqual(long["max_seconds"], 21600)
        self.assertTrue(ex.long_minimax(long))
        for change in ({"path_scope": []}, {"max_seconds": 21601}, {"agent": "codex", "model": ""}):
            with self.assertRaises(ValueError):
                ex.validate({**spec, "max_seconds": 21600, "path_scope": ["src"], **change}, root)


class ContinuationTests(unittest.TestCase):
    def folder(self, evidence, head="a" * 40):
        d = Path(tempfile.mkdtemp())
        (d / "receipt.json").write_text(json.dumps({"git_head": head, "outcome": {"evidence": evidence}}), encoding="utf-8")
        return d

    base = {"mode": "code", "repo": r"C:\projects\x", "agent": "opencode"}
    diag = {"class": "timeout"}

    def test_a_timed_out_code_job_with_a_snapshot_continues_from_it(self):
        self.assertEqual(ex.continuation_head(dict(self.base), self.folder("COMMITTED_BY_HUB"), self.diag, 1), "a" * 40)
        self.assertEqual(ex.continuation_head(dict(self.base), self.folder("COMMITTED"), self.diag, 2), "a" * 40)

    def test_order_author_timeout_continues_before_the_salvage_fallback(self):
        spec = {**self.base, "order_id": "od-123456789abc", "step_id": "author"}
        self.assertEqual(ex.continuation_head(spec, self.folder("COMMITTED_BY_HUB"), self.diag, 1), "a" * 40)

    def test_nothing_to_continue_from_means_no_continuation(self):
        for evidence in ("NO_CHANGES", "UNCOMMITTED_CHANGES", None):
            self.assertIsNone(ex.continuation_head(dict(self.base), self.folder(evidence), self.diag, 1), evidence)
        self.assertIsNone(ex.continuation_head(dict(self.base), self.folder("COMMITTED_BY_HUB", head="main"), self.diag, 1))

    def test_a_provider_quota_refusal_with_commits_continues_on_the_next_provider(self):
        limit = {"class": "limit"}
        self.assertEqual(ex.continuation_head(dict(self.base), self.folder("COMMITTED"), limit, 2), "a" * 40)        # jx-4bf2e2ba9d70: 2 own commits, then MiniMax 2056
        self.assertEqual(ex.continuation_head(dict(self.base), self.folder("COMMITTED_BY_HUB"), limit, 1), "a" * 40)
        self.assertIsNone(ex.continuation_head(dict(self.base), self.folder("NO_CHANGES"), limit, 1))                # nothing to continue from
        self.assertIsNone(ex.continuation_head(dict(self.base), self.folder("COMMITTED"), limit, ex.MAX_ATTEMPTS))

    def test_the_minimax_quota_line_is_recognised_as_a_limit_stop(self):
        import diagnose
        line = "Error: Token Plan usage limit reached: Upgrade your Token Plan or purchase Credits for more usage. (2056)"
        self.assertTrue(diagnose.limit_stop_line("", "working..." + chr(10) + line))
        self.assertIsNone(diagnose.limit_stop_line("all good", "a normal warning"))

    def test_other_failures_audit_jobs_in_place_and_exhausted_attempts_are_left_alone(self):
        f = self.folder("COMMITTED_BY_HUB")
        self.assertIsNone(ex.continuation_head(dict(self.base), f, {"class": "agent_error"}, 1))
        self.assertIsNone(ex.continuation_head({**self.base, "mode": "audit"}, f, self.diag, 1))
        self.assertIsNone(ex.continuation_head({**self.base, "in_place": True}, f, self.diag, 1))
        self.assertIsNone(ex.continuation_head({**self.base, "loop_deadline_at": 1}, f, self.diag, 1))
        self.assertIsNone(ex.continuation_head(dict(self.base), f, self.diag, ex.MAX_ATTEMPTS))
        with patch.dict(os.environ, {"AIYE_CONTINUE_FROM_SNAPSHOT": "off"}):
            self.assertIsNone(ex.continuation_head(dict(self.base), f, self.diag, 1))


class LongMiniMaxTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.jid = "jx-111111111111"
        self.folder = self.root / "jobs" / self.jid
        self.folder.mkdir(parents=True)
        self.base = "a" * 40
        self.head = "b" * 40
        self.spec = {"agent": "opencode", "model": "minimax/MiniMax-M3", "mode": "code",
                     "repo": str(self.root / "repo"), "allow_edits": True, "kind": "code", "role": "implement",
                     "max_seconds": 21600, "max_turns": 100, "client": "test",
                     "path_scope": ["src"], "base_sha": self.base, "required_artifacts": ["src/result.py"],
                     "expected_outputs": ["src/result.py"], "run_tests": True}
        self.rec = {"git_head": self.head, "base_sha": self.base, "state": "FAILED",
                    "outcome": {"evidence": "COMMITTED_BY_HUB"},
                    "git_evidence": {"committed_delta": True, "working_tree_dirty": False, "checkpoint_scope_ok": True}}
        self.write_receipt()
        (self.folder / "prompt.txt").write_text("Finish the declared implementation.", encoding="utf-8")

    def write_receipt(self, **changes):
        ex.json_write(self.folder / "receipt.json", {**self.rec, **changes})

    def test_opt_in_and_bounded_ceiling(self):
        self.assertTrue(ex.long_minimax(self.spec))
        for delta in ({"max_seconds": 14400}, {"max_seconds": 21601}, {"path_scope": []},
                      {"mode": "audit"}, {"agent": "codex"}, {"model": "local/qwen"},
                      {"in_place": True}, {"sensitive": True}, {"experiment": "test"}):
            self.assertFalse(ex.long_minimax({**self.spec, **delta}), delta)

    def test_timeout_turn_stop_and_incomplete_requirements_resume(self):
        for cls in ("timeout", "max_turns", "incomplete_checkpoint"):
            self.assertEqual(ex.continuation_head(self.spec, self.folder, {"class": cls}, 1), self.head)
        for cls in ("limit", "auth", "agent_error", "supervisor_restart"):
            self.assertIsNone(ex.continuation_head(self.spec, self.folder, {"class": cls}, 1))

    def test_no_progress_no_retry(self):
        for change in ({"git_head": self.base}, {"git_evidence": {"committed_delta": False}},
                       {"git_evidence": {"committed_delta": True, "working_tree_dirty": True}},
                       {"reason": "PATH_SCOPE_VIOLATION: outside"}):
            self.write_receipt(**change)
            self.assertIsNone(ex.continuation_head(self.spec, self.folder, {"class": "timeout"}, 1), change)

    def test_cancel_deadline_and_attempts(self):
        d = {"class": "timeout"}
        self.assertIsNone(ex.continuation_head(self.spec, self.folder, d, ex.MAX_ATTEMPTS))
        self.assertIsNone(ex.continuation_head({**self.spec, "loop_deadline_at": 1}, self.folder, d, 1))
        (self.folder / "cancel.request").touch()
        self.assertIsNone(ex.continuation_head(self.spec, self.folder, d, 1))

    def test_retry_reuses_checkpoint_model_scope_artifacts_and_is_idempotent(self):
        captured = []
        child = "jx-222222222222"
        def submit(root, raw, internal=False):
            self.assertTrue(internal)
            captured.append(raw)
            d = root / "jobs" / child
            d.mkdir()
            ex.json_write(d / "spec.json", raw)
            return child
        diag = {"class": "max_turns", "autorepair": "none", "evidence": "turn cap"}
        with patch.object(ex, "submit", submit), patch.object(ex, "seshat_unreconciled_dispatch", return_value=None):
            self.assertEqual(ex.autorepair(self.root, self.jid, self.folder, self.spec, diag), child)
            self.assertEqual(ex.autorepair(self.root, self.jid, self.folder, self.spec, diag), child)
        self.assertEqual(len(captured), 1)
        r = captured[0]
        self.assertEqual((r["ref"], r["ref_sha"], r["agent"], r["model"], r["attempt"]),
                         (self.head, self.head, "opencode", self.spec["model"], 2))
        for key in ("path_scope", "required_artifacts", "expected_outputs", "run_tests", "max_seconds"):
            self.assertEqual(r[key], self.spec[key], key)
        self.assertIn("turn cap", r["prompt"])

    def test_autorepair_refuses_without_checkpoint_and_on_auth_or_stop(self):
        with patch.object(ex, "submit") as submit, patch.object(ex, "seshat_unreconciled_dispatch", return_value=None):
            self.write_receipt(git_head=self.base)
            self.assertIsNone(ex.autorepair(self.root, self.jid, self.folder, self.spec, {"class": "timeout", "autorepair": "retry_same"}))
            self.write_receipt()
            self.assertIsNone(ex.autorepair(self.root, self.jid, self.folder, self.spec, {"class": "auth", "autorepair": "retry_same"}))
            (self.folder / "cancel.request").touch()
            self.assertIsNone(ex.autorepair(self.root, self.jid, self.folder, self.spec, {"class": "timeout", "autorepair": "retry_same"}))
            submit.assert_not_called()


class HydraScopedWorktreeTests(unittest.TestCase):
    def test_pinned_hw_worktree_and_no_implicit_publish(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        test_support.use_git_identity(self)
        base = Path(td.name)
        repo = base / "repo"
        repo.mkdir()
        ex.git(repo, "init")
        (repo / "tools").mkdir()
        (repo / "tools" / "hydra-work.ps1").write_text("# fixture")
        (repo / "src").mkdir()
        (repo / "src" / "one.py").write_text("x=1")
        ex.git(repo, "add", ".")
        ex.git(repo, "commit", "-m", "base")
        sha = ex.git(repo, "rev-parse", "HEAD")
        hookdir = repo / ".git" / "hooks"
        (hookdir / "reference-transaction").write_text(
            '#!/bin/sh' + chr(10) + '[ "$1" = prepared ] || exit 0' + chr(10) +
            'while read old new ref; do case "$ref" in refs/heads/hw/hub-*) git show-ref --verify --quiet "$ref" && continue; [ "$HYDRA_ALLOW_BRANCH" = 1 ] || exit 1;; esac; done' + chr(10),
            encoding="utf-8", newline=chr(10))
        (hookdir / "post-commit").write_text(
            '#!/bin/sh' + chr(10) + '[ "$HYDRA_SYNC_RUNNING" = 1 ] || echo published > published.txt' + chr(10),
            encoding="utf-8", newline=chr(10))
        root = base / "hub"
        (root / "worktrees").mkdir(parents=True)
        spec = {"repo": str(repo), "mode": "code", "path_scope": ["src"], "ref": sha, "base_sha": sha}
        with patch.object(ex.project_registry, "resolve_repo", return_value=str(repo)):
            self.assertTrue(ex.hydra_scoped_job(spec))
            self.assertFalse(ex.hydra_scoped_job({**spec, "path_scope": []}))
            wt, branch = ex.create_worktree(root, "jx-123456789abc", spec)
        self.assertEqual(branch, "hw/hub-123456789abc")
        self.assertEqual(ex.git(wt, "rev-parse", "HEAD"), sha)
        (wt / "src" / "one.py").write_text("x=2")
        (wt / "src" / "two.py").write_text("y=3")
        newsha = ex.snapshot_commit(wt, "jx-123456789abc", defer_hydra_publish=True)
        self.assertTrue(newsha)
        self.assertFalse((wt / "published.txt").exists())
        ev = ex.long_checkpoint_evidence(wt, sha, newsha, [["src"]])
        self.assertTrue(ev["checkpoint_scope_ok"], ev)
        self.assertEqual(set(ev["checkpoint_paths"]), {"src/one.py", "src/two.py"})
        self.assertFalse(ev["working_tree_dirty"])
        self.assertFalse(ex.long_checkpoint_evidence(wt, sha, newsha, [["docs"]])["checkpoint_scope_ok"])
        (wt / "uncommitted.txt").write_text("not in checkpoint")
        self.assertTrue(ex.long_checkpoint_evidence(wt, sha, newsha, [["src"]])["working_tree_dirty"])
        ex.git(repo, "worktree", "remove", "--force", str(wt))
        self.assertEqual(ex.git(repo, "rev-parse", "HEAD"), sha)

if __name__ == "__main__":
    unittest.main()
