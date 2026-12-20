"""Intake gate for jobs too big to be one unit (backlog B3b): advice always; hard refuse switchable."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import toobig
import executor as ex
from test_executor import ExecBase


class TooBigAdviceTests(ExecBase):
    def test_a_prompt_over_6000_chars_gets_too_big_advice_on_any_tier(self):
        codes = lambda c: [a["code"] for a in c["advice"]]
        big = ex.validate(self.spec(agent="codex", role="analyze", model_tier="standard",
                                    prompt="x" * 6001, max_seconds=600, max_turns=8), self.root)
        self.assertIn("too_big", codes(big))
        mid = ex.validate(self.spec(agent="codex", role="analyze", prompt="x" * 5000,
                                    max_seconds=600, max_turns=8), self.root)
        self.assertNotIn("too_big", codes(mid))
        step = ex.validate(self.spec(agent="codex", role="analyze", prompt="x" * 6001,
                                     order_id="pl-abcdef123456", max_seconds=600, max_turns=8), self.root)
        self.assertNotIn("too_big", codes(step))


class TooBigRefuseTests(ExecBase):
    def go(self, **extra):
        return ex.submit(self.root, self.spec(agent="codex", role="analyze", **extra))

    def test_refuse_mode_blocks_a_huge_prompt_without_order_id(self):
        with patch.dict(os.environ, {"AIYE_TOO_BIG": "refuse"}):
            with self.assertRaises(ValueError) as cm:
                self.go(prompt="x" * 6001, max_seconds=600, max_turns=8)
            self.assertIn("TOO_BIG", str(cm.exception))
            self.assertIn("executor_plan", str(cm.exception))

    def test_default_advice_mode_queues_a_huge_prompt_with_too_big_advice(self):
        self.assertEqual(toobig.mode(self.root), "advice")
        jid = self.go(prompt="x" * 6001, max_seconds=600, max_turns=8)
        advice = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["advice"]
        self.assertIn("too_big", [a["code"] for a in advice])

    def test_a_5000_char_prompt_submits_without_too_big_advice(self):
        jid = self.go(prompt="x" * 5000, max_seconds=600, max_turns=8)
        advice = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["advice"]
        self.assertNotIn("too_big", [a["code"] for a in advice])

    def test_an_order_or_plan_step_is_never_refused_for_size(self):
        with patch.dict(os.environ, {"AIYE_TOO_BIG": "refuse"}):
            jid = self.go(prompt="x" * 6001, max_seconds=7200, max_turns=80, order_id="pl-abcdef123456")
            self.assertTrue(jid.startswith("jx-"))

    def test_refuse_also_blocks_long_budget_without_a_huge_prompt(self):
        with patch.dict(os.environ, {"AIYE_TOO_BIG": "refuse"}):
            with self.assertRaisesRegex(ValueError, "TOO_BIG"):
                self.go(prompt="short", max_seconds=3600, max_turns=8)

    def test_default_max_turns_alone_does_not_refuse(self):
        # default max_turns is 100; only an explicit budget counts for the hard gate
        with patch.dict(os.environ, {"AIYE_TOO_BIG": "refuse"}):
            spec = self.spec(agent="codex", role="analyze", prompt="short", max_seconds=600)
            spec.pop("max_turns", None)
            jid = ex.submit(self.root, spec)
            self.assertTrue(jid.startswith("jx-"))

    def test_explicit_hub_default_max_turns_is_not_oversized(self):
        with patch.dict(os.environ, {"AIYE_TOO_BIG": "refuse"}):
            jid = self.go(prompt="short", max_seconds=600, max_turns=100)
            self.assertTrue(jid.startswith("jx-"))
        clean = ex.validate(self.spec(agent="codex", role="analyze", prompt="short",
                                      max_seconds=600, max_turns=100), self.root)
        self.assertNotIn("oversized_job", [a["code"] for a in clean["advice"]])

    def test_explicit_max_turns_above_the_hub_default_is_oversized(self):
        clean = ex.validate(self.spec(agent="codex", role="analyze", prompt="short",
                                      max_seconds=600, max_turns=101), self.root)
        self.assertIn("oversized_job", [a["code"] for a in clean["advice"]])

    def test_intake_json_and_off_switch_the_hard_gate(self):
        toobig.set_mode(self.root, "refuse", "test")
        with self.assertRaisesRegex(ValueError, "TOO_BIG"):
            self.go(prompt="x" * 6001, max_seconds=600, max_turns=8)
        toobig.set_mode(self.root, "off", "test")
        jid = self.go(prompt="x" * 6001, max_seconds=600, max_turns=8)
        self.assertTrue(jid.startswith("jx-"))
        with self.assertRaises(ValueError):
            toobig.set_mode(self.root, "maybe")


class HandshakeMentionsTooBig(unittest.TestCase):
    def test_handshake_tells_callers_about_the_refuse_path(self):
        import handshake
        self.assertIn("6000", handshake.HANDSHAKE)
        self.assertIn("executor_plan", handshake.HANDSHAKE)
        self.assertIn("refuse", handshake.HANDSHAKE)


if __name__ == "__main__":
    unittest.main()
