"""The dashboard shows the Anthropic API row from the hub's own spend estimate, and RDC (tool calls, not model tokens) sits last and apart (owner 2026-10-15)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import dashboard
import spendcap


class DashboardAnthropicTests(ExecBase):
    seed_budget = False

    def rows(self):
        return {r["provider"]: r for r in dashboard.data(self.root)["limits"]}

    def test_without_a_cap_the_row_has_no_bar_and_says_why(self):
        r = self.rows()["anthropic_api"]
        self.assertFalse(r["windows"])
        self.assertIn("расход", r["note"])

    def test_with_a_cap_the_bar_is_the_spend_against_it_and_the_name_carries_the_rest_of_the_credit(self):
        spendcap.set_cap(self.root, "anthropic", 10, "test")
        spendcap.set_credit(self.root, "anthropic", 120, "2099-11-05T00:00:00+00:00")
        state = json.loads((self.root / spendcap.FILE).read_text(encoding="utf-8"))
        state["anthropic"]["spent_usd"] = 2.5
        (self.root / spendcap.FILE).write_text(json.dumps(state), encoding="utf-8")
        r = self.rows()["anthropic_api"]
        w = r["windows"][0]
        self.assertAlmostEqual(w["used_fraction"], 0.25)
        self.assertEqual((w["window_label"], w["state"], w["resets_at"]), ("$10", "green", "2099-11-05T00:00:00+00:00"))
        self.assertIn("ост. ≈ $117.5 из $120", r["name"])
        state["anthropic"]["spent_usd"] = 9.0
        (self.root / spendcap.FILE).write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.rows()["anthropic_api"]["windows"][0]["state"], "red")

    def test_an_expired_credit_is_named_expired_and_shows_no_remainder(self):
        spendcap.set_cap(self.root, "anthropic", 10, "test")
        spendcap.set_credit(self.root, "anthropic", 120, "2020-01-01T00:00:00+00:00")
        name = self.rows()["anthropic_api"]["name"]
        self.assertIn("кредит истёк", name)
        self.assertNotIn("ост.", name)

    def test_rdc_is_the_last_row_and_marked_separate(self):
        limits = dashboard.data(self.root)["limits"]
        self.assertEqual(limits[-1]["provider"], "rdc")
        self.assertEqual([r["provider"] for r in limits if r.get("separate")], ["rdc"])

    def test_api_bar_uses_configured_reserve(self):
        from unittest.mock import patch
        spendcap.set_cap(self.root, "anthropic", 10, "test")
        state = json.loads((self.root / spendcap.FILE).read_text(encoding="utf-8"))
        state["anthropic"]["spent_usd"] = 9.4
        (self.root / spendcap.FILE).write_text(json.dumps(state), encoding="utf-8")
        with patch.dict("os.environ", {"AIYE_RESERVE_TOP": "0.07"}):
            self.assertEqual(self.rows()["anthropic_api"]["windows"][0]["state"], "exhausted")
        with patch.dict("os.environ", {"AIYE_RESERVE_TOP": "0.02"}):
            self.assertEqual(self.rows()["anthropic_api"]["windows"][0]["state"], "red")


if __name__ == "__main__":
    unittest.main()
