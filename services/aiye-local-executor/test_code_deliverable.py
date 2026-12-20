"""Git-evidence deliverable gate (issue #4): process exit 0 vs real code/audit outcomes."""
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
import diagnose as dg
import evolution_cycle
import executor as ex
import publication_manifest as pm
from test_executor import ExecBase, patch_agent_args, LONG_PROMPT

COMMIT_BODY = """
from pathlib import Path
import subprocess
Path('patch.txt').write_text('deliverable\\n', encoding='utf-8')
subprocess.run(['git', 'add', 'patch.txt'], check=True)
subprocess.run(['git', 'commit', '-m', 'executor test deliverable'], check=True)
"""

UNCOMMITTED_BODY = """
from pathlib import Path
Path('patch.txt').write_text('wip\\n', encoding='utf-8')
"""

BLOCKED_TEXT_WITH_DIFF = UNCOMMITTED_BODY + "print('policy says BLOCKED but diff exists')"


class GitEvidenceTests(unittest.TestCase):
    def test_evidence_detects_commit_and_dirty_tree(self):
        e = dg.git_worktree_evidence("aaa", "aaa", "")
        self.assertFalse(e["has_code_deliverable"])
        e = dg.git_worktree_evidence("aaa", "bbb", "")
        self.assertTrue(e["committed_delta"])
        e = dg.git_worktree_evidence("aaa", "aaa", " M file.py")
        self.assertTrue(e["working_tree_dirty"])


class _ClearSpawnEnv:
    """Top-level submit must not inherit AIYE_EXEC_JOB_ID from the hub worker process."""

    def setUp(self):
        super().setUp()
        self._job_env = os.environ.pop("AIYE_EXEC_JOB_ID", None)
        self._depth_env = os.environ.pop("AIYE_EXEC_DEPTH", None)

    def tearDown(self):
        if self._job_env is not None:
            os.environ["AIYE_EXEC_JOB_ID"] = self._job_env
        if self._depth_env is not None:
            os.environ["AIYE_EXEC_DEPTH"] = self._depth_env
        super().tearDown()


class CodeDeliverableJobTests(_ClearSpawnEnv, ExecBase):
    def run_code(self, body: str, **spec_kw):
        repo = self.init_repo("deliverable-repo")
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo),
                                             prompt="Implement the bounded change in the repo.", **spec_kw))
        with patch_agent_args([sys.executable, "-c", body]):
            ex.execute(self.root, jid)
        return jid, ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")

    def test_zero_diff_exit_zero_is_failed_with_preserved_exit_code(self):
        jid, receipt = self.run_code("print('stopped: BLOCKED in prompt text only')")
        self.assertEqual(ex.job_status(self.root, jid)["state"], "FAILED")
        self.assertEqual((receipt["exit_code"], receipt["state"]), (0, "FAILED"))
        self.assertEqual(receipt["diagnosis"]["class"], "no_code_deliverable")
        self.assertEqual(receipt["quality"], "NO_CODE_DELIVERABLE")
        self.assertFalse(receipt["code_deliverable"])

    def test_committed_diff_succeeds_unreviewed(self):
        _, receipt = self.run_code(COMMIT_BODY)
        self.assertEqual(receipt["state"], "SUCCEEDED")
        self.assertTrue(receipt["code_deliverable"])
        self.assertEqual(receipt["quality"], "UNREVIEWED")
        self.assertTrue(receipt["git_evidence"]["committed_delta"])

    def test_uncommitted_diff_is_snapshotted_by_the_hub_and_succeeds_unreviewed(self):
        _, receipt = self.run_code(UNCOMMITTED_BODY)
        self.assertEqual(receipt["state"], "SUCCEEDED")
        # the hub snapshot-commits the agent's uncommitted work: HEAD advanced and the tree is clean (chainable by after=)
        self.assertTrue(receipt["git_evidence"]["committed_delta"])
        self.assertFalse(receipt["git_evidence"]["working_tree_dirty"])
        self.assertTrue(receipt["outcome"]["snapshot_by_hub"])
        self.assertEqual(receipt["quality"], "UNREVIEWED")

    def test_blocked_in_stdout_with_real_diff_still_delivers(self):
        _, receipt = self.run_code(BLOCKED_TEXT_WITH_DIFF)
        self.assertEqual(receipt["state"], "SUCCEEDED")
        self.assertTrue(receipt["code_deliverable"])
        self.assertIsNone(receipt.get("diagnosis"))

    def test_downstream_after_waits_for_fallback_instead_of_falsely_succeeding(self):
        first, _ = self.run_code("pass")
        second = ex.submit(self.root, self.spec(agent="cursor", after=first, role="review",
                                                owner_approved="Deliverable dependency fixture"))
        with patch.object(ex, "can_start", return_value=False):
            ex.schedule(self.root, {})  # prevent a mock retry worker racing temp cleanup
        self.assertEqual(ex.job_status(self.root, second)["state"], "QUEUED")
        result, resolved = ex.resolve_dependency(self.root, first)
        self.assertEqual((result, resolved), ("WAIT", None))
        continuation = ex.json_read(ex.job_dir(self.root, first) / "continuation.json")
        self.assertTrue(continuation["retry_job"])

    def test_no_deliverable_auto_job_queues_retry(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                             repo=str(self.init_repo("retry-repo")),
                                             prompt="Change one file in the repository."))
        with patch_agent_args([sys.executable, "-c", "pass"]):
            ex.execute(self.root, jid)
        queued = [p.name for p in (self.root / "jobs").glob("jx-*")
                  if ex.json_read(p / "status.json")["state"] == "QUEUED"]
        self.assertEqual(len(queued), 1)
        retry_spec = ex.json_read(ex.job_dir(self.root, queued[0]) / "spec.json")
        self.assertEqual((retry_spec["attempt"], retry_spec["retry_of"]), (2, jid))


