"""The panel's data is one shared snapshot: concurrent requests never start their own multi-second recomputation."""
import test_support  # noqa: F401  (hermetic env first, see test_support.py)
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402,F401  (puts aorus_llm on the path before dashboard imports it)
import dashboard as db  # noqa: E402


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        db._snap.update(at=0.0, data=None, busy=False, forced_at=0.0)
        self.calls = []

    def slow(self, seconds=0.4):
        def fake(root):
            self.calls.append(1)
            time.sleep(seconds)
            return {"n": len(self.calls)}
        return patch.object(db, "data", fake)

    def test_concurrent_first_requests_share_one_computation(self):
        got = []
        with self.slow():
            ts = [threading.Thread(target=lambda: got.append(db.data_cached(Path("."))[0]["n"])) for _ in range(8)]
            [t.start() for t in ts]
            [t.join(10) for t in ts]
        self.assertEqual((len(self.calls), got), (1, [1] * 8))

    def test_stale_snapshot_is_served_at_once_while_one_refresh_runs(self):
        with self.slow(0.5):
            db.data_cached(Path("."))                       # first snapshot
            db._snap["at"] -= 60                            # now it is a minute old
            t0 = time.monotonic()
            first, age = db.data_cached(Path("."))
            second, _ = db.data_cached(Path("."))
            fast = time.monotonic() - t0
            self.assertEqual((first["n"], second["n"]), (1, 1))
            self.assertGreaterEqual(age, 59)                # the age is reported, so the page can see it is not live
            self.assertLess(fast, 0.3)
            time.sleep(0.9)
            self.assertEqual(len(self.calls), 2)            # exactly one background refresh, not one per request
            self.assertEqual(db.data_cached(Path("."))[0]["n"], 2)

    def test_fresh_snapshot_is_reused_without_recomputing(self):
        with self.slow(0.05):
            db.data_cached(Path("."))
            db.data_cached(Path("."))
        self.assertEqual(len(self.calls), 1)

    def test_a_thread_that_cannot_start_does_not_freeze_the_snapshot_forever(self):
        """2026-10-18: busy was set before Thread.start(); a failed start left it set and the panel served a 37-hour-old snapshot."""
        with self.slow(0.05):
            db.data_cached(Path("."))
            db._snap["at"] -= 60
            with patch.object(db.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                self.assertEqual(db.data_cached(Path("."))[0]["n"], 1)   # stale answer, no crash
            self.assertFalse(db._snap["busy"])
            db.data_cached(Path("."))                                    # the next request may refresh again
            time.sleep(0.3)
            self.assertEqual(db.data_cached(Path("."))[0]["n"], 2)

    def test_a_refresh_stuck_for_minutes_is_declared_dead(self):
        with self.slow(0.05):
            db.data_cached(Path("."))
            db._snap.update(at=db._snap["at"] - 60, busy=True, busy_since=time.monotonic() - db.SNAP_REFRESH_DEADLINE - 1)
            db.data_cached(Path("."))
            time.sleep(0.3)
            self.assertEqual(db.data_cached(Path("."))[0]["n"], 2)

    def test_snapshot_is_kept_for_snap_max_age_not_recomputed_on_every_poll(self):
        """2026-12-02: with max_age 5 s the kiosk's 10 s poll recomputed data() (every job's files) nonstop, ~0.5 core."""
        self.assertEqual(db.SNAP_MAX_AGE_S, 25.0)
        with self.slow(0.05):
            db.data_cached(Path("."))
            db._snap["at"] -= 20                            # 20 s old: still served as is
            db.data_cached(Path("."))
            time.sleep(0.2)
            self.assertEqual(len(self.calls), 1)
            db._snap["at"] -= 6                             # 26 s old: one background refresh
            db.data_cached(Path("."))
            time.sleep(0.2)
            self.assertEqual(len(self.calls), 2)

    def test_owner_write_forces_the_next_poll_to_refresh(self):
        # the overlay lives OVERLAY_TTL_S; the real state must arrive before it expires, so a click makes the snapshot stale at once
        with self.slow(0.05):
            db.data_cached(Path("."))
            db.overlay_set(pin={"agents": ["x"]})
            db.data_cached(Path("."))
            time.sleep(0.2)
            self.assertEqual(len(self.calls), 2)
            db.data_cached(Path("."))                       # the refresh after the click cleared the force
            time.sleep(0.2)
            self.assertEqual(len(self.calls), 2)
        db._OVERLAY.clear()

    def test_refresh_started_before_the_owner_write_does_not_clear_the_force(self):
        started = threading.Event()
        release = threading.Event()

        def fake(root):
            self.calls.append(1)
            if len(self.calls) == 2:
                started.set()
                release.wait(5)
            return {"n": len(self.calls)}
        with patch.object(db, "data", fake):
            db.data_cached(Path("."))
            db._snap["at"] -= 60
            db.data_cached(Path("."))                       # refresh #2 starts in the background ...
            started.wait(5)
            db.overlay_set(pin={"agents": ["y"]})           # ... the owner clicks while it reads the old state
            release.set()
            time.sleep(0.2)
            db.data_cached(Path("."))                       # so the snapshot it produced is still forced stale
            time.sleep(0.2)
            self.assertEqual(len(self.calls), 3)
        db._OVERLAY.clear()

    def test_a_failing_refresh_does_not_wedge_the_snapshot(self):
        def boom(root):
            raise RuntimeError("x")
        with patch.object(db, "data", boom):
            with self.assertRaises(RuntimeError):
                db.data_cached(Path("."))
        self.assertFalse(db._snap["busy"])                  # the next request may try again


class TurnBadgeTests(unittest.TestCase):
    def test_job_row_carries_turns_and_loop_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "jobs" / "jx-ffffff666666"
            folder.mkdir(parents=True)
            now = datetime.now(timezone.utc).isoformat()
            (folder / "spec.json").write_text(json.dumps({
                "job_id": "jx-ffffff666666", "agent": "claude", "created_at": now,
                "max_turns": 90, "client": "TEST", "max_seconds": 60,
            }), encoding="utf-8")
            (folder / "status.json").write_text(json.dumps({"state": "FAILED"}), encoding="utf-8")
            (folder / "receipt.json").write_text(json.dumps({
                "ended_at": now, "turns_used": 90, "max_turns": 90, "loop_suspect": True,
            }), encoding="utf-8")
            rows = db._jobs(root, datetime.now(timezone.utc) - timedelta(hours=1))
            self.assertEqual(rows[0]["turns_used"], 90)
            self.assertEqual(rows[0]["max_turns"], 90)
            self.assertTrue(rows[0]["loop_suspect"])

    def test_panel_html_renders_turns_and_loop_badge(self):
        html = (Path(__file__).resolve().parent / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("turns ${j.turns_used}/${j.max_turns}", html)
        self.assertIn("j.turns_used==null", html)  # hide "turns null/90" on jobs without a split stream
        self.assertIn("loop?", html)


if __name__ == "__main__":
    unittest.main()
