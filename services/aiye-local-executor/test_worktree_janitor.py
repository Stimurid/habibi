"""The worktree janitor: what it judges removable, and that a dry run really changes nothing.

Hermetic: every repository, worktree and job folder is built in a throwaway directory with real git, so
the rules are checked against git's own behaviour and never against a mock of it."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worktree_janitor as janitor

NOW = datetime(2026, 10, 22, 12, 0, 0, tzinfo=timezone.utc)


def ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat(timespec="seconds")


class JanitorBase(unittest.TestCase):
    def setUp(self):
        test_support.use_git_identity(self)
        tmp = Path(tempfile.mkdtemp(prefix="janitor-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = tmp / "root"
        for item in ("jobs", "worktrees", "logs"):
            (self.root / item).mkdir(parents=True)
        self.repo = tmp / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "master")
        (self.repo / "README.md").write_text("repo\n", encoding="utf-8")
        self.git(self.repo, "add", "README.md")
        self.git(self.repo, "commit", "-m", "init")
        self.git(self.repo, "update-ref", "refs/remotes/origin/master", "HEAD")
        self.counter = 0

    def git(self, cwd: Path, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        self.assertEqual(done.returncode, 0, f"git {' '.join(args)}: {done.stderr}")
        return done.stdout.strip()

    # ---- fixtures -------------------------------------------------------------------------------

    def job(self, state: str = "SUCCEEDED", finished: str = "", branch: str = "") -> Path:
        """A hub job: a folder under jobs/ plus its worktree and branch, exactly as the hub lays them out."""
        self.counter += 1
        jid = "jx-%012x" % self.counter
        branch = branch or "aiye/exec-" + jid[3:]
        path = self.root / "worktrees" / jid
        self.git(self.repo, "worktree", "add", "-b", branch, str(path), "HEAD")
        folder = self.root / "jobs" / jid
        folder.mkdir(parents=True)
        (folder / "status.json").write_text(json.dumps(
            {"job_id": jid, "state": state, "updated_at": finished or ago(10)}), encoding="utf-8")
        (folder / "receipt.json").write_text(json.dumps(
            {"state": state, "ended_at": finished or ago(10), "git_branch": branch, "repo": str(self.repo)}),
            encoding="utf-8")
        return path

    def other(self, name: str = "integ-1", days_old: float = 10, merged: bool = True) -> Path:
        """A non-job worktree (the `integ-*` checkouts the owner makes by hand)."""
        path = self.root / "worktrees" / name
        self.git(self.repo, "worktree", "add", "-b", name, str(path), "HEAD")
        if not merged:
            (path / "extra.txt").write_text("own work\n", encoding="utf-8")
            self.git(path, "add", "extra.txt")
            self.git(path, "commit", "-m", "work that master does not have")
        old = (NOW - timedelta(days=days_old)).timestamp()
        os.utime(path, (old, old))
        return path

    def snapshot(self, path: Path) -> str:
        """The hub's own snapshot commit: `git add -A` except the handoff file (see executor.snapshot_commit)."""
        self.git(path, "add", "-A", "--", ".", f":(exclude){janitor.HANDOFF_FILE}")
        self.git(path, "commit", "--no-verify", "-m",
                 f"aiye snapshot {path.name}: uncommitted work captured by the hub")
        return self.git(path, "rev-parse", "HEAD")

    # ---- helpers --------------------------------------------------------------------------------

    def sweep(self, **options) -> dict:
        options.setdefault("now", NOW)
        options.setdefault("live_paths", [])
        options.setdefault("alive", lambda pid: False)
        return janitor.scan(self.root, **options)

    def entry(self, report: dict, name: str) -> dict:
        found = [e for e in report["entries"] if e["name"] == name]
        self.assertEqual(len(found), 1, f"{name} missing from {[e['name'] for e in report['entries']]}")
        return found[0]

    def assertKept(self, report: dict, path: Path, because: str) -> dict:
        e = self.entry(report, path.name)
        self.assertFalse(e["removable"], f"{path.name} should have been kept")
        self.assertTrue(any(because in r for r in e["reasons"]),
                        f"expected a reason containing {because!r}, got {e['reasons']}")
        return e


