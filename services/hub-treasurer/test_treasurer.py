"""Unit + replay tests for Harpagon (treasurer.py). Pure stdlib, no model calls, no network.

The real hub jobs folder (C:/AI/llm/aiye-executor/jobs) was not readable from this isolated
worktree/session (outside its assigned workspace), so the replay test below reconstructs the
shape of the 2026-10-25/26 incident described in the order brief (15 evolution cases x 3 repair
cycles ~= 20.3M tokens, one free-tier model with zero successes, one paid slice) as a synthetic
fixture instead of reading the real folder. See OPEN QUESTIONS in the handoff report.
"""
from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import treasurer as t


_TEMPDIRS: list[tempfile.TemporaryDirectory] = []


def _mkroot() -> Path:
    d = tempfile.TemporaryDirectory()
    _TEMPDIRS.append(d)  # keep it alive for the life of the test process; cleaned up by the OS/test runner teardown
    return Path(d.name)


def _job(root: Path, *, client: str, agent: str, tokens: int, ended_at: datetime, ticket: str | None = None, model: str = "m") -> str:
    jid = "jx-" + uuid.uuid4().hex[:12]
    folder = root / "jobs" / jid
    folder.mkdir(parents=True)
    spec = {"job_id": jid, "client": client, "agent": agent, "ticket": ticket, "model": model}
    receipt = {"ended_at": t.iso(ended_at), "tokens": {"input": tokens, "output": 0}, "agent": agent, "client": client}
    (folder / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    (folder / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    return jid


def _order(root: Path, *, ticket: str, created_at: datetime) -> str:
    oid = "od-" + uuid.uuid4().hex[:12]
    (root / "orders").mkdir(parents=True, exist_ok=True)
    (root / "orders" / f"{oid}.json").write_text(
        json.dumps({"order_id": oid, "ticket": ticket, "created_at": t.iso(created_at)}), encoding="utf-8")
    return oid


def _case(root: Path, *, case_id: str, phase: str, reason_code: str | None, at: datetime) -> None:
    (root / "evolution" / "cases").mkdir(parents=True, exist_ok=True)
    history = [{"at": t.iso(at), "reason_code": reason_code}] if reason_code else []
    case = {"case_id": case_id, "phase": phase, "ticket": "HUB-EVO-" + case_id[3:], "provider": "opencode", "history": history}
    (root / "evolution" / "cases" / f"{case_id}.json").write_text(json.dumps(case), encoding="utf-8")


class ConfigTests(unittest.TestCase):
    def test_missing_config_falls_back_to_defaults(self):
        cfg = t.load_config(Path("/no/such/file.json"))
        self.assertEqual(cfg["background_classes"], ["AIYE_EVOLUTION"])
        self.assertIn("burn", cfg)

    def test_corrupt_config_falls_back_to_defaults(self):
        root = _mkroot()
        bad = root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        cfg = t.load_config(bad)
        self.assertEqual(cfg, t.DEFAULT_CONFIG)


class StatePauseTests(unittest.TestCase):
    def test_missing_class_pause_means_nothing_paused(self):
        root = _mkroot()
        self.assertIsNone(t.is_paused(root, "AIYE_EVOLUTION"))

    def test_corrupt_class_pause_is_treated_as_empty(self):
        root = _mkroot()
        (root / "treasurer").mkdir()
        (root / "treasurer" / "class_pause.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(t.read_class_pause(root), {})
        self.assertIsNone(t.is_paused(root, "AIYE_EVOLUTION"))

    def test_corrupt_state_is_rebuilt(self):
        root = _mkroot()
        (root / "treasurer").mkdir()
        (root / "treasurer" / "state.json").write_text("not json at all", encoding="utf-8")
        state = t.read_state(root)
        self.assertEqual(state["schema"], t.STATE_SCHEMA)
        self.assertEqual(state["standing_fired"], {})


class DetectorIsolationTests(unittest.TestCase):
    def test_one_broken_detector_does_not_stop_the_tick(self):
        root = _mkroot()
        now = t.utc_now()
        orig = t.detect_blind_accounting
        t.detect_blind_accounting = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            result = t.tick(root, now=now)
        finally:
            t.detect_blind_accounting = orig
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["detector"], "blind_accounting")
        # the rest of the tick still completed and wrote state
        self.assertTrue((root / "treasurer" / "state.json").exists())

    def test_watcher_cost_detector(self):
        cfg = t.load_config()
        self.assertIsNone(t.detect_watcher_cost(cfg, 1.0))
        alert = t.detect_watcher_cost(cfg, 9.0)
        self.assertEqual(alert["detector"], "watcher_cost")


class BurnDetectorTests(unittest.TestCase):
    def test_no_history_no_alert_below_floor(self):
        root = _mkroot()
        now = t.utc_now().replace(minute=30)
        _job(root, client="AIYE_EVOLUTION", agent="opencode", tokens=1000, ended_at=now)
        cfg = t.load_config()
        self.assertEqual(t.detect_evolution_burn(root, cfg, now), [])

    def test_burn_above_floor_and_median_triggers_pausable_alert(self):
        root = _mkroot()
        now = t.utc_now().replace(minute=30)
        # 7-day baseline: a modest, steady trickle well under the floor
        for d in range(1, 8):
            _job(root, client="AIYE_EVOLUTION", agent="opencode", tokens=5000,
                 ended_at=now - timedelta(days=d))
        # current hour: a burst that clears both the floor and 3x the (near-zero) median
        _job(root, client="AIYE_EVOLUTION", agent="opencode", tokens=900000,
             ended_at=now, ticket="HUB-EVO-deadbeef00", model="free-model")
        cfg = t.load_config()
        alerts = t.detect_evolution_burn(root, cfg, now)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["class"], "AIYE_EVOLUTION")
        self.assertEqual(alert["action"], "pause_class")
        self.assertIn("free-model", alert["message"])

    def test_safety_exempt_client_never_gets_pause_action(self):
        root = _mkroot()
        now = t.utc_now().replace(minute=30)
        _job(root, client="HESTIA", agent="claude", tokens=5_000_000, ended_at=now)
        cfg = t.load_config()
        alerts = t.detect_safety_exemption(root, cfg, now)
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("action", alerts[0])


class BlindAccountingTests(unittest.TestCase):
    def test_known_blind_providers_are_not_flagged(self):
        root = _mkroot()
        now = t.utc_now()
        _job(root, client="CHATGPT", agent="claude", tokens=0, ended_at=now)
        state = t.read_state(root)
        cfg = t.load_config()
        self.assertEqual(t.detect_blind_accounting(root, cfg, now, state), [])

    def test_unexpected_blind_provider_fires_once_per_day(self):
        root = _mkroot()
        now = t.utc_now()
        _job(root, client="CHATGPT", agent="gigachat", tokens=0, ended_at=now)
        state = t.read_state(root)
        cfg = t.load_config()
        first = t.detect_blind_accounting(root, cfg, now, state)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["provider"], "gigachat")
        second = t.detect_blind_accounting(root, cfg, now, state)
        self.assertEqual(second, [])  # same day: de-duplicated by state