class AuditDeliverableTests(_ClearSpawnEnv, ExecBase):
    def run_audit(self, code: str, prompt=LONG_PROMPT):
        jid = ex.submit(self.root, self.spec(agent="codex", mode="audit", prompt=prompt))
        with patch_agent_args([sys.executable, "-c", code]):
            ex.execute(self.root, jid)
        return ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")

    def test_empty_audit_is_suspect_not_success_quality(self):
        receipt = self.run_audit("print('<think>plan only')")
        self.assertEqual((receipt["state"], receipt["quality"]), ("FAILED", "SUSPECT_EMPTY"))

    def test_audit_with_substantial_output_is_advisory(self):
        receipt = self.run_audit("print('Finding 1: module boundary looks sound. ' * 40)")
        self.assertEqual((receipt["state"], receipt["quality"]), ("SUCCEEDED", "ADVISORY"))

    def test_publication_manifest_marks_no_code_deliverable_partial(self):
        repo = self.init_repo("pub-repo")
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo),
                                             prompt="edit the repo"))
        with patch_agent_args([sys.executable, "-c", "pass"]):
            ex.execute(self.root, jid)
        manifest = pm.generate(self.root, jid)
        self.assertEqual(manifest["terminal_status"], "FAILED")
        self.assertEqual(manifest["publication_status"], "PARTIAL")
        self.assertIn("no git deliverable", manifest["publication_notes"][0])


NEEDS_APPROVAL_BODY = """
from pathlib import Path
Path('NOTES.md').write_text('plan notes\\n', encoding='utf-8')
print('Finished the edit. The commit command has not been approved in this sandbox, so I did not commit.')
"""

NEEDS_APPROVAL_NO_CHANGE_BODY = """
print('Finished. The commit command has not been approved in this sandbox, so I did not commit.')
"""

# HUB-SAFE-SHELL-001 lets the agent commit itself; the tree is then clean so the hub
# makes no snapshot. The approval line still fires. That must stay DELIVERED_UNVERIFIED.
SELF_COMMIT_NEEDS_APPROVAL_BODY = """
from pathlib import Path
import subprocess
Path('NOTES.md').write_text('plan notes\\n', encoding='utf-8')
subprocess.run(['git', 'add', 'NOTES.md'], check=True)
subprocess.run(['git', 'commit', '-m', 'agent commit'], check=True)
print('Finished the edit. git push requires approval')
"""


