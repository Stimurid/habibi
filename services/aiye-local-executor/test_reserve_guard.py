"""HUB-5H-GUARD-001: per-window reserve, wait instead of cancel, backoff, pin yield."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import io
import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import executor as ex
from test_executor import ExecBase
import dashboard
import pin


class ReserveGuardTests(ExecBase):
    seed_budget = False

    def _observe(self, provider, used, window, resets_at=None):
        reset = resets_at or (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        ex.budget.record_observation(provider, used, window, reset, "stub collector")

    def test_routing_rules_reserves_match_budget_defaults(self):
        data = json.loads(ex.ROUTING_RULES.read_text(encoding="utf-8"))
        reserves = data["reserves"]
        self.assertEqual(reserves["claude"]["300"], 0.30)
        self.assertEqual(reserves["claude"]["10080"], 0.10)
        self.assertEqual(reserves["codex"]["*"], 0.05)
        self.assertEqual(reserves["codex2"]["*"], 0.05)
        self.assertEqual(reserves["default"], 0.05)
        self.assertEqual(ex.budget.reserve_for("claude", 300), reserves["claude"]["300"])

    def test_surplus_and_models_show_per_window_reserve(self):
        self._observe("claude", 0.20, 300)
        self._observe("claude", 0.05, 10080)
        score = ex.budget.surplus("claude")
        self.assertIn(300, score["reserves"])
        self.assertAlmostEqual(score["reserves"][300], 0.30)
        out = io.StringIO()
        with patch("sys.stdout", out):
            ex._main(["--root", str(self.root), "surplus"])
        text = out.getvalue()
        self.assertIn("reserve", text.splitlines()[0])
        self.assertIn("0.300", text)
        models_out = io.StringIO()
        with patch("sys.stdout", models_out):
            ex._main(["--root", str(self.root), "models"])
        models_text = models_out.getvalue()
        self.assertIn("reserve", models_text.lower())
        self.assertIn("claude", models_text)
        self.assertIn("300", models_text)
        self.assertIn("0.30", models_text)

    def test_dashboard_windows_carry_active_reserve(self):
        self._observe("claude", 0.20, 300)
        rows = {r["provider"]: r for r in dashboard.data(self.root)["limits"]}
        five = next(w for w in rows["claude"]["windows"] if w["window_minutes"] == 300)
        self.assertAlmostEqual(five["reserve"], 0.30)
        self.assertAlmostEqual(five["usable"], 0.70)

    def test_claude_5h_window_reserve_line_exhausts_the_provider(self):
        # The 5h window keeps 30% for the owner and the orchestrator, so the hub
        # stops starting Claude work at 70% of that window instead of at the flat
        # 93% global cutoff.
        self._observe("claude", 0.60, 300)
        self.assertNotEqual(ex.budget.assess("claude").state, ex.budget.EXHAUSTED)
        self._observe("claude", 0.75, 300)
        self.assertEqual(ex.budget.assess("claude").state, ex.budget.EXHAUSTED)
        self.assertAlmostEqual(ex.budget.reserve_for("claude", 300), 0.30)

    def test_global_mode_keeps_the_single_flat_reserve(self):
        self._observe("claude", 0.75, 300)
        with patch.dict(os.environ, {"AIYE_RESERVE_MODE": "global"}):
            # global mode: one 7% cutoff for every window, so 75% is still usable
            self.assertNotEqual(ex.budget.assess("claude").state, ex.budget.EXHAUSTED)
            self.assertAlmostEqual(ex.budget.reserve_for("claude", 300), 0.05)

    def test_unlocked_job_is_rerouted_not_cancelled(self):
        request = {"agent": "claude", "kind": "unknown", "prompt": "Review HUB-42", "agent_locked": False}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        self._observe("claude", 0.71, 300)
        with patch.object(ex, "_run_job"):
            started = ex.schedule(self.root, {})
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertNotEqual(spec["agent"], "claude")
        self.assertEqual(spec.get("rerouted_from"), "claude")
        self.assertIn(jid, started)
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "status.json")["state"], "QUEUED")

    def test_locked_job_waits_with_visible_reset_and_does_not_cancel_dependents(self):
        reset = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            parent = ex.submit(self.root, {"agent": "claude", "kind": "unknown",
                                           "prompt": "parent HUB-42", "agent_locked": True})
            child = ex.submit(self.root, {"agent": "codex", "kind": "unknown",
                                          "prompt": "child HUB-42", "after": parent})
        self._observe("claude", 0.71, 300, reset)
        with patch.object(ex, "_run_job") as run:
            started = ex.schedule(self.root, {})
        self.assertNotIn(parent, started)
        self.assertNotIn(child, started)
        status = ex.json_read(ex.job_dir(self.root, parent) / "status.json")
        self.assertEqual(status["state"], "QUEUED")
        self.assertIn("BUDGET_RESERVE_WAIT", status.get("wait_reason", ""))
        self.assertEqual(status.get("reserve_resets_at"), reset)
        self.assertEqual(ex.json_read(ex.job_dir(self.root, child) / "status.json")["state"], "QUEUED")
        run.assert_not_called()

    def test_locked_job_cancels_only_after_max_wait(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": "", "AIYE_RESERVE_WAIT_HOURS": "8"}):
            jid = ex.submit(self.root, {"agent": "claude", "kind": "unknown",
                                        "prompt": "Review HUB-42", "agent_locked": True})
        self._observe("claude", 0.71, 300)
        stale = (datetime.now(timezone.utc) - timedelta(hours=8, minutes=1)).isoformat()
        ex.set_status(self.root, jid, "QUEUED", reserve_wait_since=stale,
                      wait_reason="BUDGET_RESERVE_WAIT: fixture")
        with patch.object(ex, "_run_job") as run:
            self.assertNotIn(jid, ex.schedule(self.root, {}))
        status = ex.json_read(ex.job_dir(self.root, jid) / "status.json")
        self.assertEqual(status["state"], "CANCELLED")
        self.assertIn("BUDGET_RESERVE_EXHAUSTED", status["reason"])
        run.assert_not_called()

    def test_pin_yields_when_pinned_agent_is_over_reserve_and_returns_when_room(self):
        pin.set_pin(self.root, "claude", "all", ex.PROVIDERS)
        self._observe("claude", 0.71, 300)
        over = ex.validate({"agent": "auto", "kind": "code", "role": "implement",
                            "prompt": "Write a function", "agent_locked": False}, self.root)
        self.assertNotEqual(over["agent"], "claude")
        self.assertNotEqual((over.get("routing") or {}).get("decision"), "PINNED")
        self._observe("claude", 0.20, 300)
        back = ex.validate({"agent": "auto", "kind": "code", "role": "implement",
                            "prompt": "Write a function", "agent_locked": False}, self.root)
        self.assertEqual(back["agent"], "claude")
        self.assertEqual(back["routing"]["decision"], "PINNED")

    def test_running_claude_jobs_raise_estimated_use_on_the_5h_window(self):
        self._observe("claude", 0.50, 300)
        folder = ex.job_dir(self.root, "jx-aaaaaaaa0001")
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "claude", "model": "sonnet"}), encoding="utf-8")
        (folder / "status.json").write_text(json.dumps({"state": "RUNNING"}), encoding="utf-8")
        with patch.object(ex.budget, "model_stats", return_value=[{
                "provider": "claude", "model": "sonnet", "avg_tokens_per_job": 80_000}]), \
             patch.object(ex, "claude_window_tokens", return_value=200_000):
            # 0.50 observed + 80k/200k = 0.90 estimated on the 5h window, past its
            # 70% reserve line: the hub must see the window as exhausted.
            extra = ex.claude_running_used_estimate(self.root)
            self.assertGreaterEqual(extra, 0.40)
            self.assertGreaterEqual(ex.claude_five_hour_used(self.root), 0.90)
