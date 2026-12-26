"""The alarm lamp's checks (alarm.py): every reason fires on its threshold and stays quiet on a healthy reading."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import alarm

NOW = datetime(2026, 11, 26, 1, 30, tzinfo=timezone.utc)
SMART_TEXT = """Critical Warning:                   0x00
Available Spare:                    100%
Percentage Used:                    33%
Data Units Written:                 385 130 884 [197 TB]
Media and Data Integrity Errors:    0
"""


def healthy() -> dict:
    return {
        "disk_mb_s": 12.0, "disk_span_s": 3600,
        "smart": alarm.parse_smart(SMART_TEXT), "smart_rates": {"span_h": 24, "tb_per_day": 1.0, "pct_delta": 0, "pct_per_day": 0.0},
        "supervisor": {"status": "RUNNING", "updated_at": (NOW - timedelta(seconds=10)).isoformat()},
        "tasks": {"AIYE-Executor-Watchdog": "Ready", "AIYE-Remote-MCP": "Running"},
        "facade_health": 200, "funnel_ok": True, "facade_running": True, "facade_restarted_at": None,
        "recent_bad": [], "root_link": "", "c_free_gb": 296.0, "temp_gb": 3.0, "procs": 95, "commit_free_gb": 30.0,
        "sampled_at": (NOW - timedelta(seconds=30)).isoformat(), "sampler_started": True,
    }


def codes(m: dict) -> set:
    return {r["code"] for r in alarm.evaluate(m, NOW)["reasons"]}


class AlarmChecks(unittest.TestCase):
    def test_healthy_is_zsb(self):
        out = alarm.evaluate(healthy(), NOW)
        self.assertTrue(out["ok"], out)

    def test_each_reason_fires(self):
        cases = {
            "disk_write": {"disk_mb_s": 36.0},
            "smart_critical": {"smart": {**alarm.parse_smart(SMART_TEXT), "crit": 2}},
            "smart_media": {"smart": {**alarm.parse_smart(SMART_TEXT), "media_err": 1}},
            "smart_spare": {"smart": {**alarm.parse_smart(SMART_TEXT), "spare": 99}},
            "smart_write": {"smart_rates": {"span_h": 24, "tb_per_day": 3.5}},
            "smart_wear": {"smart_rates": {"span_h": 24, "pct_delta": 2, "pct_per_day": 1.0}},
            "supervisor": {"supervisor": {"status": "STOPPED", "updated_at": NOW.isoformat()}},
            "supervisor_stale": {"supervisor": {"status": "RUNNING", "updated_at": (NOW - timedelta(seconds=61)).isoformat()}},
            "task_AIYE-Executor-Watchdog": {"tasks": {"AIYE-Executor-Watchdog": "Disabled", "AIYE-Remote-MCP": "Ready"}},
            "task_AIYE-Remote-MCP": {"tasks": {"AIYE-Executor-Watchdog": "Ready", "AIYE-Remote-MCP": "Disabled"}},
            "facade_health": {"facade_health": 502},
            "facade_funnel": {"funnel_ok": False},
            "facade_restart": {"facade_restarted_at": (NOW - timedelta(minutes=5)).isoformat()},
            "facade_down": {"facade_running": False},
            "mass_fail": {"recent_bad": ["jx-1", "jx-2", "jx-3"]},
            "root_link": {"root_link": "Junction"},
            "c_free": {"c_free_gb": 49.0},
            "temp_size": {"temp_gb": 21.0},
            "procs": {"procs": 401},
            "commit": {"commit_free_gb": 3.9},
            "sampler_stale": {"sampled_at": (NOW - timedelta(minutes=10)).isoformat()},
        }
        for code, patch in cases.items():
            with self.subTest(code=code):
                self.assertEqual(codes({**healthy(), **patch}), {code})

    def test_d_drive_has_matching_write_smart_and_space_alarms(self):
        good_smart = alarm.parse_smart(SMART_TEXT)
        patches = {
            "d_disk_write": {"disk_rates": {"C": {"mb_s": 12, "span_s": 3600}, "D": {"mb_s": 50, "span_s": 3600}}},
            "d_smart_critical": {"smart_by_drive": {"C": good_smart, "D": {**good_smart, "crit": 1}}},
            "d_smart_write": {"smart_rates_by_drive": {"C": {"span_h": 24, "tb_per_day": 1}, "D": {"span_h": 24, "tb_per_day": 4}}},
            "d_free": {"free_gb": {"C": 296, "D": 99}},
        }
        for code, patch in patches.items():
            with self.subTest(code=code):
                self.assertEqual(codes({**healthy(), **patch}), {code})

    def test_just_below_thresholds_stays_quiet(self):
        m = {**healthy(), "disk_mb_s": 34.9, "c_free_gb": 50.1, "temp_gb": 19.9, "procs": 400, "commit_free_gb": 4.1,
             "recent_bad": ["jx-1", "jx-2"], "facade_restarted_at": (NOW - timedelta(minutes=31)).isoformat(),
             "supervisor": {"status": "RUNNING", "updated_at": (NOW - timedelta(seconds=59)).isoformat()}}
        self.assertEqual(codes(m), set())

    def test_short_disk_span_is_not_judged(self):
        self.assertEqual(codes({**healthy(), "disk_mb_s": 200.0, "disk_span_s": 120}), set())

    def test_missing_measurements_are_not_alarms(self):
        self.assertTrue(alarm.evaluate({"supervisor": {"status": "RUNNING", "updated_at": NOW.isoformat()}}, NOW)["ok"])

    def test_sampler_startup_has_five_minute_grace(self):
        m = {**healthy(), "sampled_at": None, "sampler_started_at": (NOW - timedelta(seconds=30)).isoformat()}
        self.assertNotIn("sampler_stale", codes(m))
        m["sampler_started_at"] = (NOW - timedelta(minutes=6)).isoformat()
        self.assertIn("sampler_stale", codes(m))

    def test_reason_text_carries_numbers(self):
        r = alarm.evaluate({**healthy(), "disk_mb_s": 130.0}, NOW)["reasons"][0]["text"]
        self.assertIn("130 МБ/с", r)
        self.assertIn("11.2 ТБ/сут", r)

    def test_parse_smart_locale_digits(self):
        s = alarm.parse_smart(SMART_TEXT)
        self.assertEqual(s, {"crit": 0, "spare": 100, "pct_used": 33, "duw": 385130884, "media_err": 0})

    def test_disk_rate_over_last_hour(self):
        t0 = 1000.0
        samples = [(t0 - 7200, 0.0), (t0 - 3600, 100e6), (t0, 100e6 + 3600 * 40e6)]
        rate, span = alarm.disk_rate_mb_s(samples)
        self.assertAlmostEqual(rate, 40.0)
        self.assertEqual(span, 3600)

    def test_smart_rates_quantisation(self):
        h = [{"at": (NOW - timedelta(days=7)).isoformat(), "duw": 0, "pct_used": 32},
             {"at": NOW.isoformat(), "duw": int(7 * 1e12 / alarm.SMART_UNIT_BYTES), "pct_used": 33}]
        r = alarm.smart_rates(h, NOW)
        self.assertAlmostEqual(r["tb_per_day"], 1.0, places=2)
        self.assertEqual(r["pct_per_day"], 0)      # a single whole-percent step is free
        self.assertEqual(alarm.smart_rates(h[1:], NOW), {})

    def test_recent_bad_jobs(self):
        with tempfile.TemporaryDirectory() as d:
            jobs = Path(d)
            for i, (state, age) in enumerate([("INTERRUPTED", 60), ("FAILED", 120), ("SUCCEEDED", 30), ("FAILED", 3600)]):
                (jobs / f"jx-{i}").mkdir()
                (jobs / f"jx-{i}" / "status.json").write_text(json.dumps(
                    {"job_id": f"jx-{i}", "state": state, "updated_at": (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()}))
            self.assertEqual(alarm.recent_bad_jobs(jobs, datetime.now(timezone.utc)), ["jx-0", "jx-1"])

    def test_view_never_raises_and_has_block(self):
        with tempfile.TemporaryDirectory() as d:
            v = alarm.view(Path(d))
        self.assertIn("ok", v)
        self.assertIn("reasons", v)


class BadJobWhy(unittest.TestCase):
    def test_lamp_names_the_cause(self):
        m = dict(healthy(), recent_bad=["jx-1", "jx-2", "jx-3"],
                 recent_bad_why={"jx-1": "mai: unreachable", "jx-2": "mai: unreachable", "jx-3": "local: RAM busy"})
        txt = [r["text"] for r in alarm.evaluate(m, NOW)["reasons"] if r["code"] == "mass_fail"][0]
        self.assertIn("mai: unreachable ×2", txt)
        self.assertIn("local: RAM busy ×1", txt)

    def test_why_from_status_file(self):
        import json, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "jx-1").mkdir()
            (Path(d) / "jx-1" / "status.json").write_text(json.dumps({"agent": "mai", "reason": "stop=unreachable", "state": "FAILED"}), encoding="utf-8")
            self.assertEqual(alarm.bad_job_why(Path(d), ["jx-1"]), {"jx-1": "mai: stop=unreachable"})


class DailyCadence(unittest.TestCase):
    def test_smart_is_sampled_once_a_day_and_the_catalog_checked_hourly(self):
        # owner 2026-12-26 (audit 2 group 2): nothing here changes by the minute
        import inspect
        import provider_catalog
        self.assertEqual(alarm.T["slow_every_s"], 86400)
        self.assertGreaterEqual(inspect.signature(provider_catalog.worker).parameters["check_every"].default, 3600)


class NoOwnerlessNumbers(unittest.TestCase):
    def test_process_count_219_is_normal_and_no_forced_worker_restart_every_half_hour(self):
        # owner 2026-12-26 (audit 2 group 3): 150 processes was an agent's number; 219 python/node processes stood red on 2026-12-25
        self.assertEqual(codes({**healthy(), "procs": 219}), set())
        import warm_dispatch
        self.assertGreaterEqual(warm_dispatch.MAX_AGE_S, 24 * 3600)


if __name__ == "__main__":
    unittest.main()
