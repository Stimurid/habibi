"""Plans and orders view for the dashboard."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
import shutil
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plans_view as pv


class PlansViewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / f".plans-view-test-{uuid.uuid4().hex}"
        self.root.mkdir()

    def tearDown(self):
        if self.root.resolve().parent == Path(__file__).resolve().parent:
            shutil.rmtree(self.root)

    def _write(self, folder, identifier, record):
        path = self.root / folder / f"{identifier}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")

    def _job(self, job_id, state, evidence=None):
        folder = self.root / "jobs" / job_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "status.json").write_text(json.dumps({"state": state}), encoding="utf-8")
        (folder / "receipt.json").write_text(
            json.dumps({"outcome": {"evidence": evidence}}), encoding="utf-8")

    def _plan(self, identifier="pl-abc123def456", state="PROPOSED", jobs=None):
        rec = {"schema": "AIYE_PLAN_v0.1", "plan_id": identifier, "state": state,
               "created_at": "2026-10-13T10:00:00+00:00", "goal": "A goal", "ticket": "P-1",
               "moves": [
                   {"id": "m1", "title": "First", "role": "implement", "depends_on": [], "produces": "text"},
                   {"id": "m2", "title": "Second", "role": "analyze", "depends_on": ["m1"], "produces": "text"}],
               "forecast": {"critical_path_seconds": 3600},
               "steps": {}, "jobs": jobs or {}, "errors": [], "planner_job": None}
        self._write("plans", identifier, rec)
        return rec

    def _order(self, identifier="od-abc123def456", verdict="STALE"):
        rec = {"schema": "AIYE_ORDER_v0.1", "order_id": identifier,
               "created_at": "2026-10-13T11:00:00+00:00", "ticket": "O-1",
               "repo": None, "outcome": None, "publish": {"mode": "none"},
               "jobs": {"author": "jx-author"}, "verdict": verdict}
        self._write("orders", identifier, rec)

    def test_empty(self):
        self.assertEqual(pv.view(self.root), {"rows": [], "total": 0, "pending": 0})

    def test_view_does_not_create_orders_dir(self):
        self.assertFalse((self.root / "orders").exists())
        self.assertEqual(pv.view(self.root), {"rows": [], "total": 0, "pending": 0})
        self.assertFalse((self.root / "orders").exists())

    def test_proposed_plan_waits_for_owner(self):
        self._plan()
        result = pv.view(self.root)
        row = result["rows"][0]
        self.assertEqual((row["moves_done"], row["moves_total"]), (0, 2))
        self.assertEqual(row["forecast_min"], 60)
        self.assertTrue(row["needs_decision"])
        self.assertEqual(result["pending"], 1)

    def test_accepted_plan_uses_live_job_steps_and_verdict(self):
        self._plan(state="ACCEPTED", jobs={"m1": "jx-one", "m2": "jx-two"})
        self._job("jx-one", "SUCCEEDED")
        self._job("jx-two", "RUNNING")
        running = pv.view(self.root)["rows"][0]
        self.assertEqual((running["moves_done"], running["moves_total"]), (1, 2))
        self.assertEqual(running["label"], pv._plan_label("RUNNING"))
        self.assertFalse(running["needs_decision"])

        self._job("jx-two", "SUCCEEDED")
        finished = pv.view(self.root)
        row = finished["rows"][0]
        self.assertEqual((row["moves_done"], row["moves_total"]), (2, 2))
        self.assertEqual(row["label"], pv._plan_label("READY_FOR_HUMAN_ACCEPTANCE"))
        self.assertTrue(row["needs_decision"])
        self.assertEqual(finished["pending"], 1)

    def test_order_uses_computed_verdict_and_step_progress(self):
        self._order(verdict="READY_FOR_HUMAN_ACCEPTANCE")
        self._job("jx-author", "RUNNING")
        running = pv.view(self.root)["rows"][0]
        self.assertEqual(running["label"], pv._order_label("RUNNING"))
        self.assertEqual((running["moves_done"], running["moves_total"]), (0, 1))
        self.assertFalse(running["needs_decision"])

        self._job("jx-author", "SUCCEEDED", "COMMITTED_BY_HUB")
        ready = pv.view(self.root)
        row = ready["rows"][0]
        self.assertEqual(row["label"], pv._order_label("READY_FOR_HUMAN_ACCEPTANCE"))
        self.assertEqual((row["moves_done"], row["moves_total"]), (1, 1))
        self.assertTrue(row["needs_decision"])
        self.assertEqual(ready["pending"], 1)

    def test_order_failure_uses_computed_attention(self):
        self._order(verdict="RUNNING")
        self._job("jx-author", "FAILED")
        row = pv.view(self.root)["rows"][0]
        self.assertEqual(row["label"], pv._order_label("AUTHOR_FAILED"))
        self.assertTrue(row["needs_decision"])

    def test_wrong_shaped_records_are_skipped_without_breaking_valid_rows(self):
        self._plan()
        self._write("plans", "pl-badshape", [])
        self._write("plans", "pl-nullsteps", {"plan_id": "pl-nullsteps", "steps": None})
        self._write("plans", "pl-badforecast", {"plan_id": "pl-badforecast", "forecast": []})
        self._write("orders", "od-badshape", [])
        self._write("orders", "od-nullsteps", {"order_id": "od-nullsteps", "steps": None})
        (self.root / "plans" / "pl-broken.json").write_text("not json{", encoding="utf-8")
        result = pv.view(self.root)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["rows"][0]["plan_id"], "pl-abc123def456")

    def test_sorts_and_limits_rows(self):
        for i in range(10):
            identifier = f"pl-{i:012x}"
            rec = self._plan(identifier)
            rec["created_at"] = f"2026-10-13T{10+i:02d}:00:00+00:00"
            self._write("plans", identifier, rec)
        result = pv.view(self.root)
        self.assertEqual((len(result["rows"]), result["total"], result["pending"]), (6, 10, 10))
        self.assertEqual(result["rows"][0]["plan_id"], "pl-000000000009")

    def test_pending_counts_beyond_display_limit(self):
        # Six recent accepted plans fill the panel; an older PROPOSED must still
        # count as pending even though it is cut from the shown rows.
        for i in range(6):
            identifier = f"pl-{i:012x}"
            rec = self._plan(identifier, state="ACCEPTED",
                             jobs={"m1": f"jx-m1-{i}", "m2": f"jx-m2-{i}"})
            rec["created_at"] = f"2026-10-13T{12+i:02d}:00:00+00:00"
            self._write("plans", identifier, rec)
            self._job(f"jx-m1-{i}", "RUNNING")
            self._job(f"jx-m2-{i}", "QUEUED")
        old = self._plan("pl-000000000099", state="PROPOSED")
        old["created_at"] = "2026-10-13T01:00:00+00:00"
        self._write("plans", "pl-000000000099", old)
        result = pv.view(self.root)
        self.assertEqual(len(result["rows"]), 6)
        self.assertEqual(result["total"], 7)
        self.assertTrue(all(not r["needs_decision"] for r in result["rows"]))
        self.assertEqual(result["pending"], 1)

    def test_settled_order_is_worked_out_again_on_file_change_or_after_a_day_only(self):
        # owner 2026-12-25: nothing about a finished order changes by itself: no 8-minute re-check, one a day at most
        self._order(verdict="READY_FOR_HUMAN_ACCEPTANCE")
        self._job("jx-author", "SUCCEEDED", "COMMITTED_BY_HUB")
        first = pv.view(self.root)["rows"][0]
        self.assertEqual(len(pv._ORDER_ROWS[str(self.root)]), 1, "an old order with only finished steps is remembered")
        self._job("jx-author", "RUNNING")                       # the job file moves, the order file does not
        for _ in range(60):                                      # far more passes than the old 20-snapshot re-check
            self.assertEqual(pv.view(self.root)["rows"][0]["label"], first["label"])
        real = pv.time.time
        try:
            pv.time.time = lambda: real() + pv.RECHECK_SECONDS + 5
            self.assertEqual(pv.view(self.root)["rows"][0]["label"], pv._order_label("RUNNING"))
        finally:
            pv.time.time = real

    def test_settled_order_file_change_is_seen_at_once(self):
        self._order(verdict="READY_FOR_HUMAN_ACCEPTANCE")
        self._job("jx-author", "SUCCEEDED", "COMMITTED_BY_HUB")
        self.assertEqual(pv.view(self.root)["rows"][0]["ticket"], "O-1")
        path = self.root / "orders" / "od-abc123def456.json"
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["ticket"] = "O-2-changed"
        path.write_text(json.dumps(rec), encoding="utf-8")
        self.assertEqual(pv.view(self.root)["rows"][0]["ticket"], "O-2-changed")


if __name__ == "__main__":
    unittest.main()
