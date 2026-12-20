"""Tests for the hub-level loop engine (loop_engine.py) and B18 instance."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import loop_engine


class LoopEngineLoadTests(unittest.TestCase):
    """Test loop loading and parsing."""

    def test_load_loop_returns_loopdef_with_trigger_step_check_populated(self):
        yaml_path = Path(__file__).resolve().parent / "loops" / "b18-until-green.yaml"
        loop_def = loop_engine.load_loop(yaml_path)
        self.assertIsInstance(loop_def, loop_engine.LoopDef)
        self.assertEqual(loop_def.loop_id, "b18-until-green")
        self.assertTrue(len(loop_def.branches) > 0)
        branch = loop_def.branches[0]
        self.assertIsNotNone(branch.trigger)
        self.assertEqual(branch.trigger.event, "author.tests_failed")
        self.assertEqual(branch.trigger.instance_key, "order_id")
        self.assertIsNotNone(branch.step)
        self.assertEqual(branch.step.adapter, "pipeline.spawn_fix")
        self.assertIsNotNone(branch.check)
        self.assertEqual(branch.check.success, "PASS")


class LoopEngineRunnerTests(unittest.TestCase):
    """Test Runner.run() behavior with fake step/check implementations."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        loop_dir = self.root / "state" / "loops" / "b18-until-green"
        loop_dir.mkdir(parents=True, exist_ok=True)
        (loop_dir / "state.jsonl").write_text("", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_with_fake_success_step_writes_one_row_with_continue(self):
        class FakeRunner(loop_engine.Runner):
            def __init__(self, root):
                super().__init__(root)

            def _trigger_and_submit(self, loop_def, branch, ctx, state):
                return "fake-job-id"

            def _check(self, branch, step_job_id, ctx, state):
                return {"ok": True, "verdict": "PASS"}

            def _feed(self, branch, check_result, ctx, state):
                pass

        loop_def = loop_engine.LoopDef(
            loop_id="b18-until-green",
            branches=[
                loop_engine.LoopBranch(
                    trigger=loop_engine.Trigger(event="author.tests_failed"),
                    step=loop_engine.Step(adapter="test_step"),
                    check=loop_engine.Check(adapter="test_check", success="PASS"),
                    stop=loop_engine.Stop(mode="strict", max_rounds=3, max_seconds=3600, max_tokens=90000, no_progress_limit=2),
                    climb=loop_engine.Climb(mode="per_round", advance="after_retryable_failure"),
                )
            ],
            default_trigger=loop_engine.Trigger(event=None),
            default_step=loop_engine.Step(adapter=None),
            default_check=loop_engine.Check(adapter=None, success="PASS"),
            default_feed=loop_engine.Feed(evidence=None),
            default_stop=loop_engine.Stop(mode="strict", max_rounds=3, max_seconds=3600, max_tokens=90000, no_progress_limit=2),
            default_climb=loop_engine.Climb(mode="per_round", advance="after_retryable_failure"),
            default_escalate=loop_engine.Escalate(adapter=None),
        )

        runner = FakeRunner(self.root)
        ctx = {"instance_key": "test-order-1", "trigger": {"event": "author.tests_failed"}}
        signal = runner.run(loop_def, ctx)

        state_path = self.root / "state" / "loops" / "b18-until-green" / "state.jsonl"
        self.assertTrue(state_path.exists())
        lines = state_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertEqual(row["last_signal"], loop_engine.LoopSignal.LOOP_STOP_OK.value)
        self.assertEqual(signal, loop_engine.LoopSignal.LOOP_STOP_OK)

    def test_run_with_step_raising_stop_iteration_exits_cleanly_with_stop_ok(self):
        class StoppingRunner(loop_engine.Runner):
            def __init__(self, root):
                super().__init__(root)

            def _trigger_and_submit(self, loop_def, branch, ctx, state):
                raise StopIteration("stop requested")

            def _check(self, branch, step_job_id, ctx, state):
                return {"ok": False, "verdict": None}

            def _feed(self, branch, check_result, ctx, state):
                pass

        loop_def = loop_engine.LoopDef(
            loop_id="b18-until-green",
            branches=[
                loop_engine.LoopBranch(
                    trigger=loop_engine.Trigger(event="author.tests_failed"),
                    step=loop_engine.Step(adapter="test_step"),
                    check=loop_engine.Check(adapter="test_check", success="PASS"),
                    stop=loop_engine.Stop(mode="strict", max_rounds=3, max_seconds=3600, max_tokens=90000, no_progress_limit=2),
                    climb=loop_engine.Climb(mode="per_round", advance="after_retryable_failure"),
                )
            ],
            default_trigger=loop_engine.Trigger(event=None),
            default_step=loop_engine.Step(adapter=None),
            default_check=loop_engine.Check(adapter=None, success="PASS"),
            default_feed=loop_engine.Feed(evidence=None),
            default_stop=loop_engine.Stop(mode="strict", max_rounds=3, max_seconds=3600, max_tokens=90000, no_progress_limit=2),
            default_climb=loop_engine.Climb(mode="per_round", advance="after_retryable_failure"),
            default_escalate=loop_engine.Escalate(adapter=None),
        )

        runner = StoppingRunner(self.root)
        ctx = {"instance_key": "test-order-2", "trigger": {"event": "author.tests_failed"}}
        signal = runner.run(loop_def, ctx)

        self.assertEqual(signal, loop_engine.LoopSignal.LOOP_STOP_OK)
        state_path = self.root / "state" / "loops" / "b18-until-green" / "state.jsonl"
        self.assertTrue(state_path.exists())
        lines = state_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 0)


if __name__ == "__main__":
    unittest.main()
