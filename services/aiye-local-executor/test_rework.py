"""Reviewer verdicts feed the author's profile; forecasts count on rework instead of assuming a clean first pass."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import executor as ex
import jobstats
import pipeline
import plan
import rework
import verdicts


class VerdictParsingTests(unittest.TestCase):
    def test_the_phrases_reviewers_really_wrote_are_understood(self):
        self.assertEqual(verdicts.parse_verdict("**PASS.** Diff меняет только три файла."), "accepted")
        self.assertEqual(verdicts.parse_verdict("**FAIL - нужны две правки checkers.**\n1. ..."), "rework")
        self.assertEqual(verdicts.parse_verdict("**Вердикт: требуется доработка.** Diff коммита затрагивает четыре файла"), "rework")
        self.assertEqual(verdicts.parse_verdict("work done\nREVIEW_VERDICT: PASS"), "accepted")
        self.assertEqual(verdicts.parse_verdict("lots of text\nREVIEW_VERDICT: FAIL"), "rework")

    def test_the_last_verdict_wins_and_unclear_text_is_none(self):
        self.assertEqual(verdicts.parse_verdict("first I thought **PASS** but then\n**FAIL - the tests are tautological**"), "rework")
        self.assertIsNone(verdicts.parse_verdict("Looks fine to me, a few questions remain."))
        self.assertIsNone(verdicts.parse_verdict(""))
        self.assertIsNone(verdicts.parse_verdict("the tests PASS locally"))                # a bare word is not a verdict


class ReworkMathTests(unittest.TestCase):
    def rows(self, rework_rate, rated):
        return [{"agent": "codex2", "model": "gpt-6-sol", "role": "implement", "experiment": False, "rated": rated, "rework_rate": rework_rate,
                 "median_seconds": 600}]

    def test_no_evidence_uses_the_prior_and_says_so(self):
        fp = rework.first_pass([], "codex2", "gpt-6-sol", "implement")
        self.assertEqual((fp["p"], fp["n"]), (0.70, 0))
        self.assertIn("prior", fp["basis"])

    def test_a_few_bad_results_pull_the_odds_down_but_are_not_taken_at_face_value(self):
        fp = rework.first_pass(self.rows(1.0, 2), "codex2", "gpt-6-sol", "implement")      # 0% observed in 2 jobs
        self.assertGreater(fp["p"], 0.3)
        self.assertLess(fp["p"], 0.70)
        many = rework.first_pass(self.rows(1.0, 40), "codex2", "gpt-6-sol", "implement")   # 0% in 40 jobs is believed
        self.assertLess(many["p"], 0.15)

    def test_expected_time_counts_the_fix_and_review_cycles(self):
        sure = rework.expected(600, 1.0, 240)
        self.assertEqual((sure["optimistic"], sure["expected"]), (840, 840))
        flaky = rework.expected(600, 0.5, 240)                                             # one extra cycle on average
        self.assertEqual(flaky["cycles"], 1.0)
        self.assertEqual(flaky["expected"], 840 + (300 + 240))
        self.assertGreater(flaky["pessimistic"], flaky["expected"])
        hopeless = rework.expected(600, 0.05, 240)
        self.assertGreater(hopeless["pessimistic"], hopeless["expected"])                   # the worst case is never below the expectation
        self.assertLessEqual(rework.expected(600, 0.01, 240)["cycles"], rework.MAX_CYCLES)   # a hopeless model does not give an infinite forecast


class ForecastTests(ExecBase):
    def test_a_plan_forecast_is_longer_than_the_everything_works_number_when_the_estimator_knows_about_rework(self):
        moves, _ = plan.validate_moves({"moves": [{"id": "a", "prompt": "x", "role": "implement"}, {"id": "b", "prompt": "y", "role": "review", "depends_on": ["a"]}]}, False)
        est = lambda m: {"agent": "codex2", "seconds": 600, "basis": "median", "budget_state": "green", "p_first_pass": 0.5,
                         "optimistic_seconds": 840, "expected_seconds": 1380, "pessimistic_seconds": 1920}
        f = plan.forecast(moves, est, parallel=2, urgency="now", deliver_by=None)
        self.assertGreater(f["estimated_seconds"], f["optimistic_seconds"])
        self.assertTrue(any("counts on rework" in w for w in f["warnings"]))

    def test_an_order_carries_a_forecast_with_rework(self):
        repo = self.init_repo()
        est = lambda m: {"agent": "codex2", "seconds": 600, "p_first_pass": 0.5, "p_basis": "test", "optimistic_seconds": 840, "expected_seconds": 1380, "pessimistic_seconds": 1920}
        rec = pipeline.create_order(self.root, {"goal": "Make the sample project print its version and cover it with one test", "repo": str(repo),
                                                "author": {"prompt": "do it", "agent": "codex"}, "review": {"prompt": "review it"}},
                                    lambda root, spec: ex.submit(root, spec), lambda root, jid: ex.json_read(ex.job_dir(root, jid) / "spec.json"), estimate=est)
        f = rec["forecast"]
        self.assertEqual((f["optimistic_seconds"], f["expected_seconds"], f["pessimistic_seconds"]), (900, 1440, 1980))      # + 60 s of hub-run tests
        self.assertIn("rework", f["note"])

    def test_a_reviewers_verdict_becomes_the_authors_rating_unless_the_owner_rated_it(self):
        def job(jid, agent, role, after=None, state="SUCCEEDED", out=""):
            folder = ex.job_dir(self.root, jid)
            folder.mkdir(parents=True)
            spec = {"job_id": jid, "agent": agent, "model": "m", "role": role, "after": after, "kind": "code", "mode": "audit", "prompt": "x"}
            ex.json_write(folder / "spec.json", spec)
            ex.json_write(folder / "status.json", {"state": state})
            ex.json_write(folder / "receipt.json", {"state": state, "quality": None, "started_at": "2026-10-13T00:00:00+00:00", "ended_at": "2026-10-13T00:05:00+00:00"})
            (folder / "stdout.log").write_text(out, encoding="utf-8")
        job("jx-aaaaaaaaaaaa", "codex2", "implement")
        job("jx-bbbbbbbbbbbb", "codex", "review", after="jx-aaaaaaaaaaaa", out="**FAIL - the checker is wrong.**")
        job("jx-cccccccccccc", "opencode", "implement")
        job("jx-dddddddddddd", "codex", "review", after="jx-cccccccccccc", out="**PASS.**")
        job("jx-eeeeeeeeeeee", "cursor", "implement")
        job("jx-ffffffffffff", "codex", "review", after="jx-eeeeeeeeeeee", out="**FAIL**")
        ex.json_write(ex.job_dir(self.root, "jx-eeeeeeeeeeee") / "rating.json", {"verdict": "accepted"})          # the owner overrides the reviewer
        recs = {r["job_id"]: r for r in jobstats.load_records(self.root)}
        self.assertEqual((recs["jx-aaaaaaaaaaaa"]["rating"], recs["jx-aaaaaaaaaaaa"]["rated_by"]), ("rework", "review: codex/m"))
        self.assertEqual(recs["jx-cccccccccccc"]["rating"], "accepted")
        self.assertEqual((recs["jx-eeeeeeeeeeee"]["rating"], recs["jx-eeeeeeeeeeee"]["rated_by"]), ("accepted", "owner"))


class QualityCostTests(unittest.TestCase):
    def test_a_cheap_model_that_fails_first_time_is_not_cheaper(self):
        self.assertAlmostEqual(rework.quality_cost(10, 1.0), 10)
        self.assertGreater(rework.quality_cost(10, 0.4), 15)
        self.assertLess(rework.quality_cost(2.5, 0.7), rework.quality_cost(10, 0.4))
        self.assertLessEqual(rework.cycles_for(0.01), rework.MAX_CYCLES)


class CalibrationTests(unittest.TestCase):
    def rows(self, per_model):
        """per_model: [(model, rated, rework_rate)] all as role implement."""
        return [{"agent": "a", "model": m, "role": "implement", "experiment": False, "rated": n, "rework_rate": rr, "n": n,
                 "ok_rate": 1.0, "median_seconds": 300} for m, n, rr in per_model]

    def test_the_guessed_prior_holds_until_enough_reviews_then_the_pooled_rate_takes_over(self):
        few = self.rows([("m1", 10, 0.5), ("m2", 10, 0.5)])                 # 20 reviewed < 30
        self.assertEqual(rework.prior_for(few, "implement")[0], rework.PRIOR_PASS["implement"])
        many = self.rows([("m1", 20, 0.5), ("m2", 20, 0.5)])                # 40 reviewed, pooled first pass 50%
        prior, how = rework.prior_for(many, "implement")
        self.assertEqual(prior, 0.5)
        self.assertIn("calibrated from 40", how)
        lo = rework.prior_for(self.rows([("m1", 40, 1.0)]), "implement")[0]
        self.assertEqual(lo, rework.CALIBRATE_CLAMP[0])                      # never below the clamp: one bad model does not condemn every newcomer
        fp = rework.first_pass(many, "a", "newcomer", "implement")
        self.assertEqual((fp["p"], fp["n"]), (0.5, 0))
        self.assertIn("calibrated", fp["basis"])


class ProjectForecastTests(unittest.TestCase):
    def rec(self, ticket, role, seconds, rating=None, agent="a", model="m"):
        return {"job_id": "x", "agent": agent, "model": model, "role": role, "ticket": ticket, "seconds": seconds, "rating": rating,
                "experiment": False, "state": "SUCCEEDED", "quality": "OK", "fail_cats": []}

    def test_range_not_a_single_date_and_rework_makes_it_longer(self):
        recs = [self.rec("HUB-A-01", "implement", 300, "accepted"), self.rec("HUB-A-01", "implement", 300, "rework"),
                self.rec("HUB-A-01", "review", 100), self.rec("OTHER-01", "implement", 9000, "accepted")]
        out = rework.project_forecast(recs, [], remaining=10, prefix="HUB", parallel=2)
        h = out["seconds"]
        self.assertLess(h["optimistic"], h["expected"])
        self.assertLess(h["expected"], h["pessimistic"])
        self.assertEqual(out["scope"], "HUB")
        self.assertIn("median 300s of 2 author job(s)", out["basis"])          # the OTHER-01 job is not part of the project
        more = rework.project_forecast(recs, [], remaining=20, prefix="HUB", parallel=2)
        self.assertAlmostEqual(more["seconds"]["expected"], 2 * h["expected"], delta=2)
        slower = rework.project_forecast(recs, [], remaining=10, prefix="HUB", parallel=1)
        self.assertAlmostEqual(slower["seconds"]["expected"], 2 * h["expected"], delta=2)

    def test_measured_cross_check_needs_five_accepted_results(self):
        recs = [self.rec("HUB-A-01", "implement", 200, "accepted") for _ in range(5)]
        out = rework.project_forecast(recs, [], remaining=5, prefix="HUB")
        self.assertEqual(out["measured_cross_check"]["accepted"], 5)
        self.assertIsNone(rework.project_forecast(recs[:3], [], remaining=5, prefix="HUB")["measured_cross_check"])

    def test_no_history_still_answers_with_a_stated_assumption(self):
        out = rework.project_forecast([], [], remaining=3)
        self.assertIn("no history", out["basis"])
        self.assertEqual(rework.project_forecast([], [], remaining=0)["seconds"]["expected"], 0)

    def test_open_items_are_counted_without_the_done_ones(self):
        md = "\n".join(["1. **DONE 2026-10-13 thing**", "2. open one", "12b. open two", "3. ~~old~~", "- bullet is not numbered",
                        "4. CLOSED: x", "5. another open"])
        self.assertEqual(rework.count_open_items(md), 3)


class FailCategoryTests(ExecBase):
    def test_a_fail_review_is_classified_and_the_authors_weak_spots_show_in_stats_and_basis(self):
        import verdicts
        self.assertEqual(verdicts.categorize("looks odd")[0], "other")
        self.assertIn("checker_too_weak", verdicts.categorize("**FAIL**: the checker is too weak and does not verify the output"))
        self.assertIn("missing_requirement", verdicts.categorize("FAIL: не реализован второй пункт"))
        self.assertNotIn("wrong_behavior", verdicts.categorize("**FAIL** only the verdict word"))
        def job(jid, agent, role, after=None, out=""):
            folder = ex.job_dir(self.root, jid)
            folder.mkdir(parents=True)
            ex.json_write(folder / "spec.json", {"job_id": jid, "agent": agent, "model": "m", "role": role, "after": after, "kind": "code", "mode": "audit",
                                                 "prompt": "x", "created_at": "2026-10-13T00:00:00+00:00"})
            ex.json_write(folder / "status.json", {"state": "SUCCEEDED"})
            ex.json_write(folder / "receipt.json", {"state": "SUCCEEDED", "quality": None, "started_at": "2026-10-13T00:00:00+00:00", "ended_at": "2026-10-13T00:05:00+00:00"})
            (folder / "stdout.log").write_text(out, encoding="utf-8")
        job("jx-aaaaaaaaaaaa", "codex2", "implement")
        job("jx-bbbbbbbbbbbb", "codex", "review", after="jx-aaaaaaaaaaaa", out="**FAIL** - the test is too weak and a requirement is missing.")
        job("jx-cccccccccccc", "codex2", "implement")
        job("jx-dddddddddddd", "codex", "review", after="jx-cccccccccccc", out="**FAIL** - the checker is too weak, it does not verify anything.")
        rows = jobstats.summarize(jobstats.load_records(self.root))
        mine = next(r for r in rows if r["agent"] == "codex2")
        self.assertEqual(mine["weak_spots"][0], "checker_too_weak")
        self.assertEqual(mine["fail_categories"]["checker_too_weak"], 2)
        fp = rework.first_pass(rows, "codex2", "m", "implement")
        self.assertIn("usually fails on: checker_too_weak", fp["basis"])


if __name__ == "__main__":
    unittest.main()
