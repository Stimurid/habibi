"""HUB-TOPGATE-001/002: the coding-ceiling fix (is_coding_work), the pure top_gate.assess() evidence
function, and the rate cap (top_gate.rate_cap / executor.top_gate_population) that can refuse a job
once premium+extra use already exceeds its trailing-24h share.

Regression fixture: job jx-5d98273b1cc6 (role=analyze, kind=code, mode=code, model=opus - a
security-sensitive review+plan author) was silently rerouted from opus to sonnet at schedule time
(model_source=ceiling_reroute_at_start) because mode=code made is_coding_work() true for a role that
never edits the repository.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import executor as ex
import top_gate
from test_executor import ExecBase


class IsCodingWorkTests(ExecBase):
    """Unit-level coverage of the exact jx-5d98273b1cc6 shape and its neighbours."""

    def test_analyze_code_mode_code_is_not_coding_work(self):
        # This is the exact shape that was mis-rerouted: role=analyze, kind=code, mode=code.
        self.assertFalse(ex.is_coding_work("analyze", "code", "code"))

    def test_plan_and_review_code_mode_code_are_not_coding_work(self):
        for role in ("plan", "review"):
            with self.subTest(role=role):
                self.assertFalse(ex.is_coding_work(role, "code", "code"))

    def test_edits_source_flag_makes_non_mutating_roles_coding_work(self):
        for role in ("analyze", "plan", "review"):
            with self.subTest(role=role):
                self.assertTrue(ex.is_coding_work(role, "code", "code", edits_source=True))
                self.assertFalse(ex.is_coding_work(role, "code", "audit", edits_source=False))

    def test_implement_and_fix_are_still_coding_work_regardless_of_mode(self):
        for role in ("implement", "fix"):
            for mode in ("audit", "code"):
                with self.subTest(role=role, mode=mode):
                    self.assertTrue(ex.is_coding_work(role, "code", mode))

    def test_jx_5d98273b1cc6_shape_keeps_opus_at_intake(self):
        """validate()/submit(): the job is accepted on opus - no owner_approved needed, because
        is_coding_work(analyze, code, code) is now False."""
        repo = self.init_repo()
        spec = self.spec(agent="claude", mode="code", allow_edits=True, repo=str(repo),
                         role="analyze", kind="code", model="opus",
                         prompt="Analyze HUB-42 and write a security review + remediation plan.")
        jid = ex.submit(self.root, spec)
        saved = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual((saved["agent"], saved["model"], saved["role"]), ("claude", "opus", "analyze"))
        self.assertIsNone(saved["owner_approved"])

    def test_jx_5d98273b1cc6_shape_is_not_rerouted_at_schedule_time(self):
        """reroute_coding_ceiling() is the function that produced model_source=ceiling_reroute_at_start
        in the field incident; with the fix it must leave this exact shape untouched."""
        folder = ex.job_dir(self.root, "jx-aaaaaaaaaaaa")
        spec = {"agent": "claude", "model": "opus", "model_tier": "premium",
                "role": "analyze", "kind": "code", "mode": "code", "owner_approved": None}
        result = ex.reroute_coding_ceiling(self.root, folder, spec)
        self.assertEqual(result, spec)
        self.assertNotEqual((result or {}).get("model_source"), "ceiling_reroute_at_start")

    def test_a_locked_or_explicit_job_is_cancelled_instead_of_changing_provider(self):
        def assess(key, now=None):
            return ex.budget.Assessment(key, ex.budget.EXHAUSTED if key == "claude" else ex.budget.GREEN, "observed")
        for label, extra in (("locked", {"agent_locked": True}),
                             ("explicit", {"model_source": "explicit_model"})):
            with self.subTest(label):
                folder = ex.job_dir(self.root, "jx-cccccccccccc" if label == "locked" else "jx-dddddddddddd")
                folder.mkdir(parents=True)
                spec = {"agent": "claude", "model": "opus", "model_tier": "premium",
                        "role": "implement", "kind": "code", "mode": "code",
                        "owner_approved": None, **extra}
                ex.json_write(folder / "status.json", {"state": "QUEUED"})
                with patch.object(ex.budget, "assess", side_effect=assess):
                    result = ex.reroute_coding_ceiling(self.root, folder, spec)
                self.assertIsNone(result)
                status = ex.json_read(folder / "status.json")
                self.assertEqual(status["state"], "CANCELLED")
                self.assertIn("CODING_CEILING_REROUTE_UNAVAILABLE", status["reason"])

    def test_an_implement_shape_is_still_rerouted_at_schedule_time(self):
        """Control: the same function still reroutes a legacy top-model implement job."""
        folder = ex.job_dir(self.root, "jx-bbbbbbbbbbbb")
        spec = {"agent": "claude", "model": "opus", "model_tier": "premium",
                "role": "implement", "kind": "code", "mode": "code", "owner_approved": None}
        result = ex.reroute_coding_ceiling(self.root, folder, spec)
        self.assertIsNotNone(result)
        self.assertNotEqual(result["model"], "opus")
        self.assertEqual(result["model_source"], "ceiling_reroute_at_start")

    def test_an_implement_job_on_the_same_shape_is_still_capped(self):
        """Control: swapping role=analyze for role=implement on the same kind/mode/model must
        still trip the coding ceiling - the fix narrows is_coding_work, it does not disable it."""
        repo = self.init_repo()
        spec = self.spec(agent="claude", mode="code", allow_edits=True, repo=str(repo),
                         role="implement", kind="code", model="opus",
                         prompt="Implement the HUB-42 fix.")
        with self.assertRaisesRegex(ValueError, "CODING_CEILING_EXCEEDED"):
            ex.validate(spec, self.root)


class TopGateAssessTests(ExecBase):
    """Pure evidence function: no network, no mutation of routing - see top_gate.py."""

    def test_no_signal_means_no_top(self):
        result = top_gate.assess({"role": "implement", "kind": "code", "prompt": "fix the off-by-one"})
        self.assertEqual(result, {"needs_top": False, "reasons": []})

    def test_role_signal_plan_analyze_review(self):
        for role in ("plan", "analyze", "review"):
            with self.subTest(role=role):
                result = top_gate.assess({"role": role, "kind": "code", "prompt": "short"})
                self.assertTrue(result["needs_top"])
                self.assertTrue(any(r.startswith("role_or_kind:") for r in result["reasons"]))

    def test_risk_keyword_signal_is_sufficient_even_for_coding_role(self):
        result = top_gate.assess({"role": "implement", "kind": "code",
                                  "prompt": "rotate the service account credential used by the installer"})
        self.assertTrue(result["needs_top"])
        self.assertTrue(any(r.startswith("risk_keywords:") for r in result["reasons"]))

    def test_risk_keyword_is_a_word_not_a_substring(self):
        with patch.object(top_gate, "_rules", return_value={"risk_keywords": ["auth"]}):
            hit = top_gate.assess({"role": "implement", "kind": "code", "prompt": "rotate the auth token"})
            miss = top_gate.assess({"role": "implement", "kind": "code", "prompt": "ask the author"})
        self.assertTrue(any(r.startswith("risk_keywords:") for r in hit["reasons"]))
        self.assertFalse(any(r.startswith("risk_keywords:") for r in miss["reasons"]))

    def test_size_prompt_chars_over_threshold(self):
        result = top_gate.assess({"role": "implement", "kind": "code", "prompt": "x" * 12001})
        self.assertTrue(result["needs_top"])
        self.assertTrue(any(r.startswith("size_prompt_chars:") for r in result["reasons"]))

    def test_size_long_context_flag(self):
        result = top_gate.assess({"role": "implement", "kind": "code", "prompt": "x", "long_context": True})
        self.assertIn("size_long_context", result["reasons"])
        self.assertTrue(result["needs_top"])

    def test_size_named_files_over_threshold(self):
        result = top_gate.assess({"role": "implement", "kind": "code", "prompt": "x",
                                  "paths": [f"f{i}.py" for i in range(9)]})
        self.assertTrue(result["needs_top"])
        self.assertTrue(any(r.startswith("size_named_files:") for r in result["reasons"]))

    def test_escalation_by_failure_allows_exactly_one_reason_regardless_of_history_size(self):
        spec = {"role": "implement", "kind": "code", "prompt": "x", "ticket": "HUB-42"}
        history = [
            {"ticket": "HUB-42", "role": "implement", "job_id": "jx-aaaaaaaaaaaa", "rating": "rework"},
            {"ticket": "HUB-42", "role": "implement", "job_id": "jx-bbbbbbbbbbbb", "rating": "rejected"},
        ]
        result = top_gate.assess(spec, history=history)
        self.assertTrue(result["needs_top"])
        escalations = [r for r in result["reasons"] if r.startswith("escalation_by_failure:")]
        self.assertEqual(len(escalations), 1)

    def test_escalation_by_failure_ignores_other_tickets_roles_and_non_quality_failures(self):
        spec = {"role": "implement", "kind": "code", "prompt": "x", "ticket": "HUB-42"}
        history = [
            {"ticket": "OTHER-1", "role": "implement", "job_id": "jx-aaaaaaaaaaaa", "rating": "rework"},
            {"ticket": "HUB-42", "role": "review", "job_id": "jx-bbbbbbbbbbbb", "rating": "rework"},
            {"ticket": "HUB-42", "role": "implement", "job_id": "jx-cccccccccccc", "rating": "accepted"},
        ]
        result = top_gate.assess(spec, history=history)
        self.assertEqual(result, {"needs_top": False, "reasons": []})

    def test_each_quality_failure_kind_counts(self):
        base = {"role": "implement", "kind": "code", "prompt": "x", "ticket": "HUB-42"}
        for rec in (
            {"ticket": "HUB-42", "role": "implement", "review_verdict": "rework"},
            {"ticket": "HUB-42", "role": "implement", "max_turns_exhausted": True},
            {"ticket": "HUB-42", "role": "implement", "quality": "SUSPECT_EMPTY"},
        ):
            with self.subTest(rec=rec):
                self.assertTrue(top_gate.assess(base, history=[rec])["needs_top"])

    def test_why_top_alone_is_not_sufficient_for_coding_work(self):
        for role in ("implement", "fix"):
            with self.subTest(role=role):
                result = top_gate.assess({"role": role, "kind": "code", "prompt": "x",
                                          "why_top": "this really needs the strongest model available"})
                self.assertFalse(result["needs_top"])
                self.assertTrue(any(r.startswith("why_top:") for r in result["reasons"]))

    def test_why_top_alone_is_sufficient_for_non_coding_roles(self):
        # role=classify: neither a CODING_ROLE nor a role_or_kind signal on its own, so why_top is isolated here.
        result = top_gate.assess({"role": "classify", "kind": "unknown", "prompt": "x",
                                  "why_top": "this really needs the strongest model available"})
        self.assertEqual(result["reasons"], ["why_top:this really needs the strongest model available"])
        self.assertTrue(result["needs_top"])

    def test_why_top_below_min_chars_is_not_recorded(self):
        result = top_gate.assess({"role": "classify", "kind": "unknown", "prompt": "x", "why_top": "too short"})
        self.assertEqual(result, {"needs_top": False, "reasons": []})

    def test_keyword_and_threshold_tuning_is_data_driven(self):
        """Keyword lists / thresholds come from routing_rules.json ("top_gate"), not from code."""
        with patch.object(top_gate, "_rules", return_value={
                "risk_keywords": ["banana"], "prompt_chars_threshold": 5, "max_named_files": 1, "why_top_min_chars": 3}):
            result = top_gate.assess({"role": "implement", "kind": "code", "prompt": "a banana order"})
            self.assertTrue(any(r.startswith("risk_keywords:") for r in result["reasons"]))
            result2 = top_gate.assess({"role": "implement", "kind": "code", "prompt": "123456"})
            self.assertTrue(any(r.startswith("size_prompt_chars:") for r in result2["reasons"]))

    def test_mode_kill_switch(self):
        with patch.dict(os.environ, {"AIYE_TOP_GATE": "off"}):
            self.assertEqual(top_gate.mode(), "off")
        with patch.dict(os.environ, {"AIYE_TOP_GATE": "enforce"}):
            self.assertEqual(top_gate.mode(), "enforce")
        with patch.dict(os.environ, {"AIYE_TOP_GATE": "garbage"}):
            self.assertEqual(top_gate.mode(), "advice")
        self.assertEqual(top_gate.mode(), "advice")  # unset: hermetic env default


class TopGateRecordingTests(ExecBase):
    """validate() records the evidence on the spec; it never changes routing (item 4, advice-only)."""

    def test_advice_mode_records_top_gate_without_changing_model(self):
        clean = ex.validate(self.spec(agent="claude", role="review", mode="audit", model="opus"), self.root)
        self.assertIn("top_gate", clean)
        self.assertEqual(clean["top_gate"]["mode"], "advice")
        self.assertTrue(clean["top_gate"]["needs_top"])
        self.assertEqual(clean["model"], "opus")

    def test_off_switch_skips_recording(self):
        with patch.dict(os.environ, {"AIYE_TOP_GATE": "off"}):
            clean = ex.validate(self.spec(agent="claude", role="review", mode="audit", model="opus"), self.root)
        self.assertNotIn("top_gate", clean)


class RateCapPureTests(ExecBase):
    """top_gate.rate_cap(): pure arithmetic over a caller-gathered population (HUB-TOPGATE-002 item 3)."""

    def test_empty_population_never_trips_the_cap(self):
        result = top_gate.rate_cap("implement", "premium", [])
        self.assertEqual(result, {"cap_used": 0.0, "cap_reached": False, "exempt": False,
                                  "population": 0, "premium_count": 0, "max_share": 0.10})

    def test_cap_reached_once_the_trailing_share_hits_max_share(self):
        jobs = [{"role": "implement", "model_tier": "cheap"} for _ in range(18)] + \
               [{"role": "implement", "model_tier": "premium"} for _ in range(2)]        # 2/20 = 10%
        result = top_gate.rate_cap("implement", "premium", jobs)
        self.assertEqual(result["cap_used"], 0.10)
        self.assertTrue(result["cap_reached"])

    def test_cap_not_reached_just_below_the_threshold(self):
        jobs = [{"role": "implement", "model_tier": "cheap"} for _ in range(19)] + \
               [{"role": "implement", "model_tier": "premium"}]                         # 1/20 = 5%
        result = top_gate.rate_cap("implement", "premium", jobs)
        self.assertEqual(result["cap_used"], 0.05)
        self.assertFalse(result["cap_reached"])

    def test_a_job_not_asking_for_a_top_tier_never_trips_the_cap(self):
        jobs = [{"role": "implement", "model_tier": "premium"} for _ in range(9)] + \
               [{"role": "implement", "model_tier": "cheap"}]                           # already 90% premium
        result = top_gate.rate_cap("implement", "standard", jobs)
        self.assertFalse(result["cap_reached"])

    def test_review_at_a_top_tier_is_exempt_and_does_not_enter_the_population(self):
        jobs = [{"role": "review", "model_tier": "premium"} for _ in range(9)] + \
               [{"role": "implement", "model_tier": "premium"}]
        result = top_gate.rate_cap("review", "premium", jobs)
        self.assertTrue(result["exempt"])
        self.assertFalse(result["cap_reached"])
        self.assertEqual(result["population"], 1)          # the 9 premium reviews are excluded
        self.assertEqual(result["premium_count"], 1)

    def test_review_below_a_top_tier_is_an_ordinary_population_member(self):
        jobs = [{"role": "review", "model_tier": "standard"} for _ in range(9)] + \
               [{"role": "implement", "model_tier": "premium"}]
        result = top_gate.rate_cap("implement", "premium", jobs)
        self.assertEqual(result["population"], 10)
        self.assertEqual(result["premium_count"], 1)

    def test_max_share_is_data_driven(self):
        with patch.object(top_gate, "_rules", return_value={"max_share": 0.5}):
            jobs = [{"role": "implement", "model_tier": "premium"}, {"role": "implement", "model_tier": "cheap"}]
            result = top_gate.rate_cap("implement", "premium", jobs)
            self.assertEqual(result["max_share"], 0.5)
            self.assertTrue(result["cap_reached"])          # 1/2 = 50% >= 50%


class TopGatePopulationTests(ExecBase):
    """executor.top_gate_population(): the filesystem-backed, caller-gathered evidence rate_cap takes."""

    def _write_job(self, role: str, tier: str, *, hours_ago: float = 1.0,
                   experiment: str | None = None, decision: str | None = None) -> str:
        jid = f"jx-{uuid.uuid4().hex[:12]}"
        folder = self.root / "jobs" / jid
        folder.mkdir(parents=True)
        created = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        ex.json_write(folder / "spec.json", {"role": role, "model_tier": tier, "created_at": created,
                                             "experiment": experiment,
                                             "routing": {"decision": decision} if decision else None})
        return jid

    def test_excludes_pinned_experiment_and_stale_jobs(self):
        self._write_job("implement", "premium")                                  # counted
        self._write_job("implement", "premium", decision="PINNED")               # owner pin: excluded
        self._write_job("implement", "premium", experiment="probe")              # deliberate experiment: excluded
        self._write_job("implement", "premium", hours_ago=25)                    # outside the 24h window: excluded
        population = ex.top_gate_population(self.root)
        self.assertEqual(population, [{"role": "implement", "model_tier": "premium"}])

    def test_route_and_sample_decisions_and_explicit_agents_all_count(self):
        self._write_job("implement", "cheap", decision="ROUTE")
        self._write_job("implement", "cheap", decision="SAMPLE")
        self._write_job("implement", "cheap")                                    # explicit agent: routing is None
        self.assertEqual(len(ex.top_gate_population(self.root)), 3)

    def test_no_root_means_no_population(self):
        self.assertEqual(ex.top_gate_population(None), [])


class TopGateHistoryTests(ExecBase):
    """executor.top_gate_history(): prior same-ticket+role outcomes feed the escalation signal (B23)."""

    def _job(self, ticket, role, rating=None, quality=None):
        jid = f"jx-{uuid.uuid4().hex[:12]}"
        folder = self.root / "jobs" / jid
        folder.mkdir(parents=True)
        ex.json_write(folder / "spec.json", {"job_id": jid, "ticket": ticket, "role": role})
        ex.json_write(folder / "receipt.json", {"state": "SUCCEEDED", "quality": quality})
        if rating:
            ex.json_write(folder / "rating.json", {"verdict": rating})
        return jid

    def test_history_feeds_escalation_by_failure(self):
        bad = self._job("HUB-9", "implement", rating="rework")
        self._job("HUB-9", "review", rating="rework")          # other role
        self._job("HUB-8", "implement", rating="rework")       # other ticket
        hist = ex.top_gate_history(self.root, "HUB-9", "implement")
        self.assertEqual([h["job_id"] for h in hist], [bad])
        res = top_gate.assess({"role": "implement", "kind": "code", "prompt": "x", "ticket": "HUB-9"}, history=hist)
        self.assertTrue(any(r.startswith("escalation_by_failure:" + bad) for r in res["reasons"]))

    def test_no_ticket_or_root_gives_nothing(self):
        self.assertEqual(ex.top_gate_history(None, "HUB-9", "implement"), [])
        self.assertEqual(ex.top_gate_history(self.root, None, "implement"), [])


class RateCapWiringTests(ExecBase):
    """executor.validate(): advice records the cap, enforce can refuse, owner_approved overrides both."""

    def _fill_population(self, premium: int, cheap: int) -> None:
        for i in range(premium):
            folder = self.root / "jobs" / f"jx-{i:012x}"
            folder.mkdir(parents=True)
            ex.json_write(folder / "spec.json", {"role": "implement", "model_tier": "premium",
                                                 "created_at": ex.utc()})
        for i in range(cheap):
            folder = self.root / "jobs" / f"jx-{(premium + i):012x}"
            folder.mkdir(parents=True)
            ex.json_write(folder / "spec.json", {"role": "implement", "model_tier": "cheap",
                                                 "created_at": ex.utc()})

    def test_advice_mode_records_the_cap_and_adds_advice_without_touching_the_model(self):
        self._fill_population(premium=2, cheap=18)                               # trailing share already 10%
        clean = ex.validate(self.spec(agent="claude", role="analyze", mode="audit"), self.root)
        self.assertEqual(clean["model_tier"], "premium")                         # untouched: advice never changes routing
        self.assertEqual(clean["top_gate"]["cap_used"], 0.10)
        self.assertTrue(clean["top_gate"]["cap_reached"])
        codes = [a["code"] for a in clean["advice"]]
        self.assertIn("top_cap_reached", codes)

    def test_below_the_cap_adds_no_advice(self):
        self._fill_population(premium=1, cheap=19)
        clean = ex.validate(self.spec(agent="claude", role="analyze", mode="audit"), self.root)
        self.assertFalse(clean["top_gate"]["cap_reached"])
        self.assertNotIn("top_cap_reached", [a["code"] for a in clean["advice"]])

    def test_enforce_mode_refuses_once_the_cap_is_reached(self):
        self._fill_population(premium=2, cheap=18)
        with patch.dict(os.environ, {"AIYE_TOP_GATE": "enforce"}):
            with self.assertRaisesRegex(ValueError, "TOP_GATE_CAP_REACHED"):
                ex.validate(self.spec(agent="claude", role="analyze", mode="audit"), self.root)

    def test_owner_approved_overrides_the_enforce_refusal(self):
        self._fill_population(premium=2, cheap=18)
        with patch.dict(os.environ, {"AIYE_TOP_GATE": "enforce"}):
            clean = ex.validate(self.spec(agent="claude", role="analyze", mode="audit",
                                          owner_approved="owner said so"), self.root)
        self.assertEqual(clean["model_tier"], "premium")
        self.assertTrue(clean["top_gate"]["cap_reached"])

    def test_off_mode_skips_the_cap_entirely(self):
        self._fill_population(premium=2, cheap=18)
        with patch.dict(os.environ, {"AIYE_TOP_GATE": "off"}):
            clean = ex.validate(self.spec(agent="claude", role="analyze", mode="audit"), self.root)
        self.assertNotIn("top_gate", clean)


class StatsByTierRoleTests(ExecBase):
    """jobstats.summarize_by_tier / format_tier_table (HUB-TOPGATE-002 item 4)."""

    def test_first_pass_rate_pools_every_model_sharing_a_tier(self):
        import jobstats
        records = [
            {"tier": "standard", "role": "implement", "rating": "accepted", "experiment": False},
            {"tier": "standard", "role": "implement", "rating": "rework", "experiment": False},
            {"tier": "premium", "role": "implement", "rating": "accepted", "experiment": False},
            {"tier": "standard", "role": "review", "rating": None, "experiment": False},
        ]
        rows = jobstats.summarize_by_tier(records)
        standard_implement = next(r for r in rows if (r["tier"], r["role"]) == ("standard", "implement"))
        self.assertEqual(standard_implement["n"], 2)
        self.assertEqual(standard_implement["rated"], 2)
        self.assertEqual(standard_implement["first_pass_rate"], 0.5)
        unrated_review = next(r for r in rows if (r["tier"], r["role"]) == ("standard", "review"))
        self.assertIsNone(unrated_review["first_pass_rate"])

    def test_experiments_are_excluded_when_asked(self):
        import jobstats
        records = [{"tier": "premium", "role": "implement", "rating": "accepted", "experiment": True}]
        self.assertEqual(jobstats.summarize_by_tier(records, include_experiments=False), [])
        self.assertEqual(len(jobstats.summarize_by_tier(records, include_experiments=True)), 1)

    def test_format_tier_table_renders_every_row(self):
        import jobstats
        rows = jobstats.summarize_by_tier([
            {"tier": "standard", "role": "implement", "rating": "accepted", "experiment": False},
        ])
        table = jobstats.format_tier_table(rows)
        self.assertIn("standard", table)
        self.assertIn("implement", table)


if __name__ == "__main__":
    import unittest
    unittest.main()
