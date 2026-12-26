"""HUB-WRONGBASE-GUARD-001: submit source/base safety and daemon heartbeat freshness."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import contextlib
import io
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402
import executor as ex  # noqa: E402


class WrongBaseGuardTests(ExecBase):
    def commit_many(self, repo: Path, count: int) -> None:
        for number in range(count):
            (repo / "history.txt").write_text(str(number), encoding="utf-8")
            ex.git(repo, "add", "history.txt")
            ex.git(repo, "commit", "-m", f"history {number}")

    def stale_repo(self, behind: int, *, checkout_old: bool = False) -> Path:
        repo = self.init_repo(f"stale-{behind}")
        ex.git(repo, "branch", "old-base")
        self.commit_many(repo, behind)
        if checkout_old:
            ex.git(repo, "checkout", "old-base")
        return repo

    def advice(self, jid: str) -> dict[str, dict]:
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        return {item["code"]: item for item in spec.get("advice") or []}

    def test_cmd_uses_its_own_directory_not_a_hard_coded_checkout(self):
        text = (Path(ex.__file__).with_name("aiye-exec.cmd")).read_text(encoding="utf-8")
        self.assertIn(r'"%~dp0executor.py"', text)
        self.assertNotIn(r"C:\projects\aorus-ecosystem", text)

    def test_source_mismatch_warns_in_advice_and_stderr(self):
        cli_repo = self.init_repo("cli-checkout")
        source = cli_repo / "services" / "aiye-local-executor" / "executor.py"
        source.parent.mkdir(parents=True)
        ex.json_write(self.root / "supervisor.json", {"source_root": str(self.projects / "other-checkout")})
        stderr = io.StringIO()
        with patch.object(ex, "SOURCE", source), contextlib.redirect_stderr(stderr):
            jid = ex.submit(self.root, self.spec())
        self.assertIn("source_mismatch", self.advice(jid))
        self.assertIn("source mismatch", stderr.getvalue())

    def test_source_mismatch_refuse_mode_rejects_submit(self):
        cli_repo = self.init_repo("cli-refuse")
        source = cli_repo / "services" / "aiye-local-executor" / "executor.py"
        source.parent.mkdir(parents=True)
        ex.json_write(self.root / "supervisor.json", {"source_root": str(self.projects / "other-checkout")})
        with patch.object(ex, "SOURCE", source), patch.dict(os.environ, {"AIYE_SOURCE_MISMATCH": "refuse"}):
            with self.assertRaisesRegex(ValueError, "SOURCE_MISMATCH_REFUSED"):
                ex.submit(self.root, self.spec())

    def test_stale_base_below_threshold_passes(self):
        repo = self.stale_repo(5)
        jid = ex.submit(self.root, self.spec(repo=str(repo), ref="old-base"))
        self.assertNotIn("stale_base", self.advice(jid))

    def test_stale_base_threshold_is_configurable(self):
        repo = self.stale_repo(5)
        with patch.dict(os.environ, {"AIYE_STALE_BASE_COMMITS": "5"}):
            jid = ex.submit(self.root, self.spec(repo=str(repo), ref="old-base"))
        self.assertEqual(self.advice(jid)["stale_base"]["suggest"]["threshold"], 5)

    def test_stale_base_warns_with_counts(self):
        repo = self.stale_repo(25)
        jid = ex.submit(self.root, self.spec(repo=str(repo), ref="old-base"))
        advice = self.advice(jid)["stale_base"]
        self.assertEqual(advice["suggest"]["ahead"], 0)
        self.assertEqual(advice["suggest"]["behind"], 25)

    def test_stale_base_refuse_mode_rejects_submit(self):
        repo = self.stale_repo(25)
        with patch.dict(os.environ, {"AIYE_STALE_BASE": "refuse"}):
            with self.assertRaisesRegex(ValueError, "STALE_BASE_REFUSED"):
                ex.submit(self.root, self.spec(repo=str(repo), ref="old-base"))

    def test_after_and_hub_internal_submits_skip_stale_check(self):
        repo = self.stale_repo(25)
        clean = ex.validate(self.spec(repo=str(repo), ref="old-base"), self.root)
        self.assertIsNone(ex.stale_base_guard({**clean, "ref": "@after"}, {}, internal=False, nested=False))
        internal = ex.submit(self.root, self.spec(repo=str(repo), ref="old-base"), internal=True)
        plan_move = ex.submit(self.root, self.spec(repo=str(repo), ref="old-base", prompt="Plan move check.",
                                                  order_id="pl-example", step_id="move-1"))
        self.assertNotIn("stale_base", self.advice(internal))
        self.assertNotIn("stale_base", self.advice(plan_move))

    def test_omitted_ref_respects_origin_head_even_when_master_exists(self):
        repo = self.init_repo("origin-head-default")
        master = ex.git(repo, "rev-parse", "master")
        ex.git(repo, "checkout", "-b", "feature")
        self.commit_many(repo, 1)
        feature = ex.git(repo, "rev-parse", "feature")
        ex.git(repo, "update-ref", "refs/remotes/origin/feature", master)
        ex.git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature")
        clean = ex.validate(self.spec(repo=str(repo)), self.root)
        self.assertEqual((clean["base_ref"], clean["base_sha"]), ("feature", feature))
        self.assertEqual(clean["base_ref_source"], "local_default_branch")

    def test_explicit_head_keeps_git_head_semantics(self):
        repo = self.init_repo("explicit-head")
        ex.git(repo, "checkout", "-b", "feature")
        self.commit_many(repo, 1)
        head = ex.git(repo, "rev-parse", "HEAD")
        clean = ex.validate(self.spec(repo=str(repo), ref="HEAD"), self.root)
        self.assertEqual((clean["base_ref"], clean["base_sha"]), ("HEAD", head))
        self.assertEqual(clean["base_ref_source"], "explicit")

    def test_explicit_head_warns_when_checkout_is_25_commits_behind_master(self):
        repo = self.stale_repo(25, checkout_old=True)
        jid = ex.submit(self.root, self.spec(repo=str(repo), ref="HEAD"))
        advice = self.advice(jid)["stale_base"]
        self.assertEqual(advice["suggest"]["ahead"], 0)
        self.assertEqual(advice["suggest"]["behind"], 25)
        self.assertEqual(advice["suggest"]["base_ref"], "HEAD")

    def test_explicit_head_does_not_warn_when_checkout_is_5_commits_behind_master(self):
        repo = self.stale_repo(5, checkout_old=True)
        jid = ex.submit(self.root, self.spec(repo=str(repo), ref="HEAD"))
        self.assertNotIn("stale_base", self.advice(jid))

    def test_stale_guard_uses_configured_default_ref(self):
        repo = self.init_repo("configured-stale-base")
        ex.git(repo, "checkout", "-b", "configured-default")
        self.commit_many(repo, 25)
        ex.git(repo, "checkout", "master")
        ex.json_write(self.root / "default_ref.json", {"ref": "configured-default"})

        jid = ex.submit(self.root, self.spec(repo=str(repo), ref="HEAD"))
        advice = self.advice(jid)["stale_base"]
        self.assertEqual(advice["suggest"]["behind"], 25)
        self.assertEqual(advice["suggest"]["main_ref"], "configured-default")

    def test_default_ref_falls_back_to_main_and_explicit_ref_is_preserved(self):
        repo = self.projects / "main-default"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
        (repo / "AGENTS.md").write_text("# main\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "AGENTS.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        main = ex.git(repo, "rev-parse", "main")
        ex.git(repo, "checkout", "-b", "chosen")
        self.commit_many(repo, 1)
        chosen = ex.git(repo, "rev-parse", "chosen")
        default = ex.validate(self.spec(repo=str(repo)), self.root)
        explicit = ex.validate(self.spec(repo=str(repo), ref="chosen"), self.root)
        self.assertEqual((default["base_ref"], default["base_sha"]), ("main", main))
        self.assertEqual((explicit["base_ref"], explicit["base_sha"]), ("chosen", chosen))

    def test_create_plan_keeps_omitted_ref_while_recording_resolved_sha(self):
        import plan
        repo = self.init_repo("plan-default")
        master = ex.git(repo, "rev-parse", "master")
        ex.git(repo, "checkout", "-b", "feature")
        self.commit_many(repo, 1)

        def fake_submit(root: Path, spec: dict) -> str:
            jid = "jx-123456789abc"
            folder = ex.job_dir(root, jid)
            folder.mkdir()
            ex.json_write(folder / "spec.json", ex.validate(spec, root))
            return jid

        rec = plan.create_plan(self.root, {"goal": "Implement a sufficiently detailed repository change.",
                                           "repo": str(repo)}, fake_submit, ValueError)
        self.assertIsNone(rec["ref"])
        self.assertEqual(rec["base_sha"], master)

    def test_create_plan_preserves_explicit_head(self):
        import plan
        repo = self.init_repo("plan-explicit-head")
        ex.git(repo, "checkout", "-b", "feature")
        self.commit_many(repo, 1)
        head = ex.git(repo, "rev-parse", "HEAD")

        def fake_submit(root: Path, spec: dict) -> str:
            jid = "jx-123456789abd"
            folder = ex.job_dir(root, jid)
            folder.mkdir()
            ex.json_write(folder / "spec.json", ex.validate(spec, root))
            return jid

        rec = plan.create_plan(self.root, {"goal": "Implement a sufficiently detailed repository change.",
                                           "repo": str(repo), "ref": "HEAD"}, fake_submit, ValueError)
        self.assertEqual((rec["ref"], rec["base_sha"]), ("HEAD", head))

    def heartbeat(self, pid: int, *, age: float = 0) -> None:
        updated = datetime.now(timezone.utc) - timedelta(seconds=age)
        ex.json_write(self.root / "supervisor.json", {"pid": pid, "status": "RUNNING",
                      "created_at": ex.utc(), "updated_at": updated.isoformat(timespec="seconds")})

    def test_start_daemon_reuses_live_pid_within_health_threshold(self):
        self.heartbeat(1234, age=ex.HEARTBEAT_STALE_SECONDS - 2)
        with patch.object(ex, "_pid_alive", return_value=True), \
             patch.object(ex, "_launch_via_wmi") as launch:
            self.assertEqual(ex.start_daemon(self.root), 1234)
        launch.assert_not_called()

    def test_start_daemon_reuses_live_pid_inside_start_grace_after_health_stale(self):
        # A stale health observation is not permission to relaunch a live
        # supervisor. Pin the interval between health and startup thresholds.
        age = (ex.HEARTBEAT_STALE_SECONDS + ex.START_ALIVE_GRACE_SECONDS) / 2
        self.assertGreater(age, ex.HEARTBEAT_STALE_SECONDS)
        self.assertLess(age, ex.START_ALIVE_GRACE_SECONDS)
        self.heartbeat(1234, age=age)
        with patch.object(ex, "_pid_alive", return_value=True), \
             patch.object(ex, "_launch_via_wmi") as launch, \
             patch.object(ex.subprocess, "Popen") as fallback:
            self.assertEqual(ex.start_daemon(self.root), 1234)
        launch.assert_not_called()
        fallback.assert_not_called()

    def test_start_daemon_launches_for_stale_or_dead_heartbeat(self):
        # T-6 (24.11.2026): a LIVE pid stays "up" for START_ALIVE_GRACE_SECONDS (the dispatch loop can stall 20-130 s), so only a
        # heartbeat older than that grace window relaunches a live pid; a dead pid relaunches at any age.
        for old_pid, age, alive in ((1234, ex.START_ALIVE_GRACE_SECONDS + 2, True), (2345, 0, False)):
            with self.subTest(age=age, alive=alive):
                self.heartbeat(old_pid, age=age)
                new_pid = old_pid + 10000
                calls = iter((alive, True) if alive else (False, True))
                with patch.object(ex.os, "name", "nt"), \
                     patch.object(ex, "supervisor_python", return_value=sys.executable), \
                     patch.object(ex.subprocess, "Popen") as fallback, \
                     patch.object(ex, "_launch_via_wmi", return_value=new_pid) as launch, \
                     patch.object(ex, "_pid_alive", side_effect=lambda _pid: next(calls)), \
                     patch.object(ex.time, "sleep", side_effect=lambda _: self.heartbeat(new_pid)):
                    self.assertEqual(ex.start_daemon(self.root), new_pid)
                launch.assert_called_once_with(self.root, False, False)
                fallback.assert_not_called()


if __name__ == "__main__":
    import unittest
    unittest.main()
