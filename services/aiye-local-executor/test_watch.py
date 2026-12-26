"""Hub self-watch (every 20 min): what counts as an anomaly, freshness signal, notice only for NEW anomalies."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

import watch

NOW = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc)


def at(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        real_collect = watch.collect                       # hermetic: the branch guard would read the real checkout
        patcher = mock.patch.object(watch, "collect", lambda *a, **kw: real_collect(*a, **{"branch_repo": None, **kw}))
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / "jobs").mkdir()
        self.write("supervisor.json", {"status": "RUNNING", "pid": 1, "updated_at": at(0.1)})

    def write(self, rel, obj):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p

    def job(self, jid, state, *, updated=1, spec=None, receipt=None, cont=None, **status):
        self.write(f"jobs/{jid}/status.json", {"state": state, "updated_at": at(updated), **status})
        if spec is not None:
            self.write(f"jobs/{jid}/spec.json", spec)
        if receipt is not None:
            self.write(f"jobs/{jid}/receipt.json", receipt)
        if cont is not None:
            self.write(f"jobs/{jid}/continuation.json", cont)

    def collect(self, **kw):
        kw.setdefault("pid_alive", lambda pid: True)
        kw.setdefault("port_open", lambda port: True)
        kw.setdefault("limits", False)
        kw.setdefault("branch_repo", None)
        return watch.collect(self.root, NOW, **kw)

    def kinds(self, summary):
        return sorted(a["kind"] for a in summary["anomalies"])


class CollectTests(Base):
    def test_quiet_hub_is_ok(self):
        s = self.collect()
        self.assertEqual(s["verdict"], "OK")
        self.assertIn("ОК", s["line"])

    def test_dead_supervisor_and_closed_port_are_critical(self):
        self.write("supervisor.json", {"status": "RUNNING", "pid": 1, "updated_at": at(30)})
        s = self.collect(port_open=lambda port: port != 8766)
        self.assertEqual(self.kinds(s), ["port_down", "supervisor_down"])
        self.assertTrue(all(a["severity"] == "critical" for a in s["anomalies"]))

    def test_failed_job_without_takeover_is_reported_but_retried_one_is_not(self):
        self.job("jx-aaa", "FAILED", updated=10, receipt={"agent": "codex", "reason": "boom"})
        self.job("jx-bbb", "TIMED_OUT", updated=10, cont={"retry_job": "jx-ccc"})
        self.job("jx-old", "FAILED", updated=300)               # outside the 60-min window
        s = self.collect()
        self.assertEqual([a["job_id"] for a in s["anomalies"]], ["jx-aaa"])
        self.assertEqual(s["jobs"]["retried_by_hub_in_window"], 1)

    def test_empty_result_of_a_succeeded_job(self):
        self.job("jx-e", "SUCCEEDED", updated=5, receipt={"agent": "claude", "quality": "SUSPECT_EMPTY"})
        self.job("jx-ok", "SUCCEEDED", updated=5, receipt={"agent": "claude", "quality": "OK"})
        self.assertEqual(self.kinds(self.collect()), ["empty_result"])

    def test_queued_too_long_skips_jobs_waiting_on_their_predecessor(self):
        self.job("jx-q1", "QUEUED", updated=90, spec={"agent": "codex"})
        self.job("jx-q2", "QUEUED", updated=90, spec={"agent": "codex", "after": "jx-q1"})
        self.job("jx-q3", "QUEUED", updated=10, spec={"agent": "codex"})
        s = self.collect()
        self.assertEqual([a["job_id"] for a in s["anomalies"]], ["jx-q1"])

    def test_running_silent_and_over_deadline(self):
        self.job("jx-s", "RUNNING", updated=1, started_at=at(50), deadline_seconds=7200, agent="cursor")
        self.job("jx-d", "RUNNING", updated=1, started_at=at(100), deadline_seconds=900, agent="codex")
        self.job("jx-fine", "RUNNING", updated=1, started_at=at(5), deadline_seconds=900, agent="codex")
        s = self.collect()
        self.assertEqual(sorted((a["kind"], a["job_id"]) for a in s["anomalies"]),
                         [("running_over_deadline", "jx-d"), ("running_silent", "jx-s")])

    def test_status_refresh_cannot_hide_an_old_queue_wait(self):
        self.job("jx-q", "QUEUED", updated=1, spec={"agent": "organ", "created_at": at(90)},
                 reason="insufficient VRAM")
        anomalies = self.collect()["anomalies"]
        self.assertEqual([a["job_id"] for a in anomalies], ["jx-q"])
        self.assertIn("90 мин", anomalies[0]["text"])
        self.assertIn("insufficient VRAM", anomalies[0]["text"])

    def test_organ_health_hold_alerts_after_fifteen_minutes_even_with_after(self):
        self.job("jx-q", "QUEUED", updated=1,
                 spec={"agent": "organ", "after": "jx-completed", "created_at": at(100)},
                 organ_wait_since=at(16), reason="service unavailable")
        self.assertEqual([a["job_id"] for a in self.collect()["anomalies"]], ["jx-q"])

    def test_running_job_with_fresh_output_is_not_silent(self):
        self.job("jx-w", "RUNNING", updated=1, started_at=at(50), deadline_seconds=7200, agent="cursor")
        log = self.root / "jobs" / "jx-w" / "stdout.log"
        log.write_text("x", encoding="utf-8")
        os.utime(log, (NOW.timestamp() - 60, NOW.timestamp() - 60))
        self.assertEqual(self.collect()["anomalies"], [])


class LimitsInfoTests(Base):
    def test_exhausted_limits_are_information_not_anomalies(self):
        import watch as w
        orig = w._limits_section
        w._limits_section = lambda now: ({"cursor": {"state": "exhausted"}},
                                         [{"provider": "cursor", "reason": "refused at X", "resets_at": None}])
        self.addCleanup(setattr, w, "_limits_section", orig)
        s = self.collect(limits=True)
        self.assertEqual(s["anomalies"], [])
        self.assertEqual(s["verdict"], "OK")
        self.assertEqual(s["limits_exhausted"][0]["provider"], "cursor")
        self.assertIn("лимиты исчерпаны (инфо): cursor", s["line"])


class FreshnessTests(Base):
    def test_no_summary_is_control_not_running(self):
        r = watch.read_latest(self.root, NOW)
        self.assertEqual(r["signal"], "CONTROL_NOT_RUNNING")

    def test_age_decides_the_signal_not_the_supervisor(self):
        watch.tick(self.root, NOW - timedelta(minutes=39), pid_alive=lambda p: True, port_open=lambda p: True, limits=False, send_fn=lambda t: None)
        self.assertEqual(watch.read_latest(self.root, NOW)["signal"], "CONTROL_RUNNING")
        r = watch.read_latest(self.root, NOW + timedelta(minutes=2))
        self.assertEqual(r["signal"], "CONTROL_NOT_RUNNING")
        self.assertIn("HUMAN: CONTROL_NOT_RUNNING", watch.human_lines(self.root, NOW + timedelta(minutes=2))[0])


class TickTests(Base):
    def run_tick(self, when, sent, events, **kw):
        self.write("supervisor.json", {"status": "RUNNING", "pid": 1, "updated_at": when.isoformat()})
        return watch.tick(self.root, when, emit=lambda kind, **f: events.append((kind, f)), send_fn=sent.append,
                          pid_alive=lambda p: True, port_open=lambda p: True, limits=False, **kw)

    def test_runs_only_when_due_and_persists_summary_and_line(self):
        sent, ev = [], []
        self.assertIsNotNone(self.run_tick(NOW, sent, ev))
        self.assertIsNone(self.run_tick(NOW + timedelta(minutes=19), sent, ev))
        self.assertIsNotNone(self.run_tick(NOW + timedelta(minutes=20), sent, ev))
        d = self.root / "state" / "watch"
        self.assertIn("КОНТРОЛЬ", (d / "latest.txt").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((d / "latest.json").read_text(encoding="utf-8"))["schema"], watch.SCHEMA)
        self.assertEqual(len((next(d.glob("journal-*.jsonl"))).read_text(encoding="utf-8").splitlines()), 2)

    def test_new_anomaly_notifies_once_then_silence_then_clear(self):
        sent, ev = [], []
        self.job("jx-f", "FAILED", updated=1, receipt={"agent": "codex", "reason": "boom"})
        s = self.run_tick(NOW, sent, ev)
        self.assertEqual(s["new_anomalies"], ["failed:jx-f"])
        self.assertEqual(len(sent), 1)
        self.assertEqual([k for k, _ in ev], ["WATCH_ANOMALY", "WATCH_NOTIFIED"])
        self.assertTrue((self.root / "state" / "watch" / "ALERT.txt").exists())
        self.run_tick(NOW + timedelta(minutes=20), sent, ev)
        self.assertEqual(len(sent), 1)                           # same anomaly: no second notice
        self.run_tick(NOW + timedelta(hours=25), sent, ev)
        self.assertEqual(len(sent), 2)                           # still there after 24 h: reminded
        (self.root / "jobs" / "jx-f" / "status.json").unlink()
        self.run_tick(NOW + timedelta(hours=25, minutes=20), sent, ev)
        self.assertFalse((self.root / "state" / "watch" / "ALERT.txt").exists())

    def test_gap_after_a_dead_watch_is_reported(self):
        sent, ev = [], []
        self.run_tick(NOW, sent, ev)
        s = self.run_tick(NOW + timedelta(minutes=95), sent, ev)
        self.assertIn("watch_gap", [a["kind"] for a in s["anomalies"]])

    def test_telegram_off_and_failing_channel_never_stop_the_watch(self):
        self.job("jx-f", "FAILED", updated=1, receipt={"agent": "codex"})
        sent, ev = [], []
        watch.set_config(self.root, "telegram", False)
        self.run_tick(NOW, sent, ev)
        self.assertEqual(sent, [])
        watch.set_config(self.root, "telegram", True)
        self.job("jx-g", "FAILED", updated=1, receipt={"agent": "codex"})

        def boom(text):
            raise RuntimeError("telegram down")
        s = watch.tick(self.root, NOW + timedelta(minutes=20), emit=lambda k, **f: ev.append(k), send_fn=boom,
                       pid_alive=lambda p: True, port_open=lambda p: True, limits=False)
        self.assertIsNotNone(s)
        self.assertIn("WATCH_NOTIFY_ERROR", ev)

    def test_disabled_does_nothing_unless_forced(self):
        watch.set_config(self.root, "enabled", False)
        sent, ev = [], []
        self.assertIsNone(self.run_tick(NOW, sent, ev))
        self.assertIsNotNone(self.run_tick(NOW, sent, ev, force=True))

    def test_failed_delivery_is_not_acknowledged_and_retries_after_five_minutes(self):
        self.job("jx-f", "FAILED", updated=1, receipt={"agent": "organ", "reason": "CLI missing"})
        ev, sent = [], []

        def unavailable(text):
            raise RuntimeError("channel down")

        s = watch.tick(self.root, NOW, send_fn=unavailable, limits=False,
                       pid_alive=lambda p: True, port_open=lambda p: True)
        self.assertEqual(s["notification"]["status"], "FAILED")
        self.assertEqual(json.loads((self.root / "state/watch/notified.json").read_text()), {})
        self.assertIsNone(self.run_tick(NOW + timedelta(minutes=4), sent, ev))
        retry = self.run_tick(NOW + timedelta(minutes=5), sent, ev)
        self.assertEqual(len(sent), 1)
        self.assertEqual(retry["notification"]["status"], "SENT")
        self.assertIn("failed:jx-f", json.loads((self.root / "state/watch/notified.json").read_text()))

    def test_disabled_telegram_does_not_acknowledge_an_unsent_alert(self):
        self.job("jx-f", "FAILED", updated=1)
        sent, ev = [], []
        watch.set_config(self.root, "telegram", False)
        self.run_tick(NOW, sent, ev)
        watch.set_config(self.root, "telegram", True)
        self.run_tick(NOW + timedelta(minutes=20), sent, ev)
        self.assertEqual(len(sent), 1)

    def test_only_the_eight_alerts_in_the_message_are_acknowledged(self):
        for n in range(10):
            self.job(f"jx-{n}", "QUEUED", updated=90, spec={"agent": "organ"})
        sent, ev = [], []
        s = self.run_tick(NOW, sent, ev)
        self.assertEqual(s["notification"]["pending_count"], 2)
        self.assertEqual(len(json.loads((self.root / "state/watch/notified.json").read_text())), 8)
        self.run_tick(NOW + timedelta(minutes=5), sent, ev)
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(json.loads((self.root / "state/watch/notified.json").read_text())), 10)

    def test_urgent_request_bypasses_the_twenty_minute_interval(self):
        sent, ev = [], []
        self.run_tick(NOW, sent, ev)
        self.job("jx-f", "FAILED", updated=0)
        watch.request_tick(self.root)
        self.run_tick(NOW + timedelta(minutes=1), sent, ev)
        self.assertEqual(len(sent), 1)
        self.assertFalse((self.root / "state/watch/urgent.request").exists())

    def test_channel_rejection_is_persisted_as_failure(self):
        self.job("jx-f", "FAILED", updated=1)
        s = watch.tick(self.root, NOW, send_fn=lambda text: {"ok": False}, limits=False,
                       pid_alive=lambda p: True, port_open=lambda p: True)
        self.assertEqual(s["notification"]["status"], "FAILED")
        self.assertEqual(json.loads((self.root / "state/watch/notified.json").read_text()), {})

    def test_unknown_setting_is_refused(self):
        with self.assertRaises(ValueError):
            watch.set_config(self.root, "nope", 1)


if __name__ == "__main__":
    unittest.main()
