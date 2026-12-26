"""New project repository intake tests."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ecology_preflight as ep
import executor as ex


class NewRepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.projects = Path(self.tmp.name) / "projects"
        self.projects.mkdir()
        self.root = Path(self.tmp.name) / "hub"
        import project_registry
        self.reg_patch = patch.object(project_registry, "REGISTRY_PATH", Path(self.tmp.name) / "projects.json")
        self.reg_patch.start()
        self.addCleanup(self.reg_patch.stop)
        self.root_patch = patch.object(ep, "PROJECTS_ROOT", self.projects)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.budget_patch = patch.object(ex.budget, "BUDGET_DIR", self.root / "budget")
        self.budget_patch.start()
        self.addCleanup(self.budget_patch.stop)

    def test_refusal_has_both_next_steps(self):
        rec = ep.run_preflight({"mode": "code", "allow_edits": True})
        block = " ".join(rec["blocks"])
        self.assertIn("--repo", block)
        self.assertIn("new_repo", block)
        self.assertIn(str(self.projects), block)
        self.assertIn("worktree and commits", block)

    def test_create_and_reuse_one_commit(self):
        with patch.dict(os.environ, {
            "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }):
            path, state = ep.init_repo("new-project")
        self.assertEqual((path, state), (self.projects / "new-project", "created"))
        self.assertEqual(subprocess.check_output(["git", "-C", str(path), "rev-list", "--count", "HEAD"], text=True, encoding="utf-8", errors="replace").strip(), "1")
        self.assertEqual(subprocess.check_output(["git", "-C", str(path), "log", "-1", "--format=%an <%ae>"], text=True, encoding="utf-8", errors="replace").strip(),
                         "AIYE Executor Hub <aiye-executor@localhost>")
        self.assertEqual(subprocess.check_output(["git", "-C", str(path), "log", "-1", "--format=%cn <%ce>"], text=True, encoding="utf-8", errors="replace").strip(),
                         "AIYE Executor Hub <aiye-executor@localhost>")
        self.assertEqual(subprocess.check_output(["git", "-C", str(path), "branch", "--show-current"], text=True, encoding="utf-8", errors="replace").strip(), "master")
        self.assertIn("AIYE", (path / "README.md").read_text(encoding="utf-8"))
        self.assertEqual(ep.init_repo("new-project"), (path, "reused"))
        self.assertEqual(subprocess.check_output(["git", "-C", str(path), "rev-list", "--count", "HEAD"], text=True, encoding="utf-8", errors="replace").strip(), "1")

    def test_bad_names_and_existing_non_repo(self):
        for name in ("../escape", "a/b", "a\\b", "Uppercase", "x", ".git", "node_modules", "venv", ".venv"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                ep.init_repo(name)
        existing = self.projects / "occupied"
        existing.mkdir()
        (existing / "data.txt").write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not a Git top-level checkout"):
            ep.init_repo("occupied")
        self.assertEqual((existing / "data.txt").read_text(encoding="utf-8"), "keep")

    def test_code_job_passes_preflight(self):
        spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True,
                "prompt": "Create the project files.", "max_seconds": 60, "max_turns": 1,
                "new_repo": "fresh-code", "ticket": "TEST-NEW-001"}
        clean = ex.validate(spec, self.root)
        self.assertIsNone(clean["repo_state"])
        self.assertFalse((self.projects / "fresh-code").exists())
        self.assertEqual(clean["ecology_preflight"]["verdict"], "PARTIAL")
        jid = ex.submit(self.root, spec)
        saved = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual(saved["repo_state"], "created")
        self.assertEqual(saved["repo"], str(self.projects / "fresh-code"))
        self.assertEqual(saved["ecology_preflight"]["verdict"], "PASS")
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "ecology_preflight.json")["verdict"], "PASS")
        self.assertEqual(ep.init_repo("fresh-code"), (self.projects / "fresh-code", "reused"))

    def test_configured_registry_failure_prevents_queue_and_reused_repo_is_not_auto_adopted(self):
        spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True,
                "prompt": "Create the project files.", "max_seconds": 60, "max_turns": 1,
                "new_repo": "registry-fault", "ticket": "TEST-NEW-001"}
        registry = ex.project_registry
        with patch.object(registry, "CONFIGURED_REGISTRY", str(self.root / "registry.json")):
            with patch.object(registry, "load", return_value={"projects": [], "duplicates": []}):
                with patch.object(registry, "register", side_effect=ValueError("PROJECT_REGISTRY_BUSY")) as reg:
                    with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_BUSY.*no job was queued"):
                        ex.submit(self.root, spec)
                    self.assertEqual(1, reg.call_count)
                with patch.object(registry, "register", side_effect=AssertionError("must not adopt reused checkout")):
                    with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_NOT_CONFIRMED.*no job was queued"):
                        ex.submit(self.root, spec)
        self.assertTrue((self.projects / "registry-fault" / ".git").exists())
        self.assertTrue(list((self.root / "jobs").glob("*/repo-intake.json")))
        self.assertEqual([], list((self.root / "jobs").glob("*/published.json")))

    def test_junction_to_empty_directory_is_rejected_without_writes(self):
        if os.name != "nt":
            self.skipTest("Windows junction regression")
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        junction = self.projects / "junction-project"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                       check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
        with self.assertRaisesRegex(ValueError, "reparse point"):
            ep.init_repo("junction-project")
        self.assertEqual(list(outside.iterdir()), [])

    def test_rejections_do_not_create_repository(self):
        spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True,
                "prompt": "Create project.", "max_seconds": 60, "max_turns": 1,
                "new_repo": "rejected-project"}
        with patch.object(ex.ticket_gate, "required", return_value=True):
            with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED"):
                ex.submit(self.root, spec)
        self.assertFalse((self.projects / "rejected-project").exists())
        with self.assertRaisesRegex(ValueError, "invalid git ref"):
            ex.submit(self.root, {**spec, "ticket": "TEST-1", "ref": "bad ref"})
        self.assertFalse((self.projects / "rejected-project").exists())
        with self.assertRaisesRegex(ValueError, "authority_pointer"):
            ex.submit(self.root, {**spec, "ticket": "TEST-1", "authority_pointer": str(self.projects / "missing")})
        self.assertFalse((self.projects / "rejected-project").exists())
        with self.assertRaisesRegex(ValueError, "actor mount required"):
            ex.submit(self.root, {**spec, "ticket": "TEST-1", "actor_mount": "UNPROVEN",
                                       "require_actor_mount": True})
        self.assertFalse((self.projects / "rejected-project").exists())

    def test_failed_initialization_keeps_staging_and_retry_succeeds(self):
        real_git = ep._git
        def fail_commit(repo, *args, **kwargs):
            if "commit" in args:
                raise RuntimeError("injected commit failure")
            return real_git(repo, *args, **kwargs)
        with patch.object(ep, "_git", side_effect=fail_commit):
            with self.assertRaisesRegex(RuntimeError, "injected commit failure"):
                ep.init_repo("retry-project")
        staging = list(self.projects.iterdir())
        self.assertEqual(len(staging), 1)
        self.assertTrue(staging[0].name.startswith(".retry-project.init-"))
        path, state = ep.init_repo("retry-project")
        self.assertEqual((path, state), (self.projects / "retry-project", "created"))
        self.assertTrue(staging[0].exists())

    def test_submit_failure_after_publication_keeps_checkout_and_job(self):
        spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True,
                "prompt": "Create project.", "max_seconds": 60, "max_turns": 1,
                "new_repo": "rollback-project", "ticket": "TEST-ROLLBACK"}
        real_preflight = ep.run_preflight

        def fail_second_preflight(*args, **kwargs):
            if kwargs.get("phase") == "submit":
                self.assertTrue((self.projects / "rollback-project" / ".git").exists())
                raise ValueError("injected authority loss")
            return real_preflight(*args, **kwargs)

        with patch.object(ep, "run_preflight", side_effect=fail_second_preflight):
            with self.assertRaisesRegex(ValueError, "injected authority loss"):
                ex.submit(self.root, spec)
        repo = self.projects / "rollback-project"
        self.assertTrue(repo.exists())
        first_folder = next((self.root / "jobs").iterdir())
        marker = ex.json_read(first_folder / "repo-intake.json")
        self.assertEqual(marker["repo"], str(repo))
        (repo / ".git" / "info" / "owner-notes").write_text("keep", encoding="utf-8")
        ex.recover_state(self.root)
        ex.recover_state(self.root)
        self.assertEqual((repo / ".git" / "info" / "owner-notes").read_text(encoding="utf-8"), "keep")
        self.assertEqual(ex.json_read(first_folder / "repo-intake.json"), marker)
        events = [json.loads(line) for line in (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        kept = [record for record in events if record["kind"] == "ORPHAN_REPO_KEPT"
                and record["job_id"] == first_folder.name]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0]["repo"], kept[0]["initial_head"]), (str(repo), marker["initial_head"]))

        real_json_write = ex.json_write

        def fail_receipt(path, data):
            if path.name == "ecology_preflight.json":
                raise OSError("injected receipt failure")
            return real_json_write(path, data)

        with patch.object(ex, "json_write", side_effect=fail_receipt):
            with self.assertRaisesRegex(OSError, "injected receipt failure"):
                ex.submit(self.root, spec)
        self.assertEqual((repo / ".git" / "info" / "owner-notes").read_text(encoding="utf-8"), "keep")
        self.assertTrue(first_folder.exists())
        self.assertEqual(len(list((self.root / "jobs").iterdir())), 2)
        self.assertTrue((first_folder / "repo-intake.json").exists())

    def test_supervisor_cannot_see_job_before_enqueue_records_finish(self):
        spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True,
                "prompt": "Create project.", "max_seconds": 60, "max_turns": 1,
                "new_repo": "unpublished-project", "ticket": "TEST-UNPUBLISHED"}
        real_event = ex.event

        def fail_event(root, kind, jid="", **fields):
            if kind == "ENQUEUED":
                self.assertEqual(ex.schedule(root, {}), [])
                self.assertFalse((ex.job_dir(root, jid) / "status.json").exists())
                raise OSError("injected event failure")
            return real_event(root, kind, jid, **fields)

        with patch.object(ex, "event", side_effect=fail_event):
            with self.assertRaisesRegex(OSError, "injected event failure"):
                ex.submit(self.root, spec)
        self.assertEqual(len(list((self.root / "jobs").iterdir())), 1)
        self.assertTrue((self.projects / "unpublished-project").exists())
        self.assertTrue(next((self.root / "jobs").iterdir()).joinpath("repo-intake.json").exists())

    def test_crashed_publication_keeps_repo_job_and_one_event(self):
        spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True,
                "prompt": "Create project.", "max_seconds": 60, "max_turns": 1,
                "new_repo": "crashed-publication", "ticket": "TEST-CRASH"}
        jid = ex.submit(self.root, spec)
        folder = ex.job_dir(self.root, jid)
        repo = self.projects / "crashed-publication"
        self.assertTrue(repo.is_dir())
        saved = ex.json_read(folder / "spec.json")
        ex.json_write(folder / "repo-intake.json", {"name": saved["new_repo"], "repo": saved["repo"],
                                                  "initial_head": saved["initial_repo_head"]})
        (folder / "published.json").unlink()  # power loss after the QUEUED status write
        (repo / ".git" / "hooks" / "owner-hook").write_text("keep", encoding="utf-8")
        ex.recover_state(self.root)
        ex.recover_state(self.root)
        self.assertTrue(folder.exists())
        self.assertTrue(repo.exists())
        self.assertTrue((folder / "repo-intake.json").exists())
        self.assertEqual((repo / ".git" / "hooks" / "owner-hook").read_text(encoding="utf-8"), "keep")
        events = [json.loads(line) for line in (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        kept = [record for record in events if record["kind"] == "ORPHAN_REPO_KEPT" and record["job_id"] == jid]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0]["repo"], kept[0]["initial_head"]),
                         (str(repo), ex.json_read(folder / "repo-intake.json")["initial_head"]))
        self.assertEqual(ep.init_repo("crashed-publication"), (repo, "reused"))

    def test_recovery_keeps_repo_published_before_spec_even_if_initial_commit_is_clean(self):
        for name, dirty in (("orphan-clean", False), ("orphan-dirty", True)):
            with self.subTest(name=name):
                folder = self.root / "jobs" / ("jx-" + name)
                folder.mkdir(parents=True)
                with ep.repo_creation(name, marker=folder / "repo-intake.json") as (repo, state):
                    self.assertEqual(state, "created")
                    self.assertFalse((folder / "spec.json").exists())
                if dirty:
                    (repo / "owner-work.txt").write_text("keep", encoding="utf-8")
                fixed = ex.recover_state(self.root)
                self.assertTrue(repo.exists())
                self.assertTrue(folder.exists())
                self.assertTrue((folder / "repo-intake.json").exists())
                if dirty:
                    self.assertEqual((repo / "owner-work.txt").read_text(encoding="utf-8"), "keep")
                self.assertIn("evidence kept", fixed[0]["what"])

    def test_orphan_recovery_preserves_ignored_files_other_branches_and_linked_worktrees(self):
        for change in ("ignored", "branch", "linked_worktree", "tag"):
            with self.subTest(change=change):
                name = f"orphan-{change.replace('_', '-')}"
                folder = self.root / "jobs" / ("jx-" + name)
                folder.mkdir(parents=True)
                with ep.repo_creation(name, marker=folder / "repo-intake.json") as (repo, state):
                    self.assertEqual(state, "created")
                if change == "ignored":
                    (repo / ".git" / "info" / "exclude").write_text("owner-work.txt\n", encoding="utf-8")
                    (repo / "owner-work.txt").write_text("keep", encoding="utf-8")
                elif change == "branch":
                    subprocess.run(["git", "-C", str(repo), "branch", "owner-work"], check=True, capture_output=True)
                elif change == "linked_worktree":
                    linked = Path(self.tmp.name) / "linked-owner-work"
                    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "owner-work", str(linked)],
                                   check=True, capture_output=True)
                else:
                    subprocess.run(["git", "-C", str(repo), "tag", "owner-work"], check=True, capture_output=True)
                fixed = ex.recover_state(self.root)
                self.assertTrue(repo.exists())
                self.assertTrue(folder.exists())
                self.assertTrue((folder / "repo-intake.json").exists())
                self.assertIn("evidence kept", fixed[0]["what"])
                if change == "ignored":
                    self.assertEqual((repo / "owner-work.txt").read_text(encoding="utf-8"), "keep")
                elif change == "linked_worktree":
                    self.assertTrue((linked / "README.md").exists())

    def test_recovery_cannot_invert_submit_publication_and_repo_locks(self):
        spec = {"agent": "claude", "kind": "code", "mode": "code", "allow_edits": True,
                "prompt": "Create project.", "max_seconds": 60, "max_turns": 1,
                "new_repo": "racing-recovery", "ticket": "TEST-RACE"}
        entered = threading.Event()
        release = threading.Event()
        recovering_now = threading.Event()
        real_creation = ep.repo_creation

        from contextlib import contextmanager
        @contextmanager
        def paused_creation(*args, **kwargs):
            with real_creation(*args, **kwargs) as result:
                entered.set()
                if not release.wait(20):
                    raise TimeoutError("test submit was not released")
                yield result

        def recover():
            recovering_now.set()
            return ex.recover_state(self.root)

        with patch.object(ep, "repo_creation", side_effect=paused_creation):
            with ThreadPoolExecutor(max_workers=2) as pool:
                submitting = pool.submit(ex.submit, self.root, spec)
                try:
                    self.assertTrue(entered.wait(20))
                    recovering = pool.submit(recover)
                    self.assertTrue(recovering_now.wait(20))
                    time.sleep(0.1)  # let recovery reach the publication guard
                finally:
                    release.set()
                jid = submitting.result(timeout=20)
                recovering.result(timeout=20)
        self.assertTrue((ex.job_dir(self.root, jid) / "published.json").exists())
        self.assertTrue((self.projects / "racing-recovery").exists())

    def test_dead_creation_lock_recovers_staging_on_retry(self):
        name = "crashed-project"
        lock = self.projects / f".{name}.init.lock"
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps({"pid": 2147483647}), encoding="utf-8")
        staging = self.projects / f".{name}.init-abandoned"
        staging.mkdir()
        (staging / "partial").write_text("unfinished", encoding="utf-8")
        (staging / "owner-work.txt").write_text("keep me", encoding="utf-8")
        other_staging = self.projects / f".{name}.init-second-attempt"
        other_staging.mkdir()
        (other_staging / "owner-work.txt").write_text("also keep me", encoding="utf-8")
        path, state = ep.init_repo(name)
        self.assertEqual((path, state), (self.projects / name, "created"))
        self.assertFalse(lock.exists())
        self.assertFalse(staging.exists())
        abandoned = list(self.projects.glob(f".{name}.abandoned-*"))
        self.assertEqual(len(abandoned), 2)
        self.assertEqual(sorted((p / "owner-work.txt").read_text(encoding="utf-8") for p in abandoned),
                         ["also keep me", "keep me"])
        self.assertEqual(len([p for p in abandoned if (p / "partial").exists()]), 1)

    def test_dead_creation_lock_never_deletes_finished_repo(self):
        name = "finished-project"
        repo, state = ep.init_repo(name)
        self.assertEqual(state, "created")
        keep = repo / "owner-work.txt"
        keep.write_text("keep", encoding="utf-8")
        lock = self.projects / f".{name}.init.lock"
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps({"pid": 2147483647}), encoding="utf-8")
        staging = self.projects / f".{name}.init-abandoned"
        staging.mkdir()
        (staging / "partial").write_text("unfinished", encoding="utf-8")

        self.assertEqual(ep.init_repo(name), (repo, "reused"))
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep")
        self.assertFalse(staging.exists())
        abandoned = list(self.projects.glob(f".{name}.abandoned-*"))
        self.assertEqual(len(abandoned), 1)
        self.assertEqual((abandoned[0] / "partial").read_text(encoding="utf-8"), "unfinished")
        self.assertFalse(lock.exists())

    def test_old_lock_without_owner_recovers_after_interrupted_mkdir(self):
        lock = self.projects / ".ownerless-project.init.lock"
        lock.mkdir()
        os.utime(lock, (1, 1))
        path, state = ep.init_repo("ownerless-project")
        self.assertEqual((path, state), (self.projects / "ownerless-project", "created"))
        self.assertFalse(lock.exists())

    def test_two_retries_cannot_both_take_over_stale_lock(self):
        name = "racing-retry"
        lock = self.projects / f".{name}.init.lock"
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps({"pid": 2147483647}), encoding="utf-8")
        entered = threading.Event()
        release = threading.Event()
        calls = []
        calls_guard = threading.Lock()
        real_stale = ep._stale_lock

        def slow_stale(path):
            with calls_guard:
                calls.append(path)
            entered.set()
            release.wait(2)
            return real_stale(path)

        def create():
            with ep.repo_creation(name) as result:
                return result

        with patch.object(ep, "_stale_lock", side_effect=slow_stale):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(create)
                self.assertTrue(entered.wait(2))
                second = pool.submit(create)
                time.sleep(0.1)
                # While the first retry is still deciding whether to remove the
                # old lock, the second must not inspect it independently.
                self.assertEqual(len(calls), 1)
                release.set()
                results = [first.result(), second.result()]
        self.assertEqual({state for _, state in results}, {"created", "reused"})
        self.assertFalse(lock.exists())

    def test_concurrent_creation_is_idempotent(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(ep.init_repo, ["shared-project", "shared-project"]))
        self.assertEqual({state for _, state in results}, {"created", "reused"})
        self.assertEqual({path for path, _ in results}, {self.projects / "shared-project"})
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.projects / "shared-project"),
                                                   "rev-list", "--count", "HEAD"], text=True, encoding="utf-8", errors="replace").strip(), "1")

    def test_creation_cleanup_waits_for_contender_reading_owner(self):
        name = "cleanup-race"
        created = threading.Event()
        finish = threading.Event()
        reading = threading.Event()
        release = threading.Event()
        cleaned = threading.Event()
        real_stale = ep._stale_lock

        def create():
            try:
                with ep.repo_creation(name):
                    created.set()
                    if not finish.wait(20):
                        raise TimeoutError("test creation was not released")
            finally:
                cleaned.set()

        def hold_owner_read(lock):
            reading.set()
            if not release.wait(20):
                raise TimeoutError("test owner read was not released")
            return real_stale(lock)

        with patch.object(ep, "_stale_lock", side_effect=hold_owner_read):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(create)
                try:
                    self.assertTrue(created.wait(20))
                    second = pool.submit(ep.init_repo, name)
                    self.assertTrue(reading.wait(20))
                    finish.set()
                    self.assertFalse(cleaned.wait(0.1))
                finally:
                    finish.set()
                    release.set()
                first.result(timeout=20)
                self.assertEqual(second.result(timeout=20)[1], "reused")

    def test_concurrent_submissions_share_one_checkout(self):
        def submit(n):
            return ex.submit(self.root, {"agent": "claude", "kind": "code", "mode": "code",
                                         "allow_edits": True, "prompt": f"Implement part {n}.",
                                         "max_seconds": 60, "max_turns": 1,
                                         "new_repo": "simultaneous-project", "ticket": f"TEST-{n}"})
        with patch.object(ex.dupgate, "mode", return_value="off"):
            with ThreadPoolExecutor(max_workers=2) as pool:
                # Under suite load, pool.map can surface timing races as opaque
                # worker errors; wait explicitly and generously per future.
                futures = [pool.submit(submit, n) for n in (1, 2)]
                jobs = [fut.result(timeout=30) for fut in futures]
        states = {ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["repo_state"] for jid in jobs}
        self.assertEqual(states, {"created", "reused"})
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.projects / "simultaneous-project"),
                                                   "rev-list", "--count", "HEAD"], text=True, encoding="utf-8", errors="replace").strip(), "1")


class PublishDirTests(unittest.TestCase):
    """Publishing a staged checkout is atomic, and a Windows handle on it must not kill the intake.

    The file indexer and the antivirus hold a file inside a freshly written git checkout for a
    moment; the rename into place then fails with WinError 5 (access denied). The publication is
    repeated, not weakened: the same rename, never a partial tree.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.staging = self.root / ".proj.init-staging"
        self.staging.mkdir()
        self.target = self.root / "proj"

    def test_a_locked_directory_is_published_on_the_next_attempt(self):
        real = Path.rename
        calls = []

        def locked_once(self, other):
            calls.append(str(other))
            if len(calls) == 1:
                raise PermissionError(5, "access denied", str(self))
            return real(self, other)

        with patch.object(Path, "rename", locked_once):
            ep._publish_dir(self.staging, self.target, attempts=3, pause=0.01)
        self.assertEqual(len(calls), 2)
        self.assertTrue(self.target.is_dir())
        self.assertFalse(self.staging.exists())

    def test_a_name_that_appeared_meanwhile_is_still_refused(self):
        taken_name = self.target

        def taken(path, other):
            taken_name.mkdir()
            raise PermissionError(5, "access denied", str(path))

        with patch.object(Path, "rename", taken):
            with self.assertRaisesRegex(ValueError, "new_repo path appeared during initialization"):
                ep._publish_dir(self.staging, self.target, attempts=3, pause=0.01)

    def test_a_lock_that_never_frees_is_reported(self):
        with patch.object(Path, "rename", side_effect=PermissionError(5, "access denied")):
            with self.assertRaises(PermissionError):
                ep._publish_dir(self.staging, self.target, attempts=2, pause=0.01)


if __name__ == "__main__":
    unittest.main()
