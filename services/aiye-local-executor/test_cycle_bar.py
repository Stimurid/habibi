"""Providers without a limit (remote Qwen, local models) are drawn as a bar of 100 million tokens that starts over when it is full."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import dashboard
from aorus_llm import budget


class CycleBarTests(ExecBase):
    def write(self, **totals):
        budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
        (budget.BUDGET_DIR / "cycle_tokens.json").write_text(json.dumps(totals), encoding="utf-8")

    def row(self, provider):
        return next(l for l in dashboard.data(self.root)["limits"] if l["provider"] == provider)

    def test_the_bar_shows_the_share_of_the_current_100_million_and_the_lap(self):
        self.write(tyumgu=25_000_000)
        w = self.row("tyumgu")["windows"][0]
        self.assertAlmostEqual(w["used_fraction"], 0.25)
        self.assertEqual((w["cycle"], w["cum"], w["window_label"]), (1, 25_000_000, "круг"))

    def test_when_the_bar_is_full_it_starts_over_and_the_lap_counts_up(self):
        self.write(tyumgu=100_000_000 + 7_000_000)
        w = self.row("tyumgu")["windows"][0]
        self.assertAlmostEqual(w["used_fraction"], 0.07)
        self.assertEqual(w["cycle"], 2)
        self.write(tyumgu=300_000_000)                                              # exactly full laps: an empty bar on lap 4
        w = self.row("tyumgu")["windows"][0]
        self.assertEqual((w["used_fraction"], w["cycle"]), (0.0, 4))

    def test_a_provider_with_no_accounting_yet_shows_an_empty_bar_in_the_same_style(self):
        self.write()
        for p in ("qwen_mai", "ollama"):
            w = self.row(p)["windows"][0]
            self.assertEqual((w["used_fraction"], w["cycle"], w["state"]), (0.0, 1, "green"))

    def test_providers_with_real_limits_are_not_turned_into_cycles(self):
        self.assertNotIn("cycle", (self.row("claude")["windows"] or [{}])[0])


if __name__ == "__main__":
    unittest.main()
