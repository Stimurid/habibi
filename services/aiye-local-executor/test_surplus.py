"""Offline SURPLUS acceptance: real temporary ledger, no provider calls."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
from test_executor import ExecBase


class SurplusTests(ExecBase):
    seed_budget = False

    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
        self.env = patch.dict(os.environ, {"AIYE_SURPLUS": "on"})
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in ("SURPLUS_PROVIDERS", "SURPLUS_MAX_BONUS", "SURPLUS_HORIZON_HOURS", "SURPLUS_HORIZON_FRACTION",
                     "SURPLUS_MIN_HEADROOM", "SURPLUS_PROMOTION_THRESHOLD"):
            os.environ.pop("AIYE_" + name, None)
        self.clock = patch.object(ex.budget, "_now", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def observe(self, provider="codex", used=.1, hours=6, window=10080):
        return ex.budget.record_observation(provider, used, window,
                    (self.now + timedelta(hours=hours)).isoformat() if hours is not None else None,
                    "surplus-test")

    def age_last_observation(self, minutes):
        path = ex.budget.BUDGET_DIR / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows[-1]["at"] = (self.now - timedelta(minutes=minutes)).isoformat()
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def clean(self, **kw):
        return ex.validate(self.spec(**{"agent": "codex", "role": "implement",
                                       "urgency": "today", **kw}), self.root)

    def test_a1_pure_ledger_score_without_collectors_or_writes(self):
        self.observe("claude")
        before = {p.name: p.read_bytes() for p in ex.budget.BUDGET_DIR.iterdir()}
        with patch.object(ex.budget, "_extra_tokens", side_effect=AssertionError("collector")):
            first = ex.budget.surplus("claude", self.now)
            self.assertEqual(first, ex.budget.surplus("claude", self.now))
            self.assertEqual(ex.budget.surplus("opencode", self.now)["bonus"], 0)
        self.assertEqual(before, {p.name: p.read_bytes() for p in ex.budget.BUDGET_DIR.iterdir()})

    def test_a2_owner_weekly_cases(self):
        # .6 with 6 h left: forecast .62 leaves a ~31% tail, i.e. a burn-down case under the 2026-11-26 scale (it was a yellow veto before)
        for used, hours, positive in ((.1, 6, True), (.1, 140, False), (.6, 6, True), (.9, 6, False), (.7, 6, False)):
            with self.subTest(used=used, hours=hours):
                self.observe(used=used, hours=hours)
                s = ex.budget.surplus("codex", self.now)
                self.assertEqual(s["bonus"] > 0, positive)
                if positive:
                    self.assertAlmostEqual(s["bonus"], 3 * (1 - s["forecast"]) * (48 - 6) / 48)

    def test_missing_expired_reset_and_void_do_not_grant_surplus(self):
        for hours in (None, 0, -1):
            self.observe(hours=hours)
            self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)
        self.observe()
        ex.budget.record_void("codex", "untrustworthy")
        self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)

    def test_all_windows_veto_pressure_and_limit_hit(self):
        for used in (.65, .93, .99):
            self.observe("codex2", used, 1, 300)
            self.observe("codex2")  # green observation LAST must not hide pressure
            self.assertEqual(ex.budget.surplus("codex2", self.now)["bonus"], 0)
        self.observe("codex2", .05, 1, 300)
        self.assertGreater(ex.budget.surplus("codex2", self.now)["bonus"], 0)
        ex.budget.record_limit_hit("codex2", "quota", (self.now + timedelta(hours=1)).isoformat())
        self.assertEqual(ex.budget.surplus("codex2", self.now)["bonus"], 0)

    def test_older_active_limit_hit_vetoes_after_newer_expired_hit(self):
        self.observe()
        ex.budget.record_limit_hit("codex", "weekly", (self.now + timedelta(hours=6)).isoformat())
        ex.budget.record_limit_hit("codex", "short", (self.now - timedelta(minutes=6)).isoformat())
        self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)
        self.assertEqual(ex.budget.assess("codex", self.now).state, ex.budget.EXHAUSTED)

    def test_codex_collector_preserves_source_measurement_time(self):
        source = self.root / "codex-sessions"
        source.mkdir()
        path = source / "snapshot.jsonl"
        old = self.now - timedelta(hours=4)
        payload = {"timestamp": old.isoformat(), "payload": {"rate_limits": {
            "primary": {"used_percent": 10, "window_minutes": 10080,
                        "resets_at": int((self.now + timedelta(hours=6)).timestamp())}}}}
        path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        with patch.object(ex.collectors, "CODEX_SESSIONS", source):
            observation = ex.collectors.collect_codex()
        self.assertEqual(observation["observed_at"], old.isoformat(timespec="seconds"))
        self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)

    def test_newer_identical_codex_snapshot_refreshes_measurement(self):
        source = self.root / "codex-sessions"
        source.mkdir()
        path = source / "snapshot.jsonl"
        reset = int((self.now + timedelta(hours=6)).timestamp())
        def write_snapshot(at):
            payload = {"timestamp": at.isoformat(), "payload": {"rate_limits": {
                "primary": {"used_percent": 10, "window_minutes": 10080, "resets_at": reset}}}}
            path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        old = self.now - timedelta(hours=4)
        write_snapshot(old)
        with patch.object(ex.collectors, "CODEX_SESSIONS", source):
            ex.collectors.collect_codex()
            write_snapshot(self.now)
            updated = ex.collectors.collect_codex()
            duplicate = ex.collectors.collect_codex()
        self.assertIsNotNone(updated)
        self.assertIsNone(duplicate)
        self.assertEqual(updated["observed_at"], self.now.isoformat(timespec="seconds"))
        self.assertEqual(ex.budget.window_assessments("codex", self.now)[0]["observed_age_minutes"], 0)
        self.assertGreater(ex.budget.surplus("codex", self.now)["bonus"], 0)

    def test_assess_skips_corrupt_values_and_checks_all_active_hits(self):
        self.observe()
        path = ex.budget.BUDGET_DIR / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows.append({"type": "observation", "provider": "codex", "window": 10080,
                     "used_fraction": "corrupt", "at": self.now.isoformat()})
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        self.assertIn(ex.budget.assess("codex", self.now).state, (ex.budget.GREEN, ex.budget.UNDER))   # 10% used with 6 h left: a tail
        self.assertGreater(ex.budget.surplus("codex", self.now)["bonus"], 0)
        ex.budget.record_limit_hit("codex", "active", (self.now + timedelta(hours=2)).isoformat())
        ex.budget.record_limit_hit("codex", "expired", (self.now - timedelta(minutes=1)).isoformat())
        self.assertEqual(ex.budget.assess("codex", self.now).state, ex.budget.EXHAUSTED)

    def test_assess_corrupt_old_limit_hit_does_not_break_order_when_off(self):
        self.observe()
        path = ex.budget.BUDGET_DIR / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows.insert(0, {"type": "limit_hit", "provider": "codex", "at":
                        (self.now - timedelta(days=40)).isoformat(), "resets_at": "corrupt"})
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        with patch.dict(os.environ, {"AIYE_SURPLUS": "off"}):
            self.assertTrue(ex.budget.order([("codex", "c"), ("ollama", "o")], self.now)[0])

    def test_missing_or_stale_required_window_blocks_promotion(self):
        self.observe("codex2")
        self.assertEqual(ex.budget.surplus("codex2", self.now)["bonus"], 0)
        self.observe("codex2", .05, 1, 300)
        self.age_last_observation(120)
        self.assertEqual(ex.budget.surplus("codex2", self.now)["bonus"], 0)
        self.assertNotIn("surplus", self.clean(agent="codex2"))

    def test_corrupt_ledger_records_behave_as_absent_with_switch_on_and_off(self):
        self.observe("codex", .1, 6)
        path = ex.budget.BUDGET_DIR / "events.jsonl"
        healthy = path.read_text(encoding="utf-8")
        candidates = [("codex", "codex"), ("ollama", "ollama")]
        for switch in ("off", "on"):
            with patch.dict(os.environ, {"AIYE_SURPLUS": switch}):
                baseline = ex.budget.order(candidates, self.now)
                baseline_score = ex.budget.surplus("codex", self.now)["bonus"]
                bad = [
                    {"type": "observation", "provider": "codex", "window": "corrupt",
                     "used_fraction": .1, "at": self.now.isoformat()},
                    {"type": "observation", "provider": "codex", "window": 10080,
                     "used_fraction": "corrupt", "at": self.now.isoformat()},
                    {"type": "limit_hit", "provider": "codex", "at":
                     (self.now - timedelta(days=40)).isoformat(), "resets_at": "corrupt"},
                    {"type": "limit_hit", "provider": "codex", "at": self.now.isoformat(),
                     "consumed_at_hit": {"10080": {"tokens": "corrupt"}}},
                    {"type": "observation", "provider": "codex", "window": 10080,
                     "used_fraction": False, "at": self.now.isoformat()},
                    {"type": "observation", "provider": "codex", "window": 10080,
                     "used_fraction": .1, "at": self.now.isoformat(), "observed_at": []},
                    {"type": "observation", "provider": "codex", "window": 10080,
                     "used_fraction": .1, "at": self.now.isoformat(), "resets_at": {}},
                    {"type": "observation", "provider": "codex", "window": 10080,
                     "used_fraction": .1, "at": self.now.isoformat(), "resets_at": ""},
                    {"type": "observation", "provider": "codex", "window": 10 ** 400,
                     "used_fraction": .1, "at": self.now.isoformat()},
                    {"type": "limit_hit", "provider": "codex", "at": self.now.isoformat(),
                     "resets_at": []},
                ]
                path.write_text("".join(json.dumps(row) + "\n" for row in bad) + healthy +
                                '{"type":"observation"', encoding="utf-8")
                self.assertEqual(ex.budget.order(candidates, self.now), baseline)
                self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], baseline_score)
                path.write_text(healthy, encoding="utf-8")

    def test_ledger_parse_failures_preserve_healthy_record_and_order(self):
        self.observe("codex", .1, 6)
        path = ex.budget.BUDGET_DIR / "events.jsonl"
        healthy = path.read_bytes()
        candidates = [("ollama", "ollama"), ("local", "local"),
                      ("override", "override"), ("other", "other"),
                      ("codex", "codex")]
        damaged_lines = {
            "cut_utf8_last_line": b'{"type":"observation","provider":"codex","note":"' + "é".encode("utf-8")[:1],
            "oversized_integer": b'{"type":"observation","provider":"codex","window":' + b"9" * 5000 + b"}\n",
            "deep_nesting": b"[" * 100000 + b"]" * 100000 + b"\n",
        }
        for switch in ("off", "on"):
            with patch.dict(os.environ, {"AIYE_SURPLUS": switch}):
                baseline_events = ex.budget.events("codex")
                baseline_order = ex.budget.order(candidates, self.now)
                baseline_bonus = ex.budget.surplus("codex", self.now)["bonus"]
                if switch == "on":
                    self.assertGreater(baseline_bonus, 0)
                for name, damaged in damaged_lines.items():
                    with self.subTest(switch=switch, damaged=name):
                        path.write_bytes(healthy + damaged)
                        self.assertEqual(ex.budget.events("codex"), baseline_events)
                        self.assertEqual(ex.budget.order(candidates, self.now), baseline_order)
                        self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], baseline_bonus)
                        path.write_bytes(healthy)

    def test_cli_diagnostics_belong_to_bonus_window(self):
        self.observe("codex2", .1, 6, 10080)
        self.observe("codex2", .1, 1, 300)  # required short window is stale
        self.age_last_observation(120)
        score = ex.budget.surplus("codex2", self.now)
        self.assertEqual(score["bonus"], 0)
        self.assertEqual(score["window"], 10080)
        self.assertEqual(score["observed_age_minutes"], 0)
        self.assertEqual(score["reason"], "missing or stale required window")
        output = io.StringIO()
        frozen_datetime = type("FrozenDateTime", (datetime,), {"now": classmethod(lambda cls, tz=None: self.now)})
        with contextlib.redirect_stdout(output), patch.object(ex, "datetime", frozen_datetime):
            ex.main(["--root", str(self.root), "surplus"])
        row = next(line for line in output.getvalue().splitlines() if line.startswith("codex2 "))
        header = output.getvalue().splitlines()[0]
        self.assertEqual(row[header.index("window"):header.index("state")].strip(), "10080")
        self.assertEqual(row[header.index("age_min"):header.index("reason")].strip(), "0")
        self.assertTrue(row.endswith(" missing or stale required window"))

    def test_stale_long_required_window_also_blocks_fresh_short(self):
        self.observe("codex2", .1, 6, 10080)
        self.age_last_observation(120)
        self.observe("codex2", .1, 1, 300)
        score = ex.budget.surplus("codex2", self.now)
        self.assertEqual(score["bonus"], 0)
        self.assertEqual(score["window"], 300)
        self.assertEqual(score["observed_age_minutes"], 0)
        self.assertEqual(score["reason"], "missing or stale required window")

    def test_opencode_monthly_balance_window_is_a_complete_plan(self):
        self.observe("opencode", .1, 6, 43200)
        score = ex.budget.surplus("opencode", self.now)
        self.assertGreater(score["bonus"], 0)

    def test_unlisted_collector_window_vetoes_bonus(self):
        self.observe("codex", .9, 1, 300)
        self.observe("codex", .1, 6, 10080)
        self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)

    def test_observation_age_boundary_and_stale_cli_reason(self):
        self.observe()
        self.age_last_observation(30)
        self.assertGreater(ex.budget.surplus("codex", self.now)["bonus"], 0)
        self.age_last_observation(31)
        score = ex.budget.surplus("codex", self.now)
        self.assertEqual(score["bonus"], 0)
        self.assertEqual(score["observed_age_minutes"], 31)
        self.assertIn("stale", score["reason"])
        self.age_last_observation(30)
        path = ex.budget.BUDGET_DIR / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows[-1]["at"] = (self.now - timedelta(minutes=30, seconds=1)).isoformat()
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)
        self.age_last_observation(180)
        self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)
        self.assertNotIn("surplus", self.clean())
        output = io.StringIO()
        frozen_datetime = type("FrozenDateTime", (datetime,), {
            "now": classmethod(lambda cls, tz=None: self.now)})
        with contextlib.redirect_stdout(output), patch.object(ex, "datetime", frozen_datetime):
            ex.main(["--root", str(self.root), "surplus"])
        self.assertIn("stale observation (>30m)", next(line for line in output.getvalue().splitlines() if line.startswith("codex ")))

    def test_max_window_bonus_not_sum(self):
        self.observe("codex2", .05, .1, 300)
        self.observe("codex2", .1, 6)
        result = ex.budget.surplus("codex2", self.now)
        self.assertEqual(result["window"], 300)
        self.assertLessEqual(result["bonus"], 3)

    def test_a3_reorder_neighbours_with_bounded_bonus_and_off_compatibility(self):
        candidates = [(p, p) for p in ("ollama", "local", "override", "other", "codex")]
        self.observe()
        ordered, _ = ex.budget.order(candidates, self.now)
        self.assertEqual([p for p, _ in ordered], ["ollama", "local", "codex", "override", "other"])
        with patch.dict(os.environ, {"AIYE_SURPLUS": "off"}):
            self.assertEqual(ex.budget.order(candidates, self.now)[0], candidates)

    def test_a3_cannot_pass_candidate_four_positions_earlier_and_caches_per_key(self):
        candidates = [(p, p) for p in ("ollama", "local", "override", "other", "codex")]
        self.observe()
        original = ex.budget.surplus
        with patch.object(ex.budget, "surplus", wraps=original) as scored:
            ordered, _ = ex.budget.order(candidates, self.now)
        self.assertGreaterEqual([key for key, _ in ordered].index("codex"), 1)
        self.assertEqual(scored.call_count, 1)

    def test_a3_pressure_and_ineligible_providers_keep_old_order(self):
        candidates = [(p, p) for p in ("codex", "codex2", "cursor", "openrouter")]
        self.observe("codex", .65)
        self.observe("codex2", .90)
        self.observe("cursor", .99, 6, 43200)
        self.observe("openrouter", .01, .1, 1440)
        enabled = ex.budget.order(candidates, self.now)[0]
        with patch.dict(os.environ, {"AIYE_SURPLUS": "off"}):
            self.assertEqual(enabled, ex.budget.order(candidates, self.now)[0])
        self.assertNotIn("cursor", [p for p, _ in enabled])
        for p in ("anthropic_api", "openrouter", "tyumgu", "gigachat", "gigachat_ultra", "rdc", "ollama"):
            window = ex.budget.WINDOWS.get(p, {}).get("windows", [10080])[0]
            self.observe(p, .01, .1, window)
            self.assertEqual(ex.budget.surplus(p, self.now)["bonus"], 0, p)

    def test_a4_promotion_both_rungs_and_advice(self):
        self.observe()
        # Coding promotions now stop at standard, the owner's ceiling.
        for prompt, before, after in (("short", "cheap", "standard"),):
            clean = self.clean(prompt=prompt)
            self.assertEqual(clean["model_tier"], after)
            self.assertEqual(clean["surplus"]["from_tier"], before)
            self.assertEqual(clean["surplus"]["to_tier"], after)
            self.assertTrue(clean["model_source"].startswith("surplus: "))
            self.assertNotIn("premium_on_implementation", [a["code"] for a in clean["advice"]])
        long_code = self.clean(prompt="x" * 13001)
        self.assertEqual((long_code["model"], long_code["model_tier"]), ("gpt-5.6-sol", "standard"))
        self.assertNotIn("surplus", long_code)
        for urgency in ("today", "by_morning", "whenever"):
            self.assertEqual(self.clean(urgency=urgency)["model_tier"], "standard")
        for role in ("fix", "analyze", "plan"):
            self.assertIn("surplus", self.clean(role=role, urgency="by_morning"))
        review = self.clean(agent="codex", role="review", urgency="by_morning")
        self.assertEqual(review["model_tier"], "premium")  # Sol moved to premium; review still does not surplus-promote.
        self.assertNotIn("surplus", review)
        fast_review = self.clean(agent="codex", role="review", urgency="by_morning", fast_path=True)
        self.assertEqual(fast_review["model_tier"], "premium")  # Fast review keeps the Sol default.
        self.assertNotIn("surplus", fast_review)

    def test_auto_route_uses_surplus_but_preserves_avoid_and_readiness(self):
        self.observe()
        # Share balance is off here on purpose: owner 2026-10-20 put claude ahead of codex in
        # the share targets, which parks Codex at index 3 — beyond what a max surplus bonus of 3
        # can overcome. This test is about surplus vs readiness/avoid, not about share ordering.
        with patch.dict(os.environ, {"AIYE_BALANCE": "off"}), \
                patch.object(ex.collectors, "collect_codex"), patch.object(ex, "sample_pick", return_value=None):
            # cursor (composer-2.5/auto) leads the code rules since 2026-10-26 and has no surplus score; avoid it so that the
            # surplus bonus, not rule order, decides between the remaining candidates.
            clean = self.clean(agent="auto", kind="code", urgency="whenever", avoid=["cursor"])
            self.assertEqual((clean["agent"], clean["model_tier"]), ("codex", "standard"))
            self.assertGreater(clean["routing"]["surplus"]["bonus"], 0)
            self.assertIn("changed candidate order", clean["routing"]["surplus"]["reason"])
            self.assertNotEqual(self.clean(agent="auto", kind="code", avoid=["cursor", "codex"])["agent"], "codex")
            self.readiness(codex="NOT_AUTHENTICATED")
            self.assertNotEqual(self.clean(agent="auto", kind="code", avoid=["cursor"])["agent"], "codex")

    def test_a4_exclusions(self):
        self.observe()
        for kw in ({"model": "gpt-6-luna"}, {"model_tier": "cheap"},
                   {"urgency": "now"}, {"experiment": "test"}, {"sensitive": True},
                   {"role": "classify"},
                   {"role": "review", "fast_path": True}):
            with self.subTest(kw=kw):
                self.assertNotIn("surplus", self.clean(**kw))
        for kw in ({"model_tier": "default"}, {"keep_cli_default": True}):
            with self.subTest(kw=kw):
                clean = self.clean(owner_approved="Explicit CLI default exclusion fixture", **kw)
                self.assertNotIn("surplus", clean)
        with patch.dict(os.environ, {"AIYE_SURPLUS": "off"}):
            self.assertNotIn("surplus", self.clean())
        with patch.dict(os.environ, {"AIYE_SURPLUS_PROMOTION_THRESHOLD": "0"}):
            self.observe(hours=140)
            self.assertNotIn("surplus", self.clean())
        self.observe(hours=40)
        self.assertLess(ex.budget.surplus("codex", self.now)["bonus"], 1)
        self.assertNotIn("surplus", self.clean())

    def test_a4_event_and_spec_persisted_on_submit(self):
        self.observe()
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": "", "AIYE_TICKET_REQUIRED": "0"}):
            jid = ex.submit(self.root, self.spec(agent="codex", role="implement", urgency="whenever"))
        saved = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        events = [json.loads(line) for line in (self.root / "logs/events.jsonl").read_text(encoding="utf-8").splitlines()]
        promoted = [e for e in events if e.get("kind") == "SURPLUS_PROMOTED"]
        self.assertEqual(len(promoted), 1)
        self.assertNotIn("event", promoted[0])
        self.assertEqual(promoted[0]["bonus"], saved["surplus"]["bonus"])

    def test_promotion_preserves_owner_model_block_and_cursor_pool(self):
        self.observe()
        with patch.object(ex.block, "model_blocked", side_effect=lambda root, agent, model, cheap: model == "gpt-5.6-sol"):
            try:  # HUB-CODING-FLOOR-001: a codex coding job now starts at gpt-5.6-sol, so the owner block is refused outright (still honoured)
                clean = self.clean()
            except ValueError as exc:
                self.assertIn("BLOCKED_BY_OWNER", str(exc))
            else:
                self.assertNotIn("surplus", clean)
        self.observe("cursor_auto", .01, 6, 43200)
        self.observe("cursor", .97, 6, 43200)
        self.assertNotIn("surplus", self.clean(agent="cursor"))

    def test_a5_no_data_preserves_model_and_order(self):
        enabled = self.clean()
        candidates = [(p, p) for p in ("codex", "cursor", "opencode")]
        self.assertEqual(ex.budget.order(candidates, self.now)[0], candidates)
        with patch.dict(os.environ, {"AIYE_SURPLUS": "off"}):
            disabled = self.clean()
        for key in ("model", "model_tier", "model_source", "advice"):
            self.assertEqual(enabled[key], disabled[key])
        self.assertNotIn("surplus", enabled)

    def test_a6_cli_table_is_read_only(self):
        self.observe()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(ex, "root_init", side_effect=AssertionError("write")):
            ex.main(["--root", str(self.root), "surplus"])
        for column in ("provider", "state", "used", "forecast", "hours_to_reset", "headroom", "bonus", "eligible", "codex"):
            self.assertIn(column, output.getvalue())
        header, *rows = output.getvalue().splitlines()
        codex = next(row for row in rows if row.startswith("codex "))
        for label in ("state", "used", "forecast", "hours_to_reset", "headroom", "bonus", "eligible", "age_min"):
            self.assertNotEqual(codex[header.index(label)], " ", label)

    def test_off_aliases_explain_cli_reason(self):
        self.observe()
        for value in ("off", "0", "false", "no", " FALSE "):
            with self.subTest(value=value), patch.dict(os.environ, {"AIYE_SURPLUS": value}):
                self.assertFalse(ex.budget.surplus_enabled())
                self.assertEqual(ex.budget.surplus("codex", self.now)["reason"], "off")
                self.assertNotIn("surplus", self.clean())
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    ex.main(["--root", str(self.root), "surplus"])
                self.assertTrue(next(line for line in output.getvalue().splitlines() if line.startswith("codex ")).endswith(" off"))

    def test_cli_reasons_for_unknown_and_excluded_provider(self):
        self.assertEqual(ex.budget.surplus("codex", self.now)["reason"], "no observation")
        self.observe("codex")
        with patch.dict(os.environ, {"AIYE_SURPLUS_PROVIDERS": "claude"}):
            self.assertEqual(ex.budget.surplus("codex", self.now)["reason"], "provider disabled")

    def test_a7_documentation_present(self):
        folder = Path(__file__).resolve().parent
        self.assertIn("## Surplus", (folder / "README.md").read_text(encoding="utf-8"))
        for path in (folder / "CALLER_PROTOCOL.md", folder.parents[1] / "backlogs/llm-hub.md"):
            self.assertIn("AIYE_SURPLUS", path.read_text(encoding="utf-8"))

    def test_environment_overrides_are_bounded_and_invalid_values_safe(self):
        self.observe()
        for value in ("nan", "inf", "bad", "100"):
            with patch.dict(os.environ, {"AIYE_SURPLUS_MAX_BONUS": value}):
                self.assertLessEqual(ex.budget.surplus("codex", self.now)["bonus"], 3)
        with patch.dict(os.environ, {"AIYE_SURPLUS_HORIZON_HOURS": "2"}):
            self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)
        with patch.dict(os.environ, {"AIYE_SURPLUS_PROVIDERS": "claude,openrouter"}):
            self.assertEqual(ex.budget.surplus("codex", self.now)["bonus"], 0)
            self.observe("openrouter", .01, .1, 1440)
            self.assertEqual(ex.budget.surplus("openrouter", self.now)["bonus"], 0)


if __name__ == "__main__":
    unittest.main()
