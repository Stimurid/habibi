"""Acceptance gates that failed on 2026-10-13 (issue #24): a reviewer without a verdict made an order READY, plan/order reports showed
first attempts instead of retries, a supervisor restart cancelled a whole plan tail, and opencode reviews stopped at a plan."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import sys
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import pipeline
import plan
from test_executor import ExecBase

GOAL = "Make the sample project print its version and cover it with one test"

# The tail of the real reviewer log jx-72ca3ed019cb (opencode in `plan` mode): the echoed instruction is the only verdict-looking line.
HUBIBI_REVIEW = """- Last line of output: exactly `REVIEW_VERDICT: PASS` or `REVIEW_VERDICT: FAIL`
But I CAN read and explore. Let me build a comprehensive plan for the review by:
1. First doing reconnaissance to understand the worktree
</think>

Я в plan mode (READ-ONLY). Прочитаю задачу и построю план независимого review ... и остановлюсь для подтверждения.
"""


class FinalVerdictTests(unittest.TestCase):
    def test_only_a_line_of_its_own_counts(self):
        v = pipeline.final_review_verdict
        self.assertEqual(v("all checked\nREVIEW_VERDICT: PASS\n"), "PASS")
        self.assertEqual(v("diff read\n**REVIEW_VERDICT: FAIL**\n"), "FAIL")
        self.assertEqual(v("> REVIEW_VERDICT: pass."), "PASS")
        self.assertIsNone(v(HUBIBI_REVIEW))                                                  # the false READY of 2026-10-13
        self.assertIsNone(v("I will end with REVIEW_VERDICT: PASS once I have read the diff"))  # an intent is not a verdict
        self.assertIsNone(v("End your answer with exactly one last line: REVIEW_VERDICT: PASS (the work meets the brief) or REVIEW_VERDICT: FAIL"))
        self.assertIsNone(v(""))
        self.assertEqual(v("REVIEW_VERDICT: FAIL\nfixed after discussion\nREVIEW_VERDICT: PASS"), "PASS")   # the last line wins


class OrderGateTests(ExecBase):
    def submit(self, root, spec):
        return ex.submit(root, spec)

    def read_spec(self, root, jid):
        return ex.json_read(ex.job_dir(root, jid) / "spec.json")

    def finish(self, jid, tests=None, evidence="COMMITTED", stdout=None, state="SUCCEEDED"):
        d = ex.job_dir(self.root, jid)
        ex.json_write(d / "receipt.json", {"tests": {"verdict": tests} if tests else {}, "outcome": {"evidence": evidence}})
        ex.json_write(d / "status.json", {**ex.json_read(d / "status.json"), "state": state})
        if stdout is not None:
            (d / "stdout.log").write_text(stdout, encoding="utf-8")

    def order(self, **extra):
        self._n = getattr(self, "_n", 0) + 1
        rec = pipeline.create_order(self.root, {"goal": GOAL, "repo": str(self.init_repo(f"repo-{self._n}")), "author": {"prompt": "x", "agent": "codex"},
                                                 "review": {"prompt": "r"}, **extra}, self.submit, self.read_spec)
        return rec

    def verdict(self, rec):
        return pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)

    def test_a_reviewer_without_a_verdict_line_never_makes_an_order_ready(self):
        rec = self.order()
        self.finish(rec["jobs"]["author"], tests="PASS")
        self.finish(rec["jobs"]["review"], stdout=HUBIBI_REVIEW, evidence="ANSWER_ONLY")
        st = self.verdict(rec)
        self.assertEqual(st["verdict"], "REVIEW_NOT_STRUCTURED")
        self.assertIsNone(st["steps"]["review"]["verdict"])

    def test_reviewer_fail_despite_green_tests_is_review_failed(self):
        rec = self.order()
        self.finish(rec["jobs"]["author"], tests="PASS")
        self.finish(rec["jobs"]["review"], stdout="the fix ignores restart recovery\nREVIEW_VERDICT: FAIL\n", evidence="ANSWER_ONLY")
        self.assertEqual(self.verdict(rec)["verdict"], "REVIEW_FAILED")

    def test_ready_only_with_tests_pass_and_reviewer_pass(self):
        rec = self.order()
        self.finish(rec["jobs"]["author"], tests="PASS")
        self.finish(rec["jobs"]["review"], stdout="read the diff and ran it\nREVIEW_VERDICT: PASS\n", evidence="ANSWER_ONLY")
        self.assertEqual(self.verdict(rec)["verdict"], "READY_FOR_HUMAN_ACCEPTANCE")

    def test_ordered_tests_that_did_not_run_are_not_a_pass(self):
        for tests in ("NO_TESTS_DECLARED", "ERROR", None):
            rec = self.order()
            self.finish(rec["jobs"]["author"], tests=tests)
            self.finish(rec["jobs"]["review"], stdout="REVIEW_VERDICT: PASS\n", evidence="ANSWER_ONLY")
            self.assertEqual(self.verdict(rec)["verdict"], "TESTS_NOT_RUN", tests)

    def test_a_failed_author_rescued_by_its_retry_reports_the_retry(self):
        rec = self.order()
        first = rec["jobs"]["author"]
        self.finish(first, state="FAILED")
        retry = ex.submit(self.root, self.spec())                  # any job: the lineage is the continuation, as autorepair writes it
        ex.json_write(ex.job_dir(self.root, first) / "continuation.json", {"settled": True, "retry_job": retry})
        self.finish(retry, tests="PASS")
        self.finish(rec["jobs"]["review"], stdout="REVIEW_VERDICT: PASS\n", evidence="ANSWER_ONLY")
        st = self.verdict(rec)
        self.assertEqual(st["verdict"], "READY_FOR_HUMAN_ACCEPTANCE")
        self.assertEqual((st["steps"]["author"]["job_id"], st["steps"]["author"]["first_job"], st["steps"]["author"]["attempts"]), (retry, first, 2))


class PlanStatusTests(ExecBase):
    def write_plan(self, jobs, moves):
        rec = {"plan_id": "pl-0123456789ab", "state": "ACCEPTED", "goal": "g", "errors": [], "forecast": {}, "notes": None, "planner_job": None,
               "moves": moves, "jobs": jobs}
        (self.root / "plans").mkdir(exist_ok=True)
        ex.json_write(self.root / "plans" / "pl-0123456789ab.json", rec)

    def job(self, state, stdout=None, **receipt):
        jid = ex.submit(self.root, self.spec())
        d = ex.job_dir(self.root, jid)
        ex.json_write(d / "status.json", {**ex.json_read(d / "status.json"), "state": state})
        ex.json_write(d / "receipt.json", receipt)
        if stdout is not None:
            (d / "stdout.log").write_text(stdout, encoding="utf-8")
        return jid

    def test_a_move_whose_retry_succeeded_is_not_a_problem(self):
        failed, retry = self.job("FAILED"), self.job("SUCCEEDED")
        ex.json_write(ex.job_dir(self.root, failed) / "continuation.json", {"retry_job": retry})
        review = self.job("SUCCEEDED", stdout="REVIEW_VERDICT: PASS\n")
        self.write_plan({"m1": failed, "m2": review}, [
            {"id": "m1", "title": "t", "role": "implement", "depends_on": [], "produces": "branch"},
            {"id": "m2", "title": "r", "role": "review", "depends_on": ["m1"], "produces": "answer"}])
        st = plan.status(self.root, "pl-0123456789ab", ex.json_read_safe)
        self.assertEqual(st["verdict"], "READY_FOR_HUMAN_ACCEPTANCE")
        self.assertEqual((st["steps"]["m1"]["state"], st["steps"]["m1"]["first_job"], st["steps"]["m1"]["attempts"]), ("SUCCEEDED", failed, 2))

    def test_the_plan_review_also_needs_a_verdict_line(self):
        review = self.job("SUCCEEDED", stdout=HUBIBI_REVIEW)
        self.write_plan({"m1": review}, [{"id": "m1", "title": "r", "role": "review", "depends_on": [], "produces": "answer"}])
        self.assertEqual(plan.status(self.root, "pl-0123456789ab", ex.json_read_safe)["verdict"], "REVIEW_NOT_STRUCTURED")


class RestartRecoveryTests(ExecBase):
    def running_job(self, **spec_changes):
        jid = ex.submit(self.root, self.spec(**spec_changes))
        ex.set_status(self.root, jid, "RUNNING", pid=None, supervisor_pid=999999, started_at=ex.utc())   # owner supervisor is gone
        return jid

    def test_an_interrupted_job_is_retried_and_its_dependent_keeps_waiting(self):
        parent = self.running_job(owner_approved="Restart continuation fixture")
        child = ex.submit(self.root, self.spec(after=parent))
        ex.interrupt_orphans(self.root)
        self.assertEqual(ex.json_read(ex.job_dir(self.root, parent) / "status.json")["state"], "INTERRUPTED")
        retry = ex.json_read(ex.job_dir(self.root, parent) / "continuation.json")["retry_job"]
        self.assertTrue(retry)
        rspec = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual((rspec["retry_of"], rspec["attempt"]), (parent, 2))
        self.assertEqual(ex.resolve_dependency(self.root, parent), ("WAIT", None))           # follows the retry, which is queued
        with unittest.mock.patch.object(ex, "can_start", return_value=False):
            ex.schedule(self.root, {})
        self.assertEqual(ex.json_read(ex.job_dir(self.root, child) / "status.json")["state"], "QUEUED")   # before the fix: CANCELLED

    def test_restart_retry_preserves_only_its_explicit_local_approval(self):
        parent = self.running_job(owner_approved="Owner approved this continuation")
        ex.interrupt_orphans(self.root)
        retry = ex.json_read(ex.job_dir(self.root, parent) / "continuation.json")["retry_job"]
        self.assertEqual(ex.json_read(ex.job_dir(self.root, retry) / "spec.json")["owner_approved"],
                         "Owner approved this continuation")
        other = self.running_job()
        ex.interrupt_orphans(self.root)
        continuation = ex.json_read(ex.job_dir(self.root, other) / "continuation.json")
        if continuation["retry_job"]:
            self.assertIsNone(ex.json_read(ex.job_dir(self.root, continuation["retry_job"]) / "spec.json")["owner_approved"])

    def test_no_retry_after_an_owner_cancel_or_when_attempts_are_used_up(self):
        cancelled = self.running_job()
        (ex.job_dir(self.root, cancelled) / "cancel.request").write_text("x", encoding="utf-8")
        exhausted = self.running_job()
        ex.json_write(ex.job_dir(self.root, exhausted) / "spec.json",
                      {**ex.json_read(ex.job_dir(self.root, exhausted) / "spec.json"), "attempt": ex.MAX_ATTEMPTS})
        ex.interrupt_orphans(self.root)
        self.assertFalse((ex.job_dir(self.root, cancelled) / "continuation.json").exists())
        self.assertIsNone(ex.json_read(ex.job_dir(self.root, exhausted) / "continuation.json")["retry_job"])
        self.assertEqual(ex.resolve_dependency(self.root, exhausted), ("FAILED", None))

    def test_a_dependency_cancelled_job_can_be_requeued_but_an_owner_cancel_cannot(self):
        dep = ex.submit(self.root, self.spec())
        ex.set_status(self.root, dep, "CANCELLED", reason="dependency jx-000000000000 exhausted")
        self.assertEqual(ex.requeue(self.root, dep), "QUEUED")
        owner = ex.submit(self.root, self.spec())
        (ex.job_dir(self.root, owner) / "cancel.request").write_text("x", encoding="utf-8")
        ex.set_status(self.root, owner, "CANCELLED", reason="dependency jx-000000000000 exhausted")
        with self.assertRaises(ValueError):
            ex.requeue(self.root, owner)
        plain = ex.submit(self.root, self.spec())
        ex.set_status(self.root, plain, "CANCELLED", reason="cancelled by the owner")
        with self.assertRaises(ValueError):
            ex.requeue(self.root, plain)

    def test_a_reused_pid_is_never_killed(self):
        me = os.getpid()
        created = ex.process_created_at(me)
        if created is None:
            self.skipTest("process creation time is read on Windows only")
        self.assertTrue(ex.is_jobs_own_process(me, created.isoformat()))
        self.assertFalse(ex.is_jobs_own_process(me, (created + timedelta(hours=2)).isoformat()))   # a job that started long after this process
        self.assertFalse(ex.is_jobs_own_process(me, "not a date"))


class ProviderMarkerTests(ExecBase):
    """A finished answer that talks ABOUT a refusal class is not a refusal (2026-10-14: a six-finding review of the repair loop mentioned
    `safety_denial` in backticks and was filed FAILED/safety_denial with its retry gated)."""
    REVIEW = ("3. **P1 - owner refusals start a new fix.** Diagnoses `sandbox_block`, `needs_approval`, `safety_denial` are not classified through "
              "`_failure`, so the NEEDS_OWNER branch never fires.\n" + "x" * 300 + "\n\nREVIEW_VERDICT: FAIL\n")

    def classify(self, state, stdout, stderr=""):
        return ex.diagnose.classify({"agent": "codex", "mode": "audit"}, state, 0 if state == "SUCCEEDED" else 1, stdout, stderr, 5, 5000)

    def test_a_review_that_discusses_safety_denial_is_not_one(self):
        self.assertIsNone(self.classify("SUCCEEDED", self.REVIEW))
        self.assertIsNone(self.classify("SUCCEEDED", "The code mentions MODEL_DECLINED_RETRYABLE in a comment while explaining the retry policy at length " + "y" * 200 + "\n" + "z" * 300))

    def test_a_real_marker_on_its_own_line_still_counts(self):
        self.assertEqual(self.classify("FAILED", "", "SAFETY_DENIAL")["class"], "safety_denial")
        self.assertEqual(self.classify("FAILED", "", "MODEL_DECLINED_RETRYABLE")["class"], "model_decline")
        self.assertEqual(self.classify("SUCCEEDED", "z" * 300 + "\nerror: SAFETY_DENIAL\n")["class"], "safety_denial")


class SampledProviderFailureTests(ExecBase):
    """Owner 2026-10-14: 'if sending to TyumGU does not end in a handover but in a fall, we are at fault'. Order od-5a549abf67b6: codex2 hit its usage limit,
    the retry was sampled to TyumGU (32k context, hopeless for a code fix) and used up attempt 2 of 3 of a real task."""

    def sampled_failure(self, attempt=1, **spec_changes):
        jid = ex.submit(self.root, self.spec(agent="codex", mode="audit",
                                             owner_approved="Sampled provider handover fixture", **spec_changes))
        folder = ex.job_dir(self.root, jid)
        spec = {**ex.json_read(folder / "spec.json"), "agent": "tyumgu", "attempt": attempt,
                "routing": {"decision": "SAMPLE", "rule": "sampling", "agent": "tyumgu"}}
        ex.json_write(folder / "spec.json", spec)
        ex.set_status(self.root, jid, "FAILED", reason="agent exited nonzero")
        diag = {"class": "agent_error", "autorepair": "none", "outcome": "recoverable_technical", "explanation": "x"}
        return jid, folder, spec, diag

    def retry_spec(self, retry):
        return ex.json_read(ex.job_dir(self.root, retry) / "spec.json")

    def test_a_failed_sample_hands_the_task_to_another_provider_without_using_an_attempt(self):
        jid, folder, spec, diag = self.sampled_failure(attempt=2)
        retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)                                                                # before: verdict 'none' -> no retry at all
        r = self.retry_spec(retry)
        self.assertEqual(r["attempt"], 2)                                                      # not 3: the experiment did not spend the task's budget
        self.assertIn("tyumgu", r["avoid"])
        self.assertNotEqual(r["agent"], "tyumgu")

    def test_a_failed_sample_is_handed_over_even_when_the_attempts_are_spent(self):
        jid, folder, spec, diag = self.sampled_failure(attempt=ex.MAX_ATTEMPTS)
        self.assertTrue(ex.autorepair(self.root, jid, folder, spec, diag))

    def test_a_restart_retry_of_a_sampled_job_does_not_go_back_to_the_sampled_provider(self):
        jid, folder, spec, diag = self.sampled_failure()
        retry = ex.autorepair(self.root, jid, folder, spec, {"autorepair": "retry_same", "class": "supervisor_restart"})
        self.assertTrue(retry)
        self.assertNotEqual(self.retry_spec(retry)["agent"], "tyumgu")

    def test_ordinary_jobs_are_unchanged(self):
        jid = ex.submit(self.root, self.spec(agent="codex", mode="audit",
                                             owner_approved="Ordinary retry fixture"))
        folder = ex.job_dir(self.root, jid)
        spec = {**ex.json_read(folder / "spec.json"), "agent_locked": False}     # a router-picked job; a NAMED agent's network failure is HUMAN (test_provider_cooldown)
        ex.set_status(self.root, jid, "FAILED", reason="x")
        self.assertIsNone(ex.autorepair(self.root, jid, folder, spec, {"class": "agent_error", "autorepair": "none", "outcome": "recoverable_technical"}))
        self.assertIsNone(ex.autorepair(self.root, jid, folder, {**spec, "attempt": ex.MAX_ATTEMPTS}, {"class": "transient_network", "autorepair": "retry_next_provider", "outcome": "recoverable_technical"}))
        retry = ex.autorepair(self.root, jid, folder, spec, {"class": "transient_network", "autorepair": "retry_next_provider", "outcome": "recoverable_technical"})
        self.assertEqual(self.retry_spec(retry)["attempt"], 2)                                 # a normal failure still spends an attempt

    def test_openrouter_sample_failure_hands_over_without_spending_an_attempt(self):
        """Owner 2026-10-18: OpenRouter is the new sampling channel. A failed sample must
        hand the task to another provider exactly like the tyumgu case above."""
        jid, folder, spec, diag = self.sampled_failure(attempt=2)
        spec["agent"] = "openrouter"
        spec["routing"] = {"decision": "SAMPLE", "rule": "sampling", "agent": "openrouter"}
        ex.json_write(folder / "spec.json", spec)
        retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)
        r = self.retry_spec(retry)
        self.assertEqual(r["attempt"], 2)                                  # the experiment did not spend the task's budget
        self.assertIn("openrouter", r["avoid"])
        self.assertNotEqual(r["agent"], "openrouter")

    def test_a_timed_out_sampled_implement_job_still_hands_over_despite_standard_tier(self):
        """P1: the premium-escalation gate on timeout must not block SAMPLE handover."""
        repo = self.init_repo("sampled-timeout-" + uuid.uuid4().hex[:8])
        jid = ex.submit(self.root, self.spec(agent="codex", mode="code", allow_edits=True, repo=str(repo),
                                             model_tier="standard", role="implement",
                                             owner_approved="Sampled timeout handover fixture"))
        folder = ex.job_dir(self.root, jid)
        spec = {**ex.json_read(folder / "spec.json"), "agent": "openrouter", "attempt": 2, "role": "implement",
                "routing": {"decision": "SAMPLE", "rule": "sampling", "agent": "openrouter"}}
        ex.json_write(folder / "spec.json", spec)
        ex.set_status(self.root, jid, "TIMED_OUT", reason="wall-clock limit reached")
        diag = ex.diagnose.classify(spec, "TIMED_OUT", -1, "partial work", "", 900, 3000)
        self.assertEqual(diag["autorepair"], "retry_next_provider")
        retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)
        r = self.retry_spec(retry)
        self.assertEqual(r["attempt"], 2)
        self.assertIn("openrouter", r["avoid"])
        self.assertNotIn(r["agent"], ex.FREE_ANSWER_AGENTS)
        self.assertIsNone(r["owner_approved"])
        self.assertTrue(ex.coding_model_allowed(r["agent"], r["model"]))

    def sampled_repo_edit_failure(self, evidence, agent="openrouter", **spec_changes):
        """A SAMPLE-routed repo-edit job that failed after leaving work behind (receipt evidence UNCOMMITTED_CHANGES / COMMITTED)."""
        repo = self.init_repo("sampled-edit-" + uuid.uuid4().hex[:8])
        jid = ex.submit(self.root, self.spec(agent="codex", mode="code", allow_edits=True, repo=str(repo), model_tier="standard",
                                             owner_approved="Sampled repo edit handover fixture", **spec_changes))
        folder = ex.job_dir(self.root, jid)
        spec = {**ex.json_read(folder / "spec.json"), "agent": agent, "attempt": 2,
                "routing": {"decision": "SAMPLE", "rule": "sampling", "agent": agent}}
        ex.json_write(folder / "spec.json", spec)
        ex.set_status(self.root, jid, "FAILED", reason="agent exited nonzero")
        partial = str(folder / "worktree")
        ex.json_write(folder / "receipt.json", {"job_id": jid, "workspace": partial, "outcome": {"evidence": evidence}})
        diag = {"class": "agent_error", "autorepair": "none", "outcome": "recoverable_technical", "explanation": "x"}
        return jid, folder, spec, diag, partial

    def test_a_failed_sampled_repo_edit_is_handed_over_even_with_partial_work(self):
        """Review of 190deb3 (finding 1): a sampled free agent may now edit a repo, so its failure can leave UNCOMMITTED_CHANGES or COMMITTED work.
        That partial work stays for inspection but must not stop the handover of the real task, and the replacement starts from the source job's exact base commit."""
        for evidence in ("UNCOMMITTED_CHANGES", "COMMITTED"):
            for agent in ("openrouter", "tyumgu"):
                with self.subTest(evidence=evidence, agent=agent):
                    jid, folder, spec, diag, partial = self.sampled_repo_edit_failure(evidence, agent)
                    receipt_before = (folder / "receipt.json").read_bytes()
                    retry = ex.autorepair(self.root, jid, folder, spec, diag)
                    self.assertTrue(retry)                                                    # before: RETRY_GATED preserve_existing_work_product -> None
                    r = self.retry_spec(retry)
                    self.assertTrue(spec["base_sha"])
                    self.assertEqual((r["ref"], r["base_sha"]), (spec["base_sha"], spec["base_sha"]))
                    self.assertEqual(r["ref_sha"], spec.get("ref_sha"))
                    self.assertNotEqual(r["ref"], "aiye/exec-" + jid[3:])                # no sampled job branch or partial work
                    self.assertEqual((r["repo"], r["mode"], r["allow_edits"]), (spec["repo"], "code", True))
                    self.assertEqual(r["attempt"], 2)                                         # the experiment did not spend the task's budget
                    self.assertEqual(r["retry_of"], jid)
                    self.assertIn(agent, r["avoid"])
                    self.assertNotIn(r["agent"], ex.FREE_ANSWER_AGENTS)
                    self.assertEqual((folder / "receipt.json").read_bytes(), receipt_before)  # the partial work's evidence is untouched
                    events = (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8")
                    self.assertIn("SAMPLE_PARTIAL_WORK_KEPT", events)

    def test_a_failed_ordinary_repo_edit_with_partial_work_is_still_not_retried(self):
        """Control for the test above: only a SAMPLE decision lifts the preserve-existing-work gate."""
        for evidence in ("UNCOMMITTED_CHANGES", "COMMITTED"):
            with self.subTest(evidence=evidence):
                jid, folder, spec, diag, partial = self.sampled_repo_edit_failure(evidence, "codex")
                spec["routing"] = {"decision": "ROUTE", "rule": "code_default", "agent": "codex"}
                ex.json_write(folder / "spec.json", spec)
                self.assertIsNone(ex.autorepair(self.root, jid, folder, spec, {"class": "transient_network", "autorepair": "retry_next_provider",
                                                                                "outcome": "recoverable_technical"}))


class RetryKeepsItsChainTests(ExecBase):
    """Round-3 Hubibi order (2026-10-14): the author was retried after a restart and came back with run_tests=False and no order_id, so the order's
    hub tests never ran; plan moves lost also_after (a retry could start with only its first parent done)."""

    def ordered_job(self):
        repo = self.init_repo()
        first = ex.submit(self.root, self.spec(agent="codex", mode="audit"))
        second = ex.submit(self.root, self.spec(agent="codex", mode="audit"))
        jid = ex.submit(self.root, self.spec(agent="codex", mode="code", allow_edits=True, repo=str(repo), model_tier="standard", order_id="od-abcdef012345",
                                             step_id="author", run_tests=True, fix_cycles_left=3, after=first, also_after=[second], context_from_after=True))
        folder = ex.job_dir(self.root, jid)
        return jid, folder, ex.json_read(folder / "spec.json"), first, second

    def test_a_restart_retry_keeps_order_tests_dependencies_and_the_automatic_tier(self):
        jid, folder, spec, first, second = self.ordered_job()
        ex.set_status(self.root, jid, "RUNNING", pid=None, supervisor_pid=999999, started_at=ex.utc())
        ex.interrupt_orphans(self.root)
        retry = ex.json_read(folder / "continuation.json")["retry_job"]
        self.assertTrue(retry)
        r = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual((r["order_id"], r["step_id"], r["run_tests"], r["fix_cycles_left"]), ("od-abcdef012345", "author", True, 3))
        self.assertEqual((r["after"], r["also_after"], r["context_from_after"]), (first, [second], True))
        self.assertEqual(r["model_tier"], "standard")                         # retries may switch provider, never cross the coding ceiling

    def test_a_timeout_cannot_escalate_implementation_to_premium_without_failed_proof(self):
        jid, folder, spec, first, second = self.ordered_job()
        ex.set_status(self.root, jid, "TIMED_OUT", reason="wall-clock limit reached")
        diag = ex.diagnose.classify(spec, "TIMED_OUT", -1, "partial", "", 900, 3000)
        retry = ex.autorepair(self.root, jid, folder, spec, diag)
        # The new ceiling supersedes the old "no retry" expectation: retrying
        # at standard is allowed, escalation to premium/TOP is still forbidden.
        self.assertTrue(retry)
        replacement = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual(replacement["model_tier"], "standard")
        self.assertIn("codex", replacement["avoid"])


class TimeoutRetryTests(ExecBase):
    """B20 m8 (2026-10-14): a cheap model flailed for 900 s, TIMED_OUT meant 'none', and everything behind it was cancelled for good."""

    def timed_out(self, **spec_changes):
        request = {"agent": "codex", "mode": "audit", "role": "analyze", **spec_changes}
        jid = ex.submit(self.root, self.spec(**request))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        ex.set_status(self.root, jid, "TIMED_OUT", reason="wall-clock limit reached")
        diag = ex.diagnose.classify(spec, "TIMED_OUT", -1, "partial work", "", 900, 3000)
        return jid, folder, spec, diag

    def test_only_automatic_tiers_are_retried_on_a_timeout(self):
        for tier, expected in (("cheap", "retry_next_provider"), ("standard", "retry_next_provider"), ("premium", "none"), ("explicit", "none")):
            spec = {"agent": "opencode", "mode": "code", "model_tier": tier, "max_seconds": 900}
            d = ex.diagnose.classify(spec, "TIMED_OUT", -1, "", "", 900, 3000)
            self.assertEqual((d["class"], d["autorepair"]), ("timeout", expected), tier)

    def test_the_retry_goes_one_tier_up_to_another_provider_and_dependents_wait_for_it(self):
        jid, folder, spec, diag = self.timed_out(model_tier="cheap")
        child = ex.submit(self.root, self.spec(after=jid))
        retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)
        r = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual((r["retry_of"], r["attempt"], r["model_tier"]), (jid, 2, "standard"))
        self.assertIn("codex", r["avoid"])
        ex.json_write(folder / "continuation.json", {"settled": True, "retry_job": retry})
        self.assertEqual(ex.resolve_dependency(self.root, jid), ("WAIT", None))                # before: FAILED -> the tail was cancelled
        with unittest.mock.patch.object(ex, "can_start", return_value=False):
            ex.schedule(self.root, {})
        self.assertEqual(ex.json_read(ex.job_dir(self.root, child) / "status.json")["state"], "QUEUED")

    def test_coding_timeout_at_ceiling_retries_another_provider_without_top_tier(self):
        jid, folder, spec, diag = self.timed_out(kind="code", role="implement", model_tier="standard")
        captured = []
        def submit(root, raw, internal=False):
            captured.append(raw)
            return "jx-ffffffffffff"
        with unittest.mock.patch.object(ex, "submit", submit):
            self.assertEqual(ex.autorepair(self.root, jid, folder, spec, diag), "jx-ffffffffffff")
        self.assertEqual(captured[0]["agent"], "auto")
        self.assertEqual(captured[0]["model_tier"], "standard")
        self.assertIn("codex", captured[0]["avoid"])

    def test_supervisor_restart_preserves_the_same_jobs_approval_and_tier(self):
        jid, folder, spec, _diag = self.timed_out(kind="code", role="implement", model_tier="standard")
        spec.update(model="gpt-6-sol", model_tier="premium",
                    owner_approved="Approval belongs to this resumed job")
        retry = ex.autorepair(self.root, jid, folder, spec,
                              {"class": "supervisor_restart", "autorepair": "retry_same",
                               "outcome": "recoverable_technical"})
        self.assertTrue(retry)
        replacement = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual((replacement["agent"], replacement["model_tier"], replacement["model"]),
                         ("codex", "premium", "gpt-6-sol"))
        self.assertEqual(replacement["owner_approved"], "Approval belongs to this resumed job")

    def test_same_provider_failure_retry_drops_source_approval_and_top_model(self):
        jid, folder, spec, _diag = self.timed_out(kind="code", role="implement", model_tier="standard")
        spec.update(model="gpt-6-sol", model_tier="premium",
                    owner_approved="Approval belongs only to the failed source job")
        retry = ex.autorepair(self.root, jid, folder, spec,
                              {"class": "transient_network", "autorepair": "retry_same",
                               "outcome": "recoverable_technical"})
        self.assertTrue(retry)
        replacement = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual((replacement["agent"], replacement["model_tier"], replacement["model"]),
                         ("codex", "standard", "gpt-5.6-sol"))
        self.assertIsNone(replacement["owner_approved"])

    def test_cross_provider_coding_retry_clamps_tier_on_destination_ladder(self):
        jid, folder, spec, _diag = self.timed_out(agent="opencode", kind="code", role="implement",
                                                  model_tier="premium")
        routed = {"agent": "cursor", "model": "", "rule": "test", "decision": "ROUTE",
                  "candidates": [], "skipped_not_ready": [], "avoided": [], "budget": {}}
        diag = {"class": "limit", "autorepair": "retry_next_provider", "outcome": "recoverable_technical"}
        with unittest.mock.patch.object(ex, "route", return_value=routed):
            retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)
        replacement = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual((replacement["agent"], replacement["model_tier"], replacement["model"]),
                         ("cursor", "standard", "claude-sonnet-5-thinking-high"))

    def test_cross_provider_coding_retry_skips_destination_without_ceiling_capacity(self):
        jid, folder, spec, _diag = self.timed_out(agent="opencode", kind="code", role="implement",
                                                  model_tier="premium")
        calls = []

        def fake_route(req, root):
            calls.append(list(req["avoid"]))
            agent = "cursor" if "cursor" not in req["avoid"] else "codex"
            return {"agent": agent, "model": "", "rule": "test", "decision": "ROUTE",
                    "candidates": [], "skipped_not_ready": [], "avoided": list(req["avoid"]), "budget": {}}

        def blocked(root, agent, model, cheap=""):
            return agent == "cursor" and model == "claude-sonnet-5-thinking-high"

        diag = {"class": "limit", "autorepair": "retry_next_provider", "outcome": "recoverable_technical"}
        with unittest.mock.patch.object(ex, "route", fake_route), \
                unittest.mock.patch.object(ex.block, "model_blocked", blocked):
            retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)
        replacement = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual((replacement["agent"], replacement["model_tier"], replacement["model"]),
                         ("codex", "standard", "gpt-5.6-sol"))
        self.assertIn("cursor", calls[1])

    def test_unfinished_edits_do_not_block_a_timeout_retry_but_commits_do(self):
        jid, folder, spec, diag = self.timed_out(model_tier="cheap")
        ex.json_write(folder / "receipt.json", {"outcome": {"evidence": "UNCOMMITTED_CHANGES"}, "workspace": "C:/old/worktree"})
        retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)                                                                   # B20 m8: 239 unfinished lines used to gate the retry
        text = (ex.job_dir(self.root, retry) / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("[RETRY NOTE]", text)
        self.assertIn("C:/old/worktree", text)
        jid2, folder2, spec2, diag2 = self.timed_out(model_tier="cheap")
        ex.json_write(folder2 / "receipt.json", {"outcome": {"evidence": "COMMITTED"}})
        self.assertIsNone(ex.autorepair(self.root, jid2, folder2, spec2, diag2))                  # delivered commits stay protected

    def test_auto_never_returns_a_carrier_whose_named_models_the_owner_blocked(self):
        """The root of the B20 m8 'RETRY_IMPOSSIBLE': the router picked cursor, the model check then refused. Now auto routes around it."""
        picks = []

        def fake_route(req, root):
            picks.append(list(req["avoid"]))
            agent = "cursor" if "cursor" not in req["avoid"] else "codex"
            return {"agent": agent, "model": "", "rule": "test", "decision": "ROUTE", "candidates": [], "skipped_not_ready": [],
                    "avoided": list(req["avoid"]), "budget": {}}
        blocked = lambda root, agent, model, cheap: agent == "cursor"
        with unittest.mock.patch.object(ex, "route", fake_route), unittest.mock.patch.object(ex.block, "model_blocked", blocked):
            jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="audit", model_tier="standard"))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual(spec["agent"], "codex")
        self.assertEqual(picks, [[], ["cursor"]])                                                # asked once, the blocked pick was added to avoid, asked again

    def test_auto_with_every_candidate_blocked_still_refuses_clearly(self):
        calls = []

        def fake_route(req, root):
            calls.append(1)
            if len(set(req["avoid"])) >= len(ex.PROVIDERS):
                raise ValueError("no eligible executor")
            agent = next(p for p in ex.PROVIDERS if p not in req["avoid"])
            return {"agent": agent, "model": "", "rule": "test", "decision": "ROUTE", "candidates": [], "skipped_not_ready": [],
                    "avoided": list(req["avoid"]), "budget": {}}
        with unittest.mock.patch.object(ex, "route", fake_route), unittest.mock.patch.object(ex.block, "model_blocked", lambda *a: True):
            with self.assertRaises(ValueError):
                ex.submit(self.root, self.spec(agent="auto", kind="code", mode="audit", model_tier="standard"))
        self.assertLessEqual(len(calls), len(ex.PROVIDERS) + 1)                                  # bounded: no endless loop

    def test_a_carrier_the_router_picked_but_the_owner_blocked_is_avoided_not_fatal(self):
        jid, folder, spec, diag = self.timed_out(model_tier="cheap")
        real_submit, seen = ex.submit, []

        def submit(root, raw, internal=False):
            seen.append(list(raw.get("avoid") or []))
            if len(seen) == 1:
                raise ValueError("BLOCKED_BY_OWNER: the named models of cursor are blocked (claude-sonnet-5-thinking-high is one of them).")
            if len(seen) == 2:
                raise ValueError("PROVIDER_UNREACHABLE: the server behind tyumgu does not answer (timed out); the hub checks it every 5 minutes")
            return real_submit(root, raw, internal=internal)
        with unittest.mock.patch.object(ex, "submit", submit):
            retry = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(retry)                                                                   # before: RETRY_IMPOSSIBLE, the plan tail stayed cancelled
        self.assertEqual(len(seen), 3)
        self.assertTrue({"codex", "cursor"} <= set(seen[1]) and {"codex", "cursor", "tyumgu"} <= set(seen[2]))

    def test_a_block_that_names_nobody_still_gives_up_cleanly(self):
        jid, folder, spec, diag = self.timed_out(model_tier="cheap")

        def submit(root, raw, internal=False):
            raise ValueError("prompt required; max 180000 chars")
        with unittest.mock.patch.object(ex, "submit", submit):
            self.assertIsNone(ex.autorepair(self.root, jid, folder, spec, diag))

    def test_no_second_retry_after_the_attempts_are_used_up_and_none_above_the_top_tier(self):
        jid, folder, spec, diag = self.timed_out(model_tier="cheap")
        self.assertIsNone(ex.autorepair(self.root, jid, folder, {**spec, "attempt": ex.MAX_ATTEMPTS}, diag))
        jid2, folder2, spec2, diag2 = self.timed_out(model_tier="premium")
        self.assertIsNone(ex.autorepair(self.root, jid2, folder2, spec2, diag2))


