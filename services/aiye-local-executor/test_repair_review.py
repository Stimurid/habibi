"""The owner's decisions on self-repair candidates: merge (guarded) or reject, nothing else touches git."""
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
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import evolution_cycle as ec
import repair_review as rr


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class RepairReviewTests(ExecBase):
    def setUp(self):
        super().setUp()
        self.repo = self.init_repo("hub-repo")
        git(self.repo, "branch", "-M", "main")
        (self.repo / "services" / "aiye-local-executor").mkdir(parents=True)
        (self.repo / "services" / "aiye-local-executor" / "a.py").write_text("x = 1\n", encoding="utf-8")
        git(self.repo, "add", "-A"), git(self.repo, "commit", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "-b", "aiye/repair")
        (self.repo / "services" / "aiye-local-executor" / "a.py").write_text("x = 2\n", encoding="utf-8")
        git(self.repo, "commit", "-am", "repair")
        self.sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        self._env = patch.dict(os.environ, {"AIYE_HUB_OWNER_REPO": str(self.repo)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        super().tearDown()

    def case(self, cid="ev-" + "a" * 20, phase="ADMISSION_PENDING", **extra):
        c = {"schema": ec.SCHEMA, "case_id": cid, "phase": phase, "failure_class": "agent_error", "repo": str(self.repo), "ticket": "T",
             "source_job": "jx-1", "hypotheses": ["h1"], "history": [{"phase": phase}], "updated_at": ec.utc(),
             "verification": {"status": "PASS", "result_sha": self.sha, "base_sha": self.base, "changed": ["services/aiye-local-executor/a.py"]}, **extra}
        ec.write(ec.case_path(self.root, cid), c)
        return cid

    def test_view_groups_cases_and_shows_the_diffstat_of_a_candidate(self):
        ready = self.case()
        self.case("ev-" + "b" * 20, "NEEDS_REVIEW", failure_class="no_code_deliverable")
        self.case("ev-" + "c" * 20, "REPAIR_RUNNING")
        self.case("ev-" + "d" * 20, "LEARNED_RECORDED")
        v = rr.view(self.root)
        self.assertEqual([c["case_id"] for c in v["ready"]], [ready])
        self.assertIn("1 file changed", v["ready"][0]["diffstat"])
        self.assertEqual((len(v["attention"]), len(v["working"]), v["closed"]), (1, 1, 1))

    def test_attention_case_carries_a_card_and_hides_the_log_of_a_sensitive_one(self):
        cid = self.case("ev-" + "e" * 20, "NEEDS_REVIEW", investigation_job="jx-inv", model="m", provider="p", source_role="classify", outcome="recoverable_technical")
        log = self.root / "jobs" / "jx-inv"
        log.mkdir(parents=True)
        (log / "stdout.log").write_text("investigation said hello", encoding="utf-8")
        card = rr.view(self.root)["attention"][0]
        self.assertEqual((card["source"]["model"], card["source"]["role"], card["source"]["outcome"]), ("m", "classify", "recoverable_technical"))
        self.assertTrue(card["timeline"])
        self.assertIn("investigation said hello", card["investigation_tail"])
        case = ec.read(ec.case_path(self.root, cid))
        case["sensitive"] = True
        ec.write(ec.case_path(self.root, cid), case)
        self.assertEqual(rr.view(self.root)["attention"][0]["investigation_tail"], "")

    def test_retry_sends_only_a_waiting_case_back_to_triage(self):
        cid = self.case("ev-" + "f" * 20, "NEEDS_REVIEW")
        self.assertEqual(rr.retry(self.root, cid, "t")["phase"], "TRIAGE_PENDING")
        with self.assertRaises(rr.RepairError):
            rr.retry(self.root, cid, "t")   # now TRIAGE_PENDING: not waiting for a look any more
        ready = self.case()
        with self.assertRaises(rr.RepairError):
            rr.retry(self.root, ready, "t")  # a verified candidate is merged or rejected, never re-investigated

    def test_merge_brings_the_verified_sha_into_main_and_asks_for_an_orderly_restart(self):
        cid = self.case()
        rr.merge(self.root, cid, "owner")
        self.assertEqual((self.repo / "services" / "aiye-local-executor" / "a.py").read_text(encoding="utf-8"), "x = 2\n")
        self.assertTrue(git(self.repo, "merge-base", "--is-ancestor", self.sha, "HEAD") == "")      # exit 0: it is in main's history
        case = ec.read(ec.case_path(self.root, cid))
        self.assertTrue(case["owner_merge"]["merge_commit"])
        self.assertTrue((self.root / rr.FLAG).exists())
        with self.assertRaises(rr.RepairError):                                                      # not twice
            rr.merge(self.root, cid, "owner")

    def test_the_restart_waits_until_nothing_runs_and_is_an_orderly_stop(self):
        cid = self.case()
        rr.merge(self.root, cid, "owner")
        self.assertFalse(rr.restart_if_due(self.root, running_jobs=2))
        self.assertFalse((self.root / "stop.request").exists())
        self.assertTrue(rr.restart_if_due(self.root, running_jobs=0))
        self.assertTrue((self.root / "stop.request").exists())
        self.assertFalse((self.root / rr.FLAG).exists())

    def test_merge_is_refused_off_main_on_a_clash_or_for_a_candidate_that_did_not_pass(self):
        cid = self.case()
        (self.repo / "services" / "aiye-local-executor" / "a.py").write_text("x = 99  # uncommitted\n", encoding="utf-8")
        with self.assertRaisesRegex(rr.RepairError, "uncommitted changes"):
            rr.merge(self.root, cid, "owner")
        git(self.repo, "checkout", "--", ".")
        git(self.repo, "checkout", "-q", "aiye/repair")
        with self.assertRaisesRegex(rr.RepairError, "not on main"):
            rr.merge(self.root, cid, "owner")
        git(self.repo, "checkout", "-q", "main")
        failed = self.case("ev-" + "e" * 20, verification={"status": "TESTS_FAILED", "result_sha": self.sha})
        with self.assertRaisesRegex(rr.RepairError, "passed the independent tests"):
            rr.merge(self.root, failed, "owner")
        early = self.case("ev-" + "f" * 20, "VERIFYING")
        with self.assertRaises(rr.RepairError):
            rr.merge(self.root, early, "owner")

    def test_an_unclean_merge_changes_nothing(self):
        cid = self.case()
        (self.repo / "services" / "aiye-local-executor" / "a.py").write_text("x = 3\n", encoding="utf-8")
        git(self.repo, "commit", "-am", "main moved on the same line")
        before = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(rr.RepairError, "not clean"):
            rr.merge(self.root, cid, "owner")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_reject_closes_the_case_without_touching_git(self):
        cid = self.case()
        head = git(self.repo, "rev-parse", "HEAD")
        rr.reject(self.root, cid, "owner")
        self.assertEqual(ec.read(ec.case_path(self.root, cid))["phase"], "OWNER_REJECTED")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(rr.view(self.root)["ready"], [])
        self.assertIn("OWNER_REJECTED", [c["phase"] for c in ec.all_cases(self.root)])
        with self.assertRaises(rr.RepairError):
            rr.reject(self.root, cid, "owner")                                                       # already closed

    def test_finish_waits_for_the_restart_then_uses_the_cycles_own_gate(self):
        cid = self.case()
        rr.merge(self.root, cid, "owner")
        with patch.object(ec, "admit", side_effect=RuntimeError("live supervisor predates verified repair")):
            self.assertEqual(rr.finish(self.root), [])
        with patch.object(ec, "admit") as admit:
            self.assertEqual(rr.finish(self.root), [cid])
            self.assertTrue(admit.call_args.kwargs["owner_approved"])


if __name__ == "__main__":
    unittest.main()
