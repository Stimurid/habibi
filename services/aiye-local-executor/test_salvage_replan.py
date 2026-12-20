"""HUB-ORDER-AUTOSPLIT-001 part 2: salvage snapshot + one replan after author max_turns/timeout."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diagnose as dg
import pipeline
import executor as ex
import report as report_mod
from test_code_deliverable import _ClearSpawnEnv
from test_executor import ExecBase, patch_agent_args
from test_order_autosplit import small_order

MAX_TURNS_BODY = """
from pathlib import Path
import sys
Path('wip.py').write_text("print('partial')\\n", encoding='utf-8')
print('Error: Reached max turns (90)', file=sys.stderr)
raise SystemExit(1)
"""


class SalvageableTests(unittest.TestCase):
    def test_order_author_max_turns_and_timeout_are_salvageable(self):
        spec = {"order_id": "od-abcdef123456", "step_id": "author"}
        self.assertTrue(dg.salvageable({"class": "max_turns"}, spec))
        self.assertTrue(dg.salvageable({"class": "timeout"}, spec))

    def test_plan_steps_other_classes_and_fix_rounds_are_not(self):
        self.assertFalse(dg.salvageable({"class": "max_turns"},
                                       {"order_id": "pl-abcdef123456", "step_id": "planner"}))
        self.assertFalse(dg.salvageable({"class": "limit"},
                                       {"order_id": "od-abcdef123456", "step_id": "author"}))
        self.assertFalse(dg.salvageable({"class": "max_turns"},
                                       {"order_id": "od-abcdef123456", "step_id": "fix-1"}))
        self.assertFalse(dg.salvageable(None, {"order_id": "od-abcdef123456", "step_id": "author"}))

    def test_max_turns_autorepair_stays_none(self):
        d = dg.classify({"agent": "claude", "model": "", "max_seconds": 900},
                        "FAILED", 1, "Error: Reached max turns (90)", "", 1315, 5000)
        self.assertEqual((d["class"], d["autorepair"]), ("max_turns", "none"))

    def test_cheap_timeout_still_retries_then_salvage_can_run_on_the_retry(self):
        spec = {"agent": "codex", "model_tier": "cheap", "order_id": "od-abcdef123456",
                "step_id": "author", "max_seconds": 900}
        d = dg.classify(spec, "TIMED_OUT", -1, "partial", "", 900, 3000)
        self.assertEqual((d["class"], d["autorepair"]), ("timeout", "retry_next_provider"))
        self.assertTrue(dg.salvageable(d, spec))
        premium = dg.classify({**spec, "model_tier": "premium"}, "TIMED_OUT", -1, "partial", "", 900, 3000)
        self.assertEqual(premium["autorepair"], "none")
        self.assertTrue(dg.salvageable(premium, spec))


class SalvageReplanTests(ExecBase):
    def order(self):
        repo = self.init_repo("salvage-repo")
        rec = pipeline.create_order(self.root, small_order(
            repo, review={"prompt": "review it"}, ticket="SALVAGE-1", urgency="today",
            references=["README.md"], scenarios=["partial work is recovered"],
            acceptance_criteria=[{"id": "saved", "description": "partial work is present"}]),
                                    ex.submit, lambda r, j: ex.json_read(ex.job_dir(r, j) / "spec.json"))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        return rec, spec, repo

    def dirty(self, repo: Path) -> str:
        (repo / "wip.py").write_text("print('partial')\n", encoding="utf-8")
        return str(repo)

    def salvage(self, rec, spec, repo, diag_class="max_turns", diff="?? wip.py",
                worktree=None, snapshot_fn=None):
        return pipeline.maybe_salvage_replan(
            self.root, spec, rec["jobs"]["author"], "FAILED",
            {"class": diag_class, "autorepair": "none"},
            worktree if worktree is not None else self.dirty(repo), diff,
            submit=lambda r, s: ex.submit(r, s, internal=True),
            snapshot_fn=snapshot_fn or ex.snapshot_commit,
            child_env=lambda extra=None: {"PATH": os.environ.get("PATH", "")},
            event=ex.event, read_json=ex.json_read_safe, write_json=ex.json_write)

    def test_first_max_turns_with_uncommitted_work_salvages_and_opens_a_plan(self):
        rec, spec, repo = self.order()
        folder = ex.job_dir(self.root, rec["jobs"]["author"])
        ex.json_write(folder / "receipt.json", {"outcome": {"evidence": "UNCOMMITTED_CHANGES"}, "state": "FAILED"})
        out = self.salvage(rec, spec, repo)
        self.assertIsNotNone(out)
        salvage = out["salvage_replan"]
        self.assertTrue(salvage["plan_id"].startswith("pl-"))
        self.assertTrue(salvage["planner_job"].startswith("jx-"))
        self.assertTrue(salvage["snapshot_sha"])
        self.assertEqual(salvage["diagnosis"], "max_turns")
        self.assertEqual(salvage["from_job"], rec["jobs"]["author"])
        self.assertIn(salvage["tests"]["verdict"], ("PASS", "FAIL", "NO_TESTS_DECLARED", "REFUSED", "ERROR"))
        receipt = ex.json_read(folder / "receipt.json")
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertEqual(receipt["outcome"]["snapshot_by_hub"], salvage["snapshot_sha"])
        plan_rec = ex.json_read(self.root / "plans" / f"{salvage['plan_id']}.json")
        self.assertEqual(plan_rec["goal"], rec["goal"])
        self.assertEqual(plan_rec["acceptance_criteria"], rec["acceptance_criteria"])
        self.assertEqual(plan_rec["references"], rec["references"])
        self.assertEqual(plan_rec["scenarios"], rec["scenarios"])
        self.assertEqual(plan_rec["ticket"], rec["ticket"])
        self.assertEqual(plan_rec["urgency"], "today")
        self.assertEqual(plan_rec["auto_accept"], rec["order_id"])     # 2026-12-09: the hub accepts the plan of the rest itself
        self.assertNotIn("fallback_order", plan_rec)                   # the author already ran; no second author from the start
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(st["verdict"], "SPLIT_TO_PLAN")
        self.assertEqual(st["plan_id"], salvage["plan_id"])

    def test_salvage_replan_carries_acceptance_criteria_into_the_plan(self):
        repo = self.init_repo("salvage-criteria-repo")
        criteria = [{"id": "ac1", "description": "partial work is kept and reviewed"}]
        rec = pipeline.create_order(
            self.root,
            small_order(repo, review={"prompt": "review it"},
                        acceptance_criteria=criteria, urgency="whenever",
                        references=["docs/salvage.md"], ticket="HUB-ORDER-AUTOSPLIT-001"),
            ex.submit, lambda r, j: ex.json_read(ex.job_dir(r, j) / "spec.json"))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        out = self.salvage(rec, spec, repo)
        plan_rec = ex.json_read(self.root / "plans" / f"{out['salvage_replan']['plan_id']}.json")
        import plan as plan_mod
        self.assertEqual(plan_rec["acceptance_criteria"],
                         plan_mod.normalize_acceptance_criteria(criteria))
        self.assertEqual(plan_rec["ticket"], "HUB-ORDER-AUTOSPLIT-001")
        self.assertEqual(plan_rec["urgency"], "whenever")
        self.assertEqual(plan_rec["references"], ["docs/salvage.md"])
        self.assertEqual(plan_rec["scenarios"], small_order()["scenarios"])

    def test_timeout_class_also_salvages(self):
        rec, spec, repo = self.order()
        out = self.salvage(rec, spec, repo, diag_class="timeout")
        self.assertEqual(out["salvage_replan"]["diagnosis"], "timeout")
        self.assertTrue(out["salvage_replan"]["plan_id"].startswith("pl-"))

    def test_second_max_turns_exhausts_the_order_and_does_not_spend_again(self):
        rec, spec, repo = self.order()
        first = self.salvage(rec, spec, repo)
        plans_after_first = list((self.root / "plans").glob("pl-*.json"))
        second = self.salvage(rec, spec, repo)
        self.assertTrue(second["split_exhausted"])
        self.assertEqual(list((self.root / "plans").glob("pl-*.json")), plans_after_first)
        self.assertEqual(second["salvage_replan"]["plan_id"], first["salvage_replan"]["plan_id"])
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(st["verdict"], "AUTHOR_FAILED_SPLIT_EXHAUSTED")

    def test_empty_snapshot_sha_fails_the_order_and_does_not_open_a_plan(self):
        rec, spec, repo = self.order()
        folder = ex.job_dir(self.root, rec["jobs"]["author"])
        ex.json_write(folder / "receipt.json", {"outcome": {"evidence": "UNCOMMITTED_CHANGES"}, "state": "FAILED"})
        wt = self.dirty(repo)
        out = self.salvage(rec, spec, repo, worktree=wt, snapshot_fn=lambda *a, **k: "")
        self.assertIsNotNone(out)
        saved = ex.json_read(self.root / "orders" / f"{rec['order_id']}.json")
        self.assertNotIn("salvage_replan", saved)
        self.assertFalse(saved.get("split_exhausted"))
        self.assertTrue(saved.get("snapshot_failed"))
        self.assertEqual(saved["snapshot_failed"]["worktree"], wt)
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(st["verdict"], "AUTHOR_FAILED_SNAPSHOT_FAILED")
        self.assertIn("uncommitted work could not be saved", st["note"])
        self.assertIn(wt, st["note"])
        receipt = ex.json_read(folder / "receipt.json")
        self.assertEqual(receipt["salvage_snapshot_failed"]["worktree"], wt)

    def test_empty_snapshot_does_not_consume_the_one_replan(self):
        rec, spec, repo = self.order()
        failed = self.salvage(rec, spec, repo, snapshot_fn=lambda *a, **k: "")
        self.assertNotIn("salvage_replan", failed)
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))
        later = self.salvage(rec, spec, repo)
        self.assertTrue(later["salvage_replan"]["plan_id"].startswith("pl-"))
        self.assertTrue(later["salvage_replan"]["snapshot_sha"])
        self.assertFalse(later.get("split_exhausted"))
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(st["verdict"], "SPLIT_TO_PLAN")

    def test_clean_worktree_is_not_salvaged(self):
        rec, spec, repo = self.order()
        self.assertIsNone(self.salvage(rec, spec, repo, diff="", worktree=str(repo),
                                       snapshot_fn=lambda *a, **k: ""))
        saved = ex.json_read(self.root / "orders" / f"{rec['order_id']}.json")
        self.assertNotIn("salvage_replan", saved)
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))

    def test_empty_snapshot_fails_explicitly_without_spending_the_replan(self):
        rec, spec, repo = self.order()
        folder = ex.job_dir(self.root, rec["jobs"]["author"])
        ex.json_write(folder / "receipt.json", {"outcome": {"evidence": "UNCOMMITTED_CHANGES"},
                                                 "state": "FAILED"})
        worktree = self.dirty(repo)
        out = self.salvage(rec, spec, repo, worktree=worktree,
                           snapshot_fn=lambda *_args: "")
        self.assertNotIn("salvage_replan", out)
        self.assertEqual(out["salvage_snapshot_failed"]["worktree"], worktree)
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))
        status = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(status["verdict"], "AUTHOR_FAILED_SNAPSHOT_FAILED")
        self.assertIn(worktree, status["note"])
        receipt = ex.json_read(folder / "receipt.json")
        self.assertEqual(receipt["salvage_snapshot_failed"]["worktree"], worktree)
        report_path = report_mod.write_report(folder, spec, receipt, "")
        report_text = report_path.read_text(encoding="utf-8")
        self.assertIn("AUTHOR_FAILED_SNAPSHOT_FAILED", report_text)
        self.assertIn("не была сохранена", report_text)
        self.assertIn(worktree, report_text)

        retried = self.salvage(rec, spec, repo, worktree=worktree)
        self.assertIn("salvage_replan", retried)
        self.assertNotIn("salvage_snapshot_failed", retried)
        self.assertEqual(len(list((self.root / "plans").glob("pl-*.json"))), 1)

    def test_plan_move_is_never_salvaged(self):
        rec, spec, repo = self.order()
        spec = {**spec, "order_id": "pl-abcdef123456", "step_id": "m1"}
        self.assertIsNone(self.salvage(rec, spec, repo))

    def test_salvage_runs_the_order_tests_for_information(self):
        rec, spec, repo = self.order()
        with patch.object(pipeline, "run_tests", wraps=pipeline.run_tests) as run:
            out = self.salvage(rec, spec, repo)
        self.assertTrue(run.called)
        self.assertTrue(out["salvage_replan"]["tests"]["informational"])


class SalvageThroughExecuteTests(_ClearSpawnEnv, ExecBase):
    """Mocked job state: a real execute() settle path, not a direct maybe_salvage_replan call."""

    def declare_tests(self, repo: Path) -> None:
        aiye = repo / ".aiye"
        aiye.mkdir(exist_ok=True)
        (aiye / "pipeline.json").write_text(json.dumps({
            "tests": [{"name": "unit", "argv": [sys.executable, "-c", "print('salvage-ok')"], "timeout": 30}],
        }), encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", ".aiye/pipeline.json"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "declare tests"], check=True, capture_output=True)

    def test_execute_salvages_uncommitted_max_turns_and_rewrites_the_report(self):
        repo = self.init_repo("salvage-exec-repo")
        self.declare_tests(repo)
        rec = pipeline.create_order(self.root, small_order(repo, review={"prompt": "review it"}),
                                    ex.submit, lambda r, j: ex.json_read(ex.job_dir(r, j) / "spec.json"))
        author = rec["jobs"]["author"]
        with patch_agent_args([sys.executable, "-c", MAX_TURNS_BODY]):
            ex.execute(self.root, author)
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(st["verdict"], "SPLIT_TO_PLAN")
        self.assertTrue(st["plan_id"].startswith("pl-"))
        plan_rec = ex.json_read(self.root / "plans" / f"{st['plan_id']}.json")
        self.assertEqual(plan_rec["goal"], rec["goal"])
        receipt = ex.json_read(ex.job_dir(self.root, author) / "receipt.json")
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertTrue(receipt["outcome"]["snapshot_by_hub"])
        self.assertTrue((receipt.get("salvage_tests") or {}).get("informational"))
        self.assertEqual((receipt.get("salvage_tests") or {}).get("verdict"), "PASS")
        text = (ex.job_dir(self.root, author) / "report.md").read_text(encoding="utf-8")
        self.assertIn("executor_plan", text)
        self.assertIn("salvage", text.lower())
        retries = [p for p in (self.root / "jobs").iterdir()
                   if (ex.json_read_safe(p / "spec.json") or {}).get("retry_of") == author]
        self.assertEqual(retries, [])

    def test_execute_empty_snapshot_fails_without_a_plan(self):
        repo = self.init_repo("salvage-empty-snap-repo")
        rec = pipeline.create_order(self.root, small_order(repo, review={"prompt": "review it"}),
                                    ex.submit, lambda r, j: ex.json_read(ex.job_dir(r, j) / "spec.json"))
        author = rec["jobs"]["author"]
        with patch_agent_args([sys.executable, "-c", MAX_TURNS_BODY]):
            with patch.object(ex, "snapshot_commit", return_value=""):
                ex.execute(self.root, author)
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual(st["verdict"], "AUTHOR_FAILED_SNAPSHOT_FAILED")
        self.assertFalse(st.get("plan_id"))
        self.assertFalse(list((self.root / "plans").glob("pl-*.json")))
        saved = ex.json_read(self.root / "orders" / f"{rec['order_id']}.json")
        self.assertNotIn("salvage_replan", saved)
        text = (ex.job_dir(self.root, author) / "report.md").read_text(encoding="utf-8")
        self.assertIn("uncommitted work could not be saved", text)
        wt = (ex.json_read_safe(ex.job_dir(self.root, author) / "receipt.json") or {}).get("workspace") or ""
        if wt:
            self.assertIn(wt, text)


if __name__ == "__main__":
    unittest.main()