class OpencodeReviewAgentTests(ExecBase):
    def test_read_only_work_runs_the_hub_review_agent_not_plan(self):
        ws = self.root / "ws"
        ws.mkdir()
        prompt = ws / "p.txt"
        prompt.write_text("review it", encoding="utf-8")
        argv, _ = ex.agent_args("opencode", "audit", 5, ws, prompt, "", {"repo": str(ws)})
        self.assertEqual(argv[argv.index("--agent") + 1], ex.OPENCODE_REVIEW_AGENT)           # with a repository: git may be read
        argv, _ = ex.agent_args("opencode", "audit", 5, ws, prompt, "", {})
        self.assertEqual(argv[argv.index("--agent") + 1], ex.OPENCODE_READ_AGENT)             # without one: no bash tool at all
        self.assertEqual(json.loads(ex.agent_env("opencode")["OPENCODE_CONFIG_CONTENT"])["agent"][ex.OPENCODE_READ_AGENT]["permission"]["bash"], "deny")
        argv, _ = ex.agent_args("opencode", "code", 5, ws, prompt, "", {})
        self.assertEqual(argv[argv.index("--agent") + 1], "build")
        cfg = json.loads(ex.agent_env("opencode")["OPENCODE_CONFIG_CONTENT"])
        perm = cfg["agent"][ex.OPENCODE_REVIEW_AGENT]["permission"]
        self.assertEqual((perm["edit"], perm["task"], perm["bash"]["*"]), ("deny", "deny", "deny"))


