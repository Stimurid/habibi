from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib

import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import branch_manager as bm
import executor as ex


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=True)
    return result.stdout.strip()


def git_result(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False)


class BranchManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="branch-manager-test-")
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime"
        self.repo = self._repository("repo-a")
        self.registry = self.root / "repositories.json"
        self.registry.write_text(json.dumps({"repositories": [{
            "name": "repo-a", "slug": "Owner/repo-a", "path": str(self.repo), "required_checks": []
        }]}), encoding="utf-8")
        self.manager = bm.BranchManager(self.runtime, self.registry)

    def tearDown(self) -> None:
        with contextlib.suppress(Exception):
            self.manager._connect().close()
        self.temp.cleanup()

    def _repository(self, name: str) -> Path:
        bare = self.root / f"{name}.git"
        subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True,
                       capture_output=True, text=True)
        repo = self.root / name
        subprocess.run(["git", "clone", str(bare), str(repo)], check=True, capture_output=True, text=True)
        git(repo, "config", "core.autocrlf", "false")
        git(repo, "config", "user.name", "Branch Manager Test")
        git(repo, "config", "user.email", "branch-manager@example.invalid")
        (repo / "src").mkdir()
        (repo / "src" / "value.txt").write_text("one\n", encoding="utf-8")
        git(repo, "add", "src/value.txt")
        git(repo, "commit", "-m", "seed")
        git(repo, "push", "-u", "origin", "main")
        git(repo, "fetch", "origin", "main")
        return repo

    def request(self, agent: str = "codex") -> dict:
        return self.manager.request(
            requester="owner", assigned_agent=agent, purpose="test lease",
            repositories=["repo-a"], path_scope={"repo-a": ["src"]},
            acceptance_tests=["unit"], actor="owner",
        )

    def test_expired_capacity_preserves_worktree(self):
        wid = self.request()["work_id"]
        lease = self.manager.allocate(wid, agent_identity="codex-agent", apply=True)["leases"][0]
        dirty = Path(lease["worktree_path"]) / "src/value.txt"
        dirty.write_text("pending")
        from contextlib import closing
        with closing(self.manager._connect()) as db, db:
            for table in ("work_orders", "repo_leases"):
                db.execute(f"UPDATE {table} SET status='EXPIRED_HOLD' WHERE work_id=?", (wid,))
        self.assertEqual(3, self.manager.status()["free_global_slots"])
        self.assertEqual(3, self.manager.status()["free_repo_slots"]["repo-a"])
        self.assertEqual(["APPROVED"]*3 + ["QUEUED"], [self.request()["status"] for _ in range(4)])
        self.assertEqual("EXPIRED_HOLD", self.manager.status(wid)["work_order"]["leases"][0]["status"])
        self.assertEqual("pending", dirty.read_text())

    def test_global_limit_is_atomic(self) -> None:
        results: list[dict] = []
        barrier = threading.Barrier(5)

        def worker(index: int) -> None:
            barrier.wait()
            results.append(self.request(f"agent-{index}"))

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(3, sum(item["status"] == "APPROVED" for item in results))
        self.assertEqual(1, sum(item["status"] == "QUEUED" for item in results))

    def test_allocate_creates_exact_branch_and_worktree(self) -> None:
        order = self.request()
        receipt = self.manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        self.assertEqual("ALLOCATED", receipt["status"])
        lease = receipt["leases"][0]
        self.assertEqual(f"work/{order['work_id']}", lease["branch_ref"])
        self.assertTrue(Path(lease["worktree_path"]).is_dir())
        remote = git(self.repo, "ls-remote", "--heads", "origin", lease["branch_ref"])
        self.assertIn(f"refs/heads/{lease['branch_ref']}", remote)
        self.assertEqual(lease["base_sha"], git(Path(lease["worktree_path"]), "rev-parse", "HEAD"))
        self.assertEqual("simple", git(Path(lease["worktree_path"]), "config", "--worktree", "push.default"))
        hook = Path(git(Path(lease["worktree_path"]), "config", "--worktree", "core.hooksPath")) / "pre-push"
        self.assertTrue(hook.is_file())
        self.assertFalse(lease["git_workflow"]["credential_required"])

    def test_default_manager_allocation_needs_no_write_enable_flag(self) -> None:
        prior = os.environ.pop("BRANCH_MANAGER_ENABLE_GIT_WRITES", None)
        try:
            manager = bm.BranchManager(self.root / "default-runtime", self.registry)
        finally:
            if prior is not None:
                os.environ["BRANCH_MANAGER_ENABLE_GIT_WRITES"] = prior
        order = manager.request(
            requester="owner", assigned_agent="codex", purpose="default live allocation",
            repositories=["repo-a"], path_scope={"repo-a": ["src"]},
            acceptance_tests=["unit"], actor="owner",
        )
        receipt = manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        self.assertEqual("ALLOCATED", receipt["status"])
        self.assertTrue(Path(receipt["leases"][0]["worktree_path"]).is_dir())

    def test_normal_agent_git_workflow_blocks_branch_sprawl_force_and_delete(self) -> None:
        first = self.request("agent-a")
        lease_a = self.manager.allocate(first["work_id"], agent_identity="agent-a", apply=True)["leases"][0]
        worktree_a = Path(lease_a["worktree_path"])
        no_op = git_result(worktree_a, "push")
        self.assertEqual(0, no_op.returncode, no_op.stderr)

        (worktree_a / "src" / "value.txt").write_text("two\n", encoding="utf-8")
        git(worktree_a, "add", "src/value.txt")
        git(worktree_a, "commit", "-m", "first ordinary agent commit")
        first_head = git(worktree_a, "rev-parse", "HEAD")
        pushed = git_result(worktree_a, "push")
        self.assertEqual(0, pushed.returncode, pushed.stderr)
        synced = self.manager.sync_lease_head(lease_a["lease_id"], actor="test")
        self.assertEqual(first_head, synced["remote_head"])
        git(worktree_a, "fetch", "origin")
        git(worktree_a, "pull", "--ff-only")

        (worktree_a / "src" / "value.txt").write_text("three\n", encoding="utf-8")
        git(worktree_a, "add", "src/value.txt")
        git(worktree_a, "commit", "-m", "second ordinary agent commit")
        second_head = git(worktree_a, "rev-parse", "HEAD")
        pushed_again = git_result(worktree_a, "push")
        self.assertEqual(0, pushed_again.returncode, pushed_again.stderr)
        self.assertEqual(second_head, self.manager.sync_lease_head(lease_a["lease_id"], actor="test")["remote_head"])

        self.assertNotEqual(0, git_result(worktree_a, "push", "origin", "HEAD:main").returncode)
        self.assertNotEqual(0, git_result(worktree_a, "push", "origin", "HEAD:feature/sprawl").returncode)
        self.assertNotEqual(0, git_result(worktree_a, "push", "origin", "--delete", lease_a["branch_ref"]).returncode)

        prior_head = git(worktree_a, "rev-parse", "HEAD~1")
        git(worktree_a, "reset", "--hard", prior_head)
        forced = git_result(worktree_a, "push", "--force", "origin", lease_a["branch_ref"])
        self.assertNotEqual(0, forced.returncode)
        git(worktree_a, "reset", "--hard", second_head)

        (worktree_a / "README.md").write_text("outside lease scope\n", encoding="utf-8")
        git(worktree_a, "add", "README.md")
        git(worktree_a, "commit", "-m", "out of scope commit")
        out_of_scope = git_result(worktree_a, "push")
        self.assertNotEqual(0, out_of_scope.returncode)
        git(worktree_a, "reset", "--hard", second_head)

        second = self.request("agent-b")
        lease_b = self.manager.allocate(second["work_id"], agent_identity="agent-b", apply=True)["leases"][0]
        worktree_b = Path(lease_b["worktree_path"])
        foreign = git_result(worktree_b, "push", "origin", f"HEAD:{lease_a['branch_ref']}")
        self.assertNotEqual(0, foreign.returncode)
        self.assertNotIn(f"refs/heads/feature/sprawl", git(self.repo, "ls-remote", "--heads", "origin"))

    def test_submit_enforces_scope_and_manager_push(self) -> None:
        order = self.request()
        receipt = self.manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        lease = receipt["leases"][0]
        patch = self.root / "change.patch"
        patch.write_text(
            "diff --git a/src/value.txt b/src/value.txt\n"
            "--- a/src/value.txt\n+++ b/src/value.txt\n@@ -1 +1 @@\n-one\n+two\n",
            encoding="utf-8",
        )
        with self.assertRaises(bm.BranchManagerError) as rejected:
            self.manager.submit_patch(
                lease["lease_id"], patch, lease_token="wrong", actor="branch-manager", message="change value",
            )
        self.assertEqual("LEASE_TOKEN_INVALID", rejected.exception.code)
        result = self.manager.submit_patch(
            lease["lease_id"], patch, lease_token=lease["lease_token"],
            actor="branch-manager", message="change value",
        )
        self.assertRegex(result["head_sha"], r"^[0-9a-f]{40}$")
        self.assertEqual(result["head_sha"], git(self.repo, "ls-remote", "origin", lease["branch_ref"]).split()[0])

        bad = self.root / "bad.patch"
        bad.write_text(
            "diff --git a/README.md b/README.md\nnew file mode 100644\nindex 0000000..ce01362\n"
            "--- /dev/null\n+++ b/README.md\n@@ -0,0 +1 @@\n+bad\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(bm.BranchManagerError, "README"):
            self.manager.submit_patch(
                lease["lease_id"], bad, lease_token=lease["lease_token"],
                actor="branch-manager", message="bad",
            )

    def test_queued_order_cannot_jump_global_limit(self) -> None:
        orders = [self.request(f"agent-{index}") for index in range(4)]
        self.assertEqual("QUEUED", orders[-1]["status"])
        with self.assertRaises(bm.BranchManagerError) as rejected:
            self.manager.allocate(orders[-1]["work_id"], agent_identity="agent-3", apply=True)
        self.assertEqual("WORK_ORDER_QUEUED", rejected.exception.code)

    def test_archive_restore_precedes_close(self) -> None:
        order = self.request()
        allocated = self.manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        lease = allocated["leases"][0]
        archived = self.manager.archive(lease["lease_id"], disposition="cancelled with preserved unique work", actor="owner")
        self.assertTrue(archived["restore_test"]["ok"])
        preview = self.manager.close(lease["lease_id"], actor="owner", apply=False)
        self.assertEqual("archive", preview["proof"])
        closed = self.manager.close(lease["lease_id"], actor="owner", apply=True)
        self.assertEqual("CLOSED", closed["status"])
        self.assertFalse(Path(lease["worktree_path"]).exists())
        remote = subprocess.run(["git", "-C", str(self.repo), "ls-remote", "--exit-code", "--heads", "origin",
                                 lease["branch_ref"]], capture_output=True, text=True)
        self.assertNotEqual(0, remote.returncode)

    def test_archive_restores_dirty_state_and_allows_proven_close(self) -> None:
        order = self.request()
        allocated = self.manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        lease = allocated["leases"][0]
        worktree = Path(lease["worktree_path"])
        (worktree / "src" / "value.txt").write_text("changed\n", encoding="utf-8")
        (worktree / "src" / "new.txt").write_text("untracked\n", encoding="utf-8")
        archived = self.manager.archive(lease["lease_id"], disposition="dirty state preserved", actor="operator")
        self.assertTrue(archived["restore_test"]["ok"])
        self.assertEqual(1, archived["restore_test"]["untracked_verified"])

        restored = self.root / "explicit-restore"
        preview = self.manager.restore_archive(
            archived["archive_id"], target=restored, actor="operator", apply=False,
        )
        self.assertEqual("DRY_RUN", preview["status"])
        receipt = self.manager.restore_archive(
            archived["archive_id"], target=restored, actor="operator", apply=True,
        )
        self.assertTrue(receipt["ok"])
        self.assertEqual("changed\n", (restored / "src" / "value.txt").read_text(encoding="utf-8"))
        self.assertEqual("untracked\n", (restored / "src" / "new.txt").read_text(encoding="utf-8"))

        preview_close = self.manager.close(lease["lease_id"], actor="operator", apply=False)
        self.assertTrue(preview_close["dirty_state_preserved"])
        closed = self.manager.close(lease["lease_id"], actor="operator", apply=True)
        self.assertEqual("CLOSED", closed["status"])

    def test_lease_check_and_review_revalidate_github_head(self) -> None:
        order = self.request()
        allocated = self.manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        lease = allocated["leases"][0]

        class FakeGitHub:
            def __init__(self, row: dict) -> None:
                self.row = row
                self.checks: list[dict] = []
                self.base_ref = "main"

            def pr(self) -> dict:
                return {
                    "number": 17, "html_url": "https://example.invalid/pr/17",
                    "base": {"ref": self.base_ref, "sha": self.row["base_sha"]},
                    "head": {
                        "ref": self.row["branch_ref"], "sha": self.row["current_head_sha"],
                        "repo": {"full_name": "Owner/repo-a"},
                    },
                }

            def request(self, method: str, path: str, body: dict | None = None):
                if method == "POST" and path.endswith("/pulls"):
                    return self.pr()
                if method == "GET" and path.endswith("/pulls/17"):
                    return self.pr()
                if method == "GET" and "/files?" in path:
                    return [{"filename": "src/value.txt"}]
                if method == "POST" and path.endswith("/check-runs"):
                    self.checks.append(body or {})
                    return {"id": len(self.checks)}
                if method == "GET" and path.endswith("/reviews?per_page=100"):
                    return [{"user": {"login": "owner-reviewer"}, "state": "APPROVED"}]
                if method == "GET" and path.endswith("/check-runs?per_page=100"):
                    return {"check_runs": [{"name": "branch-manager/lease", "conclusion": "success"}]}
                raise AssertionError((method, path, body))

        fake = FakeGitHub(lease)
        opened = self.manager.open_pr(
            lease["lease_id"], title="test", body="", actor="branch-manager", github=fake,
        )
        self.assertEqual(17, opened["number"])
        checked = self.manager.publish_lease_check(lease["lease_id"], github=fake)
        self.assertTrue(checked["valid"])
        self.assertEqual("success", fake.checks[-1]["conclusion"])
        reviewed = self.manager.review_status(lease["lease_id"], actor="branch-manager", github=fake)
        self.assertTrue(reviewed["ready"])

        fake.row = {**lease, "current_head_sha": "f" * 40}
        rejected = self.manager.publish_lease_check(lease["lease_id"], github=fake)
        self.assertFalse(rejected["valid"])
        self.assertEqual("failure", fake.checks[-1]["conclusion"])

        fake.row = lease
        fake.base_ref = "integration/not-main"
        wrong_base = self.manager.publish_lease_check(lease["lease_id"], github=fake)
        self.assertFalse(wrong_base["valid"])
        self.assertEqual("failure", fake.checks[-1]["conclusion"])

    def test_agent_cannot_use_its_token_on_another_agents_lease(self) -> None:
        first = self.request("agent-a")
        first_lease = self.manager.allocate(first["work_id"], agent_identity="agent-a", apply=True)["leases"][0]
        second = self.request("agent-b")
        second_lease = self.manager.allocate(second["work_id"], agent_identity="agent-b", apply=True)["leases"][0]
        patch = self.root / "foreign.patch"
        patch.write_text(
            "diff --git a/src/value.txt b/src/value.txt\n"
            "--- a/src/value.txt\n+++ b/src/value.txt\n@@ -1 +1 @@\n-one\n+foreign\n",
            encoding="utf-8",
        )
        with self.assertRaises(bm.BranchManagerError) as refused:
            self.manager.submit_patch(
                second_lease["lease_id"], patch, lease_token=first_lease["lease_token"],
                actor="agent-a", message="must not cross leases",
            )
        self.assertEqual("LEASE_TOKEN_INVALID", refused.exception.code)

    def test_successful_merge_automatically_closes_lease_and_frees_slot(self) -> None:
        order = self.request()
        allocated = self.manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        lease = allocated["leases"][0]
        worktree = Path(lease["worktree_path"])
        (worktree / "src" / "value.txt").write_text("merged ordinary commit\n", encoding="utf-8")
        git(worktree, "add", "src/value.txt")
        git(worktree, "commit", "-m", "ordinary agent commit before PR")
        self.assertEqual(0, git_result(worktree, "push").returncode)
        self.manager.sync_lease_head(lease["lease_id"], actor="agent")
        with contextlib.closing(self.manager._connect()) as connection:
            lease = dict(self.manager._lease(connection, lease["lease_id"]))

        class MergeGitHub:
            def __init__(self, row: dict, repository: Path) -> None:
                self.row = row
                self.repository = repository

            def pr(self) -> dict:
                return {
                    "number": 18, "html_url": "https://example.invalid/pr/18",
                    "base": {"ref": "main", "sha": self.row["base_sha"]},
                    "head": {"ref": self.row["branch_ref"], "sha": self.row["current_head_sha"],
                             "repo": {"full_name": "Owner/repo-a"}},
                }

            def request(self, method: str, path: str, body: dict | None = None):
                if method == "POST" and path.endswith("/pulls"):
                    return self.pr()
                if method == "GET" and path.endswith("/pulls/18"):
                    return self.pr()
                if method == "GET" and "/files?" in path:
                    return [{"filename": "src/value.txt"}]
                if method == "POST" and path.endswith("/check-runs"):
                    return {"id": 1}
                if method == "GET" and path.endswith("/reviews?per_page=100"):
                    return [{"user": {"login": "reviewer"}, "state": "APPROVED"}]
                if method == "GET" and path.endswith("/check-runs?per_page=100"):
                    return {"check_runs": [{"name": "branch-manager/lease", "conclusion": "success"}]}
                if method == "GET" and path.endswith("/git/ref/heads/main"):
                    return {"object": {"sha": self.row["base_sha"]}}
                if method == "PUT" and path.endswith("/pulls/18/merge"):
                    git(self.repository, "push", "origin", f"{self.row['current_head_sha']}:refs/heads/main")
                    return {"merged": True, "sha": self.row["current_head_sha"]}
                raise AssertionError((method, path, body))

        fake = MergeGitHub(lease, self.repo)
        self.manager.open_pr(lease["lease_id"], title="merge", body="", actor="branch-manager", github=fake)
        self.manager.publish_lease_check(lease["lease_id"], github=fake)
        self.manager.review_status(lease["lease_id"], actor="branch-manager", github=fake)
        merged = self.manager.merge(
            lease["lease_id"], owner_approved_by="operator", reason="accepted tested change",
            actor="branch-manager", github=fake,
        )
        self.assertTrue(merged["slot_released"])
        self.assertEqual("CLOSED", self.manager.status(order["work_id"])["work_order"]["status"])
        self.assertEqual(3, self.manager.status()["free_global_slots"])
        self.assertFalse(Path(lease["worktree_path"]).exists())
        self.assertFalse((self.manager.hooks_root / lease["lease_id"]).exists())

    def test_reconciler_archives_unfinished_work_after_timeout(self) -> None:
        order = self.request()
        allocated = self.manager.allocate(order["work_id"], agent_identity="codex-agent", apply=True)
        lease = allocated["leases"][0]
        worktree = Path(lease["worktree_path"])
        (worktree / "src" / "value.txt").write_text("unfinished\n", encoding="utf-8")
        expired = bm.iso(bm.utc_now() - timedelta(hours=1))
        with self.manager._transaction() as connection:
            connection.execute("UPDATE repo_leases SET expires_at=? WHERE lease_id=?", (expired, lease["lease_id"]))
            connection.execute("UPDATE work_orders SET expires_at=? WHERE work_id=?", (expired, order["work_id"]))

        reconciled = self.manager.reconcile(actor="branch-manager", apply=True)
        self.assertEqual(1, len(reconciled["expired_leases"]))
        self.assertEqual([], reconciled["timeout_archive_failures"])
        self.assertTrue(reconciled["timeout_archives"][0]["restore_test"]["ok"])
        self.assertTrue(worktree.exists(), "timeout preservation must not delete the source worktree")

    def test_repository_preservation_captures_bundle_reflogs_and_dirty_sha256(self) -> None:
        (self.repo / "src" / "value.txt").write_text("dirty\n", encoding="utf-8")
        (self.repo / "src" / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        (self.repo / ".patch-helper.py").write_text("print('kept')\n", encoding="utf-8")
        (self.repo / ".env").write_text("NOT_A_REAL_SECRET=test\n", encoding="utf-8")
        inventory = self.manager.repository_inventory("repo-a")
        self.assertEqual(1, inventory["counts"]["dirty_worktrees"])
        preview = self.manager.preserve_repository(
            "repo-a", actor="operator", disposition="pre-migration safety capture", apply=False,
        )
        self.assertEqual("DRY_RUN", preview["status"])
        preserved = self.manager.preserve_repository(
            "repo-a", actor="operator", disposition="pre-migration safety capture", apply=True,
        )
        self.assertTrue(preserved["bundle_verified"])
        self.assertFalse(preserved["complete"], "secret-like names are reported and intentionally omitted")
        self.assertRegex(preserved["bundle_sha256"], r"^[0-9a-f]{64}$")
        dirty = preserved["dirty_worktrees"][0]
        self.assertRegex(dirty["unstaged_patch_sha256"], r"^[0-9a-f]{64}$")
        captured = {item["path"] for item in dirty["untracked"]}
        self.assertIn(".patch-helper.py", captured)
        self.assertIn("src/untracked.txt", captured)
        self.assertEqual(".env", preserved["omitted_secret_like"][0]["path"])
        self.assertEqual([], preserved["missing_untracked"])

    def test_event_chain_detects_tamper(self) -> None:
        self.request()
        self.assertTrue(self.manager.verify_event_chain()["ok"])
        with contextlib.closing(sqlite3.connect(self.manager.db_path)) as connection:
            connection.execute("UPDATE events SET payload_json='{}' WHERE sequence=1")
            connection.commit()
        self.assertFalse(self.manager.verify_event_chain()["ok"])

    def test_default_allocation_is_dry_run(self) -> None:
        order = self.request()
        result = self.manager.allocate(order["work_id"], agent_identity="codex-agent")
        self.assertEqual("DRY_RUN", result["status"])
        self.assertFalse((self.runtime / "worktrees").exists())

    def test_emergency_unlock_needs_reason_but_no_identity_allowlist(self) -> None:
        with self.assertRaises(bm.BranchManagerError) as missing_reason:
            self.manager.emergency_unlock(actor="local-operator", reason="too short")
        self.assertEqual("OVERRIDE_REASON_REQUIRED", missing_reason.exception.code)
        result = self.manager.emergency_unlock(actor="local-operator", reason="specific incident 42")
        self.assertTrue(result["recorded"])

    def test_exception_request_is_not_authority_and_owner_grant_is_bounded(self) -> None:
        requested = self.manager.request_exception(
            requested_by="codex-agent", repository="repo-a",
            capabilities=["legacy_hub_write"], reason="legacy migration job 42",
            ticket="HUB-0042", branch_ref="HEAD", requested_hours=4,
        )
        self.assertEqual("PENDING", requested["status"])
        with self.assertRaises(bm.BranchManagerError) as not_approved:
            self.manager.authorize_exception(
                requested["exception_id"], requested_by="codex-agent", repository="repo-a",
                capability="legacy_hub_write", ticket="HUB-0042", branch_ref="HEAD",
            )
        self.assertEqual("EXCEPTION_NOT_APPROVED", not_approved.exception.code)

        decided = self.manager.decide_exception(
            requested["exception_id"], decision="approve", decided_by="review-console",
            reason="bounded bridge during migration", expires_hours=1, max_uses=1,
        )
        self.assertEqual("APPROVED", decided["status"])
        with self.assertRaises(bm.BranchManagerError) as wrong_branch:
            self.manager.authorize_exception(
                requested["exception_id"], requested_by="codex-agent", repository="repo-a",
                capability="legacy_hub_write", ticket="HUB-0042", branch_ref="main",
            )
        self.assertEqual("EXCEPTION_BRANCH_MISMATCH", wrong_branch.exception.code)
        used = self.manager.authorize_exception(
            requested["exception_id"], requested_by="codex-agent", repository="repo-a",
            capability="legacy_hub_write", ticket="HUB-0042", branch_ref="HEAD",
        )
        self.assertTrue(used["consumed"])
        with self.assertRaises(bm.BranchManagerError) as exhausted:
            self.manager.authorize_exception(
                requested["exception_id"], requested_by="codex-agent", repository="repo-a",
                capability="legacy_hub_write", ticket="HUB-0042", branch_ref="HEAD",
            )
        self.assertEqual("EXCEPTION_EXHAUSTED", exhausted.exception.code)

    def test_agent_surface_cannot_decide_but_non_agent_surface_stays_label_only(self) -> None:
        import mcp_server as ms

        requested = self.manager.request_exception(
            requested_by="agent-a", repository="repo-a", capabilities=["legacy_hub_write"],
            reason="ordinary bounded exception request",
        )
        original_source = ms.SOURCE
        try:
            with mock.patch.object(ms, "_branch_manager", return_value=self.manager):
                ms.SOURCE = "mcp"
                refused = ms.executor_branch_exception_decide(
                    requested["exception_id"], "approve", "agent-a", "agent cannot self approve",
                )
                self.assertEqual("NON_AGENT_SURFACE_REQUIRED", refused["error_code"])
                ms.SOURCE = "chatgpt_facade"
                approved = ms.executor_branch_exception_decide(
                    requested["exception_id"], "approve", "plain-operator-label",
                    "non-agent facade keeps minimal boundary",
                )
                self.assertTrue(approved["ok"])
                self.assertEqual("APPROVED", approved["status"])
        finally:
            ms.SOURCE = original_source

    def test_executor_reuses_the_allocated_lease_worktree(self) -> None:
        order = self.request("agent-a")
        lease = self.manager.allocate(order["work_id"], agent_identity="agent-a", apply=True)["leases"][0]
        admission = self.manager.admit_hub_write(
            repository=str(self.repo), requested_by="agent-a", work_id=order["work_id"],
            branch_ref=lease["branch_ref"], ticket="TEST-LEASE",
        )
        self.assertEqual("LEASE", admission["decision"])
        worktree, branch = ex.create_worktree(
            self.runtime / "executor", "jx-lease-test",
            {"repo": str(self.repo), "branch_policy": admission},
        )
        self.assertEqual(Path(lease["worktree_path"]), worktree)
        self.assertEqual(lease["branch_ref"], branch)

    def test_non_waivable_exception_is_refused(self) -> None:
        with self.assertRaises(bm.BranchManagerError) as refused:
            self.manager.request_exception(
                requested_by="codex-agent", repository="repo-a",
                capabilities=["force_push"], reason="try to bypass protected ref",
            )
        self.assertEqual("RULE_NOT_WAIVABLE", refused.exception.code)
        scoped = self.manager.request_exception(
            requested_by="codex-agent", repository="repo-a",
            capabilities=["legacy_hub_write"], reason="need one generated file",
            paths=["generated/output.json"],
        )
        self.assertEqual(["generated/output.json"], scoped["paths"])
        self.manager.decide_exception(
            scoped["exception_id"], decision="approve", decided_by="review-console",
            reason="bounded generated file only",
        )
        grant = self.manager.authorize_exception(
            scoped["exception_id"], requested_by="codex-agent", repository="repo-a",
            capability="legacy_hub_write",
        )
        self.assertEqual(["generated/output.json"], grant["paths"])

    def test_unmanaged_repository_path_scope_is_normal_isolated_admission(self) -> None:
        unknown = self.root / "unmanaged-repo"
        admission = self.manager.admit_hub_write(
            repository=str(unknown), requested_by="chatgpt", ticket="SCIGIT-0042",
            paths=["coverage/review", "docs/receipt.md"],
        )
        self.assertEqual("PATH_SCOPE", admission["decision"])
        self.assertEqual(["coverage/review", "docs/receipt.md"], admission["path_scope"])
        self.assertIn("no_push", admission["constraints"])

    def test_known_duplicate_cannot_use_path_scope_lane(self) -> None:
        with mock.patch.object(self.manager, "repository_policy", return_value={
            "repository": "donor", "mode": "hold", "canonical_state": "duplicate", "reason": "duplicate",
        }):
            with self.assertRaises(bm.BranchManagerError) as refused:
                self.manager.admit_hub_write(repository="donor", requested_by="chatgpt",
                                             ticket="HUB-0042", paths=["docs"])
        self.assertEqual("NONCANONICAL_REPOSITORY", refused.exception.code)

    def test_path_scope_normalization_and_changed_path_gate(self) -> None:
        self.assertEqual(["coverage/review", "docs/receipt.md"],
                         ex.normalize_path_scope(["./docs/receipt.md", "coverage\\review", "docs/receipt.md"]))
        with self.assertRaises(ValueError):
            ex.normalize_path_scope(["../catalog"])
        entries = [" M coverage/review/a.md", "?? docs/receipt.md", " M catalog/index.json"]
        self.assertEqual(["catalog/index.json"],
                         ex.loop_scope_violations(entries, ["coverage/review", "docs/receipt.md"]))

    def test_observe_policy_admits_legacy_write_and_journals_it(self) -> None:
        policy = {"repository": "repo-a", "mode": "observe", "canonical_state": "canonical", "reason": "owner 2026-12-26"}
        with mock.patch.object(self.manager, "repository_policy", return_value=policy):
            admission = self.manager.admit_hub_write(repository="repo-a", requested_by="codex-agent", ticket="HUB-0042")
        self.assertEqual("OBSERVE", admission["decision"])
        with contextlib.closing(self.manager._connect()) as connection:
            rows = connection.execute("SELECT COUNT(*) FROM events WHERE event_type='POLICY_OBSERVED'").fetchone()
        self.assertEqual(1, rows[0])

    def test_policy_inventory_marks_explicit_repository_enforced(self) -> None:
        policy = self.manager.repository_policy("repo-a")
        self.assertEqual("enforce", policy["mode"])
        inventory = self.manager.policy_inventory()
        self.assertTrue(inventory["ok"])
        self.assertGreaterEqual(inventory["counts"]["enforce"], 1)

    def test_github_only_repository_defaults_to_hold(self) -> None:
        self.manager.github_inventory_file.write_text(json.dumps({"owner": "OWNER", "captured_at": "2026-12-09",
            "repositories": [{"slug": "OWNER/remote-only", "name": "remote-only",
                              "default_branch": "legacy", "archived": False}]}), encoding="utf-8")
        policy = self.manager.repository_policy("OWNER/remote-only")
        self.assertEqual("hold", policy["mode"])
        self.assertEqual("github_only_unconsolidated", policy["canonical_state"])
        inventory = self.manager.policy_inventory()
        self.assertEqual(1, inventory["remote_snapshot"]["count"])

    def test_common_executor_submit_gate_refuses_legacy_write_without_exception(self) -> None:
        clean = {
            "mode": "code", "repo": str(self.repo), "new_repo": None,
            "branch_requested_by": "codex-agent", "branch_exception_id": None,
            "branch_work_id": None, "ticket": "HUB-0042", "client": "HESTIA",
        }
        prior_root = os.environ.get("AIYE_BRANCH_MANAGER_ROOT")
        prior_registry = os.environ.get("AIYE_BRANCH_MANAGER_REPOSITORIES")
        os.environ["AIYE_BRANCH_MANAGER_ROOT"] = str(self.runtime / "submit-gate")
        os.environ["AIYE_BRANCH_MANAGER_REPOSITORIES"] = str(self.registry)
        try:
            with mock.patch.object(ex, "validate", return_value=clean):
                with self.assertRaisesRegex(ValueError, "BRANCH_POLICY_ENFORCED"):
                    ex.submit(self.runtime / "executor", {"prompt": "x", "order_id": "od-test"})
        finally:
            if prior_root is None:
                os.environ.pop("AIYE_BRANCH_MANAGER_ROOT", None)
            else:
                os.environ["AIYE_BRANCH_MANAGER_ROOT"] = prior_root
            if prior_registry is None:
                os.environ.pop("AIYE_BRANCH_MANAGER_REPOSITORIES", None)
            else:
                os.environ["AIYE_BRANCH_MANAGER_REPOSITORIES"] = prior_registry


if __name__ == "__main__":
    unittest.main()