class DuplicateOrdersTests(unittest.TestCase):
    def test_two_orders_same_ticket_within_window(self):
        root = _mkroot()
        now = t.utc_now()
        a = _order(root, ticket="T-1", created_at=now)
        b = _order(root, ticket="T-1", created_at=now + timedelta(minutes=5))
        state = t.read_state(root)
        cfg = t.load_config()
        alerts = t.detect_duplicate_orders(root, cfg, now, state)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(set(alerts[0]["orders"]), {a, b})

    def test_orders_outside_window_are_not_duplicates(self):
        root = _mkroot()
        now = t.utc_now()
        _order(root, ticket="T-1", created_at=now)
        _order(root, ticket="T-1", created_at=now + timedelta(minutes=30))
        state = t.read_state(root)
        cfg = t.load_config()
        self.assertEqual(t.detect_duplicate_orders(root, cfg, now, state), [])


class ExhaustedRepairsTests(unittest.TestCase):
    def test_exhausted_case_fires_once(self):
        root = _mkroot()
        now = t.utc_now()
        _case(root, case_id="ev-" + "a" * 20, phase="NEEDS_REVIEW", reason_code="three_repair_attempts_exhausted", at=now)
        state = t.read_state(root)
        cfg = t.load_config()
        first = t.detect_exhausted_repairs(root, cfg, now, state)
        self.assertEqual(len(first), 1)
        second = t.detect_exhausted_repairs(root, cfg, now, state)
        self.assertEqual(second, [])

    def test_unrelated_phase_is_not_flagged(self):
        root = _mkroot()
        now = t.utc_now()
        _case(root, case_id="ev-" + "b" * 20, phase="REPAIR_RUNNING", reason_code=None, at=now)
        state = t.read_state(root)
        cfg = t.load_config()
        self.assertEqual(t.detect_exhausted_repairs(root, cfg, now, state), [])


