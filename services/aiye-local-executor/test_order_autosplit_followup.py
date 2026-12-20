"""Auto-split of an oversized ORDER must end in work (owner 2026-12-09, claim.9846197682ac: 'да, чини').

Before: the order went to a planner; a PROPOSED plan waited forever for a manual `plan accept` (29 of 42 plans), and a failed
planner left the order dead without an author (3 of 5 diverted orders). Now a plan the hub made FROM an order is accepted by
the hub (the caller already ordered the work), and a failed planner hands the order back to one ordinary author.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline
import plan

GOAL = "Add a --version flag to the sample CLI and cover it with one test, with review"
PLAN = {"moves": [
    {"id": "m1", "title": "implement", "prompt": "add the flag", "role": "implement", "produces": "branch"},
    {"id": "m2", "title": "assemble", "prompt": "verify everything", "role": "review", "depends_on": ["m1"], "produces": "text"}]}


class AutoSplit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.submitted = []

    def tearDown(self):
        self.tmp.cleanup()

    def submit(self, root, spec):
        jid = f"jx-{len(self.submitted) + 1:012x}"
        self.submitted.append((jid, spec))
        return jid

    def big_order(self):
        return {"goal": GOAL, "repo": r"C:\repo", "ref": "main", "author": {"prompt": "x" * 7000}, "auto_plan_if_oversized": True,
                "ticket": "T-1", "client": "chatgpt:Helm"}

    def diverted(self):
        rec = pipeline.create_order(self.root, self.big_order(), self.submit, lambda r, j: {})
        self.assertTrue(rec.get("diverted_to_plan"), rec)
        return rec, plan._load(self.root, rec["plan_id"])

    def test_diverted_plan_remembers_its_order(self):
        rec, p = self.diverted()
        self.assertEqual(p["auto_accept"], rec["order_id"])
        self.assertEqual(p["fallback_order"]["author"]["prompt"], "x" * 7000)

    def test_proposed_plan_from_an_order_is_accepted_by_the_hub(self):
        rec, p = self.diverted()
        moves, errors = plan.validate_moves(PLAN, True)
        self.assertEqual(errors, [])
        p.update(state="PROPOSED", moves=moves)
        plan._save(self.root, p)
        out = plan.follow_up(self.root, p["plan_id"], self.submit, lambda order: {"order_id": "od-unused"})
        self.assertEqual(out["state"], "ACCEPTED")
        self.assertTrue(out["accepted_by"].startswith("hub: order "))
        self.assertEqual(set(out["jobs"]), {"m1", "m2"})

    def test_failed_planner_hands_the_order_back_to_one_author(self):
        rec, p = self.diverted()
        p.update(state="PLAN_INVALID", errors=["the planner job ended FAILED"])
        plan._save(self.root, p)
        seen = []

        def reorder(order):
            seen.append(order)
            return {"order_id": "od-abcdefabcdef"}
        out = plan.follow_up(self.root, p["plan_id"], self.submit, reorder)
        self.assertEqual(out["fallback_order_id"], "od-abcdefabcdef")
        self.assertIs(seen[0]["auto_plan_if_oversized"], False)
        self.assertEqual(seen[0]["idempotency_key"], f"plan-fallback:{rec['order_id']}")
        order_rec = json.loads((self.root / "orders" / f"{rec['order_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(order_rec["fallback_order_id"], "od-abcdefabcdef")
        again = plan.follow_up(self.root, p["plan_id"], self.submit, reorder)       # once only
        self.assertEqual((len(seen), again["fallback_order_id"]), (1, "od-abcdefabcdef"))

    def test_fallback_order_really_runs_an_author(self):
        rec, p = self.diverted()
        p.update(state="PLAN_INVALID", errors=["the planner job ended FAILED"])
        plan._save(self.root, p)
        reorder = lambda order: pipeline.create_order(self.root, order, self.submit, lambda r, j: {})
        out = plan.follow_up(self.root, p["plan_id"], self.submit, reorder)
        new = json.loads((self.root / "orders" / f"{out['fallback_order_id']}.json").read_text(encoding="utf-8"))
        self.assertFalse(new.get("diverted_to_plan"))
        self.assertTrue(new["jobs"]["author"])

    def test_sweep_finds_only_order_plans_that_need_the_hub(self):
        rec, p = self.diverted()
        self.assertEqual(plan.pending_follow_ups(self.root), [])                 # still PLANNING
        p.update(state="PLAN_INVALID")
        plan._save(self.root, p)
        own = plan.create_plan(self.root, {"goal": GOAL}, self.submit, ValueError)
        own.update(state="PLAN_INVALID")
        plan._save(self.root, own)
        self.assertEqual(plan.pending_follow_ups(self.root), [p["plan_id"]])
        plan.follow_up(self.root, p["plan_id"], self.submit, lambda o: {"order_id": "od-abcdefabcdef"})
        self.assertEqual(plan.pending_follow_ups(self.root), [])

    def test_plans_made_by_callers_still_wait_for_the_owner(self):
        p = plan.create_plan(self.root, {"goal": GOAL, "repo": r"C:\repo"}, self.submit, ValueError)
        moves, _ = plan.validate_moves(PLAN, True)
        p.update(state="PROPOSED", moves=moves)
        plan._save(self.root, p)
        self.assertEqual(plan.follow_up(self.root, p["plan_id"], self.submit, lambda o: {})["state"], "PROPOSED")


if __name__ == "__main__":
    unittest.main()


class NoShortClocks(unittest.TestCase):
    """Owner 2026-12-09: MiniMax jobs run 4-5 hours and up to a day; 45-minute loop clocks killed accepted chains."""

    def test_loop_clocks_allow_a_day_of_work(self):
        import hub_plan_loop
        import loop_engine
        self.assertGreaterEqual(hub_plan_loop.MAX_TOTAL_SECONDS, 24 * 3600)
        self.assertGreaterEqual(loop_engine.STRICT_SECONDS, 24 * 3600)


class SizeByWorkNotText(unittest.TestCase):
    """Owner 2026-12-09 ('Да, как предлагаешь'): a long text is not big work. At intake an order goes to the planner only on
    the caller's explicit auto_plan_if_oversized or a hard unit_size (xlarge); real size is caught by salvage while it runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def long_text(self, **author):
        return {"goal": GOAL + " " + "g" * 1600, "scenarios": [f"s{i}" for i in range(16)],
                "author": {"prompt": "x" * 9000, "unit_size": "large", **author}}

    def test_long_text_alone_stays_one_order_and_the_signals_remain_hints(self):
        import toobig
        est = toobig.estimate_order_size(self.long_text())
        self.assertFalse(est["oversized"])
        self.assertIn("prompt_chars", est["signals"])
        self.assertFalse(toobig.should_auto_plan_order(self.root, self.long_text(), est))

    def test_xlarge_unit_goes_to_the_planner(self):
        import toobig
        order = self.long_text(unit_size="xlarge")
        est = toobig.estimate_order_size(order)
        self.assertTrue(est["oversized"])
        self.assertTrue(toobig.should_auto_plan_order(self.root, order, est))

    def test_explicit_flag_splits_even_a_short_order(self):
        import toobig
        order = {"goal": GOAL, "author": {"prompt": "short"}, "auto_plan_if_oversized": True}
        self.assertTrue(toobig.should_auto_plan_order(self.root, order, toobig.estimate_order_size(order)))
