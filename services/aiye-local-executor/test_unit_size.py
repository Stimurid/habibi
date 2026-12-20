"""Unit-size buckets on intake: explicit unit_size steers implement/fix/classify rungs (RC5/RC8)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
from test_executor import ExecBase


class UnitSizeTests(ExecBase):
    def code(self, **kw):
        # opencode has no coding floor (HUB-CODING-FLOOR-001): codex's floor and
        # ceiling both sit at "standard", so coding on codex can no longer land
        # on "cheap" at all, which would collapse this file's whole premise.
        repo = getattr(self, "_repo", None) or self.init_repo()
        self._repo = repo
        return ex.validate(self.spec(agent="opencode", mode="code", allow_edits=True, repo=str(repo),
                                     role="implement", **kw), self.root)

    def test_explicit_tiny_forces_cheap_even_when_chars_would_escalate(self):
        big = "x" * 13001
        escalated = self.code(prompt=big)
        self.assertEqual(escalated["model_tier"], "standard")
        tiny = self.code(prompt=big, unit_size="tiny")
        self.assertEqual(tiny["model_tier"], "cheap")
        self.assertEqual((tiny["unit_size"], tiny["unit_size_given"]), ("tiny", True))
        self.assertIn("unit_size", tiny["model_source"])

    def test_explicit_xlarge_floors_at_standard(self):
        # Short implement stays on cheap unless the caller marks the unit as huge.
        plain = self.code(prompt="x")
        self.assertEqual(plain["model_tier"], "cheap")
        huge = self.code(prompt="x", unit_size="xlarge")
        self.assertEqual(huge["model_tier"], "standard")
        self.assertIn("unit_size", huge["model_source"])

    def test_omitted_unit_size_keeps_prior_routing_and_records_inferred_class(self):
        big = "x" * 13001
        a = self.code(prompt=big)
        b = self.code(prompt=big)  # no unit_size either time
        self.assertEqual(a["model_tier"], b["model_tier"])
        self.assertEqual(a["model"], b["model"])
        self.assertFalse(a["unit_size_given"])
        self.assertEqual(a["unit_size"], "large")  # 8000 <= 13001 < 30000
        short = self.code(prompt="x")
        self.assertEqual(short["unit_size"], "tiny")
        self.assertFalse(short["unit_size_given"])
        self.assertNotIn("unit_size", short["model_source"])
        with patch.dict(os.environ, {"AIYE_UNIT_SIZE": "off"}):
            # Kill switch: even an explicit tiny must not change the escalated rung.
            kept = self.code(prompt=big, unit_size="tiny")
            self.assertEqual(kept["model_tier"], "standard")
            self.assertNotIn("unit_size", kept["model_source"])


if __name__ == "__main__":
    unittest.main()
