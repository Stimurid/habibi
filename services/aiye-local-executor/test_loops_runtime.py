"""Deterministic loop decisions and B18 equivalence without queue/model calls."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import loop_engine
import loop_adapters
import pipeline
from loops.b18 import B18Runner


class StrictLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.oid = "od-123456789abc"

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_progress_precedes_second_submission(self):
        failure = [{"id": "unit", "diagnostic": "AssertionError: version is None"}]
        state, decision = loop_engine.strict_decide(self.root, self.oid, "review", "jx-111111111111", failure)
        self.assertEqual((decision, state["rung"]), ("ENQUEUE", "cheap"))
        state, decision = loop_engine.strict_decide(self.root, self.oid, "review", "jx-222222222222", failure)
        self.assertEqual((decision, state["reason"], state["round"]), ("NO_PROGRESS", "NO_PROGRESS", 1))

    def test_two_rounds_then_owner(self):
        for n in range(3):
            _, result = loop_engine.strict_decide(self.root, self.oid, "review", f"jx-{n:012x}",
                [{"id": "review", "diagnostic": f"finding {n}"}])
            self.assertEqual(result, "ENQUEUE" if n < 2 else "ROUND_CAP")

    def test_ladder_reaches_premium_with_three_round_policy(self):
        rungs = []
        for n in range(4):
            state, result = loop_engine.strict_decide(self.root, self.oid, "review", f"jx-{n:012x}",
                [{"id": "review", "diagnostic": f"different failure {n}"}], round_limit=3)
            rungs.append(state.get("rung") if result == "ENQUEUE" else "owner")
        self.assertEqual(rungs, ["cheap", "standard", "premium", "owner"])

    def test_budget_reservation_and_idempotence(self):
        failure = [{"id": "x", "diagnostic": "bad"}]
        state, result = loop_engine.strict_decide(self.root, self.oid, "review", "jx-aaaaaaaaaaaa", failure, jobs_to_reserve=7)
        self.assertEqual(result, "BUDGET_CAP")
        again, result = loop_engine.strict_decide(self.root, self.oid, "review", "jx-aaaaaaaaaaaa", failure)
        self.assertEqual((result, again["round"]), ("BUDGET_CAP", 0))

    def test_b18_adapter_is_pipeline_equivalent(self):
        spec = {"order_id": self.oid, "step_id": "author", "fix_cycles_left": 1,
                "agent": "codex", "agent_locked": True, "repo": "repo", "ref": "HEAD"}   # a router-picked author gets an auto-routed fix (bug-01MA5KB2NV8N)
        tests = {"verdict": "FAIL", "commands": [{"name": "unit", "exit": 1, "output_tail": "broken"}]}
        calls = []
        def read(path):
            if path.name == self.oid + ".json":
                return {"goal": "Fix this software properly", "jobs": {"author": "jx-aaaaaaaaaaaa", "review": None}}
            return {}
        def submit(root, raw):
            calls.append(raw)
            return "jx-bbbbbbbbbbbb"
        adapter = B18Runner(self.root, submit, read, lambda path, obj: None)
        definition = loop_engine.load_loop(Path(__file__).parent / "loops" / "b18-until-green.yaml")
        adapter.run(definition, {"spec": spec, "job_id": "jx-aaaaaaaaaaaa", "tests_result": tests})
        self.assertEqual(adapter.last_fix_id, "jx-bbbbbbbbbbbb")
        self.assertEqual((calls[0]["agent"], calls[0]["model_tier"] if "model_tier" in calls[0] else None,
                          calls[0]["fix_cycles_left"]), ("codex", "cheap", 0))

    def test_review_rework_queues_fix_and_fresh_review_then_stops(self):
        oid = self.oid
        author_id, review_id = "jx-aaaaaaaaaaaa", "jx-bbbbbbbbbbbb"
        order_path = self.root / "orders" / f"{oid}.json"
        order_path.parent.mkdir()
        rec = {"order_id": oid, "goal": "Fix the parser and document it", "repo": "repo",
               "tests": True, "jobs": {"author": author_id, "review": review_id}}
        order_path.write_text(json.dumps(rec), encoding="utf-8")
        author_spec = {"agent": "codex", "repo": "repo", "ref": "HEAD"}
        (self.root / "jobs" / author_id).mkdir(parents=True)
        (self.root / "jobs" / author_id / "spec.json").write_text(json.dumps(author_spec), encoding="utf-8")
        review_folder = self.root / "jobs" / review_id
        review_folder.mkdir()
        (review_folder / "stdout.log").write_text("Parser misses empty input.\nREVIEW_VERDICT: rework\n", encoding="utf-8")
        (review_folder / "receipt.json").write_text(json.dumps({"git_head": "a" * 40}), encoding="utf-8")
        spec = {"role": "review", "order_id": oid, "after": author_id, "agent": "claude", "repo": "repo"}
        submissions, events = [], []
        def submit(root, raw):
            submissions.append(raw)
            return f"jx-{len(submissions):012x}"
        def event(*args, **kwargs):
            events.append((args, kwargs))
        loop_adapters.review_terminal(self.root, review_id, spec, "SUCCEEDED", submit, event)
        self.assertEqual(len(submissions), 2)
        self.assertEqual(submissions[0]["model_tier"], "cheap")
        self.assertEqual(submissions[1]["after"], "jx-000000000001")
        self.assertEqual(json.loads(order_path.read_text())["jobs"]["review"], "jx-000000000002")
        loop_adapters.review_terminal(self.root, review_id, spec, "SUCCEEDED", submit, event)
        self.assertEqual(len(submissions), 2)

    def test_backlog_pull_requires_ready_and_reuses_binding(self):
        backlog = self.root / "backlog.md"
        order = {key: "value" for key in ("goal", "repo", "ref")}
        order.update(goal="Implement a complete and tested parser", references=["x"], scenarios=["x"],
                     acceptance_criteria=["x"], edit_grant=True, author={"prompt": "Implement", "agent": "codex"},
                     scope=["services/parser.py"], route={"agent": "codex", "model_tier": "cheap"},
                     budget={"max_seconds": 1200, "max_tokens": 50000, "max_rounds": 2})
        backlog.write_text("## B20. Loop engine\nSTATUS: READY\n```json\n" + json.dumps(order) + "\n```\n", encoding="utf-8")
        calls = []
        def create(value):
            calls.append(value)
            return {"order_id": self.oid}
        a = loop_adapters.backlog_pull(self.root, backlog, "B20", create)
        b = loop_adapters.backlog_pull(self.root, backlog, "B20", create)
        self.assertEqual((a, b, len(calls)), (a, a, 1))

    def test_kill_switch_blocks_pull(self):
        previous = os.environ.get("AIYE_LOOPS")
        os.environ["AIYE_LOOPS"] = "off"
        try:
            with self.assertRaisesRegex(ValueError, "AIYE_LOOPS=off"):
                loop_adapters.backlog_pull(self.root, self.root / "missing.md", "B20", lambda order: {})
        finally:
            if previous is None:
                os.environ.pop("AIYE_LOOPS", None)
            else:
                os.environ["AIYE_LOOPS"] = previous

    def test_verifier_requires_bound_criterion_table(self):
        oid, jid = self.oid, "jx-cccccccccccc"
        order_path = self.root / "orders" / f"{oid}.json"
        order_path.parent.mkdir()
        order_path.write_text(json.dumps({"acceptance_criteria": [{"id": "c1", "description": "check",
            "required_output_fragments": ["CHECKED"]}]}), encoding="utf-8")
        candidate = "jx-dddddddddddd"
        artifact = self.root / "jobs" / candidate / "stdout.log"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("CHECKED", encoding="utf-8")
        (artifact.parent / "receipt.json").write_text(json.dumps({"git_head": "a" * 40}), encoding="utf-8")
        ref = f"job:{candidate}/stdout.log#sha256={loop_adapters.hashlib.sha256(artifact.read_bytes()).hexdigest()}"
        job = self.root / "jobs" / jid
        job.mkdir(parents=True)
        (job / "stdout.log").write_text(f"CRITERION c1: PASS | evidence: {ref}\nACCEPTANCE_VERDICT: PASS\n", encoding="utf-8")
        (job / "receipt.json").write_text(json.dumps({"git_head": "a" * 40}), encoding="utf-8")
        state = loop_engine._strict_load(self.root, oid, "acceptance")
        state["candidate_sha"] = "a" * 40
        state["candidate_job"] = candidate
        state["criteria_hash"] = loop_adapters.hashlib.sha256(json.dumps([{"id": "c1", "description": "check",
            "required_output_fragments": ["CHECKED"]}], sort_keys=True).encode()).hexdigest()
        loop_engine.strict_record(self.root, state)
        events = []
        loop_adapters.verifier_terminal(self.root, jid, {"step_id": "verifier", "order_id": oid}, "SUCCEEDED",
                                        lambda *a, **kw: events.append((a, kw)))
        self.assertEqual(loop_engine._strict_load(self.root, oid, "acceptance")["phase"], "READY_FOR_HUMAN_ACCEPTANCE")


if __name__ == "__main__":
    unittest.main()
