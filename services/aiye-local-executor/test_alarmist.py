"""Alarmist: silent while fine, warn/bad by days and balance, registry on disk. Fictional data only."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alarmist as al  # noqa: E402

TODAY = date(2026, 12, 1)


def item(**kw):
    return {"id": "x", "name": "Тест", "kind": "domain", "due": "", "amount": None, "balance": None, "threshold": None, "lead_days": 7, **kw}


class Evaluate(unittest.TestCase):
    def test_silent_when_everything_is_fine(self):
        items = [item(id="a", due="2027-03-01", amount=100, balance=5000),
                 item(id="b", due="2026-12-20", lead_days=7),
                 item(id="c", balance=900, threshold=500)]
        self.assertEqual(al.evaluate(items, TODAY), [])

    def test_items_without_data_are_silent_but_counted(self):
        items = [item(id="a", status="needs_data"), item(id="b")]
        self.assertEqual(al.evaluate(items, TODAY), [])
        self.assertEqual(sum(al.needs_data(i) for i in items), 2)

    def test_warn_inside_lead_days(self):
        a = al.evaluate([item(due="2026-12-07")], TODAY)
        self.assertEqual((a[0]["severity"], a[0]["days_left"]), ("warn", 6))

    def test_bad_when_two_days_or_less_and_today_and_overdue(self):
        for due, days in (("2026-12-03", 2), ("2026-12-01", 0), ("2026-11-28", -3)):
            a = al.evaluate([item(due=due)], TODAY)
            self.assertEqual((a[0]["severity"], a[0]["days_left"]), ("bad", days), due)

    def test_bad_when_balance_below_payment(self):
        a = al.evaluate([item(due="2026-12-29", amount=950, balance=450.45)], TODAY)
        self.assertEqual(a[0]["severity"], "bad")
        self.assertIn("450.45", a[0]["text"])

    def test_warn_when_balance_below_threshold(self):
        a = al.evaluate([item(balance=40, threshold=100)], TODAY)
        self.assertEqual(a[0]["severity"], "warn")

    def test_worst_of_date_and_balance_wins(self):
        a = al.evaluate([item(due="2026-12-05", amount=500, balance=100)], TODAY)
        self.assertEqual(a[0]["severity"], "bad")

    def test_sorted_bad_first_then_nearest(self):
        items = [item(id="w", name="w", due="2026-12-06"), item(id="b2", name="b2", due="2026-12-02"), item(id="b1", name="b1", due="2026-11-30")]
        self.assertEqual([a["id"] for a in al.evaluate(items, TODAY)], ["b1", "b2", "w"])

    def test_bad_date_string_does_not_crash(self):
        self.assertEqual(al.evaluate([item(due="скоро")], TODAY), [])


class Disk(unittest.TestCase):
    def test_roundtrip_and_view(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(al.view(root, TODAY), {"alerts": [], "needs_data": 0})
            al.upsert(root, item(id="dom", due="2026-12-02"))
            al.upsert(root, item(id="dom", due="2026-12-03"))     # same id replaces
            al.upsert(root, item(id="nodata", status="needs_data"))
            v = al.view(root, TODAY)
            self.assertEqual((len(al.load(root)), len(v["alerts"]), v["needs_data"]), (2, 1, 1))

    def test_corrupt_file_gives_empty_view(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / al.FILE).write_text("{not json", encoding="utf-8")
            self.assertEqual(al.view(Path(d), TODAY), {"alerts": [], "needs_data": 0})


from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path before dashboard imports it)
import dashboard  # noqa: E402


class SnapshotField(ExecBase):
    seed_budget = False

    def test_field_present_and_empty_registry_gives_no_alerts(self):
        self.assertEqual(dashboard.data(self.root)["alarmist"], {"alerts": [], "needs_data": 0})

    def test_registry_alert_reaches_snapshot(self):
        al.upsert(self.root, item(id="d", due="2020-01-01"))
        a = dashboard.data(self.root)["alarmist"]
        self.assertEqual((len(a["alerts"]), a["alerts"][0]["severity"]), (1, "bad"))


if __name__ == "__main__":
    unittest.main()
