"""alarm %TEMP% size: the walk (~140k top-level entries, 700k directories in Dec 2026) takes minutes of a core. _dir_size can reuse a
dir-mtime cache; the sampler measures at most once a day in its own background-priority thread and keeps the last value across restarts."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import alarm


def plain_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            total += os.lstat(os.path.join(base, f)).st_size
    return total


class DirSizeCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.top = Path(self.tmp.name)
        for d in ("a", "a/b", "c"):
            (self.top / d).mkdir(parents=True)
        for i, rel in enumerate(("x.bin", "a/y.bin", "a/b/z.bin", "c/w.bin")):
            (self.top / rel).write_bytes(b"0" * (100 * (i + 1)))
        self.cache = {}

    def listed(self):
        real = os.scandir
        seen = []

        def spy(p):
            seen.append(os.path.normcase(str(p)))
            return real(p)
        return seen, mock.patch.object(alarm.os, "scandir", side_effect=spy)

    def test_same_total_as_a_plain_walk(self):
        self.assertEqual(alarm._dir_size(self.top, self.cache), plain_size(self.top))
        self.assertEqual(alarm._dir_size(self.top), plain_size(self.top))          # without a cache: the old behaviour

    def test_unchanged_directories_are_not_listed_again(self):
        alarm._dir_size(self.top, self.cache)
        expected = plain_size(self.top)                 # os.walk uses os.scandir too: compute it outside the spy
        seen, patch = self.listed()
        with patch:
            got = alarm._dir_size(self.top, self.cache)
        self.assertEqual(got, expected)
        self.assertEqual(seen, [])

    def test_added_and_removed_entries_are_seen_and_only_that_directory_is_listed(self):
        alarm._dir_size(self.top, self.cache)
        (self.top / "a" / "b" / "new.bin").write_bytes(b"1" * 777)
        (self.top / "c" / "w.bin").unlink()
        (self.top / "c").rmdir()
        seen, patch = self.listed()
        with patch:
            got = alarm._dir_size(self.top, self.cache)
        self.assertEqual(got, plain_size(self.top))
        self.assertEqual(sorted(seen), sorted(os.path.normcase(str(p)) for p in (self.top, self.top / "a" / "b")))
        self.assertNotIn(os.path.normcase(str(self.top / "c")), self.cache)

class TempSizeDaily(unittest.TestCase):
    """2026-12-24: the in-memory cache started cold after every supervisor restart (twice that morning), so %TEMP% (140k top-level entries)
    was walked for minutes on a full core. Now: at most one walk a day, the last value and its time survive a restart in alarm-state.json."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.temp = self.root / "temp"
        (self.temp / "sub").mkdir(parents=True)
        (self.temp / "sub" / "f.bin").write_bytes(b"0" * 2_000_000)
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)

    def test_no_saved_value_walks_once_and_saves_value_and_time(self):
        state = {}
        with mock.patch.object(alarm, "_save_state") as save:
            m = alarm._temp_round(self.root, state, self.temp, now=self.now)
        self.assertAlmostEqual(m["temp_gb"], 0.002)
        self.assertEqual(m["temp_gb_at"], self.now.isoformat())
        self.assertEqual(state["temp"], {"gb": m["temp_gb"], "at": self.now.isoformat(), "free_gb": None})
        save.assert_called_once()

    def test_value_younger_than_a_day_is_reused_without_walking(self):
        state = {"temp": {"gb": 15.1, "at": (self.now - timedelta(hours=23)).isoformat()}}
        with mock.patch.object(alarm, "_dir_size", side_effect=AssertionError("must not walk")):
            m = alarm._temp_round(self.root, state, self.temp, now=self.now)
        self.assertEqual((m["temp_gb"], m["temp_gb_at"]), (15.1, state["temp"]["at"]))

    def test_value_older_than_a_day_is_measured_again(self):
        state = {"temp": {"gb": 15.1, "at": (self.now - timedelta(seconds=alarm.T["temp_every_s"] + 1)).isoformat()}}
        with mock.patch.object(alarm, "_save_state"):
            m = alarm._temp_round(self.root, state, self.temp, now=self.now)
        self.assertAlmostEqual(m["temp_gb"], 0.002)

    def test_restart_shows_the_saved_value_at_once(self):
        state = {"temp": {"gb": 15.1, "at": "2026-12-24T08:00:00+00:00"}}
        self.assertEqual(alarm._last_temp(state), {"temp_gb": 15.1, "temp_gb_at": "2026-12-24T08:00:00+00:00"})
        self.assertEqual(alarm._last_temp({}), {})
        self.assertEqual(alarm._last_temp({"temp": {"gb": "x"}}), {})

    def test_slow_round_no_longer_walks_temp(self):
        with mock.patch.object(alarm, "SMARTCTL", str(self.root / "no-smartctl.exe")), \
                mock.patch.object(alarm, "_dir_size", side_effect=AssertionError("_slow must not walk %TEMP%")):
            m = alarm._slow(self.root, {})
        self.assertNotIn("temp_gb", m)

    def test_walk_is_daily_and_its_time_is_reported(self):
        self.assertEqual(alarm.T["temp_every_s"], 86400)      # the temp_size lamp itself is covered in test_alarm
        state = {"temp": {"gb": 15.1, "at": (self.now - timedelta(hours=1)).isoformat()}}
        with alarm._lock:
            alarm._M.update(alarm._temp_round(self.root, state, self.temp, now=self.now))
        self.addCleanup(lambda: [alarm._M.pop(k, None) for k in ("temp_gb", "temp_gb_at")])
        self.assertEqual(alarm.view(self.root)["measured"]["temp_gb_at"], state["temp"]["at"])

    # ---- out of schedule: the lamp must go out after a cleanup, not the next day (2026-12-24)

    def red(self, hours=2, **extra):
        return {"temp": {"gb": 23.4, "at": (self.now - timedelta(hours=hours)).isoformat(), **extra}}

    def round(self, state, free, prev):
        with mock.patch.object(alarm, "_save_state"):
            return alarm._temp_round(self.root, state, self.temp, now=self.now, free_gb=free, prev_free_gb=prev)["temp_gb"]

    def test_red_value_is_measured_again_once_a_cleanup_has_finished(self):
        state = self.red(free_gb=100.0)
        self.assertEqual(self.round(state, 104.0, 101.0), 23.4)      # still freeing
        self.assertAlmostEqual(self.round(state, 107.5, 107.5), 0.002)
        self.assertEqual(state["temp"]["free_gb"], 107.5)
        self.assertEqual(alarm.evaluate({"temp_gb": state["temp"]["gb"]})["reasons"], [])

    def test_red_value_stays_without_freed_space_or_too_soon_after_a_walk(self):
        self.assertEqual(self.round(self.red(free_gb=100.0), 100.5, 100.5), 23.4)
        self.assertEqual(self.round(self.red(hours=0.1, free_gb=100.0), 107.5, 107.5), 23.4)
        self.assertEqual(self.round(self.red(free_gb=100.0), None, None), 23.4)

    def test_space_is_compared_with_the_lowest_point_since_the_walk(self):
        state = self.red(free_gb=100.0)
        self.assertEqual(self.round(state, 90.0, 90.0), 23.4)        # something else filled the disk
        self.assertAlmostEqual(self.round(state, 95.0, 95.0), 0.002)

    def test_red_value_saved_by_the_previous_version_is_measured_once(self):
        state = self.red()
        self.assertAlmostEqual(self.round(state, 100.0, None), 0.002)

    def test_green_value_is_never_measured_early(self):
        state = {"temp": {"gb": 15.1, "at": (self.now - timedelta(hours=2)).isoformat()}}
        self.assertEqual(self.round(state, 500.0, 500.0), 15.1)


if __name__ == "__main__":
    unittest.main()
