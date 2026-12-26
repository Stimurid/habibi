"""K12 (owner 2026-12-22, 'zero waste: never discard work, always repair on top').

A failed or killed author job must never lose its work:
  (A) the hub snapshots the edits on the job's own branch, names the offending paths in the receipt and
      keeps the job FAILED; a continuation starts from that snapshot with a widened scope;
  (B) the idle kill is by live-work signal (no log growth AND no CPU progress), not by a blind timer.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex  # noqa: E402
import remote_transport as rt  # noqa: E402
from test_executor import ExecBase, patch_agent_args  # noqa: E402

WRITES_IN_AND_OUT_OF_SCOPE = (
    "from pathlib import Path\n"
    "Path('src').mkdir(exist_ok=True)\n"
    "Path('other').mkdir(exist_ok=True)\n"
    "Path('src/ok.py').write_text('inside = 1\\n', encoding='utf-8')\n"
    "Path('other/bad.py').write_text('outside = 1\\n', encoding='utf-8')\n"
)


def kill_tree(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


class ScopeViolationSnapshotTests(ExecBase):
    """(A) a scope violation is a failure of the job, never of the work it did."""

    def run_job(self, jid, code):
        with patch_agent_args([sys.executable, "-c", code]):
            ex.execute(self.root, jid)

    def scoped_job(self, name="scope-repo", scope=("src",)):
        repo = self.init_repo(name)
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-SCOPE-001", path_scope=list(scope)))
        return repo, jid

    def test_a_scope_violation_snapshots_the_work_and_names_the_offending_paths(self):
        repo, jid = self.scoped_job()
        self.run_job(jid, WRITES_IN_AND_OUT_OF_SCOPE)
        folder = ex.job_dir(self.root, jid)
        receipt = ex.json_read(folder / "receipt.json")
        # the job stays FAILED
        self.assertEqual(receipt["state"], "FAILED")
        self.assertTrue(receipt["reason"].startswith("PATH_SCOPE_VIOLATION"), receipt["reason"])
        # the work is not lost: the hub committed it as a snapshot
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        snapshot = receipt["outcome"]["snapshot_by_hub"]
        self.assertRegex(snapshot, r"^[0-9a-f]{40,64}$")
        self.assertEqual(receipt["git_head"], snapshot)
        # the receipt names the paths the agent touched outside its scope
        self.assertEqual(receipt["outcome"]["scope_quarantine"], ["other/bad.py"])
        self.assertEqual(receipt["scope_quarantine"], ["other/bad.py"])
        # the snapshot sits on the job's own branch and is never pushed or merged
        branch = "aiye/exec-" + jid[3:]
        self.assertEqual(ex.git(repo, "rev-parse", branch), snapshot)
        self.assertIn("aiye snapshot " + jid, ex.git(repo, "log", "-1", "--pretty=%s", branch))
        # the committed snapshot really carries the agent's files
        listed = ex.git(repo, "show", "--name-only", "--pretty=", snapshot).split()
        self.assertIn("other/bad.py", listed)
        self.assertIn("src/ok.py", listed)
        # and the worktree is clean afterwards
        self.assertEqual(ex.git(Path(receipt["workspace"]), "status", "--short"), "")

    def test_a_scope_violation_does_not_touch_the_repository_itself(self):
        repo, jid = self.scoped_job()
        before = ex.git(repo, "rev-parse", "HEAD")
        self.run_job(jid, WRITES_IN_AND_OUT_OF_SCOPE)
        self.assertEqual(ex.git(repo, "rev-parse", "HEAD"), before)

    def test_a_plain_failure_with_partial_work_is_snapshotted_but_stays_failed(self):
        # The order says *any* failed author job must keep real work.  A snapshot is not a promotion:
        # the job remains FAILED and only an explicit continuation may build on the artifact.
        repo = self.init_repo("plain-failure")
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-PLAIN-001"))
        self.run_job(jid, "from pathlib import Path\nPath('partial.txt').write_text('x', encoding='utf-8')\n"
                          "import sys\nsys.exit(3)\n")
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertFalse(receipt["outcome"].get("scope_quarantine"))
        self.assertEqual(ex.snapshot_continuation(self.root, jid), receipt["outcome"]["snapshot_by_hub"])


class ContinuationTests(ExecBase):
    """(A) the continuation: --after + --ref @after, and the `continue` helper."""

    def run_job(self, jid, code):
        with patch_agent_args([sys.executable, "-c", code]):
            ex.execute(self.root, jid)

    def failed_scoped_job(self):
        repo = self.init_repo("continuation-repo")
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-CONT-001", path_scope=["src"]))
        self.run_job(jid, WRITES_IN_AND_OUT_OF_SCOPE)
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual(receipt["state"], "FAILED")
        return repo, jid, receipt

    def test_the_failed_predecessor_resolves_as_continuable_not_green(self):
        repo, jid, receipt = self.failed_scoped_job()
        self.assertEqual(ex.resolve_dependency(self.root, jid), (ex.CONTINUABLE, jid))
        self.assertEqual(ex.snapshot_continuation(self.root, jid), receipt["outcome"]["snapshot_by_hub"])

    def test_a_follow_up_with_after_and_ref_at_after_starts_from_the_snapshot(self):
        repo, jid, receipt = self.failed_scoped_job()
        snapshot = receipt["outcome"]["snapshot_by_hub"]
        follower = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                                  repo=str(repo), ticket="K12-CONT-001", after=jid, ref="@after",
                                                  path_scope=["src", "other/bad.py"]))
        spec = ex.json_read(ex.job_dir(self.root, follower) / "spec.json")
        worktree, _branch = ex.create_worktree(self.root, follower, spec)
        self.assertEqual(ex.git(worktree, "rev-parse", "HEAD"), snapshot)
        self.assertTrue((worktree / "other" / "bad.py").is_file())
        self.assertEqual(ex.git(worktree, "status", "--short"), "")

    def test_continue_widens_the_scope_by_the_offending_paths_and_starts_from_the_snapshot(self):
        repo, jid, receipt = self.failed_scoped_job()
        snapshot = receipt["outcome"]["snapshot_by_hub"]
        rec = ex.continue_job(self.root, jid)
        self.assertEqual(rec["continued_from"], jid)
        self.assertEqual(rec["snapshot"], snapshot)
        self.assertEqual(rec["offending_paths"], ["other/bad.py"])
        self.assertEqual(rec["path_scope"], ["other/bad.py", "src"])
        spec = ex.json_read(ex.job_dir(self.root, rec["job_id"]) / "spec.json")
        self.assertEqual((spec["after"], spec["ref"]), (jid, "@after"))
        self.assertEqual(spec["path_scope"], ["other/bad.py", "src"])
        self.assertEqual(spec["mode"], "code")
        self.assertTrue(spec["allow_edits"])
        # the new job really starts from the snapshot
        worktree, _branch = ex.create_worktree(self.root, rec["job_id"], spec)
        self.assertEqual(ex.git(worktree, "rev-parse", "HEAD"), snapshot)
        self.assertEqual((worktree / "other" / "bad.py").read_text(encoding="utf-8"), "outside = 1\n")

    def test_continue_accepts_an_explicit_scope_instead_of_the_widened_one(self):
        repo, jid, receipt = self.failed_scoped_job()
        rec = ex.continue_job(self.root, jid, path_scope=["src", "other"])
        self.assertEqual(rec["path_scope"], ["other", "src"])
        spec = ex.json_read(ex.job_dir(self.root, rec["job_id"]) / "spec.json")
        self.assertEqual(spec["path_scope"], ["other", "src"])

    def test_continue_refuses_a_job_without_a_continuable_snapshot(self):
        repo = self.init_repo("no-snapshot")
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-CONT-002"))
        self.run_job(jid, "import sys\nsys.exit(4)\n")
        with self.assertRaises(ValueError):
            ex.continue_job(self.root, jid)

    def test_a_reader_after_a_failed_job_is_not_released_on_the_snapshot(self):
        # no false green: a review of a failed author is still cancelled, only a continuation may start
        repo, jid, receipt = self.failed_scoped_job()
        reader = ex.submit(self.root, self.spec(agent="auto", kind="code-review", mode="audit",
                                                repo=str(repo), ticket="K12-CONT-001", after=jid, ref="@after"))
        with patch.object(ex, "_run_job"):
            ex.schedule(self.root, {})
        self.assertEqual(ex.job_status(self.root, reader)["state"], "CANCELLED")

    def test_a_continuation_after_a_failed_job_is_released(self):
        repo, jid, receipt = self.failed_scoped_job()
        continuation = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                                     repo=str(repo), ticket="K12-CONT-001", after=jid, ref="@after",
                                                     path_scope=["src", "other/bad.py"]))
        with patch.object(ex, "_run_job"):
            started = ex.schedule(self.root, {})
        self.assertIn(continuation, started)
        self.assertNotEqual(ex.job_status(self.root, continuation)["state"], "CANCELLED")


class IdleKillSignalTests(unittest.TestCase):
    """(B) the idle kill needs BOTH signals: no log growth AND no CPU progress."""

    def setUp(self):
        patcher = patch.object(rt, "IDLE_CHECK_EVERY", 2)      # look at the logs every second
        patcher.start()
        self.addCleanup(patcher.stop)

    def launch(self, code, idle, max_seconds=40):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        return rt.LocalTransport().launch(argv=[sys.executable, "-u", "-c", code], feed=None, workdir=folder,
                                          folder=folder, max_seconds=max_seconds, env=dict(os.environ),
                                          on_start=lambda pid: None, stop_tree=kill_tree, idle_seconds=idle)

    def test_a_silent_job_is_killed_after_the_idle_window(self):
        res = self.launch("import time; time.sleep(60)", idle=2)
        self.assertEqual(res.status, "TIMED_OUT")
        self.assertIn("idle limit", res.reason)

    def test_a_job_that_keeps_writing_is_not_killed(self):
        res = self.launch("import time\nfor i in range(7):\n    print('step', i)\n    time.sleep(1)", idle=3)
        self.assertEqual((res.status, res.exit_code), ("SUCCEEDED", 0))

    def test_a_job_that_burns_cpu_without_writing_is_not_killed(self):
        # the live-work signal: no log growth, but the process tree is busy -> it is WORKING, not hung
        res = self.launch("x = 0\nwhile True:\n    x = (x * 31 + 7) % 1000003", idle=3, max_seconds=12)
        self.assertNotEqual(res.reason and res.reason.split(":")[0], "idle limit")
        self.assertEqual(res.status, "TIMED_OUT")       # the wall clock ended it, not the idle watchdog
        self.assertNotIn("idle limit", res.reason)

    def test_a_job_that_worked_before_the_first_look_is_not_killed(self):
        # the CPU baseline starts with the job: work done BEFORE the first look counts as progress, so a
        # busy job is never killed just because the idle window is shorter than the check interval
        with patch.object(rt, "IDLE_CHECK_EVERY", 10):      # the real interval: a look every ~5 s
            res = self.launch("x = 0\nwhile True:\n    x = (x * 31 + 7) % 1000003",
                              idle=2, max_seconds=16)
        # the wall clock ended it; the idle watchdog did not
        self.assertEqual(res.status, "TIMED_OUT")
        self.assertNotIn("idle limit", res.reason)
        self.assertIn("wall-clock", res.reason)

    def test_without_a_cpu_signal_the_job_is_not_killed(self):
        # an unreadable signal is not proof of a hang: no blind killer (owner 2026-12-22)
        with patch.object(rt, "live_work_cpu", return_value=(False, 0.0)):
            res = self.launch("import time; time.sleep(12)", idle=2, max_seconds=8)
        self.assertNotIn("idle limit", res.reason)
        self.assertEqual(res.status, "TIMED_OUT")


class IdleKillOptionTests(ExecBase):
    """(B) the per-job switch: idle_kill=false never idle-kills this job."""

    def run_job(self, jid, code):
        with patch_agent_args([sys.executable, "-c", code]):
            ex.execute(self.root, jid)

    def test_the_switch_is_recorded_in_the_spec_and_reaches_the_launcher(self):
        repo = self.init_repo("idle-switch")
        jid = ex.submit(self.root, self.spec(agent="opencode", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-IDLE-001", idle_kill=False))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertIs(spec["idle_kill"], False)
        self.assertEqual(ex.idle_limit(spec), 0.0)

    def test_the_default_is_on_and_recorded(self):
        repo = self.init_repo("idle-default")
        jid = ex.submit(self.root, self.spec(agent="opencode", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-IDLE-002"))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertIs(spec["idle_kill"], True)
        self.assertEqual(ex.idle_limit(spec), 1800.0)

    def test_a_job_that_must_not_be_idle_killed_survives_the_window(self):
        repo = self.init_repo("idle-never-kill")
        jid = ex.submit(self.root, self.spec(agent="opencode", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-IDLE-003", idle_kill=False))
        # the launcher would idle-kill this agent after 2 s, if the spec asked for it
        with patch.object(ex, "idle_limit", side_effect=lambda spec: 0.0 if spec.get("idle_kill") is False else 2.0):
            self.run_job(jid, "from pathlib import Path\nPath('done.txt').write_text('finished', encoding='utf-8')\n"
                              "import time\ntime.sleep(6)\nprint('done')")
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual(receipt["state"], "SUCCEEDED")
        self.assertNotIn("idle limit", str(receipt.get("reason") or ""))

    def test_the_same_agent_is_idle_killed_when_the_switch_is_on(self):
        repo = self.init_repo("idle-kill-yes")
        jid = ex.submit(self.root, self.spec(agent="opencode", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-IDLE-004"))
        with patch.object(ex, "idle_limit", return_value=2.0):
            self.run_job(jid, "import time; time.sleep(60)")
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual(receipt["state"], "TIMED_OUT")
        self.assertIn("idle limit", receipt["reason"])

    def test_a_job_killed_by_idle_keeps_its_snapshot_and_can_be_continued(self):
        repo = self.init_repo("idle-snapshot")
        jid = ex.submit(self.root, self.spec(agent="opencode", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="K12-IDLE-005", path_scope=["src"]))
        body = ("from pathlib import Path\n"
                "Path('src').mkdir(exist_ok=True)\n"
                "Path('src/partial.py').write_text('work before the silence', encoding='utf-8')\n"
                "import time\ntime.sleep(60)\n")
        with patch.object(ex, "idle_limit", return_value=2.0):
            self.run_job(jid, body)
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual(receipt["state"], "TIMED_OUT")
        self.assertIn("idle limit", receipt["reason"])
        # the killed job keeps its work as a snapshot and the continuation may start from it
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertEqual(ex.snapshot_continuation(self.root, jid), receipt["outcome"]["snapshot_by_hub"])
        rec = ex.continue_job(self.root, jid)
        self.assertEqual(rec["snapshot"], receipt["outcome"]["snapshot_by_hub"])
        spec = ex.json_read(ex.job_dir(self.root, rec["job_id"]) / "spec.json")
        worktree, _branch = ex.create_worktree(self.root, rec["job_id"], spec)
        self.assertEqual(ex.git(worktree, "rev-parse", "HEAD"), receipt["outcome"]["snapshot_by_hub"])
        self.assertEqual((worktree / "src" / "partial.py").read_text(encoding="utf-8"), "work before the silence")


class IdleWindowConfigTests(unittest.TestCase):
    def test_the_old_blind_window_is_gone(self):
        models = json.loads((Path(__file__).resolve().parent / "models.json").read_text(encoding="utf-8"))
        self.assertEqual(models["time_limits"]["idle_seconds"]["opencode"], 1800)

    def test_the_environment_switch_still_works(self):
        with patch.dict(os.environ, {"AIYE_IDLE_KILL": "off"}):
            self.assertEqual(ex.idle_limit({"agent": "opencode"}), 0.0)


class CommandLineSurfaceTests(ExecBase):
    """The two caller-facing surfaces: `executor.py continue` and the submit switch."""

    def test_the_continue_helper_is_wired_to_the_command_line(self):
        captured = {}

        def fake_continue(root, jid, **kwargs):
            captured["jid"] = jid
            captured.update(kwargs)
            return {"job_id": "jx-000000000000", "continued_from": jid, "snapshot": "a" * 40,
                    "path_scope": kwargs.get("path_scope") or [], "offending_paths": [], "state": "QUEUED"}

        with patch.object(ex, "continue_job", fake_continue), patch.object(ex, "start_daemon", return_value=0):
            ex.main(["--root", str(self.root), "continue", "jx-123456789abc",
                     "--path-scope", "src", "--path-scope", "other", "--ticket", "K12-CLI-001"])
        self.assertEqual(captured["jid"], "jx-123456789abc")
        self.assertEqual(captured["path_scope"], ["src", "other"])
        self.assertEqual(captured["ticket"], "K12-CLI-001")

    def test_the_submit_switch_reaches_the_spec(self):
        prompt = Path(self.tmp.name) / "prompt.txt"
        prompt.write_text("Reply with the word CHECK.", encoding="utf-8")
        with patch.object(ex, "start_daemon", return_value=0):
            ex.main(["--root", str(self.root), "submit", "--agent", "claude", "--kind", "reasoning",
                     "--mode", "audit", "--prompt-file", str(prompt), "--no-idle-kill", "--ticket", "K12-CLI-002"])
        specs = [ex.json_read(folder / "spec.json") for folder in (self.root / "jobs").glob("jx-*")]
        self.assertEqual([spec["idle_kill"] for spec in specs], [False])
        self.assertEqual(ex.idle_limit(specs[0]), 0.0)


class OrderSurfaceTests(ExecBase):
    """The order surface: the switch reaches the author AND the review."""

    def submit(self, root, spec):
        return ex.submit(root, spec)

    def read_spec(self, root, jid):
        return ex.json_read(ex.job_dir(root, jid) / "spec.json")

    def test_an_order_can_switch_the_idle_kill_off_for_both_steps(self):
        import pipeline
        repo = self.init_repo("order-idle")
        rec = pipeline.create_order(
            self.root,
            {"goal": "A goal long enough to be a real goal for the order machinery.",
             "ticket": "K12-ORDER-001", "repo": str(repo), "idle_kill": False,
             "author": {"prompt": "do it", "agent": "codex"},
             "review": {"prompt": "review it"}},
            self.submit, self.read_spec,
        )
        author = self.read_spec(self.root, rec["jobs"]["author"])
        reviewer = self.read_spec(self.root, rec["jobs"]["review"])
        self.assertIs(author["idle_kill"], False)
        self.assertIs(reviewer["idle_kill"], False)

    def test_an_order_without_the_switch_keeps_the_default(self):
        import pipeline
        repo = self.init_repo("order-idle-default")
        rec = pipeline.create_order(
            self.root,
            {"goal": "A goal long enough to be a real goal for the order machinery.",
             "ticket": "K12-ORDER-002", "repo": str(repo),
             "author": {"prompt": "do it", "agent": "codex"},
             "review": {"prompt": "review it"}},
            self.submit, self.read_spec,
        )
        author = self.read_spec(self.root, rec["jobs"]["author"])
        reviewer = self.read_spec(self.root, rec["jobs"]["review"])
        self.assertIs(author["idle_kill"], True)
        self.assertIs(reviewer["idle_kill"], True)


if __name__ == "__main__":
    unittest.main()
