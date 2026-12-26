"""Direct API runs and the compact handoff (owner 2026-10-15: a small task must not carry thousands of tokens of tools and background)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import direct
import direct_run
import ecology_cold_entry as ce
import executor as ex
import spendcap
from test_executor import ExecBase


class EligibilityTests(unittest.TestCase):
    def test_answer_only_work_on_an_api_agent_runs_direct(self):
        self.assertTrue(direct.eligible("tyumgu", "audit", {"kind": "classification"}))
        self.assertTrue(direct.eligible("openrouter", "audit", {"kind": "extraction"}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "classification", "direct": True}))
        self.assertTrue(direct.eligible("anthropic", "audit", {"kind": "reasoning", "direct": True}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "classification"}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "reasoning", "role": "analyze"}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "reasoning", "role": "analyze",
                                                        "project_target": " Chiron-Didakt "}))

    def test_anything_that_needs_files_tools_or_context_does_not(self):
        self.assertFalse(direct.eligible("anthropic", "audit", {"kind": "reasoning"}))                      # not asked, not a classification
        self.assertFalse(direct.eligible("tyumgu", "code", {"kind": "classification"}))                     # edits need the CLI
        self.assertFalse(direct.eligible("tyumgu", "audit", {"kind": "classification", "repo": "C:\r"}))   # a repository to read
        self.assertFalse(direct.eligible("tyumgu", "audit", {"kind": "classification", "project_target": "HYDRA"}))
        self.assertFalse(direct.eligible("mai", "audit", {"kind": "reasoning", "role": "analyze",
                                                         "project_target": "Other"}))
        self.assertFalse(direct.eligible("tyumgu", "audit", {"kind": "classification", "direct": False}))   # the caller opted out
        self.assertFalse(direct.eligible("opencode", "audit", {"kind": "classification", "direct": True}))  # MiniMax stays on the CLI
        self.assertFalse(direct.eligible("anthropic", "audit", {"direct": True}, prompt_chars=direct.MAX_PROMPT_CHARS + 1))


class DirectJobTests(ExecBase):
    def test_a_direct_job_gets_the_runner_and_the_bare_prompt_not_the_handoff(self):
        ws = self.root / "ws"
        ws.mkdir()
        prompt = ws / "p.txt"
        prompt.write_text("Classify: the invoice is overdue", encoding="utf-8")
        argv, feed = ex.agent_args("tyumgu", "audit", 3, ws, prompt, "tyumgu/qwen3.8-27b-w4a16-awq", {"kind": "classification"})
        self.assertTrue(argv[1].endswith("direct_run.py"))
        self.assertEqual(argv[argv.index("--agent") + 1], "tyumgu")
        self.assertEqual(feed.decode("utf-8"), "Classify: the invoice is overdue")                   # no ecology preface, no policy block
        self.assertFalse((ws / "AIYE_EXECUTOR_TASK.md").exists())

    def test_the_runner_prices_a_call_and_the_ledger_feeds_the_spend_cap(self):
        usage = {"input": 1000, "output": 200, "cache_read": 0, "cache_write": 0}
        self.assertAlmostEqual(direct_run.cost_usd("anthropic/claude-sonnet-5-5", usage), 0.004)      # 1000 x 2 + 200 x 10 per million
        self.assertEqual(direct_run.cost_usd("tyumgu/x", usage), 0.0)
        spendcap.set_cap(self.root, "anthropic", 10, "test")
        state = json.loads((self.root / spendcap.FILE).read_text(encoding="utf-8"))
        state["anthropic"]["since_ms"] = 0
        (self.root / spendcap.FILE).write_text(json.dumps(state), encoding="utf-8")
        (self.root / "direct_usage.jsonl").write_text(
            json.dumps({"at_ms": 5, "agent": "anthropic", "cost_usd": 0.004, "input": 1000, "output": 200, "cache_write": 0}) + "\n"
            + json.dumps({"at_ms": 6, "agent": "tyumgu", "cost_usd": 9, "input": 1, "output": 1, "cache_write": 0}) + "\n", encoding="utf-8")
        rec = spendcap.refresh(self.root, "anthropic", self.root / "missing.db")
        self.assertEqual(rec["spent_usd"], 0.0)                                                    # an unreadable opencode database keeps the old numbers...
        with mock.patch.object(spendcap, "_query", return_value=(0.01, 1, 100)):
            rec = spendcap.refresh(self.root, "anthropic")
        self.assertEqual((rec["spent_usd"], rec["requests"], rec["tokens"]), (0.014, 2, 1300))      # ...and with it, opencode + direct runs are added; other agents are not


class CompactHandoffTests(unittest.TestCase):
    def test_an_ordinary_job_gets_pointers_and_no_excerpts(self):
        compact = ce.build_preface({"ticket": "HUB-X-001"})
        self.assertIn("ARCHIVARIUS_PORTABLE_ENTRY path=", compact)
        self.assertIn("sha256=", compact)
        self.assertIn("Compact handoff", compact)
        self.assertNotIn("bounded excerpt", compact)

    def test_project_actor_or_forced_work_keeps_the_long_form(self):
        for spec in ({"project_target": "HYDRA"}, {"actor_mount": "HESTIA"}, {"goal_doc": "x"}, {"ecology": "full"}):
            self.assertNotIn("Compact handoff", ce.build_preface(spec), spec)
        self.assertLess(len(ce.build_preface({"ticket": "HUB-X-001"})), len(ce.build_preface({"ecology": "full"})))


if __name__ == "__main__":
    unittest.main()