class PauseLifecycleTests(unittest.TestCase):
    def test_tick_pauses_background_class_on_burn(self):
        root = _mkroot()
        now = t.utc_now().replace(minute=30)
        for d in range(1, 8):
            _job(root, client="AIYE_EVOLUTION", agent="opencode", tokens=1000, ended_at=now - timedelta(days=d))
        _job(root, client="AIYE_EVOLUTION", agent="opencode", tokens=900000, ended_at=now)
        t.tick(root, now=now)
        self.assertIsNotNone(t.is_paused(root, "AIYE_EVOLUTION", now=now))

    def test_apply_pause_refuses_non_background_class(self):
        pauses: dict = {}
        cfg = t.load_config()
        result = t._apply_pause(pauses, "HESTIA", cfg, t.utc_now(), "should never pause")
        self.assertIsNone(result)
        self.assertEqual(pauses, {})

    def test_ttl_expiry_lifts_when_condition_resolved(self):
        cfg = t.load_config()
        now = t.utc_now()
        pauses = {"AIYE_EVOLUTION": {"paused_at": t.iso(now - timedelta(hours=3)),
                                      "until": t.iso(now - timedelta(hours=1)), "reason": "x", "by": "treasurer", "repause_count": 0}}
        events = t._reconcile_ttl(pauses, cfg, now, alerts=[])
        self.assertEqual(events[0]["action"], "lifted")

    def test_ttl_expiry_repauses_while_still_bursting_then_escalates(self):
        cfg = t.load_config()
        now = t.utc_now()
        pauses = {"AIYE_EVOLUTION": {"paused_at": t.iso(now - timedelta(hours=3)),
                                      "until": t.iso(now - timedelta(hours=1)), "reason": "x", "by": "treasurer", "repause_count": 2}}
        bursting_alert = [{"detector": "evolution_burn", "class": "AIYE_EVOLUTION"}]
        events = t._reconcile_ttl(pauses, cfg, now, alerts=bursting_alert)
        self.assertEqual(events[0]["action"], "escalated")
        self.assertTrue(pauses["AIYE_EVOLUTION"]["escalated"])

    def test_release_lifts_immediately(self):
        root = _mkroot()
        now = t.utc_now()
        t.write_class_pause(root, {"AIYE_EVOLUTION": {"until": t.iso(now + timedelta(hours=2)), "reason": "x"}})
        t.release(root, "AIYE_EVOLUTION", by="owner-chat")
        self.assertIsNone(t.is_paused(root, "AIYE_EVOLUTION", now=now))

    def test_owner_pause_rejects_non_background_class(self):
        root = _mkroot()
        with self.assertRaises(ValueError):
            t.owner_pause(root, "HESTIA", hours=1)

    def test_owner_pause_accepts_background_class(self):
        root = _mkroot()
        t.owner_pause(root, "AIYE_EVOLUTION", hours=1)
        self.assertIsNotNone(t.is_paused(root, "AIYE_EVOLUTION"))


class SafetyNeverPausedTests(unittest.TestCase):
    """Owner decision 2026-10-26: gates, provider blocks, interactive owner work, HESTIA, accounts,
    money and data deletion are never touched. These tests pin the never-paused half of that rule."""

    def test_huge_safety_client_spend_never_produces_a_pause_event(self):
        root = _mkroot()
        now = t.utc_now().replace(minute=30)
        for client in ("CLAUDE_CODE", "CHATGPT", "HESTIA"):
            _job(root, client=client, agent="claude", tokens=9_000_000, ended_at=now)
        result = t.tick(root, now=now)
        self.assertEqual(result["pause_events"], [])
        self.assertEqual(t.read_class_pause(root), {})
        alert_classes = {a.get("class") for a in result["alerts"] if a["detector"] == "safety_exemption"}
        self.assertEqual(alert_classes, {"CLAUDE_CODE", "CHATGPT", "HESTIA"})


