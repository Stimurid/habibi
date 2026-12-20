"""Per-job report.md and the structured outcome in the receipt (owner 2026-10-12: 'where are the reports')."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import report as rp
from test_code_deliverable import COMMIT_BODY, UNCOMMITTED_BODY, _ClearSpawnEnv
from test_executor import ExecBase, patch_agent_args, LONG_PROMPT


class ReportTests(_ClearSpawnEnv, ExecBase):
    def run_code(self, body):
        repo = self.init_repo("report-repo")
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo), ticket="T-RPT",
                                             prompt="Implement the bounded change.", purpose="demo change"))
        with patch_agent_args([sys.executable, "-c", body]):
            ex.execute(self.root, jid)
        folder = ex.job_dir(self.root, jid)
        return jid, ex.json_read(folder / "receipt.json"), (folder / "report.md").read_text(encoding="utf-8")

    def test_uncommitted_work_is_stated_plainly_with_files_and_next_step(self):
        jid, receipt, text = self.run_code(UNCOMMITTED_BODY + "print('Ran 3 tests ... OK')")
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertEqual(receipt["report_path"], str(ex.job_dir(self.root, jid) / "report.md"))
        self.assertIn("ХАБ сохранил снимок", text)
        self.assertIn("patch.txt", text)                       # the changed file is named
        self.assertIn("Ran 3 tests", text)                     # tests are quoted as the agent's claim...
        self.assertIn("НЕ запускает", text)                    # ...and the hub says it verified nothing
        self.assertIn("T-RPT", text)

    def test_snapshot_makes_the_result_visible_to_a_follower_started_with_after_and_ref_at_after(self):
        import json
        jid, receipt, _ = self.run_code(UNCOMMITTED_BODY)
        wt = Path(receipt["workspace"])
        log = ex.git(wt, "log", "--format=%s", "-1")      # (author is not asserted: tests set GIT_AUTHOR_* in the env)
        self.assertTrue(log.startswith("aiye snapshot " + jid), log)
        self.assertEqual(ex.git(wt, "status", "--short"), "")                      # nothing left uncommitted
        repo = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["repo"]
        fid = ex.submit(self.root, self.spec(agent="codex", mode="audit", repo=repo, ref="@after", after=jid, role="review"))
        dest, _ = ex.create_worktree(self.root, fid, ex.json_read(ex.job_dir(self.root, fid) / "spec.json"))
        self.assertEqual((dest / "patch.txt").read_text(encoding="utf-8").strip(), "wip")   # the follower sees the new code

    def test_the_hubs_own_handoff_file_is_not_a_deliverable_and_is_never_snapshotted(self):
        _, receipt, text = self.run_code("from pathlib import Path; Path('AIYE_EXECUTOR_TASK.md').write_text('x')")
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["quality"], "NO_CODE_DELIVERABLE")
        self.assertIsNone(receipt["outcome"]["snapshot_by_hub"])

    def test_committed_work_lists_the_commit(self):
        _, receipt, text = self.run_code(COMMIT_BODY)
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED")
        self.assertTrue(any("executor test deliverable" in c for c in receipt["outcome"]["commits"]))
        self.assertIn("закоммичен", text)

    def test_exit_zero_without_changes_says_the_work_was_not_done(self):
        _, receipt, text = self.run_code("print('blocked: need authority to proceed')")
        self.assertEqual(receipt["outcome"]["evidence"], "NO_CHANGES")
        self.assertIn("ИЗМЕНЕНИЙ НЕТ", text)
        self.assertIn("exit 0 не равно результату", text)
        self.assertIn("blocked: need authority", text)         # the agent's own last words are in the report

    def test_audit_job_gets_a_report_too(self):
        jid = ex.submit(self.root, self.spec(agent="codex", mode="audit", prompt=LONG_PROMPT))
        with patch_agent_args([sys.executable, "-c", "print('Finding 1: fine. ' * 40)"]):
            ex.execute(self.root, jid)
        text = (ex.job_dir(self.root, jid) / "report.md").read_text(encoding="utf-8")
        self.assertIn("результат — текст ответа", text)

    def test_tests_claimed_only_quotes_test_lines(self):
        got = rp.tests_claimed("did stuff\nRan 12 tests in 1.2s\nOK\nunrelated line\nТесты не запускал: нет доступа")
        self.assertTrue(any("Ran 12 tests" in g for g in got))
        self.assertTrue(any("не запускал" in g for g in got))
        self.assertFalse(any("unrelated" in g for g in got))

    def test_report_states_turns_and_loop_when_the_receipt_has_them(self):
        folder = self.root / "jobs" / "jx-traceeeeeee"
        folder.mkdir(parents=True)
        (folder / "trace.jsonl").write_text('{"type":"tool","tool":"Read","args":"a.py"}\n', encoding="utf-8")
        spec = {"purpose": "trace", "repo": None}
        receipt = {
            "job_id": "jx-traceeeeeee", "state": "FAILED", "agent": "claude", "model": "sonnet",
            "role": "implement", "ticket": "HUB-TURN-TRACE-001", "client": "TEST",
            "started_at": "2026-10-24T00:00:00+00:00", "ended_at": "2026-10-24T00:01:00+00:00",
            "reason": "agent exited nonzero", "turns_used": 90, "max_turns": 90,
            "loop_suspect": True, "loop_pattern": "Read a.py",
            "edits_count": 0, "tests_run_count": 0, "outcome": {"evidence": "ANSWER_ONLY"},
            "stdout": str(folder / "stdout.log"), "stderr": str(folder / "stderr.log"),
        }
        text = rp.write_report(folder, spec, receipt, "Error: Reached max turns (90)").read_text(encoding="utf-8")
        self.assertIn("Ходы: 90/90", text)
        self.assertIn("LOOP на Read a.py", text)
        self.assertIn("trace.jsonl", text)
        self.assertIn("Error: Reached max turns (90)", text)


if __name__ == "__main__":
    unittest.main()


class SnapshotMeetsDependencyContractTests(_ClearSpawnEnv, ExecBase):
    def test_snapshot_satisfies_the_committed_clean_artifact_check_used_by_dependents(self):
        repo = self.init_repo("dep-repo")
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo), prompt="Implement the change."))
        with patch_agent_args([sys.executable, "-c", UNCOMMITTED_BODY]):
            ex.execute(self.root, jid)
        ev = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")["git_evidence"]
        self.assertTrue(ev["committed_delta"])
        self.assertFalse(ev["working_tree_dirty"])          # dependents reject a dirty tree; the snapshot leaves none
