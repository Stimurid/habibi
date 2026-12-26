"""Binding model-choice contract, using only local job evidence."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import executor as ex
import pin
from test_executor import isolate_budget


class ModelGuardTests(unittest.TestCase):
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

    def spec(self, **kw):
        return {"agent": "codex", "kind": "code", "role": "implement", "mode": "audit",
                "prompt": "Implement HUB-42", "ticket": "HUB-42", "model_tier": "premium", **kw}

    def prior(self, *, ticket="HUB-42", state="FAILED", tier="standard", rating=None):
        jid = "jx-123456789abc"
        folder = ex.job_dir(self.root, jid)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "codex", "model": ex.json_read(ex.MODEL_TIERS)["tiers"]["codex"][tier],
                                                  "ticket": ticket, "role": "implement"}), encoding="utf-8")
        (folder / "status.json").write_text(json.dumps({"state": state}), encoding="utf-8")
        if rating:
            (folder / "rating.json").write_text(json.dumps({"verdict": rating}), encoding="utf-8")
        return jid

    def test_free_text_and_experiment_do_not_bypass_guard(self):
        for extra in ({"escalation_reason": "the owner wants it"}, {"experiment": "try premium"}, {"model": "gpt-6-astra"}, {"model": "gpt-6-sol"}):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
                ex.validate(self.spec(**extra), self.root)

    def test_failed_same_ticket_lower_rung_does_not_override_ceiling(self):
        jid = self.prior()
        # Old ladder test allowed failed work to unlock premium; the owner removed that exception.
        with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
            ex.validate(self.spec(escalation_reason=f"{jid}: tests failed"), self.root)

    def test_other_ticket_and_unfailed_job_do_not_qualify(self):
        jid = self.prior(ticket="OTHER-42")
        with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
            ex.validate(self.spec(escalation_reason=jid), self.root)
        self.prior(state="SUCCEEDED")
        with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
            ex.validate(self.spec(escalation_reason=jid), self.root)
        self.prior(state="SUCCEEDED", rating="rework")
        with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
            ex.validate(self.spec(escalation_reason=jid), self.root)

    def test_owner_approval_is_persisted_and_emitted(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, self.spec(owner_approved="Owner requested this trial"))
        saved = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual(saved["owner_approved"], "Owner requested this trial")
        self.assertEqual(saved["owner_approved_by_job"], jid)
        self.assertIn("MODEL_GUARD_OWNER_APPROVED", (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8"))

    def test_hub_created_coding_child_cannot_inherit_top_model_approval(self):
        raw = self.spec(model="gpt-6-sol", model_tier=None,
                        fix_for="jx-111111111111",
                        owner_approved="Approval belongs only to the source job")
        jid = ex.submit(self.root, raw, internal=True)
        saved = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual((saved["agent"], saved["model_tier"], saved["model"]),
                         ("codex", "standard", "gpt-5.6-sol"))
        self.assertIsNone(saved["owner_approved"])
        self.assertNotIn("MODEL_GUARD_OWNER_APPROVED", (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8"))

    def test_owner_can_explicitly_approve_a_separately_submitted_child(self):
        raw = self.spec(model="gpt-6-sol", model_tier=None,
                        fix_for="jx-111111111111", owner_approved="Fresh approval for this child")
        jid = ex.submit(self.root, raw)
        saved = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual((saved["model"], saved["owner_approved"]),
                         ("gpt-6-sol", "Fresh approval for this child"))

    def test_advisory_kill_switch_does_not_disable_coding_ceiling(self):
        with patch.dict(os.environ, {"AIYE_MODEL_GUARD": "off"}):
            with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
                ex.validate(self.spec(), self.root)

    def test_owner_machine_emergency_switch_disables_coding_ceiling(self):
        with patch.dict(os.environ, {"AIYE_CODING_CEILING": "off"}):
            self.assertEqual(ex.validate(self.spec(), self.root)["model"], "gpt-6-sol")

    def test_explicit_audit_review_of_code_is_not_coding_work(self):
        review = self.spec(role="review", mode="audit", model="gpt-6-sol", model_tier=None,
                           prompt="Review HUB-42")
        clean = ex.validate(review, self.root)
        self.assertEqual((clean["role"], clean["model"]), ("review", "gpt-6-sol"))
        self.assertFalse(ex.is_coding_work("review", "code", "audit"))

    def test_explicit_audit_plan_and_analyze_of_code_are_not_coding_work(self):
        for role in ("plan", "analyze"):
            with self.subTest(role=role):
                clean = ex.validate(self.spec(role=role, mode="audit", model="gpt-6-sol",
                                              model_tier=None, prompt=f"{role} HUB-42"), self.root)
                self.assertEqual((clean["role"], clean["model"]), (role, "gpt-6-sol"))
                self.assertFalse(ex.is_coding_work(role, "code", "audit"))

    def test_implementation_surplus_cannot_promote_above_ceiling_at_any_bonus(self):
        score = {"eligible": True, "bonus": 1.5, "provider": "codex", "window": 10080,
                 "headroom": .5, "hours_to_reset": 2}
        spec = {"urgency": "today"}
        with patch.object(ex.budget, "surplus", return_value=score):
            model, tier, record = ex.surplus_promotion("codex", spec, "implement", "gpt-5.6-sol", "standard", self.root)
        self.assertEqual((model, tier, record), ("gpt-5.6-sol", "standard", None))
        score["bonus"] = 2.0
        with patch.object(ex.budget, "surplus", return_value=score):
            model, tier, record = ex.surplus_promotion("codex", spec, "implement", "gpt-5.6-sol", "standard", self.root)
        self.assertEqual((model, tier, record), ("gpt-5.6-sol", "standard", None))

    def test_hub_computed_surplus_of_two_stops_at_ceiling(self):
        score = {"eligible": True, "bonus": 2.1, "provider": "codex", "window": 10080,
                 "headroom": .7, "hours_to_reset": 2}
        request = self.spec(model_tier=None, prompt="x" * 13001, urgency="today")
        with patch.object(ex.budget, "surplus", return_value=score):
            clean = ex.validate(request, self.root)
        self.assertEqual(clean["model"], "gpt-5.6-sol")
        self.assertNotIn("surplus", clean)

    def test_internal_submit_cannot_bypass_implementation_guard(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
                ex.submit(self.root, self.spec())
            with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
                ex.submit(self.root, self.spec(), internal=True)

    def test_explicit_top_models_and_structured_kind(self):
        for agent, model in (("codex", "gpt-6-sol"), ("codex2", "gpt-6-astra"),
                             ("claude", "opus"), ("claude", "claude-opus-5-5"),
                             ("cursor", "claude-opus-5-5-high")):
            with self.subTest(agent=agent, model=model):
                with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
                    ex.validate(self.spec(agent=agent, model=model, kind="structured"), self.root)
                self.assertEqual(ex.validate(self.spec(agent=agent, model=model, kind="structured",
                                                       owner_approved="Owner explicitly requested top coding"), self.root)["model"], model)

    def test_auto_route_codex_stays_at_ceiling(self):
        with patch.object(ex, "route", return_value={"agent": "codex", "model": "", "rule": "code_default",
                                                    "decision": "ROUTE", "candidates": [], "budget": {}}):
            clean = ex.validate(self.spec(agent="auto", model_tier=None, prompt="x" * 13001), self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("codex", "gpt-5.6-sol"))

    def test_cursor_auto_pool_is_allowed_for_coding(self):
        clean = ex.validate(self.spec(agent="cursor", model="auto"), self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("cursor", "auto"))
        self.assertTrue(ex.coding_model_allowed("cursor", "auto"))

    def test_schedule_reroutes_legacy_top_model_before_start(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, self.spec(model="gpt-6-sol",
                                                owner_approved="legacy queue fixture"))
        folder = ex.job_dir(self.root, jid)
        saved = ex.json_read(folder / "spec.json")
        saved["owner_approved"] = None
        ex.json_write(folder / "spec.json", saved)

        running = {}
        with patch.object(ex.threading.Thread, "start", lambda _thread: None):
            self.assertEqual(ex.schedule(self.root, running), [jid])

        launched = running[jid][1]
        persisted = ex.json_read(folder / "spec.json")
        self.assertEqual((launched["agent"], launched["model"]), ("codex", "gpt-5.6-sol"))
        self.assertEqual(persisted["model_source"], "ceiling_reroute_at_start")
        events = [json.loads(line) for line in (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        ceiling_events = [item for item in events if item.get("kind") == "CEILING_REROUTED"]
        self.assertEqual(len(ceiling_events), 1)
        self.assertEqual((ceiling_events[0]["from_model"], ceiling_events[0]["to_model"]),
                         ("gpt-6-sol", "gpt-5.6-sol"))

    def test_schedule_keeps_owner_approved_top_model(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, self.spec(model="gpt-6-sol",
                                                owner_approved="owner accepted top coding"))
        running = {}
        with patch.object(ex.threading.Thread, "start", lambda _thread: None):
            self.assertEqual(ex.schedule(self.root, running), [jid])
        self.assertEqual(running[jid][1]["model"], "gpt-6-sol")
        self.assertNotIn("CEILING_REROUTED",
                         (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8"))

    def test_schedule_reroutes_legacy_retry_with_inherited_approval(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""}):
            jid = ex.submit(self.root, self.spec(model="gpt-6-sol",
                                                owner_approved="approval copied from parent"))
        folder = ex.job_dir(self.root, jid)
        saved = ex.json_read(folder / "spec.json")
        saved["retry_of"] = "jx-111111111111"
        saved.pop("owner_approved_by_job")  # queued by the pre-marker retry path
        ex.json_write(folder / "spec.json", saved)

        running = {}
        with patch.object(ex.threading.Thread, "start", lambda _thread: None):
            self.assertEqual(ex.schedule(self.root, running), [jid])

        launched = running[jid][1]
        self.assertEqual((launched["agent"], launched["model"]), ("codex", "gpt-5.6-sol"))
        events = [json.loads(line) for line in (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len([item for item in events if item.get("kind") == "CEILING_REROUTED"]), 1)

    def test_restart_retry_keeps_its_own_approval(self):
        raw = self.spec(model="gpt-6-sol", model_tier=None,
                        retry_of="jx-111111111111", _restart_resume=True,
                        owner_approved="approval for the interrupted unit")
        jid = ex.submit(self.root, raw, internal=True)
        saved = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual(saved["owner_approved_by_job"], jid)

        running = {}
        with patch.object(ex.threading.Thread, "start", lambda _thread: None):
            self.assertEqual(ex.schedule(self.root, running), [jid])
        self.assertEqual(running[jid][1]["model"], "gpt-6-sol")
        self.assertNotIn("CEILING_REROUTED",
                         (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8"))

    def test_schedule_still_enforces_ceiling_when_advisory_guard_is_off(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": "", "AIYE_CODING_CEILING": "off"}):
            jid = ex.submit(self.root, self.spec(model="gpt-6-sol"))
        running = {}
        with patch.dict(os.environ, {"AIYE_MODEL_GUARD": "off"}), \
                patch.object(ex.threading.Thread, "start", lambda _thread: None):
            self.assertEqual(ex.schedule(self.root, running), [jid])
        self.assertEqual(running[jid][1]["model"], "gpt-5.6-sol")

    def test_markers_are_data_driven(self):
        self.assertEqual(ex.model_marker("codex", "gpt-5.6-sol"), "CEILING")
        self.assertEqual(ex.model_marker("codex", "gpt-6-sol"), "TOP")
        self.assertEqual(ex.model_marker("codex2", "gpt-6-sol"), "TOP")
        self.assertEqual(ex.model_marker("codex2", "gpt-6-astra"), "OTHER")
        self.assertEqual(ex.model_marker("cursor", "composer-2.5"), "ALLOWED")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            ex._main(["models"])
        self.assertIn("standard  gpt-5.6-sol", output.getvalue())
        self.assertIn("CEILING", output.getvalue())
        self.assertIn("TOP", output.getvalue())

    def test_weaker_review_cannot_use_unavailable_top_as_exhaustion(self):
        jid = self.prior(tier="premium")
        review = {"agent": "cursor", "kind": "code-review", "role": "review", "prompt": "Review",
                  "after": jid, "model_tier": "cheap"}
        with patch.object(ex, "not_ready_providers", return_value={"codex", "codex2", "claude"}), \
                self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate(review, self.root)

    def test_weaker_review_advice_has_capacity_evidence(self):
        jid = self.prior(tier="premium")
        review = {"agent": "cursor", "kind": "code-review", "role": "review", "prompt": "Review",
                  "after": jid, "model_tier": "cheap"}
        with patch.object(ex.budget, "assess", side_effect=lambda p: ex.budget.Assessment(
                p, ex.budget.GREEN if p == "cursor_auto" else ex.budget.EXHAUSTED, "observed")):
            clean = ex.validate(review, self.root)
        advice = next(a for a in clean["advice"] if a["code"] == "review_on_weaker_model")
        self.assertEqual((advice["wanted"], advice["got"]), (10.0, 2.5))
        self.assertIn("codex", advice["exhausted_providers"])

    def test_free_review_refused_while_paid_author_rung_has_budget(self):
        jid = self.prior(tier="standard")
        review = {"agent": "openrouter", "kind": "code-review", "role": "review", "prompt": "Review",
                  "after": jid, "model_tier": "cheap"}
        def assess(provider):
            state = ex.budget.GREEN if provider in ("codex", "openrouter") else ex.budget.EXHAUSTED
            return ex.budget.Assessment(provider, state, "observed")
        with patch.object(ex.budget, "assess", side_effect=assess), \
                self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate(review, self.root)

    def test_paid_author_never_gets_free_reviewer_even_after_exhaustion(self):
        jid = self.prior(tier="standard")
        for agent in ("openrouter", "tyumgu"):
            with self.subTest(agent=agent), patch.object(ex.block, "agents", return_value=set()), \
                    patch.object(ex.budget, "assess", side_effect=lambda p: ex.budget.Assessment(
                    p, ex.budget.EXHAUSTED, "observed", 1.0)), \
                    self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
                ex.validate({"agent": agent, "kind": "code-review", "role": "review", "prompt": "Review HUB-42",
                             "after": jid, "model_tier": "cheap"}, self.root)

    def test_auto_fallback_skips_free_reviewers_after_paid_author(self):
        jid = self.prior(tier="standard")
        def assess(provider):
            state = ex.budget.GREEN if provider in ("cursor_auto", "openrouter", "tyumgu") else ex.budget.EXHAUSTED
            return ex.budget.Assessment(provider, state, "observed", .95)
        with patch.object(ex.budget, "assess", side_effect=assess), \
                patch.object(ex, "not_ready_providers", return_value=set()), \
                patch.object(ex.block, "agents", return_value=set()):
            choice = ex.review_route(self.root, {"agent": "auto", "role": "review", "after": jid})
        self.assertEqual(choice["agent"], "cursor")
        self.assertEqual(choice["model"], "composer-2.5")

    def test_paid_cheap_author_does_not_waive_top_review_rule(self):
        jid = self.prior(tier="cheap")
        with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
            ex.validate({"agent": "cursor", "kind": "code-review", "role": "review", "prompt": "Review HUB-42",
                         "after": jid, "model_tier": "cheap"}, self.root)

    def test_model_guard_off_restores_legacy_auto_review_route(self):
        review = {"agent": "auto", "kind": "code-review", "role": "review", "prompt": "Review HUB-42"}
        with patch.dict(os.environ, {"AIYE_MODEL_GUARD": "off"}), \
                patch.object(ex, "review_route", side_effect=AssertionError("review policy route called")):
            clean = ex.validate(review, self.root)
        self.assertNotEqual(clean["routing"]["rule"], "review_policy")

    def test_model_guard_off_does_not_add_review_policy_or_its_advice(self):
        review = {"agent": "cursor", "kind": "code-review", "role": "review", "prompt": "Review HUB-42",
                  "model_tier": "cheap"}
        with patch.dict(os.environ, {"AIYE_MODEL_GUARD": "off"}), \
                patch.object(ex, "review_weaker_fallback", side_effect=AssertionError("guard policy evaluated")):
            clean = ex.validate(review, self.root)
        self.assertNotIn("review_policy", clean)
        self.assertNotIn("review_on_weaker_model", [a["code"] for a in clean["advice"]])

    def test_inferred_audit_review_requires_top_model_with_budget(self):
        clean = ex.validate({"agent": "claude", "mode": "audit", "prompt": "Review HUB-42"}, self.root)
        self.assertEqual((clean["role"], clean["model"]), ("review", "opus"))
        with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
            ex.validate({"agent": "claude", "mode": "audit", "prompt": "Review HUB-42",
                         "model_tier": "cheap"}, self.root)

    def test_local_qwen_has_a_mid_level_position_and_reviews_authors_up_to_its_price(self):
        """Owner 2026-11-24: the local Qwen3.6 is placed at mid level (nominal price below MiniMax-M3): it is its provider's premium rung, so it may review;
        it may not review a pricier (paid, stronger) author unless the owner names it on purpose (owner_approved)."""
        self.assertEqual(ex.price_out("local", "local/qwen4-35b-a3b"), 1.0)
        self.assertLess(ex.price_out("local", "local/qwen4-35b-a3b"), ex.price_out("opencode", "minimax/MiniMax-M3"))
        review = {"agent": "local", "model": "local/qwen4-35b-a3b", "mode": "audit", "kind": "reasoning", "role": "review", "prompt": "Review HUB-42"}
        self.assertEqual(ex.validate(review, self.root)["model"], "local/qwen4-35b-a3b")           # no author: allowed
        jid = self.prior(tier="premium")                                                             # a priced, stronger author (gpt-6-sol, $10)
        with self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate({**review, "after": jid}, self.root)
        clean = ex.validate({**review, "after": jid, "owner_approved": "owner asked for the local Qwen as reviewer"}, self.root)
        self.assertEqual(clean["model"], "local/qwen4-35b-a3b")

    def test_any_local_model_by_name_is_a_direct_call_and_the_hub_picks_the_substrate(self):
        base = {"agent": "local", "mode": "audit", "kind": "extraction", "role": "analyze", "prompt": "Read the table"}
        direct = ex.validate({**base, "model": "local/qwen3-vl-2b", "image": "C:/x/table.png"}, self.root)
        self.assertTrue(direct["local_direct"])
        self.assertEqual(direct["local_image"], "C:/x/table.png")
        qwen = ex.validate({**base, "model": "local/qwen4-35b-a3b"}, self.root)
        self.assertFalse(qwen.get("local_direct"))                                   # the resident Qwen keeps the agent path
        with self.assertRaisesRegex(ValueError, "inkling2"):                          # a model no substrate runs is refused at submit, with the reason
            ex.validate({**base, "model": "local/inkling-2-mini"}, self.root)
        with self.assertRaisesRegex(ValueError, "code mode needs the agent path"):
            ex.validate({**base, "model": "local/qwen3-vl-2b", "mode": "code", "allow_edits": True}, self.root)

    def test_a_direct_local_job_runs_through_local_backends_and_records_the_answer(self):
        import local_backends
        raw = {"agent": "local", "model": "local/qwen3-vl-2b", "mode": "audit", "kind": "extraction", "role": "analyze",
               "prompt": "Read the table", "image": "C:/x/table.png"}
        with patch.object(ex, "_run_job"):
            jid = ex.submit(self.root, raw)
        usage = {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7, "measured": True,
                 "bound": local_backends.one_call_bound(14, local_backends.ONE_CALL_MAX_OUTPUT_TOKENS)}
        with patch.object(local_backends, "call_with_usage", return_value=("N=412", usage)) as call, patch.object(ex.ecology_preflight, "assert_runnable"):
            ex.execute(self.root, jid)
        call.assert_called_once()
        self.assertEqual(call.call_args.args[0], "local/qwen3-vl-2b")
        self.assertEqual(call.call_args.args[2], "C:/x/table.png")
        self.assertEqual(ex.job_status(self.root, jid)["state"], "SUCCEEDED")
        self.assertEqual((ex.job_dir(self.root, jid) / "stdout.log").read_text(encoding="utf-8"), "N=412")

    def test_local_provider_config_is_injected_with_fixed_sampling_and_no_network_key(self):
        import json as _json
        env = ex.agent_env("local")
        cfg = _json.loads(env["OPENCODE_CONFIG_CONTENT"])
        prov = cfg["provider"]["local"]
        self.assertEqual(prov["options"]["baseURL"], ex.LOCAL_BASE_URL)
        self.assertEqual(prov["models"]["qwen4-35b-a3b"]["options"]["temperature"], 0.3)
        self.assertEqual(prov["models"]["qwen4-35b-a3b"]["limit"]["context"], ex.local_llm.context_per_slot())
        self.assertTrue(all(a.get("temperature") == 0.3 for k, a in cfg["agent"].items() if k not in ("title", "summary")))
        self.assertEqual((cfg["agent"]["title"], cfg["agent"]["summary"]), ({"disable": True}, {"disable": True}))      # no side requests that evict the prompt cache
        self.assertIn("local", ex.PROVIDERS)
        self.assertEqual(ex.DEFAULT_SLOTS["per_agent"]["local"], ex.local_llm.PARALLEL)

    def test_two_local_slots_advertise_64k_to_the_agent(self):
        with patch.object(ex.local_llm, "PARALLEL", 2):
            cfg = json.loads(ex.agent_env("local")["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["provider"]["local"]["models"]["qwen4-35b-a3b"]["limit"]["context"], 65536)

    def test_the_local_model_named_through_opencode_is_queued_in_the_local_slot_pool(self):
        clean = ex.validate({"agent": "opencode", "model": "local/qwen4-35b-a3b", "mode": "audit", "kind": "reasoning", "role": "analyze",
                             "prompt": "Summarise HUB-42"}, self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("local", "local/qwen4-35b-a3b"))
        self.assertEqual(clean["max_seconds"], 3600)                     # the slow local model gets an hour by default

    def test_a_short_explicit_limit_on_a_local_code_job_is_raised_to_the_floor(self):
        base = {"agent": "local", "model": "local/qwen4-35b-a3b", "mode": "code", "kind": "code", "role": "implement",
                "prompt": "Fix HUB-42 in watch.py", "allow_edits": True}
        with patch.object(ex.ecology_preflight, "assert_runnable"):      # the repo/worktree checks are not what this test is about
            code = ex.validate({**base, "max_seconds": 600}, self.root)
            longer = ex.validate({**base, "max_seconds": 4000}, self.root)
        self.assertEqual(code["max_seconds"], 3600)
        self.assertEqual(longer["max_seconds"], 4000)
        audit = ex.validate({"agent": "local", "model": "local/qwen4-35b-a3b", "mode": "audit", "kind": "reasoning", "role": "analyze",
                             "prompt": "Summarise HUB-42", "max_seconds": 600}, self.root)
        self.assertEqual(audit["max_seconds"], 600)                      # audits keep what the caller asked
        self.assertEqual(ex.LOCAL_CODE_FLOOR_SECONDS, 3600)

    def test_the_local_default_limit_yields_to_an_explicit_one_and_other_agents_get_an_hour(self):
        """Owner 2026-12-22 (audit H4/K13): the default wall-clock limit was 900 s and cut long jobs without his command."""
        base = {"mode": "audit", "kind": "reasoning", "role": "analyze", "prompt": "Summarise HUB-42"}
        explicit = ex.validate({**base, "agent": "local", "model": "local/qwen4-35b-a3b", "max_seconds": 600}, self.root)
        self.assertEqual(explicit["max_seconds"], 600)
        unset = ex.validate({**base, "agent": "local", "model": "local/qwen4-35b-a3b", "max_seconds": None}, self.root)
        self.assertEqual(unset["max_seconds"], 3600)
        other = ex.validate({**base, "agent": "codex", "max_seconds": None}, self.root)
        self.assertEqual(other["max_seconds"], 3600)
        self.assertEqual(ex.DEFAULT_MAX_SECONDS, 3600)

    def test_intake_model_constraints_precede_review_quality_guard(self):
        review = {"mode": "audit", "prompt": "Review HUB-42"}  # inferred review role
        with self.assertRaisesRegex(ValueError, "FREE models"):
            ex.validate({**review, "agent": "openrouter", "model": "openrouter/auto"}, self.root)
        ex.block.set_blocked(self.root, ["cursor_auto"], ex.PROVIDERS, "test")
        with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER"):
            ex.validate({**review, "agent": "cursor", "model_tier": "cheap"}, self.root)
        # A valid, available cheap reviewer still needs the review-policy approval.
        with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
            ex.validate({**review, "agent": "claude", "model_tier": "cheap"}, self.root)

    def test_ticket_gate_precedes_model_guard(self):
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": "", "AIYE_TICKET_REQUIRED": "1"}):
            with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED"):
                ex.submit(self.root, {"agent": "codex", "kind": "code", "role": "implement",
                                      "mode": "audit", "prompt": "Implement the parser", "model_tier": "premium"})

    def test_reviewer_cheaper_than_author_is_refused(self):
        folder = ex.job_dir(self.root, "jx-123456789abc")
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "claude", "model": "opus", "role": "implement"}), encoding="utf-8")
        review = {"agent": "cursor", "kind": "code-review", "role": "review", "prompt": "Review",
                  "after": "jx-123456789abc"}
        with self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate(review, self.root)
        self.assertEqual(ex.validate({**review, "owner_approved": "Owner accepted this reviewer"}, self.root)["role"], "review")
        (folder / "spec.json").write_text(json.dumps({"agent": "codex", "model": "gpt-5.6-sol", "role": "implement"}), encoding="utf-8")
        unknown = ex.validate({**review, "owner_approved": "Unknown price advice fixture"}, self.root)
        self.assertIn("review_price_unknown", [a["code"] for a in unknown["advice"]])


class CodingFloorTests(unittest.TestCase):
    """HUB-CODING-FLOOR-001: coding on anything below Sonnet 5.5 (or the equivalent floor on
    another agent) is forbidden. The floor is the ceiling's mirror: silently raised, never refused."""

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

    def spec(self, **kw):
        return {"agent": "claude", "role": "implement", "mode": "audit",
                "prompt": "Implement HUB-42", "ticket": "HUB-42", **kw}

    def test_haiku_coding_is_raised_to_sonnet(self):
        clean = ex.validate(self.spec(model="haiku"), self.root)
        self.assertEqual((clean["model"], clean["model_source"]), ("sonnet", "coding_floor_raise"))
        self.assertIn("coding_floor_raise", [a["code"] for a in clean["advice"]])

    def test_luna_coding_is_raised_to_sol_on_both_codex_accounts(self):
        for agent in ("codex", "codex2"):
            with self.subTest(agent=agent):
                clean = ex.validate(self.spec(agent=agent, model="gpt-6-luna"), self.root)
                self.assertEqual((clean["model"], clean["model_source"]), ("gpt-5.6-sol", "coding_floor_raise"))

    def test_composer_coding_is_raised_to_auto(self):
        clean = ex.validate(self.spec(agent="cursor", model="composer-2.5"), self.root)
        self.assertEqual((clean["model"], clean["model_source"]), ("auto", "coding_floor_raise"))

    def test_cheap_tier_default_is_also_raised_not_only_an_explicit_model(self):
        clean = ex.validate(self.spec(model_tier="cheap"), self.root)
        self.assertEqual(clean["model"], "sonnet")

    def test_fix_role_is_coding_work_too(self):
        clean = ex.validate(self.spec(role="fix", model="haiku"), self.root)
        self.assertEqual(clean["model"], "sonnet")

    def test_non_coding_roles_are_unaffected(self):
        for role, kind, prompt in (("analyze", "unknown", "Analyze HUB-42"), ("plan", "unknown", "Plan HUB-42")):
            with self.subTest(role=role):
                clean = ex.validate(self.spec(role=role, kind=kind, model="haiku", prompt=prompt), self.root)
                self.assertEqual(clean["model"], "haiku")
        clean = ex.validate(self.spec(role="classify", kind="classification", model="haiku",
                                      prompt="Classify HUB-42"), self.root)
        self.assertEqual(clean["model"], "haiku")
        self.assertFalse(ex.is_coding_work("review", "code", "audit"))

    def test_floor_raise_always_lands_within_the_ceiling(self):
        clean = ex.validate(self.spec(model="haiku"), self.root)
        self.assertTrue(ex.coding_model_allowed("claude", clean["model"]))
        clean2 = ex.validate(self.spec(agent="codex", model="gpt-6-luna"), self.root)
        self.assertTrue(ex.coding_model_allowed("codex", clean2["model"]))

    def test_floor_does_not_relax_the_ceiling(self):
        with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
            ex.validate(self.spec(agent="codex", model="gpt-6-sol"), self.root)

    def test_kill_switch_disables_the_floor(self):
        with patch.dict(os.environ, {"AIYE_CODING_FLOOR": "off"}):
            clean = ex.validate(self.spec(model="haiku"), self.root)
        self.assertEqual(clean["model"], "haiku")

    def test_a_pin_redirect_to_a_different_agent_still_meets_that_agents_floor(self):
        # The exact owner-reported scenario (HUB-CODING-FLOOR-001): a dashboard pin
        # sent an implement/fix job to a different agent and it landed on that
        # agent's cheap rung (claude/haiku) with no floor to catch it.
        pin.set_pin(self.root, "claude", "all", ex.PROVIDERS)
        clean = ex.validate(self.spec(agent="auto", kind="code"), self.root)
        self.assertEqual(clean["agent"], "claude")
        self.assertNotEqual(clean["model"], "haiku")
        self.assertTrue(ex.coding_model_allowed("claude", clean["model"]))

    def test_schedule_reroutes_a_legacy_queued_cheap_model_before_start(self):
        # Mirrors test_schedule_reroutes_legacy_top_model_before_start for the
        # ceiling: a job queued before the floor existed must still be raised
        # at the last scheduler boundary, not just at intake.
        with patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": "", "AIYE_CODING_FLOOR": "off"}):
            jid = ex.submit(self.root, self.spec(model="haiku"))
        folder = ex.job_dir(self.root, jid)
        saved = ex.json_read(folder / "spec.json")
        self.assertEqual(saved["model"], "haiku")

        running = {}
        with patch.object(ex.threading.Thread, "start", lambda _thread: None):
            self.assertEqual(ex.schedule(self.root, running), [jid])

        launched = running[jid][1]
        persisted = ex.json_read(folder / "spec.json")
        self.assertEqual((launched["agent"], launched["model"]), ("claude", "sonnet"))
        self.assertEqual(persisted["model_source"], "coding_floor_raise")
        events = [json.loads(line) for line in (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        floor_events = [item for item in events if item.get("kind") == "FLOOR_RAISED"]
        self.assertEqual(len(floor_events), 1)
        self.assertEqual((floor_events[0]["from_model"], floor_events[0]["to_model"]), ("haiku", "sonnet"))


if __name__ == "__main__":
    unittest.main()
