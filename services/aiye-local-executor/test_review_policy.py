"""Top-model reserve and review routing policy."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import contextlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import executor as ex
from test_executor import isolate_budget


class ReviewPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ex.root_init(self.root)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.old_projects = ex.ecology_preflight.PROJECTS_ROOT
        ex.ecology_preflight.PROJECTS_ROOT = self.projects
        isolate_budget(self, self.root)

    def tearDown(self):
        ex.ecology_preflight.PROJECTS_ROOT = self.old_projects
        self.tmp.cleanup()

    def test_budget_reset_pending_is_only_true_for_a_future_timestamp(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.assertTrue(ex.budget_reset_pending(ex.budget.Assessment("claude", ex.budget.EXHAUSTED, "observed", resets_at=future)))
        self.assertFalse(ex.budget_reset_pending(ex.budget.Assessment("claude", ex.budget.EXHAUSTED, "observed", resets_at=past)))
        self.assertFalse(ex.budget_reset_pending(ex.budget.Assessment("claude", ex.budget.EXHAUSTED, "observed")))
        self.assertFalse(ex.budget_reset_pending(ex.budget.Assessment("claude", ex.budget.EXHAUSTED, "observed", resets_at="not-a-date")))

    def test_reserve_is_five_percent_and_override_cannot_go_below_it(self):
        self.assertEqual(ex.budget.RESERVE_TOP, .05)
        with patch.dict(os.environ, {"AIYE_RESERVE_TOP": "0.05"}):
            self.assertEqual(ex.budget._state_for(.94, None), ex.budget.RED)
            self.assertEqual(ex.budget._state_for(.95, None), ex.budget.EXHAUSTED)
        with patch.dict(os.environ, {"AIYE_RESERVE_TOP": "0.02"}):   # below the 5% floor: the floor wins
            self.assertEqual(ex.budget._state_for(.94, None), ex.budget.RED)
            self.assertEqual(ex.budget._state_for(.95, None), ex.budget.EXHAUSTED)

    def test_named_agent_reserve_uses_isolated_ledger_even_with_owner_approval(self):
        with patch.dict(os.environ, {"AIYE_RESERVE_TOP": "0.05"}):
            ex.budget.record_observation("claude", .95, 10080, None, "test fixture")
            request = {"agent": "claude", "kind": "unknown", "prompt": "Review HUB-42"}
            self.assertEqual(ex.budget.assess("claude").state, ex.budget.EXHAUSTED)
            with self.assertRaisesRegex(ValueError, "BUDGET_RESERVE_EXHAUSTED: claude"):
                ex.validate(request, self.root)
            with self.assertRaisesRegex(ValueError, "BUDGET_RESERVE_EXHAUSTED: claude"):
                ex.validate({**request, "owner_approved": "Owner approved model choice"}, self.root)

    def test_five_hour_reserve_blocks_intake_after_healthy_weekly_record(self):
        ex.budget.record_observation("claude", .93, 300, None, "stub collector")
        ex.budget.record_observation("claude", .10, 10080, None, "stub collector")
        request = {"agent": "claude", "kind": "unknown", "prompt": "Review HUB-42"}
        self.assertEqual(ex.budget.assess("claude").window_minutes, 300)
        with self.assertRaisesRegex(ValueError, "BUDGET_RESERVE_EXHAUSTED: claude"):
            ex.validate(request, self.root)

    def _exhaust_claude(self, resets_at=None):
        ex.budget.record_observation("claude", .93, 300, resets_at, "stub collector")
        ex.budget.record_observation("claude", .10, 10080, resets_at, "stub collector")

    def test_five_hour_reserve_reroutes_an_unlocked_queued_job_at_launch(self):
        request = {"agent": "claude", "kind": "unknown", "prompt": "Review HUB-42", "agent_locked": False}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        self._exhaust_claude()
        with patch.object(ex, "_run_job"):
            started = ex.schedule(self.root, {})
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertNotEqual(spec["agent"], "claude")
        self.assertEqual(spec.get("rerouted_from"), "claude")
        self.assertIn(jid, started)
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "status.json")["state"], "QUEUED")

    def test_locked_queued_job_waits_when_reserve_has_a_future_reset(self):
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        request = {"agent": "claude", "kind": "unknown", "prompt": "Review HUB-42", "agent_locked": True}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        self._exhaust_claude(reset)
        with patch.object(ex, "_run_job") as run:
            self.assertNotIn(jid, ex.schedule(self.root, {}))
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "status.json")["state"], "QUEUED")
        run.assert_not_called()

    def test_locked_queued_job_waits_when_reserve_has_no_reset(self):
        request = {"agent": "claude", "kind": "unknown", "prompt": "Review HUB-42", "agent_locked": True}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        self._exhaust_claude()
        with patch.object(ex, "_run_job") as run:
            self.assertNotIn(jid, ex.schedule(self.root, {}))
        status = ex.json_read(ex.job_dir(self.root, jid) / "status.json")
        self.assertEqual(status["state"], "QUEUED")
        self.assertIn("BUDGET_RESERVE_WAIT", status.get("wait_reason", ""))
        run.assert_not_called()

    def test_surplus_reports_reserve_and_usable(self):
        with patch.dict(os.environ, {"AIYE_RESERVE_TOP": "0.02"}):
            score = ex.budget.surplus("codex")
        self.assertEqual((score["reserve"], score["usable"]), (.05, .95))

    def test_surplus_cli_shows_reserve_and_usable(self):
        output = io.StringIO()
        with patch.dict(os.environ, {"AIYE_RESERVE_TOP": "0.02"}), contextlib.redirect_stdout(output):
            ex._main(["--root", str(self.root), "surplus"])
        self.assertIn("reserve", output.getvalue().splitlines()[0])
        self.assertIn("usable", output.getvalue().splitlines()[0])
        self.assertIn("0.050", output.getvalue())
        self.assertIn("0.950", output.getvalue())

    def test_review_auto_defaults_to_sol(self):
        def assess(provider):
            return ex.budget.Assessment(provider, ex.budget.EXHAUSTED if provider == "codex2" else ex.budget.GREEN, "observed")
        with patch.object(ex.budget, "assess", side_effect=assess), patch.object(ex, "not_ready_providers", return_value=set()):
            choice = ex.review_route(self.root, {"agent": "auto", "role": "review"})
            clean = ex.validate({"agent": "auto", "kind": "code-review", "prompt": "Review HUB-42"}, self.root)
        self.assertEqual((choice["agent"], choice["model"]), ("codex", "gpt-6-sol"))
        self.assertEqual((clean["agent"], clean["model"]), ("codex", "gpt-6-sol"))
        self.assertFalse(choice["review_policy"]["all_exhausted"])

    def test_explicit_extra_review_uses_cursor_opus(self):
        # Extra used to buy Astra ($50). With Astra gone, auto extra still
        # lands on a priced top reviewer (Cursor Opus), never a Codex Astra slug.
        clean = ex.validate({"agent": "auto", "kind": "code-review", "model_tier": "extra",
                             "prompt": "Review HUB-42"}, self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("cursor", "claude-opus-5-5-high"))
        self.assertNotEqual(clean["model"], "gpt-6-astra")

    def test_extra_high_review_uses_cursor_opus(self):
        clean = ex.validate({"agent": "auto", "kind": "code-review", "extra_high": True,
                             "prompt": "Review HUB-42"}, self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("cursor", "claude-opus-5-5-high"))
        self.assertTrue(clean["extra_high"])
        self.assertNotEqual(clean["model"], "gpt-6-astra")

    def test_named_codex_review_defaults_to_sol_and_rejects_explicit_astra(self):
        request = {"agent": "codex", "kind": "code-review", "prompt": "Review HUB-42"}
        self.assertEqual(ex.validate(request, self.root)["model"], "gpt-6-sol")
        with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
            ex.validate({**request, "model": "gpt-6-astra"}, self.root)

    def test_sol_author_can_be_reviewed_by_sol(self):
        author_id = "jx-123456789abc"
        folder = ex.job_dir(self.root, author_id)
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "codex", "model": "gpt-6-sol",
                                                      "role": "implement"}), encoding="utf-8")
        clean = ex.validate({"agent": "auto", "kind": "code-review", "after": author_id,
                             "prompt": "Review HUB-42"}, self.root)
        self.assertEqual((clean["model"], clean["review_policy"]["got"]), ("gpt-6-sol", 10.0))

    def test_opus_author_raises_default_review_floor(self):
        author_id = "jx-123456789abc"
        folder = ex.job_dir(self.root, author_id)
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "claude", "model": "opus",
                                                      "role": "implement"}), encoding="utf-8")
        clean = ex.validate({"agent": "auto", "kind": "code-review", "after": author_id,
                             "prompt": "Review HUB-42"}, self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("claude", "opus"))
        self.assertGreaterEqual(clean["review_policy"]["got"], 25.0)

    def test_opus_author_excluded_on_rereview_refuses_weaker_fallback(self):
        # Astra used to be the $50 escape when Claude was excluded. With it
        # gone, Cursor Opus ($20) is weaker than the author and must be refused.
        author_id = "jx-123456789abc"
        folder = ex.job_dir(self.root, author_id)
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "claude", "model": "opus",
                                                      "role": "implement"}), encoding="utf-8")
        review_id, fix_id = "jx-123456789abd", "jx-123456789abe"
        for jid, spec in ((review_id, {"agent": "codex", "role": "review", "after": author_id}),
                          (fix_id, {"agent": "claude", "model": "sonnet", "role": "fix", "after": review_id})):
            review_folder = ex.job_dir(self.root, jid)
            review_folder.mkdir(parents=True)
            (review_folder / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        request = {"agent": "auto", "kind": "code-review", "role": "review",
                   "after": fix_id, "avoid": ["claude"], "prompt": "Fresh review HUB-42"}
        with self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate(request, self.root)
        with patch.object(ex.block, "agents", return_value={"codex"}):
            with self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
                ex.validate(request, self.root)
        # the hub samples every 3rd eligible code-review for anthropic (routing_rules.json sampling); the call counter
        # is shared with the validate() calls above, so pin sampling off: this test is about the review policy.
        with patch.object(ex, "sample_pick", return_value=None):
            approved = ex.validate({**request, "owner_approved": "Owner accepted this reviewer"}, self.root)
        self.assertEqual((approved["agent"], approved["model"]), ("cursor", "claude-opus-5-5-high"))
        self.assertLess(approved["review_policy"]["got"], approved["review_policy"]["wanted"])

    def test_unavailable_sol_falls_to_opus_without_astra(self):
        def assess(provider):
            state = ex.budget.EXHAUSTED if provider in ("codex", "codex2") else ex.budget.GREEN
            return ex.budget.Assessment(provider, state, "observed")
        with patch.object(ex.budget, "assess", side_effect=assess):
            choice = ex.review_route(self.root, {"agent": "auto", "role": "review"})
        self.assertEqual((choice["agent"], choice["model"]), ("claude", "opus"))
        self.assertEqual(choice["review_policy"]["wanted"], 10.0)

    def test_surplus_does_not_silently_promote_review_to_astra(self):
        with patch.object(ex.budget, "surplus_enabled", return_value=True), \
                patch.object(ex.budget, "surplus", side_effect=AssertionError("review must not request surplus")):
            self.assertEqual(ex.surplus_promotion("codex", {"urgency": "today"}, "review",
                                                  "gpt-6-sol", "premium", self.root),
                             ("gpt-6-sol", "premium", None))

    def test_all_top_models_exhausted_uses_best_remaining(self):
        def assess(provider):
            state = ex.budget.GREEN if provider == "cursor_auto" else ex.budget.EXHAUSTED
            return ex.budget.Assessment(provider, state, "observed")
        with patch.object(ex.budget, "assess", side_effect=assess), patch.object(ex, "not_ready_providers", return_value=set()):
            choice = ex.review_route(self.root, {"agent": "auto", "role": "review"})
        self.assertEqual(choice["model"], "composer-2.5")
        self.assertTrue(choice["review_policy"]["all_exhausted"])

    def test_exhausted_stronger_pools_allow_paid_reviewer_below_opus_author(self):
        author = "jx-123456789abc"
        folder = ex.job_dir(self.root, author)
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "claude", "model": "opus",
                                                      "role": "implement"}), encoding="utf-8")
        def assess(key):
            state = ex.budget.GREEN if key == "cursor" else ex.budget.EXHAUSTED
            return ex.budget.Assessment(key, state, "observed", .5 if state == ex.budget.GREEN else .94)
        with patch.object(ex.budget, "assess", side_effect=assess), \
                patch.object(ex, "not_ready_providers", return_value=set()):
            clean = ex.validate({"agent": "auto", "kind": "code-review", "after": author,
                                 "prompt": "Review HUB-42"}, self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("cursor", "claude-opus-5-5-high"))
        advice = next(item for item in clean["advice"] if item["code"] == "review_on_weaker_model")
        self.assertEqual((advice["wanted"], advice["got"]), (25.0, 20.0))
        self.assertIn("claude", advice["exhausted_providers"])
        # Sol is below the Opus floor, so Codex is no longer a "stronger pool".
        self.assertIn(["claude", .94], advice["exhausted"])
        self.assertNotIn(["codex", .94], advice["exhausted"])

    def test_blocked_or_unready_top_is_not_budget_exhaustion(self):
        with patch.object(ex.budget, "assess", side_effect=lambda p: ex.budget.Assessment(p, ex.budget.GREEN, "observed")), \
                patch.object(ex, "not_ready_providers", return_value=set(ex.PROVIDERS)):
            self.assertIsNone(ex.review_route(self.root, {"agent": "auto", "role": "review"}))
            policy = ex.review_weaker_fallback("cursor", "composer-2.5", 20.0)
        self.assertFalse(policy["all_exhausted"])

    def test_busy_top_has_no_route_but_is_not_exhausted(self):
        load = {a: {"running": 1, "queued": 0, "cap": 1} for a in ex.PROVIDERS}
        with patch.object(ex, "agent_load", return_value=load), \
                patch.object(ex.budget, "assess", side_effect=lambda p: ex.budget.Assessment(p, ex.budget.GREEN, "observed")), \
                patch.object(ex, "not_ready_providers", return_value=set()):
            self.assertIsNone(ex.review_route(self.root, {"agent": "auto", "role": "review"}))

    def test_closed_gate_providers_are_dropped_from_stronger(self):
        def assess(key, now=None):
            state = ex.budget.GREEN if key == "anthropic_api" else ex.budget.EXHAUSTED
            return ex.budget.Assessment(key, state, "observed", .2 if state == ex.budget.GREEN else .94)
        with patch.object(ex.block, "agents", return_value={"anthropic"}), \
                patch.object(ex.budget, "assess", side_effect=assess):
            policy = ex.review_weaker_fallback("cursor", "composer-2.5", 20.0, root=self.root)
        self.assertTrue(policy["all_exhausted"])
        self.assertNotIn("anthropic_api", policy["exhausted_providers"])

    def test_weaker_fallback_records_prices_and_exhausted_pools(self):
        with patch.object(ex.budget, "assess", side_effect=lambda p: ex.budget.Assessment(p, ex.budget.EXHAUSTED, "observed")):
            policy = ex.review_weaker_fallback("cursor", "composer-2.5", 20.0)
        self.assertTrue(policy["all_exhausted"])
        self.assertEqual((policy["wanted"], policy["got"]), (20.0, 2.5))
        self.assertIn("codex", policy["exhausted_providers"])

    def test_exhaustion_evidence_contains_provider_and_used_fraction_in_saved_spec(self):
        def assess(provider):
            state = ex.budget.GREEN if provider == "cursor_auto" else ex.budget.EXHAUSTED
            return ex.budget.Assessment(provider, state, "observed", .2 if state == ex.budget.GREEN else .94)
        with patch.object(ex.budget, "assess", side_effect=assess), \
                patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, {"agent": "cursor", "kind": "code-review", "role": "review",
                                        "model_tier": "cheap", "prompt": "Review HUB-42"})
        policy = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["review_policy"]
        self.assertTrue(policy["all_exhausted"])
        self.assertIn(["codex", .94], policy["exhausted"])

    def test_auto_review_keeps_exhaustion_evidence_at_top_level(self):
        def assess(provider):
            state = ex.budget.EXHAUSTED if provider == "codex2" else ex.budget.GREEN
            return ex.budget.Assessment(provider, state, "observed", .96 if state == ex.budget.EXHAUSTED else .2)
        with patch.object(ex.budget, "assess", side_effect=assess):
            clean = ex.validate({"agent": "auto", "kind": "code-review", "role": "review",
                                 "prompt": "Review HUB-42"}, self.root)
        self.assertIn(["codex2", .96], clean["review_policy"]["exhausted"])
        self.assertEqual(clean["review_policy"]["exhausted"], clean["routing"]["review_policy"]["exhausted"])

    def test_named_agent_reserve_is_checked_at_intake_and_launch(self):
        request = {"agent": "claude", "kind": "code-review", "role": "review",
                   "prompt": "Review HUB-42", "agent_locked": False}
        def assess(key):
            return ex.budget.Assessment(key, ex.budget.EXHAUSTED if key == "claude" else ex.budget.GREEN,
                                        "observed", .93 if key == "claude" else .2)
        with patch.object(ex.budget, "assess", side_effect=assess):
            with self.assertRaisesRegex(ValueError, "BUDGET_RESERVE_EXHAUSTED: claude"):
                ex.validate(request, self.root)
            with self.assertRaisesRegex(ValueError, "BUDGET_RESERVE_EXHAUSTED: claude"):
                ex.validate({**request, "owner_approved": "Owner approved model choice"}, self.root)
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
            approved = ex.submit(self.root, {**request, "owner_approved": "Owner approved model choice"})
        with patch.object(ex.budget, "assess", side_effect=assess), patch.object(ex, "_run_job"):
            started = ex.schedule(self.root, {})
        self.assertIn(jid, started)
        self.assertIn(approved, started)
        for job in (jid, approved):
            spec = ex.json_read(ex.job_dir(self.root, job) / "spec.json")
            self.assertNotEqual(spec["agent"], "claude")
            self.assertEqual(spec.get("rerouted_from"), "claude")
            self.assertEqual(ex.json_read(ex.job_dir(self.root, job) / "status.json")["state"], "QUEUED")

    def test_owner_approval_cannot_bypass_top_review_model(self):
        request = {"agent": "cursor", "kind": "code-review", "role": "review",
                   "model_tier": "cheap", "prompt": "Review HUB-42"}
        for approval in (None, "Owner approved author comparison"):
            with self.subTest(owner_approved=approval):
                with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
                    ex.validate({**request, "owner_approved": approval}, self.root)

    def test_free_reviewer_cannot_follow_paid_author_even_when_all_stronger_pools_exhausted(self):
        author_id = "jx-123456789abc"
        folder = ex.job_dir(self.root, author_id)
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "codex", "model": "gpt-6-sol",
                                                      "role": "implement"}), encoding="utf-8")
        with patch.object(ex.budget, "assess", side_effect=lambda p: ex.budget.Assessment(
                p, ex.budget.EXHAUSTED if p != "tyumgu" and p != "openrouter" else ex.budget.GREEN,
                "observed")):
            for agent in ("tyumgu", "openrouter"):
                with self.subTest(agent=agent), self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
                    ex.validate({"agent": agent, "kind": "code-review", "role": "review",
                                 "model_tier": "premium", "after": author_id,
                                 "owner_approved": "approved", "prompt": "Review HUB-42"}, self.root)

    def test_cli_default_review_cannot_bypass_premium_rung(self):
        for default in ({"model_tier": "default"}, {"keep_cli_default": True}):
            with self.subTest(default=default), self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
                ex.validate({"agent": "cursor", "kind": "code-review", "role": "review",
                             "prompt": "Review HUB-42", **default}, self.root)

    def test_cli_default_review_is_unknown_even_when_top_pools_exhausted(self):
        with patch.object(ex.budget, "assess", side_effect=lambda p: ex.budget.Assessment(
                p, ex.budget.EXHAUSTED if p != "cursor_auto" else ex.budget.GREEN, "observed")):
            with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
                ex.validate({"agent": "cursor", "kind": "code-review", "role": "review",
                             "model_tier": "default", "prompt": "Review HUB-42"}, self.root)

    def test_owner_approval_cannot_bypass_top_review_model_after_reroute(self):
        request = {"agent": "cursor", "kind": "code-review", "role": "review",
                   "model_tier": "premium", "prompt": "Review HUB-42",
                   "agent_locked": False,
                   "owner_approved": "Owner approved author comparison"}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        folder = ex.job_dir(self.root, jid)
        with patch.object(ex.block, "agents", return_value={"cursor"}), \
                patch.object(ex, "review_route", return_value=None), \
                patch.object(ex, "route", return_value={"agent": "cursor_auto", "model": "", "rule": "fixture"}):
            updated = ex.reroute_blocked(self.root, folder, ex.json_read(folder / "spec.json"))
        self.assertIsNone(updated)
        self.assertIn("REVIEW_MODEL_TOO_WEAK", ex.json_read(folder / "status.json")["reason"])

    def test_blocked_review_reroutes_to_strongest_and_refreshes_policy(self):
        # Premium (not extra): extra's $50 floor has no remaining model, so the
        # reroute-to-strongest subject lives on the ordinary review rung.
        request = {"agent": "cursor", "kind": "code-review", "role": "review",
                   "prompt": "Review HUB-42", "model_tier": "premium", "agent_locked": False}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        folder = ex.job_dir(self.root, jid)
        with patch.object(ex.block, "agents", return_value={"cursor"}), \
                patch.object(ex, "not_ready_providers", return_value=set()), \
                patch.object(ex.budget, "assess", side_effect=lambda key, now=None: ex.budget.Assessment(
                    key, ex.budget.EXHAUSTED if key == "codex" else ex.budget.GREEN, "observed")):
            updated = ex.reroute_blocked(self.root, folder, ex.json_read(folder / "spec.json"))
        self.assertEqual((updated["agent"], updated["model"]), ("codex2", "gpt-6-sol"))
        self.assertEqual(updated["review_policy"]["got"], 10.0)
        self.assertEqual(updated["routing"]["review_policy"], updated["review_policy"])

    def test_blocked_explicit_premium_keeps_astra_floor(self):
        # Compatibility name from the three-rung ladder: premium now means
        # Sol, but the explicit premium floor must still survive rerouting.
        request = {"agent": "cursor", "kind": "code-review", "role": "review",
                   "prompt": "Review HUB-42", "model_tier": "premium", "agent_locked": False}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        folder = ex.job_dir(self.root, jid)
        with patch.object(ex.block, "agents", return_value={"cursor"}), \
                patch.object(ex, "not_ready_providers", return_value=set()):
            updated = ex.reroute_blocked(self.root, folder, ex.json_read(folder / "spec.json"))
        self.assertEqual((updated["agent"], updated["model"]), ("codex", "gpt-6-sol"))
        self.assertEqual((updated["review_policy"]["wanted"], updated["review_policy"]["got"]), (10.0, 10.0))

    def test_blocked_explicit_extra_keeps_extra_floor(self):
        # Extra still asks for the $50 floor. No priced model meets it, so the
        # job is cancelled rather than silently dropping to Sol or Cursor Opus.
        request = {"agent": "cursor", "kind": "code-review", "role": "review",
                   "prompt": "Review HUB-42", "model_tier": "extra", "agent_locked": False}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        folder = ex.job_dir(self.root, jid)
        with patch.object(ex.block, "agents", return_value={"cursor"}), \
                patch.object(ex, "not_ready_providers", return_value=set()):
            updated = ex.reroute_blocked(self.root, folder, ex.json_read(folder / "spec.json"))
        self.assertIsNone(updated)
        self.assertIn("REVIEW_MODEL_TOO_WEAK", ex.json_read(folder / "status.json")["reason"])

    def test_blocked_explicit_model_keeps_requested_price_floor(self):
        request = {"agent": "claude", "kind": "code-review", "role": "review",
                   "prompt": "Review HUB-42", "model": "opus", "agent_locked": False}
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, request)
        folder = ex.job_dir(self.root, jid)
        with patch.object(ex.block, "agents", return_value={"claude"}), \
                patch.object(ex, "not_ready_providers", return_value=set()):
            updated = ex.reroute_blocked(self.root, folder, ex.json_read(folder / "spec.json"))
        # Cursor Opus ($20) and Sol ($10) are below the requested Opus floor.
        self.assertIsNone(updated)
        reason = ex.json_read(folder / "status.json")["reason"]
        self.assertTrue("REVIEWER_WEAKER_THAN_AUTHOR" in reason or "REVIEW_MODEL_TOO_WEAK" in reason)

    def test_unknown_price_author_does_not_hide_priced_author(self):
        ids = ("jx-123456789abc", "jx-123456789abd")
        authors = (
            {"agent": "codex", "model": "gpt-5.6-sol", "role": "implement"},
            {"agent": "claude", "model": "opus", "role": "implement"},
        )
        for jid, spec in zip(ids, authors):
            folder = ex.job_dir(self.root, jid)
            folder.mkdir(parents=True)
            (folder / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate({"agent": "cursor", "kind": "code-review", "role": "review",
                         "prompt": "Review HUB-42", "after": ids[0], "also_after": [ids[1]]}, self.root)

    def test_gpt6_astra_cannot_be_selected_on_codex_or_codex2(self):
        """Owner 2026-10-23: Astra is off both Codex ladders and has no price row.

        Covers every hub selection path (ladder, extra/high, auto review_route,
        named explicit review). An owner_approved coding override can still
        name a historical slug; that is a ceiling waiver, not selection.
        """
        models = ex.json_read(ex.MODEL_TIERS)
        for agent in ("codex", "codex2"):
            table = models["tiers"][agent]
            self.assertNotIn("gpt-6-astra", table.values())
            self.assertNotIn("gpt-6-astra", models["top_models"][agent]["models"])
            self.assertIsNone(ex.price_out(agent, "gpt-6-astra"))
            self.assertEqual(ex.model_marker(agent, "gpt-6-astra"), "OTHER")
            ordinary = ex.validate({"agent": agent, "kind": "code-review",
                                    "prompt": "Review HUB-42"}, self.root)
            extra = ex.validate({"agent": agent, "kind": "code-review",
                                 "model_tier": "extra", "prompt": "Review HUB-42"}, self.root)
            self.assertEqual(ordinary["model"], "gpt-6-sol")
            self.assertEqual(extra["model"], "gpt-6-sol")
            with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
                ex.validate({"agent": agent, "kind": "code-review", "role": "review",
                             "model": "gpt-6-astra", "prompt": "Review HUB-42"}, self.root)
        for request in (
            {"agent": "auto", "kind": "code-review", "prompt": "Review HUB-42"},
            {"agent": "auto", "kind": "code-review", "model_tier": "premium", "prompt": "Review HUB-42"},
            {"agent": "auto", "kind": "code-review", "model_tier": "extra", "prompt": "Review HUB-42"},
            {"agent": "auto", "kind": "code-review", "extra_high": True, "prompt": "Review HUB-42"},
        ):
            clean = ex.validate(request, self.root)
            self.assertNotEqual((clean["agent"], clean["model"]), ("codex", "gpt-6-astra"))
            self.assertNotEqual((clean["agent"], clean["model"]), ("codex2", "gpt-6-astra"))
            self.assertNotEqual(clean["model"], "gpt-6-astra")
        for spec in (
            {"agent": "auto", "role": "review"},
            {"agent": "auto", "role": "review", "model_tier": "premium"},
            {"agent": "auto", "role": "review", "model_tier": "extra", "extra_high": True},
        ):
            routed = ex.review_route(self.root, spec)
            if routed is not None:
                self.assertNotEqual(routed["model"], "gpt-6-astra")
        author_id = "jx-123456789abc"
        folder = ex.job_dir(self.root, author_id)
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "claude", "model": "opus",
                                                      "role": "implement"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate({"agent": "auto", "kind": "code-review", "after": author_id,
                         "avoid": ["claude"], "prompt": "Review HUB-42"}, self.root)


if __name__ == "__main__":
    unittest.main()
