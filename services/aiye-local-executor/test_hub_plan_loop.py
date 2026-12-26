"""Regression tests for HUB-LOOP-020. No provider, daemon, or remote service is started."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import shutil
import subprocess
import tempfile
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import ExitStack
from datetime import datetime, timezone, timedelta

import executor as ex
import evolution_cycle
import hub_plan_loop as loop
import pipeline
import plan
from test_executor import isolate_budget


class PlanLoopTests(unittest.TestCase):
    def test_scratch_root_is_outside_repository(self):
        repo = Path(__file__).resolve().parents[2]
        self.assertNotIn(repo, self.root.parents)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix=".hub-loop-test-"))
        isolate_budget(self, self.root)
        spawn_env = patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""})
        spawn_env.start()
        self.addCleanup(spawn_env.stop)
        (self.root / "jobs").mkdir()
        (self.root / "plans").mkdir()
        (self.root / "logs").mkdir()
        self.repo = str(Path(__file__).resolve().parents[2])
        self.sha = subprocess.check_output(["git", "-C", self.repo, "rev-parse", "HEAD"], text=True).strip()
        # The repository under test is "this checkout", wherever it lives (canonical tree, a job worktree, a sleepwalk clone). Without this the
        # Branch Manager holds every non-canonical path ("repository is not mapped to a canonical Hub project") and 8 tests fail outside the
        # canonical directory (bug-01MAAY30Y5, 2026-12-21).
        import project_registry
        registry = patch.object(project_registry, "load", return_value={
            "projects": [{"name": "aorus-ecosystem-live", "aliases": [], "path": self.repo, "default_ref": "master"}], "duplicates": []})
        registry.start()
        self.addCleanup(registry.stop)
        self.pid = "pl-" + "a" * 12
        self.source = "jx-" + "1" * 12
        self.plan = {"plan_id": self.pid, "state": "ACCEPTED", "repo": self.repo, "ref": self.sha,
                     "goal": "Repair a bounded code move", "jobs": {"m1": self.source},
                     "errors": [], "forecast": {}, "planner_job": None,
                     "moves": [{"id": "m1", "title": "code", "role": "implement", "depends_on": [],
                                "produces": "branch", "prompt": "repair code"}]}
        self.write(self.root / "plans" / (self.pid + ".json"), self.plan)
        self.spec = {"agent": "codex", "model": "gpt-6-sol", "model_tier": "standard",
                     "owner_approved": "Approval belongs only to the original plan job", "agent_locked": True,
                     "kind": "code", "role": "implement", "mode": "code", "allow_edits": True,
                     "repo": self.repo, "ref": self.sha, "run_tests": True, "max_seconds": 900,
                     "acceptance_criteria": [{"id": "A", "required_output_fragments": ["ok"]}],
                     "authority_pointer": "local", "require_actor_mount": False,
                     "order_id": self.pid, "step_id": "m1"}
        self.put_job(self.source, self.spec, "SUCCEEDED", tests={"verdict": "FAIL", "verified_by_hub": True,
                                                                    "source": "same", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 1, "output_tail": "bad"}]})
        self.created = []

    def tearDown(self):
        shutil.rmtree(self.root)

    def write(self, path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding="utf-8")

    def put_job(self, jid, spec, state, **receipt):
        folder = self.root / "jobs" / jid
        folder.mkdir(exist_ok=True)
        self.write(folder / "spec.json", spec)
        self.write(folder / "status.json", {"state": state, "updated_at": "2026-10-13T22:00:00+00:00"})
        if state != "QUEUED":
            now = datetime.now(timezone.utc)
            if not (folder / "continuation.json").exists():
                self.write(folder / "continuation.json", {"settled": True, "retry_job": None})
            if spec.get("loop_key") and isinstance(receipt.get("tests"), dict):
                receipt["tests"] = {**receipt["tests"], "tested_head": self.sha, "tested_dirty": False}
            self.write(folder / "receipt.json", {"mode": spec.get("mode"), "git_head": self.sha,
                       "git_evidence": {"committed_delta": True, "working_tree_dirty": False,
                                        "git_head_at_start": "0" * 40, "git_head_at_end": self.sha},
                       "started_at": (now - timedelta(seconds=60)).isoformat(), "ended_at": now.isoformat(), **receipt})

    def submit(self, root, spec):
        if spec.get("role") == "review" and spec.get("agent") == "auto":
            spec = {**spec, "agent": "opencode"}  # fake provider routing returns a concrete agent
        jid = "jx-" + f"{len(self.created) + 2:012x}"
        self.created.append((jid, spec.copy()))
        self.put_job(jid, spec, "QUEUED")
        return jid

    def tick(self):
        return loop.tick(self.root, self.submit, ex.json_read_safe, ex.json_write)

    # ---- 2026-12-24: plan files are parsed once and again only when they change
    def plan_reads(self):
        real, seen = loop._read, []
        def spy(path):
            seen.append(Path(path).name)
            return real(path)
        return seen, patch.object(loop, "_read", side_effect=spy)

    def test_unchanged_plans_are_not_parsed_again(self):
        path = self.root / "plans" / (self.pid + ".json")
        self.write(path, {**self.plan, "state": "PROPOSED"})
        self.tick()
        seen, spy = self.plan_reads()
        with spy:
            self.tick()
            self.assertEqual(seen, [])
            self.write(path, self.plan)                       # accepted now: seen on the very next pass
            self.tick()
        self.assertIn(path.name, seen)
        self.assertEqual(len(self.created), 1)

    def test_deleted_plan_leaves_the_cache(self):
        self.write(self.root / "plans" / ("pl-" + "b" * 12 + ".json"), {"state": "PROPOSED"})
        self.tick()
        (self.root / "plans" / ("pl-" + "b" * 12 + ".json")).unlink()
        self.tick()
        self.assertFalse([k for k in loop._PARSED[str(self.root)] if "b" * 12 in k])

    def test_settled_plan_is_skipped_without_the_lock_until_its_state_changes(self):
        state = self.root / "state" / "plan_loops" / (self.pid + ".json")
        self.write(state, {"schema": loop.SCHEMA, "plan_id": self.pid, "moves": {"m1": {"verdict": "PASS"}}})
        with patch.object(loop, "_plan_lock", side_effect=AssertionError("nothing to do here")):
            self.assertEqual(self.tick(), [])
        state.unlink()
        self.tick()
        self.assertEqual(len(self.created), 1)

    def test_corrupt_state_is_still_reported(self):
        state = self.root / "state" / "plan_loops" / (self.pid + ".json")
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text("{broken", encoding="utf-8")
        self.tick()
        self.assertEqual(json.loads((state.parent / (self.pid + ".blocked.json")).read_text(encoding="utf-8"))["verdict"], "BLOCKED")

    def accept_real_chain(self):
        """Use plan.accept and the real submit validation for the original chain."""
        proposed = {**self.plan, "state": "PROPOSED", "client": "TEST", "ticket": "HUB-LOOP-020",
                    "decision_id": "test-decision", "urgency": "whenever", "deliver_by": None,
                    "moves": [{"id": "m1", "title": "code", "role": "implement", "produces": "branch",
                               "depends_on": [], "prompt": "repair code", "agent_hint": "codex"},
                              {"id": "m2", "title": "review", "role": "review", "produces": "text",
                               "depends_on": ["m1"], "prompt": "review code", "agent_hint": "opencode"}]}
        self.write(self.root / "plans" / (self.pid + ".json"), proposed)
        with patch.object(ex.ecology_preflight, "PROJECTS_ROOT", Path(self.repo).parent):
            def submit_fixture(root, spec):
                if spec.get("role") == "review":
                    spec = {**spec, "owner_approved": "Test fixture: exercise plan acceptance"}
                return ex.submit(root, spec, internal=True)
            accepted = plan.accept(self.root, self.pid, submit_fixture, "test")
        self.plan = accepted
        self.source = accepted["jobs"]["m1"]
        self.spec = ex.json_read(self.root / "jobs" / self.source / "spec.json")
        return accepted

    def state(self):
        return json.loads((self.root / "state" / "plan_loops" / (self.pid + ".json")).read_text(encoding="utf-8"))

    def test_kill_switch_disables_without_flag_file(self):
        """AIYE_PLAN_SELF_REPAIR=off restores the old off behavior; the flag file is no longer required."""
        self.assertFalse((self.root / "plan_self_repair.enabled").exists())
        with patch.dict(os.environ, {"AIYE_PLAN_SELF_REPAIR": "off"}):
            self.assertEqual(self.tick(), [])
            self.assertEqual(self.created, [])

    def test_external_caller_cannot_forge_loop_lineage(self):
        with self.assertRaisesRegex(ValueError, "hub-internal"):
            ex.submit(self.root, {"loop_key": "forged"})

    def test_failed_source_has_runnable_fix_and_preserves_policy(self):
        self.tick()
        jid, spec = self.created[0]
        self.assertIsNone(spec.get("after"))
        self.assertEqual(spec["model"], "gpt-5.6-sol")
        self.assertEqual(spec["model_tier"], "standard")
        self.assertNotIn("owner_approved", spec)
        self.assertEqual(spec["acceptance_criteria"], self.spec["acceptance_criteria"])
        self.assertEqual(spec["authority_pointer"], "local")
        self.assertTrue(spec["run_tests"] and spec["tests_ref"] == self.sha)
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "WAIT")
        self.assertEqual(self.state()["moves"]["m1"]["code_job"], jid)
        self.assertEqual(plan.status(self.root, self.pid, ex.json_read_safe)["verdict"], "RUNNING")

    def test_plan_without_repo_never_waits_for_a_repair_loop(self):
        """2026-11-18 (MIP plan pl-a2e53c7a6848): tick() repairs only plans with a repo. A failed move of a repo-less plan must
        not leave its dependents WAITing forever for a loop that will never be created."""
        self.plan.pop("repo")
        self.write(self.root / "plans" / (self.pid + ".json"), self.plan)
        self.assertEqual(self.tick(), [])
        self.assertFalse((self.root / "state" / "plan_loops" / (self.pid + ".json")).exists())
        self.assertEqual(ex.resolve_dependency(self.root, self.source), ("SUCCEEDED", self.source))
        self.plan["repo"] = self.repo                       # the same failed move in a repo plan still waits for its repair
        self.write(self.root / "plans" / (self.pid + ".json"), self.plan)
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "WAIT")

    def test_crash_after_submit_reconciles_by_job_key(self):
        self.tick()
        state = self.state()
        state["moves"]["m1"]["code_job"] = None
        self.write(self.root / "state" / "plan_loops" / (self.pid + ".json"), state)
        self.tick()
        self.assertEqual(len(self.created), 1)

    def test_executor_retry_of_fix_is_same_lineage(self):
        self.tick()
        first, spec = self.created[0]
        child = "jx-" + "c" * 12
        self.put_job(first, spec, "FAILED", diagnosis={"class": "transient_network"})
        self.put_job(child, {**spec, "retry_of": first}, "QUEUED")
        self.write(self.root / "jobs" / first / "continuation.json", {"retry_job": child, "settled": True})
        self.tick()
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.state()["moves"]["m1"]["tail"], child)
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "WAIT")
        self.put_job(child, {**spec, "retry_of": first}, "SUCCEEDED", tests={"verdict": "PASS",
                     "verified_by_hub": True, "source": "same",
                     "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 0}]})
        self.tick()
        self.assertEqual(self.created[1][1]["after"], child)

    def test_three_round_lineage_resolves_without_hop_cutoff(self):
        self.tick()
        chain = [self.source] + ["jx-" + f"{n:012x}" for n in range(20, 26)]
        for prior, nxt in zip(chain, chain[1:]):
            self.write(self.root / "jobs" / prior / "continuation.json", {"settled": True, "retry_job": nxt})
        for n, jid in enumerate(chain[1:], 1):
            role = "review" if n % 2 == 0 else "fix"
            spec = {"order_id": self.pid, "loop_key": f"round-{n}", "role": role,
                    "mode": "audit" if role == "review" else "code"}
            self.put_job(jid, spec, "SUCCEEDED", tests={"verdict": "PASS", "tested_head": self.sha,
                     "tested_dirty": False} if role == "fix" else None)
        final = chain[-1]
        (self.root / "jobs" / final / "stdout.log").write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
        state = self.state()
        state["moves"]["m1"].update(tail=final, verdict="PASS")
        self.write(self.root / "state" / "plan_loops" / (self.pid + ".json"), state)
        self.assertEqual(ex.resolve_dependency(self.root, self.source), ("SUCCEEDED", final))

    def test_parallel_ticks_do_not_duplicate(self):
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.tick(), range(2)))
        self.assertEqual(len(self.created), 1)

    def test_plan_lock_is_exclusive_across_processes(self):
        marker = self.root / "held.lock"
        here = str(Path(__file__).resolve().parent)
        holder = (
            "import sys, time\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {here!r})\n"
            "import hub_plan_loop as loop\n"
            f"root = Path({str(self.root)!r})\n"
            f"with loop._plan_lock(root, {self.pid!r}):\n"
            f"    Path({str(marker)!r}).write_text('held', encoding='utf-8')\n"
            "    time.sleep(20)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", holder])
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not marker.exists():
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "holder process did not take the plan lock")
            lock_path = self.root / "state" / "plan_loops" / (self.pid + ".lock")
            with lock_path.open("a+b") as handle:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    with self.assertRaises(OSError):
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            proc.kill()
            proc.wait(timeout=5)

    def test_corrupt_state_fails_closed(self):
        path = self.root / "state" / "plan_loops" / (self.pid + ".json")
        path.parent.mkdir(parents=True)
        path.write_text("broken", encoding="utf-8")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.created, [])
        self.assertTrue((path.parent / (self.pid + ".blocked.json")).exists())
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "FAILED")

    def test_corrupt_plan_file_fails_closed_and_does_not_raise(self):
        (self.root / "plans" / (self.pid + ".json")).write_text("{not-json", encoding="utf-8")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.created, [])
        blocked = self.root / "state" / "plan_loops" / (self.pid + ".blocked.json")
        self.assertTrue(blocked.exists())
        self.assertIn("corrupt plan file", json.loads(blocked.read_text(encoding="utf-8"))["reason"])

    def test_one_corrupt_plan_does_not_stall_other_plans(self):
        (self.root / "plans" / "pl-zzzzzzzzzzzz.json").write_text("broken", encoding="utf-8")
        self.tick()
        self.assertEqual(len(self.created), 1)
        self.assertTrue((self.root / "state" / "plan_loops" / "pl-zzzzzzzzzzzz.blocked.json").exists())

    def test_unexpected_advance_error_blocks_the_move(self):
        with patch.object(loop, "_advance", side_effect=KeyError("coding_ceiling")):
            self.assertEqual(self.tick(), [])
        item = self.state()["moves"]["m1"]
        self.assertEqual(item["verdict"], "BLOCKED")
        self.assertIn("KeyError", item.get("error", ""))

    def test_a_budget_read_error_blocks_repair_instead_of_saturating(self):
        with patch.object(ex.budget, "assess", side_effect=OSError("ledger unreadable")):
            self.tick()
        self.assertEqual(self.created, [])
        item = self.state()["moves"]["m1"]
        self.assertEqual(item["verdict"], "BLOCKED")
        self.assertIn("budget assessment failed", item.get("error", ""))

    def test_supervisor_dispatch_schedules_after_a_raising_tick(self):
        with patch.object(loop, "tick", side_effect=RuntimeError("boom")), \
             patch.object(ex, "schedule", return_value=["jx-x"]) as sched:
            started = ex._supervisor_dispatch(self.root, {})
        self.assertEqual(started, ["jx-x"])
        sched.assert_called_once()

    def test_review_verdict_is_line_anchored(self):
        self.assertIsNone(pipeline.final_review_verdict("Example: REVIEW_VERDICT: PASS"))
        self.assertEqual(pipeline.final_review_verdict("findings\nREVIEW_VERDICT: FAIL\n"), "FAIL")

    def test_no_missing_test_pass(self):
        self.tick()
        jid = self.created[0][0]
        _, spec = self.created[0]
        self.put_job(jid, spec, "SUCCEEDED", tests=None)
        self.tick()
        self.assertNotEqual(self.state()["moves"]["m1"].get("verdict"), "PASS")
        self.assertEqual(len([x for x in self.created if x[1].get("role") == "review"]), 0)

    def test_no_progress_saturates(self):
        self.tick()
        jid, spec = self.created[0]
        self.put_job(jid, spec, "SUCCEEDED", tests={"verdict": "FAIL", "verified_by_hub": True,
                 "source": "same", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 1, "output_tail": "bad"}]})
        self.tick()
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "SATURATED")
        self.assertEqual(len(self.created), 1)

    def test_owner_gate_does_not_spawn(self):
        self.write(self.root / "jobs" / self.source / "receipt.json", {"diagnosis": {"class": "needs_approval"}})
        self.tick()
        self.assertEqual(self.created, [])
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "NEEDS_OWNER")

    def test_repair_reviewer_permission_denial_needs_owner(self):
        self.test_exact_sha_and_review_after_green_tests()
        reviewer, spec = self.created[1]
        folder = self.root / "jobs" / reviewer
        self.write(folder / "spec.json", {**spec, "job_id": reviewer, "client": "PLAN", "max_turns": 2,
                                        "prompt_sha256": "0" * 64, "flags": {}, "depth": 0, "chain": []})
        (folder / "prompt.txt").write_text("review", encoding="utf-8")
        denial = {"class": "sandbox_block", "autorepair": "none", "quality": None}
        with ExitStack() as stack:
            stack.enter_context(patch.object(ex.ecology_preflight, "run_preflight",
                                             return_value={"verdict": "BLOCKED", "blocks": ["sandbox denied"]}))
            stack.enter_context(patch.object(ex.ecology_preflight, "publish_status", return_value={}))
            stack.enter_context(patch.object(ex.diagnose, "classify", return_value=denial))
            stack.enter_context(patch.object(ex, "finalize_accounting", return_value=None))
            stack.enter_context(patch.object(ex.report, "outcome", return_value={"evidence": "ANSWER_ONLY"}))
            stack.enter_context(patch.object(ex.report, "write_report", return_value=folder / "report.md"))
            stack.enter_context(patch.object(ex.publication_manifest, "generate", return_value={"publication_status": "LOCAL",
                                                                                               "semantic_acceptance": {"status": "PENDING"}}))
            ex.execute(self.root, reviewer)
        self.tick()
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "NEEDS_OWNER")
        self.assertEqual(len([s for _, s in self.created if s.get("role") == "fix"]), 1)

    def test_routed_reviewer_cannot_run_as_author(self):
        self.test_exact_sha_and_review_after_green_tests()
        reviewer, spec = self.created[1]
        self.write(self.root / "jobs" / reviewer / "spec.json", {**spec, "agent": "codex"})
        with patch.object(ex, "_run_job") as run, patch.object(ex, "can_start", return_value=True):
            self.assertNotIn(reviewer, ex.schedule(self.root, {}))
        run.assert_not_called()
        self.assertEqual(ex.job_status(self.root, reviewer)["state"], "CANCELLED")

    def test_exhausted_quota_stops_before_submit(self):
        with patch.object(loop, "_quota_available", return_value=False):
            self.tick()
        self.assertEqual(self.created, [])
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "SATURATED")

    def test_evolution_observer_does_not_start_second_repair(self):
        cid = "ev-" + "a" * 20
        case = {"schema": evolution_cycle.SCHEMA, "case_id": cid, "source_job": self.source,
                "failure_class": "agent_error", "sensitive": False, "phase": "OBSERVED", "history": []}
        self.write(evolution_cycle.case_path(self.root, cid), case)
        after = evolution_cycle.advance(self.root, cid)
        self.assertEqual(after["phase"], "NEEDS_REVIEW")
        self.assertEqual(after["history"][-1]["reason_code"], "plan_self_repair_owns_job")

    def test_exact_sha_and_review_after_green_tests(self):
        self.tick()
        jid, spec = self.created[0]
        self.put_job(jid, spec, "SUCCEEDED", tests={"verdict": "PASS", "verified_by_hub": True,
                 "source": "same", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 0}]})
        self.tick()
        self.assertEqual(self.created[1][1]["role"], "review")
        self.assertEqual(self.created[1][1]["ref"], self.sha)
        self.assertTrue(self.created[1][1]["needs_tests_pass"])
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "WAIT")

    def test_review_schedules_while_code_lineage_waits_for_it(self):
        self.test_exact_sha_and_review_after_green_tests()
        review = self.created[1][0]
        with patch.object(ex, "_run_job") as run, patch.object(ex, "can_start", return_value=True):
            started = ex.schedule(self.root, {})
        self.assertIn(review, started)
        run.assert_called_once_with(self.root, review)

    def test_missing_tests_cancel_review_at_scheduler(self):
        self.test_exact_sha_and_review_after_green_tests()
        code = self.created[0][0]
        review = self.created[1][0]
        receipt = ex.json_read(self.root / "jobs" / code / "receipt.json")
        receipt["tests"] = None
        self.write(self.root / "jobs" / code / "receipt.json", receipt)
        with patch.object(ex, "_run_job"):
            ex.schedule(self.root, {})
        self.assertEqual(ex.job_status(self.root, review)["state"], "CANCELLED")

    def test_adversarial_bare_pass_cannot_unblock(self):
        self.test_exact_sha_and_review_after_green_tests()
        jid, spec = self.created[1]
        self.put_job(jid, spec, "SUCCEEDED")
        (self.root / "jobs" / jid / "stdout.log").write_text("REVIEW_VERDICT: PASS\n", encoding="utf-8")
        self.tick()
        self.assertNotEqual(self.state()["moves"]["m1"]["verdict"], "PASS")
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "WAIT")

    def test_review_fail_creates_code_fix_and_another_review(self):
        self.test_exact_sha_and_review_after_green_tests()
        review, spec = self.created[1]
        self.put_job(review, spec, "SUCCEEDED")
        (self.root / "jobs" / review / "stdout.log").write_text("Finding in executor.py\nREVIEW_VERDICT: FAIL\n", encoding="utf-8")
        self.tick()
        self.tick()
        self.assertEqual(self.created[2][1]["mode"], "code")
        self.assertTrue(self.created[2][1]["run_tests"])
        self.assertEqual(self.created[2][1]["ref"], self.sha)
        self.assertIn("Finding in executor.py", self.created[2][1]["prompt"])
        self.assertIn(review, self.created[2][1]["prompt"])
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "WAIT")

    def test_accepted_reviewer_uses_repaired_code_test_receipt(self):
        accepted = self.accept_real_chain()
        self.put_job(self.source, self.spec, "SUCCEEDED", tests={"verdict": "FAIL", "verified_by_hub": True,
                     "source": "same", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 1}]})
        self.tick()
        fix, fix_spec = self.created[0]
        self.put_job(fix, fix_spec, "SUCCEEDED", tests={"verdict": "PASS", "verified_by_hub": True,
                     "source": "same", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 0}]})
        self.tick()
        repair_review, review_spec = self.created[1]
        self.put_job(repair_review, review_spec, "SUCCEEDED")
        (self.root / "jobs" / repair_review / "stdout.log").write_text(
            "DIFF_FINDING: executor.py:1: def corrected_behavior(): | This changed function repairs the test failure and preserves the required result.\nREVIEW_VERDICT: PASS\n",
            encoding="utf-8")
        responses = [subprocess.CompletedProcess([], 0, "executor.py\n", ""),
                     subprocess.CompletedProcess([], 0, "+++ b/executor.py\n@@ -0,0 +1 @@\n+def corrected_behavior():\n", "")]
        with patch.object(loop.subprocess, "run", side_effect=responses):
            self.tick()
        original_review = accepted["jobs"]["m2"]
        with patch.object(ex, "_run_job") as run, patch.object(ex, "can_start", return_value=True):
            self.assertIn(original_review, ex.schedule(self.root, {}),
                          (ex.job_status(self.root, original_review), ex.resolve_dependency(self.root, self.source),
                           ex.json_read(self.root / "jobs" / original_review / "spec.json")))
        run.assert_called()
        self.assertNotEqual(ex.job_status(self.root, original_review)["state"], "CANCELLED")

    def test_terminal_crash_reconciles_and_missing_receipt_blocks(self):
        self.accept_real_chain()
        self.put_job(self.source, self.spec, "SUCCEEDED", tests={"verdict": "FAIL", "verified_by_hub": True,
                     "source": "same", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 1}]})
        (self.root / "jobs" / self.source / "continuation.json").unlink()
        self.tick()
        self.assertTrue((self.root / "jobs" / self.source / "continuation.json").exists())
        self.assertEqual(len(self.created), 1)
        fix, spec = self.created[0]
        self.put_job(fix, spec, "CANCELLED")
        (self.root / "jobs" / fix / "continuation.json").unlink()
        (self.root / "jobs" / fix / "receipt.json").unlink()
        self.tick()
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "BLOCKED")

    def test_real_worker_terminal_crash_releases_live_supervisor_gate(self):
        # Real execute and worker exception boundary, with only the CLI replaced
        # by a local stand-in. No provider, worktree, or daemon is launched.
        jid = ex.submit(self.root, {"agent": "codex", "mode": "audit",
                                   "ticket": "HUB-LOOP-020",
                                   "prompt": "Inspect the result", "max_seconds": 20,
                                   "owner_approved": "Test fixture: exercise worker crash recovery"})
        self.plan["jobs"]["m1"] = jid
        self.write(self.root / "plans" / (self.pid + ".json"), self.plan)
        reached = threading.Event()
        release = threading.Event()

        def crash_after_terminal(*args):
            reached.set()
            if not release.wait(10):
                raise RuntimeError("test release timed out")
            raise RuntimeError("injected terminal finisher crash")

        worker = threading.Thread(target=ex._run_job, args=(self.root, jid), name=jid)
        with patch.object(ex, "agent_args", return_value=(
                [sys.executable, "-c", "print('Completed local inspection. ' * 30)"], None)), \
                patch.object(ex.publication_manifest, "generate", side_effect=crash_after_terminal):
            worker.start()
            try:
                self.assertTrue(reached.wait(15), "execute never reached terminal finalization")
                status = ex.job_status(self.root, jid)
                self.assertEqual(status["state"], "SUCCEEDED")
                self.assertEqual(status["supervisor_pid"], os.getpid())
                self.assertTrue(loop._finisher_alive(status))
                self.assertFalse(loop._terminal_ready(self.root, jid, ex.json_read_safe, ex.json_write))
            finally:
                release.set()
                worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertTrue(ex.pid_alive(os.getpid()))
        self.assertTrue(ex.job_status(self.root, jid)["worker_crashed"])
        folder = self.root / "jobs" / jid
        self.assertFalse((folder / "continuation.json").exists())
        self.assertTrue(loop._terminal_ready(self.root, jid, ex.json_read_safe, ex.json_write))
        self.assertTrue(ex.json_read(folder / "continuation.json")["recovered_after_terminal"])
        # Missing evidence must also terminate, rather than wait for this PID.
        (folder / "continuation.json").unlink()
        (folder / "receipt.json").unlink()
        self.tick()
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "BLOCKED")
        self.assertEqual(self.created, [])

    def test_terminal_crash_relinks_existing_technical_retry(self):
        child = "jx-" + "c" * 12
        self.put_job(child, {**self.spec, "retry_of": self.source}, "QUEUED")
        (self.root / "jobs" / self.source / "continuation.json").unlink()
        self.tick()
        continuation = ex.json_read(self.root / "jobs" / self.source / "continuation.json")
        self.assertEqual(continuation["retry_job"], child)
        self.assertEqual(self.created, [])
        self.tick()
        self.assertEqual(self.created, [])

    def test_retry_lineage_budget_and_deadline_survive_autorepair(self):
        self.tick()
        fix, spec = self.created[0]
        initial = self.state()["moves"]["m1"]["budget_started_at"]
        self.put_job(fix, spec, "FAILED", diagnosis={"class": "transient_network"})
        folder = self.root / "jobs" / fix
        (folder / "prompt.txt").write_text(spec["prompt"], encoding="utf-8")
        actual = {**spec, "job_id": fix, "client": "TEST", "max_turns": 2, "attempt": 1,
                  "acceptance_criteria": None, "authority_pointer": None,
                  "loop_deadline_at": datetime.fromisoformat(initial).timestamp() + loop.MAX_TOTAL_SECONDS}
        self.write(folder / "spec.json", actual)
        errors = []
        real_submit = ex.submit
        def submit_spy(root, raw, internal=False):
            try:
                return real_submit(root, raw, internal=internal)
            except Exception as exc:
                errors.append(str(exc))
                raise
        with patch.object(ex.ecology_preflight, "PROJECTS_ROOT", Path(self.repo).parent), patch.object(ex, "submit", side_effect=submit_spy):
            retry = ex.autorepair(self.root, fix, folder, actual,
                                  {"class": "transient_network", "autorepair": "retry_same"})
        self.assertIsNotNone(retry, errors)
        retry_spec = ex.json_read(self.root / "jobs" / retry / "spec.json")
        self.assertEqual(retry_spec["loop_deadline_at"], actual["loop_deadline_at"])
        self.assertEqual(loop._lineage_started(self.root, retry, ex.json_read_safe),
                         ex.json_read(self.root / "jobs" / fix / "receipt.json")["started_at"])
        self.assertEqual(self.state()["moves"]["m1"]["budget_started_at"], initial)
        self.write(self.root / "jobs" / retry / "spec.json",
                   {**retry_spec, "loop_deadline_at": time.time() - 1})
        with patch.object(ex, "create_worktree") as create:
            ex.execute(self.root, retry)
        create.assert_not_called()
        self.assertEqual(ex.job_status(self.root, retry)["state"], "FAILED")

    def local_execution(self, script, delivered=False):
        """Isolate Git/provider/accounting boundaries, not execute or its subprocess timer.

        Receipts, status and continuations are always written by execute itself.
        No test creates a Git worktree or writes Git metadata.
        """
        stack = ExitStack()
        worktree = self.root / "local-work"
        worktree.mkdir(exist_ok=True)
        heads = iter([self.sha, "b" * 40])

        def local_git(path, *args, **kwargs):
            if args[:2] == ("rev-parse", "HEAD"):
                return next(heads, "b" * 40) if delivered else self.sha
            return ""

        stack.enter_context(patch.object(ex.ecology_preflight, "run_preflight", return_value={"verdict": "PASS"}))
        stack.enter_context(patch.object(ex.ecology_preflight, "publish_status", return_value={}))
        stack.enter_context(patch.object(ex, "create_worktree", return_value=(worktree, "local-test")))
        stack.enter_context(patch.object(ex, "git", side_effect=local_git))
        stack.enter_context(patch.object(ex, "agent_args", return_value=([sys.executable, "-c", script], None)))
        stack.enter_context(patch.object(ex, "agent_env", return_value={}))
        stack.enter_context(patch.object(ex, "finalize_accounting", return_value=None))
        stack.enter_context(patch.object(ex.report, "outcome", return_value={"evidence": "NO_CHANGES"}))
        stack.enter_context(patch.object(ex.report, "write_report", return_value=worktree / "report.md"))
        stack.enter_context(patch.object(ex.publication_manifest, "generate", return_value={
            "publication_status": "LOCAL", "semantic_acceptance": {"status": "PENDING"}}))
        # Invoke the real tick explicitly after the retry, so the test controls
        # the terminal handover without fabricating any receipt/continuation.
        stack.enter_context(patch.object(ex, "self_repair_enabled", return_value=False))
        return stack

    def test_original_cli_deadline_retry_and_bounded_stop_real_path(self):
        before = time.time()
        with patch.object(loop, "MAX_TOTAL_SECONDS", 4):
            self.accept_real_chain()
        deadline = self.spec["loop_deadline_at"]
        self.assertGreaterEqual(deadline, before + 4 - 1e-3)   # float epoch: 1797773345.264634 vs ...2646341 failed once
        self.assertLessEqual(deadline, time.time() + 4)
        self.assertEqual(self.spec["max_seconds"], 900)
        with self.local_execution("import time; time.sleep(30)"), \
                patch.object(ex.ecology_preflight, "PROJECTS_ROOT", Path(self.repo).parent), \
                patch.object(ex, "finalize_accounting", return_value={"class": "timeout", "autorepair": "retry_same"}), \
                patch.object(ex.reachability, "endpoints", return_value={}), \
                patch.object(evolution_cycle, "observe", return_value=None):
            ex.execute(self.root, self.source)
        folder = self.root / "jobs" / self.source
        receipt = ex.json_read(folder / "receipt.json")
        self.assertEqual(ex.job_status(self.root, self.source)["state"], "TIMED_OUT")
        self.assertLessEqual(ex.job_status(self.root, self.source)["deadline_seconds"], 4)
        self.assertLess(time.time() - before, 15, receipt)
        self.assertTrue((folder / "launch.json").exists(), "must exercise a running CLI, not early refusal")
        retry = ex.json_read(folder / "continuation.json")["retry_job"]
        self.assertIsNotNone(retry)
        retry_spec = ex.json_read(self.root / "jobs" / retry / "spec.json")
        self.assertEqual(retry_spec["loop_deadline_at"], deadline)
        self.assertEqual(retry_spec["retry_of"], self.source)
        with self.local_execution("raise AssertionError('expired retry must not launch')"), \
                patch.object(ex, "create_worktree") as create:
            ex.execute(self.root, retry)
        create.assert_not_called()
        self.tick()
        item = self.state()["moves"]["m1"]
        self.assertEqual(item["verdict"], "SATURATED")
        self.assertEqual(self.created, [])
        self.assertEqual(item["loop_deadline_at"], deadline)
        self.assertEqual(item["source"], retry)
        self.assertEqual(ex.json_read(self.root / "jobs" / retry / "continuation.json")["repair_stop"], "SATURATED")
        self.tick()
        self.assertEqual(self.created, [])

    def test_original_hub_tests_use_absolute_deadline_real_runner(self):
        before = time.time()
        with patch.object(loop, "MAX_TOTAL_SECONDS", 10):
            self.accept_real_chain()
        deadline = self.spec["loop_deadline_at"]
        commands = {"source": "local regression", "commands": [
            {"name": "slow", "argv": ["python", "-c", "import time; time.sleep(30)"], "timeout": 30}]}
        runner_finished_at = []
        real_run_tests = pipeline.run_tests

        def run_with_exit_time(*args, **kwargs):
            result = real_run_tests(*args, **kwargs)
            runner_finished_at.append(time.time())
            return result

        with self.local_execution("print('Completed local code change. ' * 30)", delivered=True), \
                patch.object(pipeline, "resolve_commands", return_value=commands), \
                patch.object(pipeline, "run_tests", side_effect=run_with_exit_time) as runner:
            ex.execute(self.root, self.source)
        self.assertEqual(runner.call_args.kwargs["deadline_at"], deadline)
        tests = ex.json_read(self.root / "jobs" / self.source / "receipt.json")["tests"]
        self.assertTrue(tests["verified_by_hub"])
        self.assertEqual(tests["verdict"], "FAIL")
        output = tests["commands"][0]["output_tail"]
        if output == "skipped: total time cap reached":
            # Under suite load, pre-test work can consume the final five seconds.
            self.assertLessEqual(deadline - runner_finished_at[0], 5)
        else:
            self.assertIn("TIMEOUT after", output)
        self.assertLess(time.time() - before, 18)
        # run_tests rounds its subprocess timeout down to whole seconds.
        time.sleep(max(0, deadline - time.time()) + 0.05)
        self.tick()
        self.assertIn(self.state()["moves"]["m1"]["verdict"], loop.STOP)
        self.assertEqual(self.created, [])

    def test_absolute_deadline_times_out_a_real_test_subprocess(self):
        commands = {"source": "local regression", "commands": [
            {"name": "slow", "argv": ["python", "-c", "import time; time.sleep(30)"], "timeout": 30}]}
        started = time.time()
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        result = pipeline.run_tests(commands, self.root, env, deadline_at=started + 7)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertIn("TIMEOUT after", result["commands"][0]["output_tail"])
        self.assertLess(time.time() - started, 9)

    def test_absolute_deadline_skips_when_less_than_five_seconds_remain(self):
        commands = {"source": "local regression", "commands": [
            {"name": "slow", "argv": ["python", "-c", "import time; time.sleep(30)"], "timeout": 30}]}
        with patch.object(pipeline.subprocess, "run") as run:
            result = pipeline.run_tests(commands, self.root, {}, deadline_at=time.time() + 4)
        run.assert_not_called()
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["commands"][0]["output_tail"], "skipped: total time cap reached")

    def test_accept_without_loop_leaves_original_budget_untouched(self):
        accepted = []
        real_submit = ex.submit

        def capture(root, raw, internal=False):
            accepted.append(raw.copy())
            return real_submit(root, raw, internal=internal)

        with patch.dict(os.environ, {"AIYE_PLAN_SELF_REPAIR": "off"}), \
                patch.object(loop, "MAX_TOTAL_SECONDS", 1), patch.object(ex, "submit", side_effect=capture):
            self.accept_real_chain()
        for raw in accepted:
            self.assertNotIn("loop_deadline_at", raw)
            self.assertEqual(raw["max_seconds"], 900)
        self.assertIsNone(self.spec.get("loop_deadline_at"))
        self.assertEqual(self.spec["max_seconds"], 900)

    def test_loop_absent_real_execute_autorepair_and_tick_leave_the_ordinary_path_untouched(self):
        """Kill switch off: accept alone proves nothing about the ordinary path. Real execute of a failing job, real autorepair, real tick."""
        with patch.dict(os.environ, {"AIYE_PLAN_SELF_REPAIR": "off"}), \
                patch.object(loop, "MAX_TOTAL_SECONDS", 1):
            self.accept_real_chain()
        self.assertIsNone(self.spec.get("loop_deadline_at"))
        with patch.dict(os.environ, {"AIYE_PLAN_SELF_REPAIR": "off"}), \
                self.local_execution("import sys; sys.exit(3)"), \
                patch.object(ex.ecology_preflight, "PROJECTS_ROOT", Path(self.repo).parent), \
                patch.object(ex, "finalize_accounting", return_value={"class": "agent_error", "autorepair": "retry_next_provider",
                                                                         "outcome": "recoverable_technical"}), \
                patch.object(ex.reachability, "endpoints", return_value={}), \
                patch.object(evolution_cycle, "observe", return_value=None):
            ex.execute(self.root, self.source)
        folder = self.root / "jobs" / self.source
        self.assertTrue((folder / "launch.json").exists(), "the CLI must really have run")
        self.assertEqual(ex.job_status(self.root, self.source)["state"], "FAILED")
        self.assertEqual(ex.job_status(self.root, self.source)["deadline_seconds"], 900)       # the CLI limit is the plain max_seconds: no clipping
        retry = ex.json_read(folder / "continuation.json")["retry_job"]
        self.assertIsNotNone(retry)
        retry_spec = ex.json_read(self.root / "jobs" / retry / "spec.json")
        self.assertNotIn("loop_deadline_at", {k for k, v in retry_spec.items() if v is not None})
        self.assertEqual(retry_spec["max_seconds"], 900)
        with patch.dict(os.environ, {"AIYE_PLAN_SELF_REPAIR": "off"}):
            self.tick()
        self.assertEqual(self.created, [])                                                    # the loop is off: no repair is ever created

    def test_adversarial_quoted_path_constant_and_pass_is_not_source_proof(self):
        self.tick()
        code = self.created[0][0]
        # The diff the reviewer must have read lives in a SYNTHETIC two-commit repository. It used to be the real repository's own history
        # (merge-base HEAD master .. HEAD), which only exists while the loop branch is unmerged: the test failed the moment it reached master.
        synth = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, synth, ignore_errors=True)

        def run_git(*args):
            return subprocess.run(["git", "-C", str(synth), *args], check=True, capture_output=True, text=True).stdout.strip()
        run_git("init")
        run_git("config", "user.email", "t@t")
        run_git("config", "user.name", "t")
        module = synth / "services" / "aiye-local-executor"
        module.mkdir(parents=True)
        (module / "hub_plan_loop.py").write_text("ROUND_LIMIT = 1\n", encoding="utf-8")
        run_git("add", ".")
        run_git("commit", "-m", "base")
        before = run_git("rev-parse", "HEAD")
        (module / "hub_plan_loop.py").write_text("ROUND_LIMIT = 1\nMAX_ROUNDS = 3\n", encoding="utf-8")
        run_git("add", ".")
        run_git("commit", "-m", "add the round limit")
        after = run_git("rev-parse", "HEAD")
        code_spec = ex.json_read(self.root / "jobs" / code / "spec.json")
        self.write(self.root / "jobs" / code / "spec.json", {**code_spec, "repo": str(synth)})
        code_receipt = ex.json_read(self.root / "jobs" / code / "receipt.json") if (self.root / "jobs" / code / "receipt.json").exists() else {}
        code_receipt["git_evidence"] = {"git_head_at_start": before, "git_head_at_end": after}
        self.write(self.root / "jobs" / code / "receipt.json", code_receipt)
        review = "jx-" + "e" * 12
        self.put_job(review, {"mode": "audit"}, "SUCCEEDED")
        (self.root / "jobs" / review / "stdout.log").write_text(
            "hub_plan_loop.py MAX_ROUNDS = 3 " + "The weather is clear and this review claims success. " * 4
            + "\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
        self.assertFalse(loop._review_read_source(self.root, {"code_job": code}, review, ex.json_read_safe))
        line = (module / "hub_plan_loop.py").read_text(encoding="utf-8").splitlines().index("MAX_ROUNDS = 3") + 1
        (self.root / "jobs" / review / "stdout.log").write_text(
            f"DIFF_FINDING: services/aiye-local-executor/hub_plan_loop.py:{line}: MAX_ROUNDS = 3 | "
            "The new limit bounds the number of code repair rounds and prevents another unbounded attempt.\n"
            "REVIEW_VERDICT: PASS\n", encoding="utf-8")
        self.assertTrue(loop._review_read_source(self.root, {"code_job": code}, review, ex.json_read_safe))

    def test_original_reviewer_fail_uses_prior_code_permission(self):
        reviewer = "jx-" + "a" * 12
        self.plan["jobs"]["m2"] = reviewer
        self.plan["moves"].append({"id": "m2", "role": "review", "produces": "report", "prompt": "review code"})
        self.write(self.root / "plans" / (self.pid + ".json"), self.plan)
        code_tests = {"verdict": "PASS", "verified_by_hub": True, "source": "same", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 0}]}
        self.put_job(self.source, self.spec, "SUCCEEDED", tests=code_tests)
        review_spec = {"agent": "opencode", "role": "review", "mode": "audit", "repo": self.repo,
                       "ref": self.sha, "after": self.source, "order_id": self.pid, "step_id": "m2"}
        self.put_job(reviewer, review_spec, "SUCCEEDED")
        (self.root / "jobs" / reviewer / "stdout.log").write_text("Finding in executor.py\nREVIEW_VERDICT: FAIL\n", encoding="utf-8")
        self.tick()
        self.assertEqual(len(self.created), 1)
        _, fix = self.created[0]
        self.assertEqual(fix["mode"], "code")
        self.assertEqual(fix["agent"], "codex")
        self.assertEqual(fix["model"], "gpt-5.6-sol")  # Coding ceiling moved below Sol 6.
        self.assertEqual(fix["after"], self.source)

    def test_budget_stop_blocks_descendants(self):
        self.tick()
        state = self.state()
        state["moves"]["m1"]["budget_started_at"] = (datetime.now(timezone.utc) -
            timedelta(seconds=loop.MAX_TOTAL_SECONDS)).isoformat()
        self.write(self.root / "state" / "plan_loops" / (self.pid + ".json"), state)
        jid, spec = self.created[0]
        self.put_job(jid, spec, "SUCCEEDED", tests={"verdict": "FAIL", "verified_by_hub": True,
                 "source": "different", "commands": [{"name": "unit", "argv": ["python", "-m", "unittest"], "exit": 1, "output_tail": "new failure"}]})
        self.tick()
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "SATURATED")
        self.assertEqual(len(self.created), 1)
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "FAILED")

    def test_total_budget_includes_source_time_and_tests(self):
        receipt_path = self.root / "jobs" / self.source / "receipt.json"
        receipt = ex.json_read(receipt_path)
        receipt["started_at"] = (datetime.now(timezone.utc) -
                                 timedelta(seconds=loop.MAX_TOTAL_SECONDS + 1)).isoformat()
        self.write(receipt_path, receipt)
        self.tick()
        self.assertEqual(self.created, [])
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "SATURATED")
        test_plan = {"source": "test", "commands": [{"name": "unit", "argv": ["python", "-V"]}]}
        with patch.object(pipeline.subprocess, "run") as run:
            result = pipeline.run_tests(test_plan, self.root, {}, deadline_at=time.time() - 1)
        run.assert_not_called()
        self.assertEqual(result["verdict"], "FAIL")

    def test_full_green_chain_requires_review_pass(self):
        self.test_exact_sha_and_review_after_green_tests()
        descendant = "jx-" + "d" * 12
        self.put_job(descendant, {"agent": "codex", "mode": "audit", "after": self.source,
                                  "role": "analyze", "ref": self.sha}, "CANCELLED")
        self.write(self.root / "jobs" / descendant / "status.json",
                   {"state": "CANCELLED", "reason": f"dependency {self.source} exhausted"})
        review, spec = self.created[1]
        self.put_job(review, spec, "SUCCEEDED")
        (self.root / "jobs" / review / "stdout.log").write_text(
            "DIFF_FINDING: executor.py:1: def corrected_behavior(): | This added function changes the reported behavior and the test now covers it.\n"
            "REVIEW_VERDICT: PASS\n", encoding="utf-8")
        diff_responses = [subprocess.CompletedProcess([], 0, "executor.py\n", ""),
                          subprocess.CompletedProcess([], 0, "+++ b/executor.py\n@@ -0,0 +1 @@\n+def corrected_behavior():\n", "")]
        with patch.object(loop.subprocess, "run", side_effect=diff_responses):
            self.tick()
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "PASS")
        self.assertEqual(ex.resolve_dependency(self.root, self.source), ("SUCCEEDED", review))
        self.assertEqual(plan.status(self.root, self.pid, ex.json_read_safe)["verdict"], "READY_FOR_HUMAN_ACCEPTANCE")
        self.assertEqual(ex.job_status(self.root, descendant)["state"], "QUEUED")
        with patch.object(ex, "_run_job") as run, patch.object(ex, "can_start", return_value=True):
            self.assertIn(descendant, ex.schedule(self.root, {}))
        run.assert_called_once_with(self.root, descendant)

    def test_review_source_read_requires_real_changed_path(self):
        self.tick()
        jid = self.created[0][0]
        item = {"code_job": jid}
        review = "jx-" + "e" * 12
        self.put_job(review, {"mode": "audit"}, "SUCCEEDED")
        (self.root / "jobs" / review / "stdout.log").write_text("A" * 110 + "\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
        self.assertFalse(loop._review_read_source(self.root, item, review, ex.json_read_safe))

    def test_review_path_and_pass_without_changed_line_fails(self):
        self.tick()
        code = self.created[0][0]
        review = "jx-" + "e" * 12
        self.put_job(review, {"mode": "audit"}, "SUCCEEDED")
        (self.root / "jobs" / review / "stdout.log").write_text(
            "executor.py " + "The weather is clear and unrelated to the change. " * 5 +
            "\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
        responses = [subprocess.CompletedProcess([], 0, "executor.py\n", ""),
                     subprocess.CompletedProcess([], 0, "+++ b/executor.py\n+def corrected_behavior():\n", "")]
        with patch.object(loop.subprocess, "run", side_effect=responses):
            self.assertFalse(loop._review_read_source(self.root, {"code_job": code}, review, ex.json_read_safe))

    def test_after_checkout_uses_receipt_sha_not_moving_branch(self):
        """A loop job (loop_key) is checked out on exactly the commit that was tested, not on the moving branch. (The 'dependency accepted' check
        belongs to the loop state, not to the SHA: it is stubbed so this test covers the checkout rule alone.)"""
        follower = "jx-" + "f" * 12
        spec = {"repo": self.repo, "ref": "@after", "after": self.source, "loop_key": "m1:1"}
        self.put_job(follower, spec, "QUEUED")
        with patch.object(ex, "resolve_dependency", return_value=("SUCCEEDED", self.source)), patch.object(ex, "git", return_value="") as git:
            ex.create_worktree(self.root, follower, spec)
        self.assertEqual(git.call_args.args[-1], self.sha)

    def test_ordinary_after_checkout_pins_receipt_git_head(self):
        """Ordinary @after (not only loop jobs) starts from the predecessor's receipt git_head, never a movable branch name."""
        follower = "jx-" + "e" * 12
        spec = {"repo": self.repo, "ref": "@after", "after": self.source}
        self.put_job(follower, spec, "QUEUED")
        status_path = self.root / "jobs" / self.source / "status.json"
        self.write(status_path, {**ex.json_read(status_path), "git_branch": "aiye/exec-ordinarybranch"})
        with patch.object(ex, "resolve_dependency", return_value=("SUCCEEDED", self.source)), patch.object(ex, "git", return_value="") as git:
            ex.create_worktree(self.root, follower, spec)
        self.assertEqual(git.call_args.args[-1], self.sha)
        self.assertEqual(spec["base_sha"], self.sha)
        self.assertEqual(spec["base_ref_source"], "after_git_head")

    def test_ordinary_after_without_receipt_sha_is_refused(self):
        """An ordinary @after job must not fall back to a branch name when the receipt lacks git_head."""
        follower = "jx-" + "a" * 12
        spec = {"repo": self.repo, "ref": "@after", "after": self.source}
        self.put_job(follower, spec, "QUEUED")
        receipt_path = self.root / "jobs" / self.source / "receipt.json"
        self.write(receipt_path, {**ex.json_read(receipt_path), "git_head": ""})
        with patch.object(ex, "resolve_dependency", return_value=("SUCCEEDED", self.source)):
            with self.assertRaisesRegex(RuntimeError, "after dependency lacks an exact receipt SHA"):
                ex.create_worktree(self.root, follower, spec)

    def test_stale_or_missing_sha_blocks(self):
        self.write(self.root / "jobs" / self.source / "receipt.json", {"tests": {"verdict": "FAIL"}, "git_head": "bad"})
        self.tick()
        self.assertEqual(self.state()["moves"]["m1"]["verdict"], "BLOCKED")
        self.assertEqual(self.created, [])

    def test_execute_terminal_hook_queues_repair_before_scheduler(self):
        """Exercise execute itself with a fake CLI and fake hub tests, not a prewritten terminal status."""
        self.accept_real_chain()
        folder = self.root / "jobs" / self.source
        run_spec = {**self.spec, "job_id": self.source, "client": "PLAN", "max_turns": 2,
                    "purpose": "repair sample", "prompt_sha256": "0" * 64,
                    "flags": {}, "depth": 0, "chain": [], "caller": {}, "fix_cycles_left": 0,
                    "loop_deadline_at": time.time() + 300}
        self.write(folder / "spec.json", run_spec)
        self.write(folder / "status.json", {"state": "QUEUED"})
        (folder / "continuation.json").unlink(missing_ok=True)
        (folder / "prompt.txt").write_text("Repair the sample", encoding="utf-8")
        with patch.object(ex, "_run_job"), patch.object(ex, "can_start", return_value=True):
            self.assertIn(self.source, ex.schedule(self.root, {}))
        worktree = self.root / "fake-worktree"
        worktree.mkdir()
        fake_process = type("FakeProcess", (), {"pid": 12345, "poll": lambda self: 0,
                       "wait": lambda self, timeout=None: 0})()
        before, after = "a" * 40, "b" * 40
        heads = iter([before, after, after])

        def fake_git(_repo, *args, **kwargs):
            if args[:2] == ("rev-parse", "HEAD"):
                return next(heads)
            if args[:2] == ("status", "--short"):
                return " M executor.py"
            if args[:2] == ("status", "--porcelain"):
                return ""
            return ""

        def fake_submit(root, spec, internal=False):
            return self.submit(root, spec)

        terminal_window = []
        real_set_status = ex.set_status

        def paused_terminal(root, jid, state, **kwargs):
            result = real_set_status(root, jid, state, **kwargs)
            if jid == self.source and state == "SUCCEEDED":
                # Supervisor tick while execute has published terminal status,
                # but has not decided ordinary retry or written continuation.
                terminal_window.append(self.tick())
                self.assertEqual(self.created, [])
            return result

        with ExitStack() as stack:
            stack.enter_context(patch.object(ex.ecology_preflight, "run_preflight", return_value={"verdict": "PASS"}))
            stack.enter_context(patch.object(ex.ecology_preflight, "publish_status", return_value={}))
            stack.enter_context(patch.object(ex, "create_worktree", return_value=(worktree, "fake-branch")))
            stack.enter_context(patch.object(ex, "agent_args", return_value=(["fake-cli"], None)))
            stack.enter_context(patch.object(ex.subprocess, "Popen", return_value=fake_process))
            # the Seshat guard shells out to `git remote get-url`; the fake Popen above is process-wide, so isolate the guard here
            stack.enter_context(patch.object(ex.seshat_archive_guard, "check_launch", return_value=None))
            stack.enter_context(patch.object(loop, "_sha", side_effect=lambda repo, ref: self.sha if ref == self.sha else None))
            stack.enter_context(patch.object(ex, "git", side_effect=fake_git))
            stack.enter_context(patch.object(ex, "snapshot_commit", return_value=after))
            stack.enter_context(patch.object(ex.pipeline, "resolve_commands", return_value={"source": "same", "commands": []}))
            fake_tests = stack.enter_context(patch.object(ex.pipeline, "run_tests", return_value={"verdict": "FAIL", "verified_by_hub": True,
                                "source": "same", "commands": [{"name": "unit", "argv": ["python"], "exit": 1}]}))
            stack.enter_context(patch.object(ex, "finalize_accounting", return_value=None))
            stack.enter_context(patch.object(ex.report, "outcome", return_value={"evidence": "COMMITTED_BY_HUB"}))
            stack.enter_context(patch.object(ex.report, "write_report", return_value=folder / "report.md"))
            stack.enter_context(patch.object(ex.publication_manifest, "generate", return_value={"publication_status": "LOCAL",
                                                                                               "semantic_acceptance": {"status": "PENDING"}}))
            stack.enter_context(patch.object(ex, "submit", side_effect=fake_submit))
            stack.enter_context(patch.object(ex, "autorepair", return_value=None))
            stack.enter_context(patch.object(ex, "set_status", side_effect=paused_terminal))
            ex.execute(self.root, self.source)
        self.assertEqual(fake_tests.call_args.kwargs["deadline_at"], run_spec["loop_deadline_at"])
        self.assertEqual(terminal_window, [[]])
        self.assertEqual(ex.job_status(self.root, self.source)["state"], "SUCCEEDED")
        self.assertEqual((ex.json_read(folder / "receipt.json")["tests"])["verdict"], "FAIL")
        self.assertEqual(len(self.created), 1, (self.state(), (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8")))
        self.assertEqual(ex.resolve_dependency(self.root, self.source)[0], "WAIT")


if __name__ == "__main__":
    unittest.main()
