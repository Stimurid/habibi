"""HUB-FORECAST-GATE-001: a weak-first-pass auto author is moved to the cheapest-per-ACCEPTED-result stronger
candidate; an explicit author is only advised. Synthetic job stats (no real agent runs)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import executor as ex  # noqa: E402
import jobstats  # noqa: E402
import pipeline  # noqa: E402

GOAL = "Make the sample project print its version and cover it with one test"
WEAK_AGENT, WEAK_MODEL = "opencode", "minimax/MiniMax-M3.1-Flash"   # not one of the forecast_gate candidates


def est(agent, model):
    return lambda move: {"agent": agent, "model": model, "seconds": 300}


class ForecastGateTests(ExecBase):
    def rated(self, agent, model, role, verdict, n):
        for _ in range(n):
            jid = ex.submit(self.root, self.spec(agent=agent, model=model, role=role))
            f = ex.job_dir(self.root, jid)
            ex.json_write(f / "receipt.json", {"state": "SUCCEEDED", "quality": "OK",
                                                "started_at": "2026-10-11T10:00:00+00:00", "ended_at": "2026-10-11T10:01:00+00:00"})
            ex.json_write(f / "rating.json", {"verdict": verdict})

    def order(self, author_extra=None, estimate=None):
        repo = str(self.init_repo())
        author = {"prompt": "do it", "agent": "auto", **(author_extra or {})}
        return pipeline.create_order(self.root, {"goal": GOAL, "repo": repo, "author": author},
                                     lambda root, spec: ex.submit(root, spec),
                                     lambda root, jid: ex.json_read(ex.job_dir(root, jid) / "spec.json"),
                                     estimate=estimate)

    def advice_codes(self, spec):
        return [a["code"] for a in spec.get("advice") or []]

    def test_weak_auto_author_is_moved_to_the_cheapest_stronger_candidate(self):
        self.rated(WEAK_AGENT, WEAK_MODEL, "implement", "rework", 20)   # p = 3.5/25 = 0.14 < 0.15, n=20 >= 8
        rec = self.order(estimate=est(WEAK_AGENT, WEAK_MODEL))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        self.assertEqual((spec["agent"], spec["model"]), ("opencode", "minimax/MiniMax-M3"))   # the cheapest qualifying candidate
        self.assertIn("author_upgraded_by_forecast", self.advice_codes(spec))
        entry = next(a for a in spec["advice"] if a["code"] == "author_upgraded_by_forecast")
        self.assertTrue(entry["applied"])
        self.assertEqual(rec["forecast"]["forecast_gate"]["code"], "author_upgraded_by_forecast")

    def test_strong_history_is_left_alone(self):
        self.rated(WEAK_AGENT, WEAK_MODEL, "implement", "accepted", 20)
        rec = self.order(estimate=est(WEAK_AGENT, WEAK_MODEL))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        self.assertNotIn("author_upgraded_by_forecast", self.advice_codes(spec))
        self.assertIsNone(rec["forecast"].get("forecast_gate"))

    def test_insufficient_reviewed_jobs_keeps_the_choice(self):
        self.rated(WEAK_AGENT, WEAK_MODEL, "implement", "rework", 3)    # n=3 < min_reviewed=8: not enough evidence
        rec = self.order(estimate=est(WEAK_AGENT, WEAK_MODEL))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        self.assertNotIn("author_upgraded_by_forecast", self.advice_codes(spec))
        self.assertIsNone(rec["forecast"].get("forecast_gate"))

    def test_explicit_author_is_advised_but_never_overridden(self):
        self.rated(WEAK_AGENT, WEAK_MODEL, "implement", "rework", 20)
        rec = self.order(author_extra={"agent": WEAK_AGENT, "model": WEAK_MODEL}, estimate=est("codex", "gpt-6-luna"))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        self.assertEqual((spec["agent"], spec["model"]), (WEAK_AGENT, WEAK_MODEL))   # never moved: the pin is explicit
        entry = next(a for a in spec["advice"] if a["code"] == "author_upgraded_by_forecast")
        self.assertFalse(entry["applied"])
        self.assertEqual(entry["to"]["agent"], "opencode")

    def test_kill_switch_restores_the_plain_forecast(self):
        self.rated(WEAK_AGENT, WEAK_MODEL, "implement", "rework", 20)
        with mock.patch.dict(os.environ, {"AIYE_FORECAST_GATE": "off"}):
            rec = self.order(estimate=est(WEAK_AGENT, WEAK_MODEL))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        self.assertNotIn("author_upgraded_by_forecast", self.advice_codes(spec))
        self.assertIsNone(rec["forecast"].get("forecast_gate"))

    def test_text_only_orders_are_never_gated(self):
        self.rated(WEAK_AGENT, WEAK_MODEL, "implement", "rework", 20)
        rec = pipeline.create_order(self.root, {"goal": GOAL, "author": {"prompt": "write a poem", "agent": "auto"}},
                                    lambda root, spec: ex.submit(root, spec),
                                    lambda root, jid: ex.json_read(ex.job_dir(root, jid) / "spec.json"),
                                    estimate=est(WEAK_AGENT, WEAK_MODEL))
        spec = ex.json_read(ex.job_dir(self.root, rec["jobs"]["author"]) / "spec.json")
        self.assertNotIn("author_upgraded_by_forecast", self.advice_codes(spec))


class CostPerAcceptedDashboardTests(ExecBase):
    def test_outcomes_carry_cost_per_accepted(self):
        import dashboard
        jid = ex.submit(self.root, self.spec(agent="claude", model="sonnet", role="implement"))
        f = ex.job_dir(self.root, jid)
        ex.json_write(f / "receipt.json", {"state": "SUCCEEDED", "quality": "OK",
                                            "started_at": "2026-10-11T10:00:00+00:00", "ended_at": "2026-10-11T10:01:00+00:00"})
        ex.json_write(f / "rating.json", {"verdict": "accepted"})
        d = dashboard.data(self.root)
        row = next(r for r in d["outcomes"] if (r["agent"], r["model"]) == ("claude", "sonnet"))
        self.assertIn("cost_per_accepted", row)
        self.assertIsNotNone(row["cost_per_accepted"])
        self.assertIn("usd_per_mtok_accepted", row["cost_per_accepted"])


if __name__ == "__main__":
    unittest.main()