class ScanTests(JanitorBase):
    def test_a_finished_clean_job_with_its_branch_intact_is_removable(self):
        path = self.job()
        report = self.sweep()
        e = self.entry(report, path.name)
        self.assertTrue(e["removable"], e["reasons"])
        self.assertEqual((e["kind"], e["state"], e["dirty"]), ("job", "SUCCEEDED", 0))
        self.assertTrue(e["branch_exists"])
        self.assertEqual(e["branch_tip"], self.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(e["repo"], str(self.repo))
        self.assertGreater(e["bytes"], 0)
        self.assertEqual(report["totals"]["removable"], 1)

    def test_every_terminal_state_counts_and_a_running_or_queued_job_is_never_touched(self):
        for state in sorted(janitor.TERMINAL):
            path = self.job(state=state)
            self.assertTrue(self.entry(self.sweep(), path.name)["removable"], state)
        for state in ("RUNNING", "QUEUED"):
            path = self.job(state=state)
            self.assertKept(self.sweep(), path, f"job is {state}")

    def test_a_job_still_inside_the_keep_window_stays(self):
        fresh, old = self.job(finished=ago(1)), self.job(finished=ago(10))
        report = self.sweep()
        self.assertKept(report, fresh, "only 1.0d old")
        self.assertTrue(self.entry(report, old.name)["removable"])
        self.assertTrue(self.entry(self.sweep(job_days=0.5), fresh.name)["removable"])

    def test_uncommitted_or_untracked_work_keeps_the_worktree(self):
        edited, added = self.job(), self.job()
        (edited / "README.md").write_text("edited by the agent\n", encoding="utf-8")
        (added / "new_module.py").write_text("print('work')\n", encoding="utf-8")
        report = self.sweep()
        self.assertKept(report, edited, "1 uncommitted path(s) no snapshot captured")
        self.assertEqual(self.entry(report, edited.name)["uncaptured"], ["README.md"])
        self.assertEqual(self.assertKept(report, added, "uncommitted")["uncaptured"], ["new_module.py"])
        self.assertEqual(self.entry(report, added.name)["uncaptured_count"], 1)

    def test_work_already_inside_the_hubs_snapshot_commit_does_not_keep_it(self):
        path = self.job()
        (path / "new_module.py").write_text("print('work')\n", encoding="utf-8")
        sha = self.snapshot(path)
        (path / janitor.HANDOFF_FILE).write_text("the hub's own task file\n", encoding="utf-8")
        e = self.entry(self.sweep(), path.name)
        self.assertEqual((e["dirty"], e["uncaptured"], e["uncaptured_count"], e["snapshot"]), (1, [], 0, sha))
        self.assertTrue(e["removable"], e["reasons"])

    def test_work_added_after_the_snapshot_keeps_it_again(self):
        path = self.job()
        (path / "new_module.py").write_text("print('work')\n", encoding="utf-8")
        self.snapshot(path)
        (path / "new_module.py").write_text("print('more work, never captured')\n", encoding="utf-8")
        self.assertEqual(self.assertKept(self.sweep(), path, "uncommitted")["uncaptured"], ["new_module.py"])

    def test_a_worktree_whose_branch_is_gone_is_kept_so_the_work_stays_reachable(self):
        path = self.job(branch="aiye/exec-vanished")
        self.git(path, "checkout", "--detach")
        self.git(self.repo, "branch", "-D", "aiye/exec-vanished")
        e = self.assertKept(self.sweep(), path, "no longer exists")
        self.assertFalse(e["branch_exists"])
        self.assertEqual(e["branch_tip"], "")

    def test_a_live_process_or_a_git_lock_holds_a_worktree_back(self):
        alive, locked, mine = self.job(), self.job(), self.job()
        self.git(self.repo, "worktree", "lock", str(locked), "--reason", "the owner is inspecting it")
        self.addCleanup(self.git, self.repo, "worktree", "unlock", str(locked))
        self.assertKept(self.sweep(alive=lambda pid: True), alive, "still alive")
        self.assertTrue(self.entry(self.sweep(), locked.name)["locked"])
        self.assertKept(self.sweep(), locked, "git marks this worktree locked")
        self.assertKept(self.sweep(live_paths=[mine / "services"]), mine, "a live process")

    def test_anything_the_janitor_cannot_read_is_kept_with_the_reason(self):
        plain = self.root / "worktrees" / "jx-000000000099"
        plain.mkdir()
        orphan = self.job()
        admin = janitor.owning_repo(orphan)[1]
        shutil.rmtree(admin)
        stranger = self.job()
        (self.root / "jobs" / stranger.name / "status.json").unlink()
        (self.root / "jobs" / stranger.name / "receipt.json").unlink()
        report = self.sweep()
        self.assertKept(report, plain, "not a linked git worktree")
        self.assertKept(report, orphan, "git admin directory is gone")
        self.assertKept(report, stranger, "no job record")
        self.assertEqual(report["totals"]["removable"], 0)

    def test_keep_last_protects_the_newest_job_worktrees_whatever_their_age(self):
        old, middle, newest = self.job(finished=ago(30)), self.job(finished=ago(20)), self.job(finished=ago(10))
        report = self.sweep(keep_last=2)
        self.assertTrue(self.entry(report, old.name)["removable"])
        for path in (middle, newest):
            self.assertKept(report, path, "among the newest 2 job worktrees")
        self.assertTrue(all(e["removable"] for e in self.sweep(keep_last=0)["entries"]))

    def test_no_size_walk_leaves_the_sizes_unknown(self):
        self.job()
        report = self.sweep(with_size=False)
        self.assertIsNone(report["entries"][0]["bytes"])
        self.assertIsNone(report["totals"]["bytes"])
        self.assertEqual(report["policy"]["sized"], False)


class NonJobTests(JanitorBase):
    def test_an_integ_worktree_needs_the_longer_window_and_its_work_in_master(self):
        old, fresh = self.other("integ-old", days_old=10), self.other("integ-fresh", days_old=4)
        unmerged = self.other("integ-unmerged", days_old=10, merged=False)
        report = self.sweep()
        e = self.entry(report, old.name)
        self.assertEqual((e["kind"], e["state"], e["merged_into_master"]), ("other", "n/a (not a hub job)", True))
        self.assertTrue(e["removable"], e["reasons"])
        self.assertKept(report, fresh, "only 4.0d old")
        self.assertKept(report, unmerged, f"not fully merged into {janitor.MERGE_TARGET}")
        self.assertFalse(self.entry(report, unmerged.name)["merged_into_master"])

    def test_without_origin_master_a_non_job_worktree_is_never_judged_removable(self):
        path = self.other("integ-old", days_old=10)
        self.git(self.repo, "update-ref", "-d", "refs/remotes/origin/master")
        e = self.assertKept(self.sweep(), path, "cannot tell whether its branch is in")
        self.assertIsNone(e["merged_into_master"])

    def test_the_job_window_does_not_apply_to_a_non_job_worktree(self):
        path = self.other("integ-old", days_old=5)          # older than job_days, younger than other_days
        self.assertKept(self.sweep(), path, "only 5.0d old")
        self.assertTrue(self.entry(self.sweep(other_days=4), path.name)["removable"])


class ApplyTests(JanitorBase):
    def test_a_dry_run_removes_nothing_and_writes_no_report(self):
        path = self.job()
        report = janitor.run(self.root, now=NOW, live_paths=[], alive=lambda pid: False)
        self.assertTrue(self.entry(report, path.name)["removable"])
        self.assertFalse(report["applied"])
        self.assertNotIn("report_path", report)
        self.assertTrue(path.exists())
        self.assertEqual(list((self.root / "logs").iterdir()), [])
        self.assertIn(path.as_posix(), self.git(self.repo, "worktree", "list"))

    def test_apply_removes_the_checkout_keeps_the_branch_and_writes_the_report(self):
        gone, kept = self.job(), self.job(state="RUNNING")
        branch, size = "aiye/exec-" + gone.name[3:], janitor.dir_size(gone)
        report = janitor.run(self.root, apply=True, now=NOW, live_paths=[], alive=lambda pid: False)

        self.assertFalse(gone.exists())
        self.assertTrue(kept.exists())
        self.assertEqual((report["removed"], report["bytes_freed"]), (1, size))
        self.assertGreater(report["bytes_freed"], 0)
        self.assertTrue(self.entry(report, gone.name)["removed"])
        self.assertNotIn(gone.as_posix(), self.git(self.repo, "worktree", "list"))
        self.assertTrue(self.git(self.repo, "rev-parse", "--verify", branch))        # the work stays reachable
        self.assertEqual((self.root / "jobs" / gone.name).is_dir(), True)            # the job record stays too

        written = json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(Path(report["report_path"]).parent, self.root / "logs")
        self.assertEqual(written["bytes_freed"], size)
        self.assertEqual([e["name"] for e in written["entries"] if e.get("removed")], [gone.name])
        self.assertEqual([e["reasons"] for e in written["entries"] if e["name"] == kept.name],
                         [["job is RUNNING"]])

    def test_a_removal_that_git_refuses_is_recorded_and_never_claimed_as_freed(self):
        path = self.job()
        report = self.sweep()
        self.assertTrue(self.entry(report, path.name)["removable"])
        shutil.rmtree(janitor.owning_repo(path)[1])         # git can no longer remove it cleanly
        janitor.apply_removals(report)
        e = self.entry(report, path.name)
        self.assertFalse(e["removed"])
        self.assertTrue(e["error"])
        self.assertEqual((report["removed"], report["bytes_freed"]), (0, 0))

    def test_two_runs_on_one_day_keep_both_reports(self):
        first = janitor.write_report(self.root, {"generated_at": NOW.isoformat(), "x": 1})
        second = janitor.write_report(self.root, {"generated_at": NOW.isoformat(), "x": 2})
        self.assertEqual(first.name, "janitor-2026-10-22.json")
        self.assertEqual(second.name, "janitor-2026-10-22-2.json")
        self.assertEqual(json.loads(second.read_text(encoding="utf-8"))["x"], 2)


class FormatTests(JanitorBase):
    def test_the_table_names_the_verdict_and_the_reason_for_every_worktree(self):
        removable, running = self.job(), self.job(state="RUNNING")
        text = janitor.format_table(self.sweep())
        self.assertIn(removable.name, text)
        self.assertIn(" remove ", text)
        self.assertIn("job is RUNNING", text)
        self.assertIn("2 worktrees (2 jobs, 0 other), 1 removable", text)
        self.assertIn("dry run: nothing was removed", text)
        self.assertNotIn(running.name + " REMOVED", text)

    def test_the_table_reports_an_applied_run(self):
        self.job()
        report = janitor.run(self.root, apply=True, now=NOW, live_paths=[], alive=lambda pid: False)
        text = janitor.format_table(report)
        self.assertIn("REMOVED", text)
        self.assertIn("removed 1, freed", text)

    def test_human_sizes(self):
        self.assertEqual([janitor.human(v) for v in (None, 0, 900, 2048, 5 * 1024**3)],
                         ["-", "0B", "900B", "2.0K", "5.0G"])


class CommandLineTests(JanitorBase):
    """`executor.py janitor` end to end against a throwaway root: the wiring, not the rules."""

    def run_cli(self, *args: str) -> str:
        import executor as ex
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ex.main(["--root", str(self.root), "janitor", *args])
        return out.getvalue()

    def test_the_subcommand_is_a_dry_run_by_default(self):
        path = self.job()
        text = self.run_cli("--no-size")
        self.assertIn(path.name, text)
        self.assertIn("dry run: nothing was removed", text)
        self.assertTrue(path.exists())
        self.assertEqual(list((self.root / "logs").iterdir()), [])

    def test_json_and_the_option_defaults_reach_the_scan(self):
        self.job()
        data = json.loads(self.run_cli("--json", "--no-size", "--keep-last", "1", "--days", "9", "--other-days", "11"))
        self.assertEqual(data["policy"], {"job_days": 9.0, "other_days": 11.0, "keep_last": 1,
                                          "merge_target": janitor.MERGE_TARGET, "sized": False})
        self.assertEqual(data["totals"]["removable"], 0)       # --keep-last 1 holds the only worktree back


class ProcessProbeTests(unittest.TestCase):
    def test_the_liveness_probe_answers_for_this_very_process_and_shrugs_at_nonsense(self):
        self.assertTrue(janitor.process_alive(os.getpid()))
        self.assertFalse(janitor.process_alive(None))
        self.assertFalse(janitor.process_alive(0))


if __name__ == "__main__":
    unittest.main()
