"""Weekly pace gate for paid executors (owner 2026-12-26, option B)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pacing

NOW = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
WEEK = 10080


def win(used=0.5, forecast=None, resets_in_h=72, stale=False, age=3, minutes=WEEK):
    return {"window_minutes": minutes, "used_fraction": used, "forecast_fraction": forecast,
            "resets_at": (NOW + timedelta(hours=resets_in_h)).isoformat(), "stale": stale, "observed_age_minutes": age}


class Ledger:
    """windows_of() stand-in: key -> list of windows, changeable between calls."""
    def __init__(self, **by_key):
        self.by_key = by_key

    def __call__(self, key, now):
        return self.by_key.get(key, [])


class PacingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def cfg(self, **kw):
        (self.root / "pacing.json").write_text(json.dumps(kw), encoding="utf-8")

    def closed(self, ledger):
        return pacing.closed_agents(self.root, NOW, windows_of=ledger)

    def test_forecast_closes_above_and_opens_below_with_hysteresis(self):
        self.assertEqual(self.closed(Ledger(cursor=[win(0.52, 1.14)])).keys(), {"cursor"})
        self.assertEqual(set(self.closed(Ledger(cursor=[win(0.5, 1.00)]))), {"cursor"})     # 1.00 is inside the band: stays closed
        self.assertEqual(self.closed(Ledger(cursor=[win(0.5, 0.94)])), {})                  # below 0.95: open
        self.assertEqual(self.closed(Ledger(cursor=[win(0.5, 1.00)])), {})                  # inside the band while OPEN: stays open
        self.assertEqual(self.closed(Ledger(cursor=[win(0.5, 1.04)])), {})                  # not above 1.05 yet
        self.assertEqual(set(self.closed(Ledger(cursor=[win(0.5, 1.06)]))), {"cursor"})

    def test_state_survives_between_calls_through_the_state_file(self):
        self.closed(Ledger(codex=[win(0.5, 1.2)]))
        self.assertTrue((self.root / "state" / "pacing.json").exists())
        self.assertEqual(set(self.closed(Ledger(codex=[win(0.5, 1.0)]))), {"codex"})

    def test_fallback_without_a_forecast_uses_the_lead_over_the_linear_schedule(self):
        # 6.15 days left of 7 -> 12% elapsed. Codex today: 34% used -> lead 0.22 < 0.25: open; 67% used -> lead 0.55: closed.
        self.assertEqual(self.closed(Ledger(codex=[win(0.34, None, resets_in_h=24 * 6.15)])), {})
        self.assertEqual(set(self.closed(Ledger(codex2=[win(0.67, None, resets_in_h=24 * 6.15)]))), {"codex2"})
        rows = pacing.evaluate(self.root, NOW, windows_of=Ledger(codex2=[win(0.67, None, resets_in_h=24 * 6.15)]), persist=False)
        self.assertEqual(rows["codex2"]["basis"], "linear_lead")
        self.assertAlmostEqual(rows["codex2"]["pace"], 0.67 - (1 - 6.15 / 7), places=2)

    def test_fallback_hysteresis(self):
        led = lambda used: Ledger(codex=[win(used, None, resets_in_h=24 * 3.5)])           # half the week elapsed
        self.assertEqual(set(self.closed(led(0.80))), {"codex"})                           # lead 0.30 > 0.25: closes
        self.assertEqual(set(self.closed(led(0.67))), {"codex"})                           # lead 0.17 is inside the band: stays closed
        self.assertEqual(self.closed(led(0.60)), {})                                       # lead 0.10 < 0.15: opens
        self.assertEqual(self.closed(led(0.67)), {})                                       # lead 0.17 inside the band while open: stays open
        self.assertEqual(set(self.closed(led(0.76))), {"codex"})                           # lead 0.26: closes again

    def test_no_data_never_closes_and_drops_a_closure(self):
        self.assertEqual(self.closed(Ledger(cursor=[win(0.9, 1.5, stale=True)])), {})
        self.assertEqual(self.closed(Ledger(cursor=[win(0.9, 1.5, age=2000)])), {})
        self.assertEqual(self.closed(Ledger(cursor=[])), {})
        self.assertEqual(self.closed(Ledger()), {})
        self.assertEqual(set(self.closed(Ledger(cursor=[win(0.5, 1.5)]))), {"cursor"})
        self.assertEqual(self.closed(Ledger(cursor=[win(0.5, 1.5, stale=True)])), {})      # stale after a closure: fail open
        rows = pacing.evaluate(self.root, NOW, windows_of=Ledger(cursor=[]), persist=False)
        self.assertEqual(rows["cursor"]["state"], "no_data")

    def test_a_broken_ledger_is_no_data(self):
        def boom(key, now):
            raise RuntimeError("ledger unreadable")
        self.assertEqual(pacing.closed_agents(self.root, NOW, windows_of=boom), {})

    def test_only_weekly_windows_count(self):
        self.assertEqual(self.closed(Ledger(claude=[win(0.9, 1.6, minutes=300)])), {})
        self.assertEqual(set(self.closed(Ledger(claude=[win(0.1, 0.2, minutes=300), win(0.5, 1.3)]))), {"claude"})

    def test_only_listed_providers_are_paced(self):
        self.assertEqual(self.closed(Ledger(opencode=[win(0.9, 1.6)], tyumgu=[win(0.9, 1.6)])), {})
        self.cfg(providers=["opencode"])
        self.assertEqual(set(self.closed(Ledger(opencode=[win(0.9, 1.6)]))), {"opencode"})

    def test_cursor_auto_pool_closes_the_cursor_agent(self):
        self.assertEqual(set(self.closed(Ledger(cursor_auto=[win(0.5, 1.2)]))), {"cursor"})

    def test_auto_avoids_the_closed_provider(self):
        led = Ledger(cursor=[win(0.5, 1.2)])
        spec, note = pacing.intake(self.root, {"agent": "auto", "avoid": ["kimi"]}, False, NOW, windows_of=led)
        self.assertEqual(spec["avoid"], ["kimi", "cursor"])
        self.assertEqual(note["kind"], "avoided")
        self.assertEqual(pacing.advice(note)["code"], "paced_by_weekly_forecast")

    def test_named_executor_is_refused_with_a_clear_text(self):
        led = Ledger(cursor=[win(0.524, 1.43, resets_in_h=60)])
        with self.assertRaises(ValueError) as cm:
            pacing.intake(self.root, {"agent": "cursor", "model": "x"}, False, NOW, windows_of=led)
        text = str(cm.exception)
        self.assertTrue(text.startswith("PACED_BY_WEEKLY_FORECAST"))
        for part in ("cursor", "143%", "52%", "urgent=true", "escalation_reason", "resets", "blocked.json"):
            self.assertIn(part, text)

    def test_urgent_and_escalation_pass(self):
        led = Ledger(cursor=[win(0.5, 1.4)])
        for extra, why in (({"urgent": True}, "urgent"), ({"escalation_reason": "jx-1: failed"}, "escalation_reason"),
                           ({"urgency": "now"}, "urgency=now"), ({"urgency": "today"}, "urgency=today"),
                           ({"paid_ok": "needed"}, "paid_ok"), ({"owner_approved": "yes"}, "owner_approved"),
                           ({"client": "OWNER"}, "owner_client")):
            spec, note = pacing.intake(self.root, {"agent": "cursor", **extra}, False, NOW, windows_of=led)
            self.assertEqual(note["kind"], "passed", extra)
            self.assertEqual(note["reason"], why)
            self.assertEqual(pacing.advice(note)["code"], "paced_provider_urgent_pass")
            self.assertEqual(spec["agent"], "cursor")

    def test_low_priority_urgencies_are_not_urgent(self):
        led = Ledger(cursor=[win(0.5, 1.4)])
        for extra in ({}, {"urgency": "whenever"}, {"urgency": "by_morning"}, {"client": "SLEEPWALK"}, {"client": "AIYE_EVOLUTION"},
                      {"experiment": "sampling"}, {"urgent": False}):
            with self.assertRaises(ValueError, msg=extra):
                pacing.intake(self.root, {"agent": "cursor", **extra}, False, NOW, windows_of=led)

    def test_hub_internal_jobs_pass(self):
        led = Ledger(cursor=[win(0.5, 1.4)])
        spec, note = pacing.intake(self.root, {"agent": "cursor"}, True, NOW, windows_of=led)
        self.assertEqual(note["reason"], "hub_internal")

    def test_an_open_provider_is_untouched(self):
        led = Ledger(cursor=[win(0.2, 0.5)])
        spec, note = pacing.intake(self.root, {"agent": "cursor"}, False, NOW, windows_of=led)
        self.assertIsNone(note)
        self.assertEqual(spec, {"agent": "cursor"})

    def test_kill_switch(self):
        self.cfg(enabled=False)
        led = Ledger(cursor=[win(0.5, 1.9)])
        spec, note = pacing.intake(self.root, {"agent": "cursor"}, False, NOW, windows_of=led)
        self.assertIsNone(note)
        self.assertEqual(pacing.status(self.root), {"enabled": False, "providers": {}})

    def test_config_is_read_at_every_call(self):
        led = Ledger(cursor=[win(0.5, 1.2)])
        self.assertEqual(set(self.closed(led)), {"cursor"})
        self.cfg(close_above=1.5, open_below=1.4)
        self.assertEqual(self.closed(led), {})

    def test_independent_of_the_owners_block_file(self):
        (self.root / "blocked.json").write_text(json.dumps({"agents": ["cursor"]}), encoding="utf-8")
        before = (self.root / "blocked.json").read_text(encoding="utf-8")
        self.closed(Ledger(codex=[win(0.5, 1.4)]))
        self.assertEqual((self.root / "blocked.json").read_text(encoding="utf-8"), before)      # pacing never writes there
        # and a pacing closure does not need blocked.json: nothing is blocked, codex is still closed
        (self.root / "blocked.json").unlink()
        self.assertEqual(set(self.closed(Ledger(codex=[win(0.5, 1.4)]))), {"codex"})
        import block
        self.assertNotIn("codex", set(block.agents(self.root)))

    def test_status_rows_for_data_json(self):
        import pacing as p
        orig = p._default_windows
        p._default_windows = Ledger(cursor=[win(0.52, 1.14)])
        try:
            st = p.status(self.root)
        finally:
            p._default_windows = orig
        row = st["providers"]["cursor"]
        self.assertEqual((st["enabled"], row["state"], row["closed"], row["basis"]), (True, "closed", True, "forecast"))
        self.assertEqual((row["close_above"], row["open_below"]), (1.05, 0.95))
        self.assertEqual(st["providers"]["codex"]["state"], "no_data")


class SubmitIntegrationTests(unittest.TestCase):
    """validate() wiring: the gate runs at intake, before routing."""
    def test_validate_refuses_a_named_closed_executor_and_auto_avoids(self):
        import executor
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            orig = pacing._default_windows
            pacing._default_windows = Ledger(cursor=[win(0.5, 1.3)])
            real_now = pacing._now
            pacing._now = lambda: NOW
            try:
                with self.assertRaises(ValueError) as cm:
                    executor.validate({"agent": "cursor", "prompt": "hello", "kind": "reasoning"}, root)
                self.assertIn("PACED_BY_WEEKLY_FORECAST", str(cm.exception))
                clean = executor.validate({"agent": "cursor", "prompt": "hello", "kind": "reasoning", "urgent": True}, root)
                self.assertEqual(clean["agent"], "cursor")
                self.assertTrue(clean["urgent"])
                self.assertIn("paced_provider_urgent_pass", [a["code"] for a in clean.get("advice", [])])
                clean = executor.validate({"agent": "auto", "prompt": "hello", "kind": "reasoning"}, root)
                self.assertNotEqual(clean["agent"], "cursor")
                self.assertIn("cursor", clean["avoid"])
            finally:
                pacing._default_windows, pacing._now = orig, real_now


if __name__ == "__main__":
    unittest.main()
