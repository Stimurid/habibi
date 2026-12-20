"""Regression checks for the six independently reviewed loop failures."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import loop_adapters
import loop_engine
import pipeline
import executor


class LoopP1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.oid = "od-123456789abc"

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def review_job(self, jid, finding):
        folder = self.root / "jobs" / jid
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "stdout.log").write_text(f"{finding}\nREVIEW_VERDICT: rework\n", encoding="utf-8")
        self.put(folder / "receipt.json", {"git_head": "a" * 40, "usage_tokens": 100})

    def test_acceptance_verifier_uses_review_default_even_in_cheap_round(self):
        candidate = "jx-aaaaaaaaaaaa"
        self.put(self.root / "jobs" / candidate / "receipt.json", {"git_head": "a" * 40})
        rec = {"order_id": self.oid, "repo": "repo", "jobs": {},
               "acceptance_criteria": [{"id": "c", "required_output_fragments": ["PASS"]}]}
        state = {"order_id": self.oid, "kind": "acceptance", "round": 1, "rung": "cheap",
                 "deadline_at": time.time() + 300, "budget_jobs": []}
        submitted = []
        with patch.object(loop_engine, "_strict_load", return_value=state), \
                patch.object(loop_engine, "strict_decide", return_value=(state, "ENQUEUE")):
            loop_adapters.queue_verifier(self.root, "jx-bbbbbbbbbbbb", {"agent": "codex", "after": candidate},
                                         rec, lambda root, raw: submitted.append(raw) or "jx-cccccccccccc",
                                         lambda *a, **kw: None)
        self.assertEqual(submitted[0]["role"], "review")
        self.assertEqual(submitted[0]["agent"], "auto")
        # This test encoded the old premium-by-default rule. The internal
        # verifier has no owner request to promote Codex from Sol to Astra.
        self.assertNotIn("model_tier", submitted[0])
        self.assertNotIn("model", submitted[0])
        review_fields = {key: submitted[0][key] for key in ("agent", "kind", "role", "mode", "prompt")}
        self.assertEqual(executor.validate(review_fields, self.root)["model"], "gpt-6-sol")

    def test_acceptance_verifier_routes_above_opus_author(self):
        author = "jx-aaaaaaaaaaaa"
        self.put(self.root / "jobs" / author / "spec.json",
                 {"agent": "claude", "model": "opus", "role": "implement"})
        self.put(self.root / "jobs" / author / "receipt.json", {"git_head": "a" * 40})
        rec = {"order_id": self.oid, "repo": "repo", "jobs": {},
               "acceptance_criteria": [{"id": "c", "required_output_fragments": ["PASS"]}]}
        state = {"order_id": self.oid, "kind": "acceptance", "round": 1, "rung": "cheap",
                 "deadline_at": time.time() + 300, "budget_jobs": []}
        submitted = []
        # The review policy reads provider limits: with the LIVE ledger (Claude at 91% on 2026-12-09) the top rung is
        # exhausted and the verifier honestly falls back. The test is about the policy, so it gets a healthy ledger.
        from test_executor import isolate_budget
        executor.root_init(self.root)
        isolate_budget(self, self.root)
        with patch.object(loop_engine, "_strict_load", return_value=state), \
                patch.object(loop_engine, "strict_decide", return_value=(state, "ENQUEUE")):
            loop_adapters.queue_verifier(self.root, "jx-bbbbbbbbbbbb",
                                         {"agent": "codex", "model": "gpt-6-sol", "after": author},
                                         rec, lambda _root, raw: submitted.append(raw) or "jx-cccccccccccc",
                                         lambda *a, **kw: None)
        self.assertEqual(submitted[0]["agent"], "auto")
        fields = {key: submitted[0][key] for key in ("agent", "kind", "role", "mode", "prompt", "after")}
        routed = executor.validate(fields, self.root)
        self.assertGreaterEqual(routed["review_policy"]["got"], 25.0)
        self.assertNotEqual(routed["model"], "gpt-6-sol")

    def test_second_round_uses_new_jobs(self):
        author, first = "jx-aaaaaaaaaaaa", "jx-bbbbbbbbbbbb"
        self.put(self.root / "orders" / f"{self.oid}.json",
                 {"order_id": self.oid, "goal": "Fix the parser completely", "repo": "repo",
                  "jobs": {"author": author, "review": first}})
        self.put(self.root / "jobs" / author / "spec.json", {"agent": "codex", "ref": "HEAD"})
        self.review_job(first, "First defect")
        submitted = []
        def submit(root, spec):
            submitted.append(spec)
            jid = f"jx-{len(submitted):012x}"
            self.put(self.root / "jobs" / jid / "spec.json", spec)
            self.put(self.root / "jobs" / jid / "receipt.json", {"usage_tokens": 100})
            return jid
        spec = {"role": "review", "order_id": self.oid, "after": author, "agent": "claude"}
        loop_adapters.review_terminal(self.root, first, spec, "SUCCEEDED", submit, lambda *a, **k: None)
        second = "jx-000000000002"
        self.review_job(second, "Different defect")
        loop_adapters.review_terminal(self.root, second,
                                      {**spec, "after": "jx-000000000001"}, "SUCCEEDED", submit,
                                      lambda *a, **k: None)
        self.assertEqual(len(submitted), 4)
        self.assertEqual(submitted[3]["after"], "jx-000000000003")

    def test_real_usage_and_unknown_usage_stop_next_round(self):
        state = loop_engine._strict_load(self.root, self.oid, "review")
        state["budget_jobs"] = ["jx-aaaaaaaaaaaa"]
        loop_engine.strict_record(self.root, state)
        self.put(self.root / "orders" / f"{self.oid}.json",
                 {"budget": {"max_seconds": 1200, "max_tokens": 31000, "max_rounds": 2}})
        failure = [{"id": "review", "diagnostic": "broken"}]
        _, decision = loop_engine.strict_decide(self.root, self.oid, "review", "jx-bbbbbbbbbbbb", failure)
        self.assertEqual(decision, "UNKNOWN_TOKEN_USAGE")
        state["phase"] = "ACTIVE"
        state["sources"] = {}
        loop_engine.strict_record(self.root, state)
        self.put(self.root / "jobs" / "jx-aaaaaaaaaaaa" / "receipt.json", {"usage_tokens": 2000})
        result, decision = loop_engine.strict_decide(self.root, self.oid, "review", "jx-bbbbbbbbbbbb", failure)
        self.assertEqual((decision, result["used_tokens"]), ("BUDGET_CAP", 2000))

    def test_queued_child_cannot_start_after_measured_budget_is_spent(self):
        first, child = "jx-aaaaaaaaaaaa", "jx-bbbbbbbbbbbb"
        self.put(self.root / "jobs" / first / "spec.json", {"order_id": self.oid})
        self.put(self.root / "jobs" / first / "status.json", {"state": "SUCCEEDED"})
        self.put(self.root / "jobs" / first / "receipt.json", {"usage_tokens": 500})
        self.put(self.root / "jobs" / child / "spec.json",
                 {"agent": "codex", "order_id": self.oid,
                  "loop_token_budget": 500, "loop_deadline_at": 9999999999})
        self.put(self.root / "jobs" / child / "status.json", {"state": "QUEUED"})
        executor.schedule(self.root, {})
        self.assertEqual(json.loads((self.root / "jobs" / child / "status.json").read_text())["state"], "CANCELLED")

    def test_two_concurrent_jobs_reserve_before_second_start(self):
        class SleepingThread:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                pass
            def is_alive(self):
                return True
        first, second = "jx-aaaaaaaaaaaa", "jx-bbbbbbbbbbbb"
        for jid in (first, second):
            self.put(self.root / "jobs" / jid / "spec.json",
                     {"agent": "codex", "order_id": self.oid,
                      "loop_token_budget": loop_engine.TOKEN_RESERVATION,
                      "loop_deadline_at": 9999999999})
            self.put(self.root / "jobs" / jid / "status.json", {"state": "QUEUED"})
        running = {}
        with patch.object(executor.threading, "Thread", SleepingThread), \
             patch.object(executor, "can_start", return_value=True), \
             patch.object(executor, "foreign_running", return_value=[]), \
             patch.object(executor, "slot_config", return_value=dict(executor.DEFAULT_SLOTS)), \
             patch.object(executor, "effective_total", return_value=6), \
             patch.object(executor.block, "agents", return_value=set()), \
             patch.object(executor, "is_model_blocked", return_value=False), \
             patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            started = executor.schedule(self.root, running)
        self.assertEqual(started, [first])
        self.assertEqual(list(running), [first])
        self.assertEqual(json.loads((self.root / "jobs" / second / "status.json").read_text())["state"], "CANCELLED")

    def test_committed_path_outside_scope_is_detected_on_clean_tree(self):
        def fake_git(_worktree, *args, **kwargs):
            return "" if args[0] == "status" else "src/escape.py\0"
        with patch.object(executor, "git", side_effect=fake_git):
            changed = executor.loop_changed_paths(self.root, "a" * 40)
        self.assertEqual(executor.loop_scope_violations(changed, ["src/parser.py"]), ["src/escape.py"])

    def test_b18_fix_preserves_ready_limits(self):
        author = "jx-aaaaaaaaaaaa"
        self.put(self.root / "orders" / f"{self.oid}.json",
                 {"goal": "Fix the parser completely", "jobs": {"author": author, "review": None}})
        spec = {"order_id": self.oid, "step_id": "author", "fix_cycles_left": 1,
                "agent": "codex", "loop_scope": ["src/parser.py"], "loop_token_budget": 30000,
                "loop_deadline_at": 9999999999, "max_seconds": 400}
        submitted = []
        with patch.dict(os.environ, {"AIYE_LOOPS": "on"}):
            pipeline.spawn_fix(self.root, spec, author, {"verdict": "FAIL", "commands": [
                                   {"name": "unit", "exit": 1, "output_tail": "AssertionError: parser"}]},
                               lambda _root, fix: submitted.append(fix) or "jx-bbbbbbbbbbbb",
                               lambda path: json.loads(path.read_text()) if path.exists() else None, self.put)
        for key in ("loop_scope", "loop_token_budget", "loop_deadline_at", "max_seconds"):
            self.assertEqual(submitted[0][key], spec[key])

    def test_runner_terminal_is_idempotent_and_limits_are_required(self):
        class Fake(loop_engine.Runner):
            def _trigger_and_submit(self, *args):
                calls.append(1)
                return "fake"
            def _check(self, *args):
                return {"ok": False, "failures": [{"id": "x", "diagnostic": "same"}]}
        calls = []
        branch = loop_engine.LoopBranch(check=loop_engine.Check(adapter="test"),
            stop=loop_engine.Stop(mode="strict", max_rounds=3, max_seconds=3600, max_tokens=90000),
            climb=loop_engine.Climb(mode="per_round", advance="after_retryable_failure"))
        definition = loop_engine.LoopDef(loop_id="strict", default_stop=branch.stop, default_climb=branch.climb)
        runner = Fake(self.root)
        with self.assertRaises(ValueError):
            runner.run(loop_engine.LoopDef(loop_id="missing"), {})
        self.assertEqual(runner.run(definition, {}), loop_engine.LoopSignal.LOOP_CONTINUE)
        self.assertEqual(runner.run(definition, {"usage_tokens": 100}), loop_engine.LoopSignal.LOOP_STOP_NOPROGRESS)
        self.assertEqual(runner.run(definition, {"usage_tokens": 100}), loop_engine.LoopSignal.LOOP_STOP_NOPROGRESS)
        self.assertEqual(len(calls), 2)

    def test_off_order_status_ignores_loop_jobs_and_state(self):
        author, original, newer = "jx-aaaaaaaaaaaa", "jx-bbbbbbbbbbbb", "jx-cccccccccccc"
        self.put(self.root / "orders" / f"{self.oid}.json",
                 {"order_id": self.oid, "ticket": None, "repo": "repo", "outcome": None,
                  "publish": {"mode": "none"}, "tests": False,
                  "acceptance_criteria": [{"id": "c1"}],
                  "jobs": {"author": author, "review": newer, "review-before-1": original,
                           "verifier": "jx-dddddddddddd"}})
        for jid in (author, original, newer):
            self.put(self.root / "jobs" / jid / "status.json", {"state": "SUCCEEDED"})
            self.put(self.root / "jobs" / jid / "receipt.json",
                     {"outcome": {"evidence": "COMMITTED"}})
        (self.root / "jobs" / original / "stdout.log").write_text("REVIEW_VERDICT: PASS", encoding="utf-8")
        state = loop_engine._strict_load(self.root, self.oid, "review")
        loop_engine.strict_record(self.root, state, phase="ESCALATED")
        with patch.dict(os.environ, {"AIYE_LOOPS": "off"}):
            result = pipeline.order_status(self.root, self.oid, lambda p: json.loads(p.read_text()) if p.exists() else None)
        self.assertEqual(result["verdict"], "READY_FOR_HUMAN_ACCEPTANCE")
        self.assertEqual(set(result["steps"]), {"author", "review"})
        self.assertEqual(result["steps"]["review"]["job_id"], original)

    def test_ready_validation_and_job_constraints(self):
        order = {"goal": "Build and test a useful parser", "repo": "repo", "ref": "HEAD",
                 "references": ["brief"], "scenarios": ["parse"], "acceptance_criteria": ["check"],
                 "scope": ["src/parser.py"], "edit_grant": True,
                 "route": {"agent": "codex", "model_tier": "cheap"},
                 "budget": {"max_seconds": 1200, "max_tokens": 50000, "max_rounds": 2},
                 "author": {"prompt": "Implement", "agent": "codex"},
                 "review": {"prompt": "Review"}}
        backlog = self.root / "backlog.md"
        def write(value):
            backlog.write_text("## B20. Loop\nSTATUS: READY\n```json\n" + json.dumps(value) + "\n```", encoding="utf-8")
        write({**order, "scope": ["../escape"]})
        with self.assertRaisesRegex(ValueError, "scope"):
            loop_adapters.backlog_pull(self.root, backlog, "B20", lambda o: {})
        write({**order, "route": {"agent": "unknown", "model_tier": "cheap"}})
        with self.assertRaisesRegex(ValueError, "route"):
            loop_adapters.backlog_pull(self.root, backlog, "B20", lambda o: {})
        write({**order, "budget": {"max_seconds": "oops", "max_tokens": 1, "max_rounds": 2}})
        with self.assertRaisesRegex(ValueError, "budget"):
            loop_adapters.backlog_pull(self.root, backlog, "B20", lambda o: {})
        write(order)
        calls = []
        def create(value):
            pipeline.create_order(self.root, value,
                lambda root, spec: calls.append(spec) or f"jx-{len(calls):012x}",
                lambda root, jid: calls[int(jid[-1], 16)-1])
            return {"order_id": self.oid}
        with patch.dict(os.environ, {"AIYE_TICKET_REQUIRED": "0"}):
            loop_adapters.backlog_pull(self.root, backlog, "B20", create)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["loop_scope"], order["scope"])
        self.assertEqual(calls[0]["model_tier"], "cheap")
        self.assertEqual(calls[1]["loop_token_budget"], 50000)
        self.assertEqual(calls[0]["loop_deadline_at"], calls[1]["loop_deadline_at"])
        self.assertEqual(executor.loop_scope_violations([" M src/parser.py", "?? src/escape.py"],
                        order["scope"]), ["src/escape.py"])

    def test_ready_review_route_is_pinned_and_conflicts_are_refused(self):
        order = {"goal": "Build and test a useful parser", "repo": "repo", "ref": "HEAD",
                 "references": ["brief"], "scenarios": ["parse"], "acceptance_criteria": ["check"],
                 "scope": ["src/parser.py"], "edit_grant": True,
                 "route": {"agent": "codex", "model_tier": "cheap"},
                 "budget": {"max_seconds": 1200, "max_tokens": 50000, "max_rounds": 2},
                 "author": {"prompt": "Implement"}, "review": {"prompt": "Review"}}
        backlog = self.root / "backlog.md"
        def write(value):
            backlog.write_text("## B20. Loop\nSTATUS: READY\n```json\n" + json.dumps(value) + "\n```", encoding="utf-8")
        write({**order, "review": {"prompt": "Review", "agent": "claude"}})
        with self.assertRaisesRegex(ValueError, "READY review conflicts with route"):
            loop_adapters.backlog_pull(self.root, backlog, "B20", lambda value: {})
        write(order)
        calls = []
        def create(value):
            pipeline.create_order(self.root, value,
                lambda _root, spec: calls.append(spec) or f"jx-{len(calls):012x}",
                lambda _root, jid: calls[int(jid[-1], 16)-1])
            return {"order_id": self.oid}
        with patch.dict(os.environ, {"AIYE_TICKET_REQUIRED": "0", "AIYE_LOOPS": "on"}):
            loop_adapters.backlog_pull(self.root, backlog, "B20", create)
        self.assertEqual([(spec["agent"], spec["model_tier"]) for spec in calls],
                         [("codex", "cheap"), ("codex", "cheap")])

    def test_verifier_requires_existing_hash_bound_content(self):
        criterion = {"id": "c", "required_output_fragments": ["CHECKED"]}
        candidate = "jx-aaaaaaaaaaaa"
        artifact = self.root / "jobs" / candidate / "stdout.log"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("unrelated", encoding="utf-8")
        ref = f"job:{candidate}/stdout.log#sha256={hashlib.sha256(artifact.read_bytes()).hexdigest()}"
        self.assertFalse(loop_adapters._witness(self.root, ref, criterion, candidate))
        artifact.write_text("CHECKED", encoding="utf-8")
        self.assertFalse(loop_adapters._witness(self.root, ref, criterion, candidate))
        ref = f"job:{candidate}/stdout.log#sha256={hashlib.sha256(artifact.read_bytes()).hexdigest()}"
        self.assertTrue(loop_adapters._witness(self.root, ref, criterion, candidate))
        self.assertFalse(loop_adapters._witness(self.root, ref, criterion, "jx-bbbbbbbbbbbb"))


if __name__ == "__main__":
    unittest.main()