class HubChildCeilingTests(ExecBase):
    def test_hub_child_keeps_a_tier_at_or_below_the_ceiling(self):
        cheap = ex.hub_child_ceiling_spec({"model_tier": "cheap", "owner_approved": "old"}, "cursor")
        self.assertEqual(cheap["model_tier"], "cheap")
        self.assertIsNone(cheap["owner_approved"])
        self.assertEqual(cheap["model"], "")
        mid = ex.hub_child_ceiling_spec({"model_tier": "standard"}, "cursor")
        self.assertEqual(mid["model_tier"], "standard")
        top = ex.hub_child_ceiling_spec({"model_tier": "premium"}, "cursor")
        self.assertEqual(top["model_tier"], "standard")

    def test_coding_ceiling_off_does_not_clamp_a_hub_child(self):
        repo = self.init_repo("hub-child-ceiling")
        raw = self.spec(agent="opencode", mode="code", allow_edits=True, repo=str(repo),
                        role="implement", kind="code", model_tier="cheap",
                        prompt="rename foo to bar", retry_of="jx-aaaaaaaaaaaa",
                        _hub_coding_child=True)
        with unittest.mock.patch.dict(os.environ, {"AIYE_CODING_CEILING": "off"}):
            clean = ex.validate(raw, self.root, internal=True)
        self.assertEqual(clean["model_tier"], "cheap")


import unittest.mock  # noqa: E402  (used above through unittest.mock.patch)

if __name__ == "__main__":
    unittest.main()