class DoctorStatusDigestTests(unittest.TestCase):
    def test_human_lines_for_active_and_escalated_pause(self):
        root = _mkroot()
        now = t.utc_now()
        t.write_class_pause(root, {
            "AIYE_EVOLUTION": {"until": t.iso(now + timedelta(hours=1)), "reason": "burn", "repause_count": 0},
        })
        lines = t.human_lines(root, now=now)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("HUMAN:"))

    def test_status_never_mutates_or_ticks(self):
        root = _mkroot()
        before = (root / "treasurer").exists()
        self.assertFalse(before)
        s = t.status(root)
        self.assertEqual(s["paused"], {})
        self.assertFalse((root / "treasurer" / "state.json").exists())

    def test_digest_counts_alerts_by_detector(self):
        root = _mkroot()
        now = t.utc_now()
        t.append_alert(root, {"detector": "duplicate_orders", "at": t.iso(now)})
        t.append_alert(root, {"detector": "duplicate_orders", "at": t.iso(now)})
        t.append_alert(root, {"detector": "blind_accounting", "at": t.iso(now - timedelta(hours=30))})  # outside window
        digest = t.build_digest(root, window_hours=24, now=now)
        self.assertEqual(digest["by_detector"], {"duplicate_orders": 2})


class WatcherCostOnRealisticTreeTests(unittest.TestCase):
    def test_tick_stays_under_five_seconds_on_a_few_hundred_jobs(self):
        root = _mkroot()
        now = t.utc_now()
        for i in range(300):
            _job(root, client="AIYE_EVOLUTION" if i % 5 else "CHATGPT", agent="opencode", tokens=1000,
                 ended_at=now - timedelta(hours=i % 48))
        for i in range(20):
            _order(root, ticket=f"T-{i}", created_at=now - timedelta(minutes=i))
        for i in range(10):
            _case(root, case_id=f"ev-{i:020x}", phase="NEEDS_REVIEW", reason_code="three_repair_attempts_exhausted", at=now)
        result = t.tick(root, now=now)
        self.assertLess(result["duration_ms"], 5000)
        self.assertEqual(result["errors"], [])


class IncidentReplayTests(unittest.TestCase):
    """Reconstructs the shape of the 2026-10-25/26 incident (order brief, Background section):
    15 evolution cases x 3 repair cycles (~20.3M tokens), a free-tier model with zero successes
    (~12M tokens), and ~5.9M tokens of paid quota - all under client AIYE_EVOLUTION. The real
    jobs folder was not accessible from this run (see module docstring); this is a modeled
    reconstruction, not a read of the real incident data."""

    def test_replay_would_have_tripped_the_burn_detector_and_paused_evolution(self):
        root = _mkroot()
        now = t.utc_now().replace(minute=45)
        # quiet 7-day baseline
        for d in range(1, 8):
            _job(root, client="AIYE_EVOLUTION", agent="opencode", tokens=8000, ended_at=now - timedelta(days=d))
        # the incident hour: 15 cases, 3 cycles each, split across a free model (zero success) and a paid one
        for case_n in range(15):
            ticket = f"HUB-EVO-{case_n:08x}"
            for cycle in range(3):
                model = "openrouter/free-model" if case_n < 9 else "codex/paid-model"
                tokens = 900_000 if model.startswith("openrouter") else 437_000
                _job(root, client="AIYE_EVOLUTION", agent="opencode", tokens=tokens,
                     ended_at=now, ticket=ticket, model=model)
        result = t.tick(root, now=now)
        pause_classes = {e["class"] for e in result["pause_events"] if e["action"] == "paused"}
        self.assertIn("AIYE_EVOLUTION", pause_classes)
        self.assertIsNotNone(t.is_paused(root, "AIYE_EVOLUTION", now=now))
        burn_alerts = [a for a in result["alerts"] if a["detector"] == "evolution_burn"]
        self.assertEqual(len(burn_alerts), 1)
        self.assertGreater(burn_alerts[0]["current_hour_tokens"], 20_000_000)


if __name__ == "__main__":
    unittest.main()
