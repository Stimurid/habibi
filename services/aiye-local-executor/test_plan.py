"""Plans: goal -> planner job -> validated moves -> forecast -> one decision -> cascade of jobs."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import pipeline
import plan
from test_executor import ExecBase

GOAL = "Add a --version flag to the sample CLI and cover it with one test"
PLAN = {"moves": [
    {"id": "m1", "title": "research", "prompt": "find where flags are parsed", "role": "analyze", "produces": "text"},
    {"id": "m2", "title": "implement", "prompt": "add the flag", "role": "implement", "depends_on": ["m1"], "produces": "branch"},
    {"id": "m3", "title": "test", "prompt": "add a test", "role": "implement", "depends_on": ["m2"], "produces": "branch"},
    {"id": "m4", "title": "assemble", "prompt": "verify everything", "role": "review", "depends_on": ["m3"], "produces": "text"}],
    "notes": "assumes argparse"}


def answer_with(obj):
    return "some preamble\n```json\n" + json.dumps(obj) + "\n```\ntrailing words"


class PlanUnitTests(unittest.TestCase):
    def test_extracts_the_last_json_plan_and_tolerates_noise(self):
        self.assertEqual(plan.extract_plan_json(answer_with(PLAN))["notes"], "assumes argparse")
        self.assertEqual(plan.extract_plan_json('x {"moves": [], "notes": "n"} tail')["notes"], "n")
        self.assertIsNone(plan.extract_plan_json("no plan here"))
        self.assertIsNone(plan.extract_plan_json('```json\n{"other": 1}\n```'))

    def test_valid_plan_passes_and_the_reviewer_is_the_last_move(self):
        moves, errors = plan.validate_moves(PLAN, has_repo=True)
        self.assertEqual(errors, [])
        self.assertEqual(moves[-1]["role"], "review")

    def test_a_missing_final_review_is_added_by_the_hub(self):
        p = {"moves": [{"id": "a", "prompt": "x", "role": "analyze"}, {"id": "b", "prompt": "y", "role": "classify"}]}
        moves, errors = plan.validate_moves(p, has_repo=False)
        self.assertEqual(errors, [])
        self.assertEqual((moves[-1]["id"], moves[-1]["depends_on"], moves[-1].get("added_by_hub")), ("final-review", ["a", "b"], True))

    def test_unusable_plans_are_refused_with_reasons(self):
        self.assertIn("no moves", plan.validate_moves({"moves": [], "notes": "too vague"}, True)[1][0])
        forward = {"moves": [{"id": "a", "prompt": "x", "role": "analyze", "depends_on": ["b"]}, {"id": "b", "prompt": "y", "role": "review"}]}
        self.assertTrue(any("EARLIER" in e for e in plan.validate_moves(forward, False)[1]))
        no_repo = {"moves": [{"id": "a", "prompt": "x", "role": "implement", "produces": "branch"}]}
        moves, errors = plan.validate_moves(no_repo, False)
        self.assertEqual((errors, moves[0]["produces"]), ([], "text"))          # no repository: a "branch" move becomes a text move
        many = {"moves": [{"id": f"m{i}", "prompt": "x", "role": "analyze"} for i in range(13)]}
        self.assertTrue(any("too many" in e for e in plan.validate_moves(many, False)[1]))
        split = {"moves": [{"id": "a", "prompt": "x", "role": "implement", "produces": "branch"},
                           {"id": "b", "prompt": "y", "role": "implement", "produces": "branch"},
                           {"id": "c", "prompt": "z", "role": "review"}]}
        self.assertTrue(any("one chain" in e for e in plan.validate_moves(split, True)[1]))

    def test_forecast_uses_the_critical_path_and_warns_about_pressure_and_defaults(self):
        moves, _ = plan.validate_moves({"moves": [
            {"id": "a", "prompt": "x", "role": "analyze"}, {"id": "b", "prompt": "y", "role": "analyze"},
            {"id": "c", "prompt": "z", "role": "review", "depends_on": ["a", "b"]}]}, False)
        est = lambda m: {"agent": "codex", "seconds": 600, "basis": "default", "budget_state": "red" if m["id"] == "a" else "green"}
        f = plan.forecast(moves, est, parallel=3, urgency="now", deliver_by=None)
        self.assertEqual((f["sequential_seconds"], f["critical_path_seconds"], f["estimated_seconds"]), (1800, 1200, 1200))   # a and b in parallel
        self.assertTrue(any("budget is red" in w for w in f["warnings"]))
        self.assertTrue(any("default" in w for w in f["warnings"]))
        self.assertIn("not forecast", f["tokens"])


class PlanFlowTests(ExecBase):
    def setUp(self):
        super().setUp()
        self.submitted = []

    def submit(self, root, spec):
        self.submitted.append(spec)
        return ex.submit(root, spec)

    def create(self, **kw):
        req = {"goal": GOAL, "references": ["README.md"], "scenarios": ["a user runs --version"], **kw}
        return plan.create_plan(self.root, req, self.submit, pipeline.GoalRequired)

    def ingest(self, rec, state="SUCCEEDED", text=""):
        est = lambda m: {"agent": "codex", "seconds": 300, "basis": "default", "budget_state": "green"}
        return plan.ingest(self.root, rec["plan_id"], lambda j: state, lambda j: text, est, parallel=2)

    def test_pool_survives_forecast_and_every_step(self):
        pool = ["mai", "tyumgu", "gemini"]
        def send(root, spec):
            self.submitted.append(spec)
            return "jx-%012d" % len(self.submitted)
        def estimate(move):
            agent = move["agent_hint"]
            self.assertIn(agent, pool)
            return dict(agent=agent, seconds=100, basis="history", budget_state="green")
        req = dict(goal=GOAL, swarm_pool=pool, swarm_brief="public", repo="sample")
        rec = plan.create_plan(self.root, req, send, pipeline.GoalRequired)
        self.assertNotIn("MiniMax", self.submitted[0]["prompt"])
        proposed = plan.ingest(self.root, rec["plan_id"], lambda j:"SUCCEEDED",
                               lambda j:answer_with(PLAN), estimate, 2)
        self.assertTrue(all(e["agent"] in pool for e in proposed["forecast"]["per_move"].values()))
        (self.root/"swarm-live.enabled").touch()
        plan.accept(self.root, rec["plan_id"], send, "test")
        self.assertEqual(len(self.submitted), 5)
        self.assertTrue(all(s["swarm_pool"] == pool and s["agent"] == "auto"
                            and s["swarm_brief"] == "public" for s in self.submitted))

    def test_order_pool_on_author_and_review(self):
        pool = ["mai", "tyumgu", "gemini"]
        def send(root, spec):
            self.submitted.append(spec)
            return "jx-%012d" % len(self.submitted)
        req = dict(goal=GOAL, swarm_pool=pool, author=dict(prompt="write"), review=dict(prompt="check"))
        pipeline.create_order(self.root, req, send, lambda root,j:dict(agent="mai"))
        self.assertEqual([s["swarm_pool"] for s in self.submitted], [pool, pool])
        self.assertIn("mai", self.submitted[-1]["avoid"])
        import swarm_native
        with self.assertRaisesRegex(ValueError, "SWARM_POOL_UNAVAILABLE"):
            swarm_native.chain_submit(self.root, self.submitted[0], ex)

    def test_sweep_ingests_finished_planner_jobs_and_gives_up_on_a_missing_one(self):
        """15 of 31 real plans sat in PLANNING for good: nobody called plan_status (6 planner jobs SUCCEEDED, 3 FAILED, 6 had no job folder)."""
        est = lambda m: {"agent": "codex", "seconds": 300, "basis": "default", "budget_state": "green"}
        ok, failed, missing, running = self.create(), self.create(), self.create(), self.create()
        states = {ok["planner_job"]: "SUCCEEDED", failed["planner_job"]: "FAILED", missing["planner_job"]: "?", running["planner_job"]: "RUNNING"}
        old = (plan._load(self.root, missing["plan_id"]) | {"created_at": "2026-11-24T00:00:00+00:00"})
        plan._save(self.root, old)                                              # created hours ago, still no job folder
        fresh = self.create()                                                   # created now, no job folder yet: still waiting
        states[fresh["planner_job"]] = "?"

        def refresh(pid):
            rec = plan._load(self.root, pid)
            return plan.ingest(self.root, pid, lambda j: states[j], lambda j: answer_with(PLAN), est, parallel=2)
        changed = plan.sweep(self.root, refresh)
        self.assertEqual(sorted(changed), sorted([ok["plan_id"], failed["plan_id"], missing["plan_id"]]))
        got = {k: plan._load(self.root, r["plan_id"])["state"] for k, r in (("ok", ok), ("failed", failed), ("missing", missing), ("running", running), ("fresh", fresh))}
        self.assertEqual(got, {"ok": "PROPOSED", "failed": "PLAN_INVALID", "missing": "PLAN_INVALID", "running": "PLANNING", "fresh": "PLANNING"})
        self.assertEqual(plan.sweep(self.root, refresh), [])                    # nothing left to change

    def test_loop_absent_real_execution_pass_keeps_reviewer_runnable(self):
        import subprocess

        with patch.dict(os.environ, {"AIYE_PLAN_SELF_REPAIR": "off"}):
            repo = self.init_repo()
            (repo / ".aiye").mkdir()
            (repo / ".aiye" / "pipeline.json").write_text(json.dumps({"tests": [{
                "name": "check-edit", "argv": ["python", "-c",
                    "from pathlib import Path; assert Path('result.txt').read_text() == 'fixed'"]
            }]}), encoding="utf-8")
            for args in (("add", ".aiye"), ("commit", "-m", "declare hub tests")):
                subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
            self.assertFalse((self.root / "plan_self_repair.enabled").exists())
            rec = self.create(repo=str(repo))
            self.ingest(rec, text=answer_with({"moves": [
                {"id": "code", "title": "edit", "prompt": "write result.txt", "role": "implement",
                 "produces": "branch", "agent_hint": "codex"},
                {"id": "review", "title": "review", "prompt": "review the edit", "role": "review",
                 "produces": "text", "depends_on": ["code"], "agent_hint": "opencode"}]}))
            accepted = plan.accept(self.root, rec["plan_id"], self.submit, "test")
            author, reviewer = accepted["jobs"]["code"], accepted["jobs"]["review"]
            author_spec = ex.json_read(ex.job_dir(self.root, author) / "spec.json")
            self.assertTrue(author_spec["run_tests"])
            self.assertFalse(author_spec.get("loop_key"))
            self.assertIsNone(author_spec.get("loop_deadline_at"))
            self.assertTrue(ex.json_read(ex.job_dir(self.root, reviewer) / "spec.json")["needs_tests_pass"])
            script = (
                "from pathlib import Path; import subprocess; "
                "Path('result.txt').write_text('fixed'); "
                "subprocess.run(['git', 'add', 'result.txt'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'fix'], check=True); "
                "print('Implemented and committed the requested edit. ' * 10)"
            )
            with patch.object(ex, "agent_args", return_value=([sys.executable, "-c", script], None)):
                ex.execute(self.root, author)
            self.assertEqual(ex.job_status(self.root, author)["state"], "SUCCEEDED")
            receipt = ex.json_read(ex.job_dir(self.root, author) / "receipt.json")
            self.assertTrue(receipt["git_evidence"]["committed_delta"])
            self.assertEqual(receipt["tests"]["verdict"], "PASS")
            self.assertTrue(receipt["tests"]["verified_by_hub"])
            self.assertNotIn("tested_head", receipt["tests"])
            self.assertNotIn("tested_dirty", receipt["tests"])
            # The scheduler's real dependency gates AND a real start: the review must actually run (stub agent), not merely stay QUEUED.
            reviewer_script = "print('Read the diff and the tests: the edit is correct. ' * 6); print('REVIEW_VERDICT: PASS')"
            running: dict = {}
            with patch.object(ex, "agent_args", return_value=([sys.executable, "-c", reviewer_script], None)):
                started = ex.schedule(self.root, running)
                self.assertIn(reviewer, started)                    # before the fix: CANCELLED by the gate, never started
                for thread, _spec in list(running.values()):
                    thread.join(60)
            self.assertEqual(ex.job_status(self.root, reviewer)["state"], "SUCCEEDED")
            self.assertIn("REVIEW_VERDICT: PASS", (ex.job_dir(self.root, reviewer) / "stdout.log").read_text(encoding="utf-8", errors="replace"))

    def _accept_and_run(self, moves, author_script, declare_tests):
        """Real plan.accept -> real execute of the first move (stub CLI) -> real schedule that must really START the review (stub CLI).

        Runs with AIYE_PLAN_SELF_REPAIR=off so the ordinary cascade (not the default repair loop) is under test.
        """
        import subprocess
        with patch.dict(os.environ, {"AIYE_PLAN_SELF_REPAIR": "off"}):
            repo = self.init_repo()
            if declare_tests:
                (repo / ".aiye").mkdir()
                (repo / ".aiye" / "pipeline.json").write_text(json.dumps({"tests": [{"name": "ok", "argv": ["python", "-c", "pass"]}]}), encoding="utf-8")
                for args in (("add", ".aiye"), ("commit", "-m", "declare hub tests")):
                    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
            self.assertFalse((self.root / "plan_self_repair.enabled").exists())
            rec = self.create(repo=str(repo))
            self.ingest(rec, text=answer_with({"moves": moves}))
            accepted = plan.accept(self.root, rec["plan_id"], self.submit, "test")
            first, review = accepted["jobs"][moves[0]["id"]], accepted["jobs"]["review"]
            self.assertTrue(ex.json_read(ex.job_dir(self.root, review) / "spec.json")["needs_tests_pass"])
            with patch.object(ex, "agent_args", return_value=([sys.executable, "-c", author_script], None)):
                ex.execute(self.root, first)
            self.assertEqual(ex.job_status(self.root, first)["state"], "SUCCEEDED")
            reviewer_script = "print('Read the result and checked it: it is correct. ' * 6); print('REVIEW_VERDICT: PASS')"
            running = {}
            with patch.object(ex, "agent_args", return_value=([sys.executable, "-c", reviewer_script], None)):
                started = ex.schedule(self.root, running)
                self.assertIn(review, started)                      # master starts it; the loop branch's PASS-required gate cancelled it
                for thread, _spec in list(running.values()):
                    thread.join(60)
            self.assertEqual(ex.job_status(self.root, review)["state"], "SUCCEEDED")
            return first

    def test_a_text_plan_analyze_then_review_still_runs_the_review_with_the_loop_off(self):
        """Final safe-to-merge review (2026-10-14): analyze produces text, no hub tests exist at all (tests=None); master ran the review."""
        first = self._accept_and_run(
            [{"id": "a", "title": "look", "prompt": "analyze the repo", "role": "analyze", "produces": "text", "agent_hint": "codex"},
             {"id": "review", "title": "review", "prompt": "review the analysis", "role": "review", "produces": "text", "depends_on": ["a"],
              "agent_hint": "opencode"}],
            "print('Analysis of the repository: the structure is simple and consistent. ' * 6)", declare_tests=False)
        self.assertIsNone((ex.json_read(ex.job_dir(self.root, first) / "receipt.json").get("tests") or {}).get("verdict"))

    def test_a_code_move_with_no_declared_hub_tests_still_runs_the_review_with_the_loop_off(self):
        script = ("from pathlib import Path; import subprocess; Path('result.txt').write_text('done'); "
                  "subprocess.run(['git', 'add', 'result.txt'], check=True); subprocess.run(['git', 'commit', '-m', 'work'], check=True); "
                  "print('Implemented and committed the requested change. ' * 8)")
        first = self._accept_and_run(
            [{"id": "code", "title": "edit", "prompt": "write result.txt", "role": "implement", "produces": "branch", "agent_hint": "codex"},
             {"id": "review", "title": "review", "prompt": "review the edit", "role": "review", "produces": "text", "depends_on": ["code"],
              "agent_hint": "opencode"}], script, declare_tests=False)
        verdict = (ex.json_read(ex.job_dir(self.root, first) / "receipt.json").get("tests") or {}).get("verdict")
        self.assertNotIn(verdict, ("PASS", "FAIL", "ERROR"))                                   # NO_TESTS_DECLARED / REFUSED: not a pass, not a failure

    def test_no_goal_is_refused_and_nothing_is_queued(self):
        with self.assertRaises(pipeline.GoalRequired):
            plan.create_plan(self.root, {"repo": None}, self.submit, pipeline.GoalRequired)
        self.assertEqual(self.submitted, [])

    def test_the_planner_job_carries_the_brief_and_the_json_instructions(self):
        rec = self.create()
        text = (ex.job_dir(self.root, rec["planner_job"]) / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("GOAL: " + GOAL, text)
        self.assertIn("You are the PLANNER", text)
        spec = ex.json_read(ex.job_dir(self.root, rec["planner_job"]) / "spec.json")
        self.assertEqual((spec["role"], spec["mode"], spec["allow_edits"]), ("plan", "audit", False))

    def test_ingest_waits_then_proposes_or_rejects(self):
        rec = self.create()
        self.assertEqual(self.ingest(rec, state="RUNNING")["state"], "PLANNING")
        self.assertEqual(self.ingest(rec, text="no plan at all")["state"], "PLAN_INVALID")
        rec2 = self.create(repo=str(self.init_repo()))
        got = self.ingest(rec2, text=answer_with(PLAN))
        self.assertEqual(got["state"], "PROPOSED")
        self.assertEqual(len(got["moves"]), 4)
        self.assertEqual(got["forecast"]["critical_path_seconds"], 1200)
        self.assertIn("show the moves", plan.status(self.root, rec2["plan_id"], ex.json_read_safe)["next"])

    def test_accept_builds_the_cascade_with_dependencies_and_one_decision(self):
        repo = self.init_repo()
        rec = self.create(repo=str(repo), urgency="by_morning")
        self.ingest(rec, text=answer_with(PLAN))
        self.submitted.clear()
        done = plan.accept(self.root, rec["plan_id"], self.submit, "owner")
        self.assertEqual((done["state"], done["accepted_by"]), ("ACCEPTED", "owner"))
        specs = {s["step_id"]: s for s in self.submitted}
        self.assertEqual(list(done["jobs"]), ["m1", "m2", "m3", "m4"])
        self.assertEqual((specs["m2"]["mode"], specs["m2"]["ref"], specs["m2"]["after"]),
                         ("code", rec["base_sha"], done["jobs"]["m1"]))
        self.assertEqual((specs["m3"]["ref"], specs["m3"]["after"]), ("@after", done["jobs"]["m2"]))   # the second code move continues the first branch
        self.assertEqual((specs["m4"]["role"], specs["m4"]["after"], specs["m4"]["needs_tests_pass"]), ("review", done["jobs"]["m3"], True))
        self.assertTrue(all(s["urgency"] == "by_morning" and s["order_id"] == rec["plan_id"] for s in specs.values()))
        with self.assertRaises(plan.PlanError):                                # a second decision is refused
            plan.accept(self.root, rec["plan_id"], self.submit, "owner")

    def test_an_agent_hint_from_the_planner_is_used_and_an_unknown_one_ignored(self):
        p = {"moves": [{"id": "a", "prompt": "x", "role": "classify", "agent": "openrouter"},
                       {"id": "b", "prompt": "y", "role": "analyze", "agent": "hal9000"},
                       {"id": "c", "prompt": "z", "role": "review", "depends_on": ["a", "b"], "agent": "cursor"}]}
        rec = self.create()
        self.ingest(rec, text=answer_with(p))
        self.submitted.clear()
        def submit_with_review_approval(root, spec):
            if spec.get("step_id") == "c":
                spec = {**spec, "owner_approved": "Planner agent-hint fixture"}
            return self.submit(root, spec)
        plan.accept(self.root, rec["plan_id"], submit_with_review_approval, "owner")
        agents = {s["step_id"]: s["agent"] for s in self.submitted}
        self.assertEqual(agents, {"a": "openrouter", "b": "auto", "c": "cursor"})

    def test_only_a_proposed_plan_can_be_accepted(self):
        rec = self.create()
        with self.assertRaises(plan.PlanError):
            plan.accept(self.root, rec["plan_id"], self.submit, "owner")

    def test_a_move_with_two_dependencies_waits_for_both(self):
        a = ex.submit(self.root, self.spec(agent="claude"))
        b = ex.submit(self.root, self.spec(agent="claude"))
        c = ex.submit(self.root, self.spec(agent="claude", after=a, also_after=[b], context_from_after=True))
        self.assertEqual(ex.json_read(ex.job_dir(self.root, c) / "spec.json")["also_after"], [b])
        for jid, state in ((a, "SUCCEEDED"), (b, "QUEUED")):
            ex.json_write(ex.job_dir(self.root, jid) / "continuation.json", {})
            st = ex.json_read(ex.job_dir(self.root, jid) / "status.json")
            ex.json_write(ex.job_dir(self.root, jid) / "status.json", {**st, "state": state})
        with patch.object(ex, "_run_job") as run:                                 # never launch a real CLI from a test
            started = ex.schedule(self.root, {})
        self.assertNotIn(c, started)                                            # b is not finished: c must not start
        self.assertIn(b, started)
        self.assertEqual(ex.json_read(ex.job_dir(self.root, c) / "status.json")["state"], "QUEUED")
        with self.assertRaisesRegex(ValueError, "also_after"):
            ex.validate(self.spec(agent="claude", also_after=["jx-000000000000"]), self.root)



CRITERIA3 = [
    {"id": "A", "description": "flag exists"},
    {"id": "B", "description": "test covers flag"},
    {"id": "C", "description": "docs mention flag"},
]
PLAN3 = {"moves": [
    {"id": "m1", "title": "implement", "prompt": "add the flag", "role": "implement", "produces": "branch"},
    {"id": "m2", "title": "test", "prompt": "add a test", "role": "implement", "depends_on": ["m1"], "produces": "branch"},
    {"id": "m3", "title": "assemble", "prompt": "verify everything", "role": "review", "depends_on": ["m2"], "produces": "text"}],
    "notes": "three moves"}


class PlanVerdictTests(PlanFlowTests):
    def accepted(self, final_text, *, criteria=None, plan_obj=None, review_step="m4"):
        self.n = getattr(self, "n", 0) + 1
        repo = self.init_repo(f"verdict-repo-{self.n}")
        kw = {"repo": str(repo)}
        if criteria is not None:
            kw["acceptance_criteria"] = criteria
        rec = self.create(**kw)
        self.ingest(rec, text=answer_with(plan_obj or PLAN))
        done = plan.accept(self.root, rec["plan_id"], self.submit, "owner")
        for jid in done["jobs"].values():
            folder = ex.job_dir(self.root, jid)
            st = ex.json_read(folder / "status.json")
            ex.json_write(folder / "status.json", {**st, "state": "SUCCEEDED"})
        (ex.job_dir(self.root, done["jobs"][review_step]) / "stdout.log").write_text(final_text, encoding="utf-8")
        return plan.status(self.root, rec["plan_id"], ex.json_read_safe)

    def test_the_review_prompt_demands_a_verdict_line(self):
        rec = self.create(repo=str(self.init_repo()))
        self.ingest(rec, text=answer_with(PLAN))
        self.submitted.clear()
        done = plan.accept(self.root, rec["plan_id"], self.submit, "owner")
        review = next(s for s in self.submitted if s["step_id"] == "m4")
        self.assertIn("REVIEW_VERDICT: PASS", review["prompt"])

    def test_a_plan_is_green_only_when_the_final_reviewer_says_pass(self):
        self.assertEqual(self.accepted("all good\nREVIEW_VERDICT: PASS")["verdict"], "READY_FOR_HUMAN_ACCEPTANCE")

    def test_a_failing_or_unstructured_review_is_not_green(self):
        self.assertEqual(self.accepted("nothing was produced\nREVIEW_VERDICT: FAIL")["verdict"], "REVIEW_FAILED")
        self.assertEqual(self.accepted("looks fine to me")["verdict"], "REVIEW_NOT_STRUCTURED")

    def test_final_review_assembly_counts_criteria_and_fail_overrides_pass_verdict(self):
        """Accepted plan with 3 moves + 3 criteria: CRITERION lines fill assembly; one FAIL => REVIEW_FAILED."""
        rec = self.create(repo=str(self.init_repo("assembly-prompt")), acceptance_criteria=CRITERIA3)
        self.ingest(rec, text=answer_with(PLAN3))
        self.submitted.clear()
        plan.accept(self.root, rec["plan_id"], self.submit, "owner")
        review = next(s for s in self.submitted if s["step_id"] == "m3")
        self.assertIn("CRITERION <id>: PASS|FAIL", review["prompt"])
        self.assertIn("- A: flag exists", review["prompt"])
        pass_text = ("assembled\nCRITERION A: PASS\nCRITERION B: PASS\nCRITERION C: PASS\nREVIEW_VERDICT: PASS\n")
        st = self.accepted(pass_text, criteria=CRITERIA3, plan_obj=PLAN3, review_step="m3")
        self.assertEqual(st["verdict"], "READY_FOR_HUMAN_ACCEPTANCE")
        self.assertEqual(st["assembly"], {"pass": 3, "fail": 0, "criteria": {"A": "PASS", "B": "PASS", "C": "PASS"}})
        loop = json.loads((self.root / "state" / "plan_loops" / (st["plan_id"] + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(loop["assembly"]["pass"], 3)
        fail_text = ("assembled\nCRITERION A: PASS\nCRITERION B: FAIL\nCRITERION C: PASS\nREVIEW_VERDICT: PASS\n")
        st_fail = self.accepted(fail_text, criteria=CRITERIA3, plan_obj=PLAN3, review_step="m3")
        self.assertEqual(st_fail["verdict"], "REVIEW_FAILED")
        self.assertEqual(st_fail["assembly"]["fail"], 1)
        self.assertEqual(st_fail["assembly"]["pass"], 2)

    def test_assembly_review_with_no_criterion_lines_is_not_structured(self):
        """REVIEW_VERDICT: PASS with zero CRITERION lines is not a judged assembly."""
        st = self.accepted("assembled\nREVIEW_VERDICT: PASS\n", criteria=CRITERIA3,
                           plan_obj=PLAN3, review_step="m3")
        self.assertEqual(st["verdict"], "REVIEW_NOT_STRUCTURED")
        self.assertEqual(st["assembly"]["pass"], 0)
        self.assertEqual(st["assembly"]["fail"], 0)
        self.assertEqual(st["assembly"]["criteria"], {"A": "MISSING", "B": "MISSING", "C": "MISSING"})

    def test_assembly_review_kill_switch_restores_verdict_only_prompt(self):
        import os
        from unittest import mock
        rec = self.create(repo=str(self.init_repo()), acceptance_criteria=CRITERIA3)
        self.ingest(rec, text=answer_with(PLAN3))
        self.submitted.clear()
        with mock.patch.dict(os.environ, {plan.ASSEMBLY_REVIEW_ENV: "0"}):
            plan.accept(self.root, rec["plan_id"], self.submit, "owner")
        review = next(s for s in self.submitted if s["step_id"] == "m3")
        self.assertIn("REVIEW_VERDICT: PASS", review["prompt"])
        self.assertNotIn("CRITERION <id>", review["prompt"])
        self.assertNotIn("Acceptance criteria:", review["prompt"])

    def test_inline_reference_text_reaches_the_brief_and_pointers_are_marked_unreadable(self):
        brief = pipeline._brief({"goal": GOAL, "references": [{"name": "protocol", "text": "URGENCY IS NOW OR LATER"}, "docs/readme.md"]})
        self.assertIn("protocol (inline):", brief)
        self.assertIn("URGENCY IS NOW OR LATER", brief)
        self.assertIn("docs/readme.md (pointer only: NOT readable here", brief)


if __name__ == "__main__":
    unittest.main()