class DeliveredUnverifiedTests(_ClearSpawnEnv, ExecBase):
    """HUB-DELIVERED-STATUS-001: a code job that could not run shell commands but whose work the hub
    snapshot-committed must end SUCCEEDED/DELIVERED_UNVERIFIED, not FAILED, when the hub's own tests
    pass or do not apply."""

    def run_code(self, body: str, pipeline_tests=None, **spec_kw):
        repo = self.init_repo("delivered-unverified-repo")
        if pipeline_tests is not None:
            (repo / ".aiye").mkdir()
            (repo / ".aiye" / "pipeline.json").write_text(json.dumps({"tests": pipeline_tests}), encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", ".aiye"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "declare tests"], check=True, capture_output=True)
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo),
                                             prompt="Implement the bounded change in the repo.", **spec_kw))
        with patch_agent_args([sys.executable, "-c", body]):
            ex.execute(self.root, jid)
        return jid, ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")

    def test_self_committed_work_with_approval_line_is_delivered_unverified(self):
        jid, receipt = self.run_code(SELF_COMMIT_NEEDS_APPROVAL_BODY)
        self.assertEqual(receipt["state"], "SUCCEEDED")
        self.assertEqual(receipt["quality"], "DELIVERED_UNVERIFIED")
        self.assertEqual(receipt["diagnosis"]["class"], "needs_approval")
        self.assertTrue((receipt.get("git_evidence") or {}).get("has_code_deliverable"))
        self.assertFalse(receipt["outcome"].get("snapshot_by_hub"))
        self.assertEqual(ex.job_status(self.root, jid)["state"], "SUCCEEDED")

    def test_doc_only_snapshot_with_no_tests_requested_is_delivered_unverified(self):
        jid, receipt = self.run_code(NEEDS_APPROVAL_BODY)
        self.assertEqual(receipt["state"], "SUCCEEDED")
        self.assertEqual(receipt["quality"], "DELIVERED_UNVERIFIED")
        self.assertEqual(receipt["diagnosis"]["class"], "needs_approval")
        self.assertEqual(receipt["diagnosis"]["autorepair"], "none")
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertEqual(ex.job_status(self.root, jid)["state"], "SUCCEEDED")
        self.assertEqual(evolution_cycle.all_cases(self.root), [])  # no NEEDS_AUTHORITY case opened

    def test_code_with_passing_hub_tests_is_delivered_unverified(self):
        jid, receipt = self.run_code(
            NEEDS_APPROVAL_BODY, pipeline_tests=[{"name": "t", "argv": [sys.executable, "-c", "pass"]}],
            run_tests=True)
        self.assertEqual(receipt["state"], "SUCCEEDED")
        self.assertEqual(receipt["quality"], "DELIVERED_UNVERIFIED")
        self.assertEqual(receipt["tests"]["verdict"], "PASS")

    def test_failing_hub_tests_still_fail_the_job(self):
        jid, receipt = self.run_code(
            NEEDS_APPROVAL_BODY,
            pipeline_tests=[{"name": "t", "argv": [sys.executable, "-c", "import sys; sys.exit(1)"]}],
            run_tests=True)
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["quality"], "TESTS_FAILED")
        self.assertEqual(receipt["diagnosis"]["class"], "needs_approval")

    def test_no_change_at_all_is_still_no_code_deliverable_not_delivered_unverified(self):
        jid, receipt = self.run_code(NEEDS_APPROVAL_NO_CHANGE_BODY)
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["diagnosis"]["class"], "no_code_deliverable")
        self.assertEqual(receipt["quality"], "NO_CODE_DELIVERABLE")

    def test_kill_switch_restores_the_old_failed_behaviour(self):
        with patch.dict(os.environ, {"AIYE_DELIVERED_STATUS": "off"}):
            jid, receipt = self.run_code(NEEDS_APPROVAL_BODY)
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["diagnosis"]["class"], "needs_approval")
        self.assertEqual(receipt["quality"], "INCOMPLETE")

    def test_dependent_after_treats_delivered_unverified_like_succeeded(self):
        jid, _ = self.run_code(NEEDS_APPROVAL_BODY)
        self.assertEqual(ex.resolve_dependency(self.root, jid), ("SUCCEEDED", jid))


if __name__ == "__main__":
    unittest.main()
