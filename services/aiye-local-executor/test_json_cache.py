"""json_cache: a file is parsed once until it changes, callers never share a result, snapshot() looks at each file once (2026-12-25)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import direct_usage
import executor as ex
import json_cache
import pipeline
import plans_view


class JsonCache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "a.json"

    def put(self, value, path=None, age=60):
        path = path or self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        os.utime(path, (time.time() - age,) * 2)

    def parses(self):
        return mock.patch.object(json_cache.json, "loads", side_effect=json.loads)

    def test_unchanged_file_is_parsed_once_and_results_are_not_shared(self):
        self.put({"a": [1]})
        with self.parses() as loads:
            first = ex.json_read(self.path)
            first["a"].append(2)
            self.assertEqual(ex.json_read(self.path), {"a": [1]})
            ex.json_read(self.path)["a"].clear()
            self.assertEqual(ex.json_read(self.path), {"a": [1]})
        self.assertEqual(loads.call_count, 1)

    def test_replaced_file_with_the_same_size_and_time_is_read_again(self):
        self.put({"a": 1})
        self.assertEqual(ex.json_read(self.path), {"a": 1})
        st = os.stat(self.path)
        other = self.root / "b.tmp"
        self.put({"a": 2}, other)
        os.utime(other, ns=(st.st_mtime_ns, st.st_mtime_ns))
        os.replace(other, self.path)
        self.assertEqual(ex.json_read(self.path), {"a": 2})

    def test_file_written_just_now_is_not_remembered(self):
        self.put({"a": 1}, age=0)
        with self.parses() as loads:
            ex.json_read(self.path)
            ex.json_read(self.path)
        self.assertEqual(loads.call_count, 2)

    def test_missing_broken_and_bom_files_behave_as_before(self):
        self.assertEqual(ex.json_read_safe(self.path, {"d": 1}), {"d": 1})
        with self.assertRaises(FileNotFoundError):
            ex.json_read(self.path)
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            ex.json_read(self.path)
        for encoding in ("utf-8-sig", "utf-16"):
            self.path.write_text('{"я": 1}', encoding=encoding)
            self.assertEqual(ex.json_read(self.path), {"я": 1})
        self.path.unlink()
        self.assertIsNone(ex.json_read_safe(self.path))

    def test_memory_is_bounded(self):
        with mock.patch.object(json_cache, "MAX_TOTAL_BYTES", 5000), mock.patch.object(json_cache, "_entries", {}), \
                mock.patch.object(json_cache, "_total", 0):
            for i in range(30):
                self.put({"x": "y" * 500}, self.root / f"{i}.json")
                ex.json_read(self.root / f"{i}.json")
            self.assertLessEqual(json_cache._total, 5000)
            self.assertEqual(json_cache._total, sum(len(e[1]) for e in json_cache._entries.values()))
            self.assertIn(("json", str(self.root / "29.json")), json_cache._entries)

    def test_snapshot_looks_once_and_the_next_one_sees_changes(self):
        self.put({"a": 1})
        gone = self.root / "gone.json"
        with mock.patch.object(json_cache.os, "stat", side_effect=os.stat) as stat:
            with json_cache.snapshot():
                for _ in range(3):
                    self.assertEqual(ex.json_read(self.path), {"a": 1})
                    self.assertIsNone(ex.json_read_safe(gone))
        self.assertEqual(stat.call_count, 2)
        self.put({"a": 2})
        self.put({"new": 1}, gone)
        with json_cache.snapshot():
            self.assertEqual((ex.json_read(self.path), ex.json_read(gone)), ({"a": 2}, {"new": 1}))

    # ---- users of the cache

    def test_one_scheduler_pass_reads_each_waiting_status_once(self):
        for i in range(3):
            self.put({"state": "SUCCEEDED"}, self.root / "jobs" / f"jx-{i}" / "status.json")
        self.put({"state": "RUNNING", "supervisor_pid": 999}, self.root / "jobs" / "jx-9" / "status.json")
        self.put({"agent": "codex"}, self.root / "jobs" / "jx-9" / "spec.json")
        read = []
        real = ex.json_read_safe
        with mock.patch.object(ex, "json_read_safe", side_effect=lambda p, d=None: read.append(Path(p)) or real(p, d)), \
                mock.patch.object(ex, "pid_alive", return_value=True):
            ex.schedule(self.root, {})
            self.assertEqual(sum(p.name == "status.json" and p.parent.name == "jx-1" for p in read), 1)
            seen = {"jx-9": {"state": "RUNNING", "supervisor_pid": 999}, "jx-1": {"state": "SUCCEEDED"}}
            self.assertEqual(ex.foreign_running(self.root, set(), seen), ex.foreign_running(self.root, set()))
            self.assertEqual(ex.foreign_running(self.root, set(), seen), [{"agent": "codex"}])

    def order(self, oid, days, state="SUCCEEDED"):
        jid = "jx-" + oid[3:]
        created = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        self.put({"order_id": oid, "ticket": "T", "repo": "r", "outcome": "o", "publish": None, "created_at": created,
                  "jobs": {"author": jid}}, self.root / "orders" / f"{oid}.json")
        self.put({"state": state}, self.root / "jobs" / jid / "status.json")
        self.put({}, self.root / "jobs" / jid / "receipt.json")
        return self.root / "jobs" / jid / "status.json"

    def test_old_finished_orders_are_worked_out_once_the_rest_every_time(self):
        # owner 2026-12-25: a finished order is worked out again only when its file changes or a day has passed
        old, new, open_ = "od-" + "a" * 12, "od-" + "b" * 12, "od-" + "c" * 12
        old_status = self.order(old, 10)
        self.order(new, 0)
        self.order(open_, 10, "RUNNING")
        first = plans_view.view(self.root)
        calls = []
        real = pipeline.order_status
        with mock.patch.object(pipeline, "order_status", side_effect=lambda r, o, f: calls.append(o) or real(r, o, f)):
            for _ in range(20):
                self.assertEqual(plans_view.view(self.root), first)
            self.assertEqual((calls.count(old), calls.count(new), calls.count(open_)), (0, 20, 20))
            self.put({"state": "RUNNING"}, old_status)
            labels = [next(r["label"] for r in plans_view.view(self.root)["rows"] if r["order_id"] == old) for _ in range(20)]
            self.assertEqual(calls.count(old), 0)
            self.assertEqual(labels[-1], next(r["label"] for r in first["rows"] if r["order_id"] == old))
            real_time = plans_view.time.time
            try:
                plans_view.time.time = lambda: real_time() + plans_view.RECHECK_SECONDS + 5
                after_a_day = next(r["label"] for r in plans_view.view(self.root)["rows"] if r["order_id"] == old)
            finally:
                plans_view.time.time = real_time
        self.assertNotEqual(after_a_day, next(r["label"] for r in first["rows"] if r["order_id"] == old))
        (self.root / "orders" / f"{old}.json").unlink()
        self.assertEqual(plans_view.view(self.root)["total"], 2)

    def test_backfill_reads_the_ledger_once_per_provider(self):
        from aorus_llm import budget
        rows = [{"job": f"jx-{i}", "agent": "codex", "input": 1, "output": 1} for i in (1, 2, 3, 3)]
        (self.root / "direct_usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        with mock.patch.object(budget, "BUDGET_DIR", self.root / "budget"):
            self.assertEqual(direct_usage.backfill(self.root)["ledger"], 3)
            with mock.patch.object(budget, "events", side_effect=budget.events) as events:
                self.assertEqual(direct_usage.backfill(self.root)["ledger"], 0)
            self.assertEqual(events.call_count, 1)


if __name__ == "__main__":
    unittest.main()
