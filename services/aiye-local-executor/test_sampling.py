"""Profile sampling: a gated mid-tier model still gets every Nth eligible job, otherwise it never gets a profile (owner 2026-10-13)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
from test_executor import ExecBase

# The openrouter free ids rotate (openrouter_free_refresh.py, Mon/Thu): read the live per-kind map instead of pinning ids.
_OR_BY_KIND = json.loads((Path(__file__).resolve().parent / "routing_rules.json").read_text(encoding="utf-8-sig"))["sampling"]["openrouter"]["model_by_kind"]
OR_CODE = _OR_BY_KIND["code"]
OR_REASONING = _OR_BY_KIND["reasoning"]


class SamplingTests(ExecBase):
    def setUp(self):
        super().setUp()
        # gemini (sampled every 3rd job since 2026-12-09) and opencode (every job, since 2026-12-14) are held out of these shared-period tests; their own classes cover them.
        for target, value in (("not_ready_providers", {"gemini", "opencode"}),):
            p = mock.patch.object(ex, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(ex.block, "agents", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def picks(self, n, **task):
        return [ex.route({"kind": "classification", "avoid": [], **task}, self.root)["decision"] for _ in range(n)]

    def test_fractional_period_3_5_samples_at_counts_4_7_11_14(self):
        # tyumgu and openrouter share every=3.5 in routing_rules.json: each fires when
        # floor(count/3.5) first exceeds floor((count-1)/3.5). In the per-call loop the
        # first entry whose counter crosses the boundary wins, the other waits one call.
        # For 8 picks with kind=classification (anthropic is skipped) the SAMPLES are at
        # positions 3 (tyumgu count=4), 4 (openrouter count=4), 6 (tyumgu count=7).
        d = self.picks(8)
        self.assertEqual([i for i, x in enumerate(d) if x == "SAMPLE"], [3, 4, 6, 7])
        # The 9th call (openrouter counter=7) IS a boundary; only the 10th is a quiet ROUTE.
        r = ex.route({"kind": "classification", "avoid": []}, self.root)
        self.assertEqual(r["decision"], "SAMPLE")
        self.assertEqual(r["agent"], "openrouter")

    def test_fractional_threshold_fires_only_on_the_boundary(self):
        # Direct test of the pure threshold math: every=3.5 fires at counts 4, 7, 11, 14.
        for count, expected in [(1, False), (3, False), (4, True), (5, False), (7, True),
                                (10, False), (11, True), (14, True), (15, False)]:
            with self.subTest(count=count):
                self.assertIs(ex.sampling_threshold(count, 3.5), expected)
        # Integer periods stay on the integer-modulo branch (no regression).
        for count in (1, 2, 3, 4, 5, 8):
            self.assertEqual(ex.sampling_threshold(count, 4), count % 4 == 0)

    def test_the_sample_picks_the_kind_model_for_each_kind(self):
        rules = ex.json_read(ex.ROUTING_RULES)
        sampling = rules["sampling"]
        # Per-kind map is honoured by sample_model_for (tyumgu does not use one here,
        # so its plain `model` field stays; openrouter picks per kind).
        self.assertEqual(ex.sample_model_for(sampling["tyumgu"], "code"), "tyumgu/qwen3.8-27b-w4a16-awq")
        self.assertEqual(ex.sample_model_for(sampling["openrouter"], "code"),
                         OR_CODE)
        self.assertEqual(ex.sample_model_for(sampling["openrouter"], "reasoning"),
                         OR_REASONING)
        self.assertEqual(ex.sample_model_for(sampling["openrouter"], "classification"),
                         OR_CODE)
        self.assertEqual(ex.sample_model_for(sampling["openrouter"], "extraction"),
                         OR_CODE)

    def prime(self, **counts):
        """Force the next sample_pick to fire a specific agent by writing the counter."""
        ex.json_write(self.root / "sampling.json", {k: int(v) for k, v in counts.items()})

    def test_a_code_job_can_be_sampled_to_openrouter_with_the_code_model(self):
        # Push anthropic and tyumgu out of the way so openrouter's next call fires for kind=code.
        self.prime(anthropic=99, tyumgu=0, openrouter=3)
        r = ex.route({"kind": "code", "avoid": []}, self.root)
        self.assertEqual((r["decision"], r["agent"]), ("SAMPLE", "openrouter"))
        self.assertEqual(r["model"], OR_CODE)

    def test_a_reasoning_job_lands_on_the_reasoning_openrouter_model(self):
        self.prime(anthropic=99, tyumgu=0, openrouter=3)
        r = ex.route({"kind": "reasoning", "avoid": []}, self.root)
        self.assertEqual((r["decision"], r["agent"]), ("SAMPLE", "openrouter"))
        self.assertEqual(r["model"], OR_REASONING)

    def test_a_classification_job_picks_the_openrouter_code_model_for_small_extraction(self):
        self.prime(anthropic=99, tyumgu=0, openrouter=3)
        r = ex.route({"kind": "extraction", "avoid": []}, self.root)
        self.assertEqual((r["decision"], r["agent"]), ("SAMPLE", "openrouter"))
        self.assertEqual(r["model"], OR_CODE)

    def test_resolve_model_keeps_the_sampled_kind_model_over_an_explicit_tier(self):
        # 2026-10-18: only a SAMPLE routing decision lets from_rule beat an explicit model_tier (the experiment channel owns its choice).
        # A ROUTE/PINNED pick only walks the candidate list and must not override the spec's tier (see test_executor::test_suspect_cheap_answer_escalates_one_tier).
        code_model = OR_CODE
        model, _tier, source = ex.resolve_model(
            "openrouter", "code", {"model_tier": "standard", "_from_rule_is_sample": True}, from_rule=code_model,
            role="implement", role_source="explicit")
        self.assertEqual((model, source), (code_model, "routing_rule"))

    def test_a_submitted_sampled_code_job_runs_the_kind_model_not_the_tier_default(self):
        repo = self.init_repo("sampled-code-tier-" + uuid.uuid4().hex[:8])
        self.prime(anthropic=99, tyumgu=0, openrouter=3)
        jid = ex.submit(self.root, self.spec(
            agent="auto", kind="code", mode="code", allow_edits=True, repo=str(repo), model_tier="standard",
            role="implement", owner_approved="Sampled code model tier fixture", prompt="fix"))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual((spec.get("routing") or {}).get("decision"), "SAMPLE")
        self.assertEqual(spec["agent"], "openrouter")
        self.assertEqual(spec["model"], OR_CODE)

    def test_never_for_long_context_structured_or_when_the_sampled_agents_are_all_avoided_or_blocked(self):
        self.assertNotIn("SAMPLE", self.picks(8, long_context=True))
        self.assertNotIn("SAMPLE", self.picks(8, structured=True))
        # With the sampled providers avoided, nothing fires (mai is in sampling too).
        self.assertNotIn("SAMPLE", self.picks(8, avoid=["tyumgu", "openrouter", "mai", "opencode", "gemini_web"]))
        with mock.patch.object(ex.block, "agents", return_value={"tyumgu", "openrouter", "mai", "opencode", "gemini_web"}):       # closed owner gates
            self.assertNotIn("SAMPLE", self.picks(8))

    def test_ineligible_jobs_do_not_move_the_counter(self):
        # Run with long_context first so no provider matches and counters stay at 0.
        self.picks(3, long_context=True)
        d = self.picks(8)
        # Only the eligible counters advance; with the fractional period tyumgu and
        # openrouter fire on counts 4, 7 of THEIR OWN counters (positions 3 and 4),
        # then tyumgu again at count=7 (position 6).
        self.assertEqual([i for i, x in enumerate(d) if x == "SAMPLE"], [3, 4, 6, 7])

    def test_sensitive_work_is_still_refused_for_auto(self):
        with self.assertRaises(ValueError):
            ex.route({"kind": "classification", "sensitive": True}, self.root)

    def test_a_long_prompt_is_never_sampled_because_the_32k_window_is_mostly_the_clis_own_preamble(self):
        # gemini_web has its own 20000-char limit (a web chat, no CLI preamble): this test is about the 32k CLI-window providers
        self.assertNotIn("SAMPLE", self.picks(8, prompt_chars=9000, avoid=["gemini_web"]))
        self.assertIn("SAMPLE", self.picks(8, prompt_chars=800))


class SubqSavantSamplingTests(ExecBase):
    """HUB-SUBQ-001 (2026-12-14): opencode/subq-savant-1.4-free is a sampled, answer-style-only candidate."""

    def test_entry_is_a_non_code_free_listing_model(self):
        s = json.loads((Path(__file__).resolve().parent / "routing_rules.json").read_text(encoding="utf-8-sig"))["sampling"]["opencode"]
        self.assertEqual(s["model"], "opencode/subq-savant-1.4-free")
        self.assertNotIn("code", s["kinds"])
        self.assertEqual(s["every"], 1)                       # owner 2026-12-14: the free window may close any moment, load it fully
        self.assertTrue(s["skip_top"] and s["only_if_slot_free"])
        prices = json.loads((Path(__file__).resolve().parent / "models.json").read_text(encoding="utf-8-sig"))
        self.assertIn("opencode/subq-savant-1.4-free", json.dumps(prices))


class SamplingCounterConcurrencyTests(ExecBase):
    """Review of 190deb3 (finding 2): sampling.json was read, incremented and replaced without a lock, so two concurrent routes could read the same
    count and lose an increment (shifting which job crosses the 3.5 boundary)."""

    def test_concurrent_threads_never_lose_an_increment(self):
        import threading
        results, errors = [], []

        def work():
            try:
                for _ in range(25):
                    results.append(ex.sampling_bump(self.root, "tyumgu"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=work) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertNotIn(None, results)
        self.assertEqual(sorted(results), list(range(1, 151)))                    # every call saw a distinct count
        self.assertEqual(ex.json_read(self.root / "sampling.json")["tyumgu"], 150)

    def test_concurrent_processes_never_lose_an_increment(self):
        import subprocess
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import executor as ex; from pathlib import Path\n"
                "root = Path(sys.argv[2])\n"
                "for _ in range(20):\n"
                "    assert ex.sampling_bump(root, 'openrouter') is not None\n")
        here = str(Path(__file__).resolve().parent)
        procs = [subprocess.Popen([sys.executable, "-c", code, here, str(self.root)], stderr=subprocess.PIPE, text=True) for _ in range(4)]
        errs = [p.communicate(timeout=120)[1] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0, 0, 0], errs)
        self.assertEqual(ex.json_read(self.root / "sampling.json")["openrouter"], 80)

    def test_a_busy_counter_never_blocks_a_submit_and_sampling_is_skipped_this_time(self):
        import msvcrt
        import time
        ex.json_write(self.root / "sampling.json", {"tyumgu": 3, "openrouter": 3})        # both would fire on the next eligible job
        holder = (self.root / "sampling.lock").open("a+b")
        holder.write(b"0")
        holder.flush()
        holder.seek(0)
        msvcrt.locking(holder.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            with mock.patch.object(ex, "SAMPLING_LOCK_TIMEOUT", 0.2), \
                 mock.patch.object(ex, "not_ready_providers", return_value=set()), \
                 mock.patch.object(ex.block, "agents", return_value=set()):
                started = time.monotonic()
                r = ex.route({"kind": "classification", "avoid": []}, self.root)
                elapsed = time.monotonic() - started
        finally:
            holder.seek(0)
            msvcrt.locking(holder.fileno(), msvcrt.LK_UNLCK, 1)
            holder.close()
        self.assertEqual(r["decision"], "ROUTE")                                          # skipped, not failed and not blocked
        self.assertLess(elapsed, 5)
        self.assertEqual(ex.json_read(self.root / "sampling.json"), {"tyumgu": 3, "openrouter": 3})   # nothing written under a lock we do not hold

    def test_an_unwritable_counter_skips_sampling_instead_of_raising(self):
        with mock.patch.object(ex, "json_write", side_effect=OSError("disk full")):
            self.assertIsNone(ex.sampling_bump(self.root, "tyumgu"))


class SampleRouteResultCarriesSharesTests(ExecBase):
    """Review of 190deb3 (finding 3): the CLI prints route()'s return value, and a SAMPLE result returned before `shares` was added."""

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(ex, "not_ready_providers", return_value=set()),
                        mock.patch.object(ex.block, "agents", return_value=set())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def prime(self, **counts):
        ex.json_write(self.root / "sampling.json", {k: int(v) for k, v in counts.items()})

    def sampled_job_in_history(self):
        jid = ex.submit(self.root, self.spec(agent="auto", mode="audit", owner_approved="Share fixture"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        # share_state skips explicit/locked jobs; a SAMPLE row is an auto decision.
        ex.json_write(folder / "spec.json", {**spec, "agent": "openrouter",
                                             "model": OR_CODE,
                                             "agent_locked": False,
                                             "routing": {"decision": "SAMPLE", "rule": "sampling"}})

    def test_a_sample_result_carries_the_shares_with_the_sampled_fields(self):
        self.sampled_job_in_history()
        self.prime(anthropic=99, tyumgu=0, openrouter=3)
        r = ex.route({"kind": "code", "avoid": []}, self.root)
        self.assertEqual(r["decision"], "SAMPLE")
        self.assertTrue(r["shares"]["rows"])
        for key, row in r["shares"]["rows"].items():
            with self.subTest(key=key):
                self.assertIn("sampled", row)
                self.assertIn("sampled_share", row)
        self.assertEqual(r["shares"]["sampled_total"], 1)
        self.assertEqual(r["shares"]["rows"]["openrouter"]["sampled"], 1)
        # a ROUTE result exposes the same shares structure
        self.prime(anthropic=99, tyumgu=0, openrouter=0)
        routed = ex.route({"kind": "code", "avoid": []}, self.root)
        self.assertEqual(routed["decision"], "ROUTE")
        self.assertEqual(set(routed["shares"]), set(r["shares"]))
        self.assertEqual(set(routed["shares"]["rows"]), set(r["shares"]["rows"]))

    def test_the_cli_route_command_prints_shares_for_a_sample_decision(self):
        import contextlib
        import io
        self.sampled_job_in_history()
        self.prime(anthropic=99, tyumgu=0, openrouter=3)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ex.main(["--root", str(self.root), "route", "--kind", "code"])
        printed = json.loads(out.getvalue())
        self.assertEqual(printed["decision"], "SAMPLE")
        self.assertEqual(printed["shares"]["rows"]["openrouter"]["sampled"], 1)
        self.assertIn("sampled_share", printed["shares"]["rows"]["tyumgu"])

    def test_the_dashboard_share_row_renders_the_sampled_fields(self):
        html = (Path(__file__).resolve().parent / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("v.sampled_share", html)


class SamplingRepoEditTests(ExecBase):
    """Owner 2026-10-18: a sampled job may edit a repository (the experiment channel).
    The explicit refusal of `agent=openrouter|tyumgu` for repo edits and the share-ordering
    keep their refusal: only a SAMPLED decision (no agent the caller named) reaches a free
    provider for a repo edit."""

    def setUp(self):
        super().setUp()
        for target, value in (("not_ready_providers", set()),):
            p = mock.patch.object(ex, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(ex.block, "agents", return_value=set())
        p.start()
        self.addCleanup(p.stop)
        self.init_repo("sampling-edit")

    def repo_task(self, **over):
        base = {"agent": "auto", "kind": "code", "mode": "code", "allow_edits": True,
                "repo": str(self.projects / "sampling-edit")}
        return {**base, **over}

    def prime(self, **counts):
        ex.json_write(self.root / "sampling.json", {k: int(v) for k, v in counts.items()})

    def test_a_sampled_repo_edit_can_be_picked(self):
        # Owner 2026-10-18: a sampled free agent IS allowed to edit a repository.
        # The failure of the sampled run is the signal; autorepair hands the real work over.
        # Owner 2026-10-22: only a small unit; large repo edits stay off the free models.
        self.prime(anthropic=99, tyumgu=3, openrouter=0)
        r = ex.route(self.repo_task(prompt_chars=400), self.root)
        self.assertEqual(r["decision"], "SAMPLE")
        self.assertEqual(r["agent"], "tyumgu")

    def test_a_medium_or_larger_repo_edit_is_not_sampled(self):
        self.prime(anthropic=99, tyumgu=3, openrouter=0)
        r = ex.route(self.repo_task(prompt_chars=2500), self.root)
        self.assertNotEqual(r["decision"], "SAMPLE")
        self.assertNotIn(r["agent"], ex.FREE_ANSWER_AGENTS)

    def test_explicit_small_unit_may_still_sample_a_long_repo_edit(self):
        self.prime(anthropic=99, tyumgu=3, openrouter=0)
        r = ex.route(self.repo_task(prompt_chars=2500, unit_size="small"), self.root)
        self.assertEqual(r["decision"], "SAMPLE")
        self.assertEqual(r["agent"], "tyumgu")

    def test_sample_unit_ok_uses_prompt_length_unless_unit_size_is_named(self):
        self.assertTrue(ex.sample_unit_ok({"prompt_chars": 400}))
        self.assertFalse(ex.sample_unit_ok({"prompt_chars": 2500}))
        self.assertTrue(ex.sample_unit_ok({"prompt_chars": 2500, "unit_size": "tiny"}))
        self.assertFalse(ex.sample_unit_ok({"prompt_chars": 100, "unit_size": "medium"}))

    def test_explicit_free_agent_for_repo_edit_is_still_refused(self):
        # The explicit refusal of agent=openrouter|tyumgu for repo edits stays in place;
        # only the sampled path (router-chosen) is exempt.
        with self.assertRaises(ValueError):
            ex.validate(self.repo_task(agent="openrouter", prompt="Edit the repo"),
                        self.root, internal=True)

    def test_explicit_share_ordering_refuses_free_agents_for_repo_edits(self):
        # The share-ordering pass excludes FREE_ANSWER_AGENTS from the candidate list of a
        # repo-edit job. Push the share state to a wide-open cursor and the share pass
        # must NOT pick openrouter/tyumgu.
        shares = {"enabled": True, "rows": {
            "opencode": {"gap": -0.10},
            "cursor_auto": {"gap": -0.10},
            "openrouter": {"gap": 0.50},                       # hugely underused
            "tyumgu": {"gap": 0.50}}}
        with mock.patch.object(ex, "not_ready_providers", return_value=set()), \
             mock.patch.object(ex, "sample_pick", return_value=None), \
             mock.patch.object(ex, "share_state", return_value=shares), \
             mock.patch.object(ex.budget, "surplus_enabled", return_value=False):
            r = ex.route(self.repo_task(), self.root)
        self.assertEqual(r["decision"], "ROUTE")
        self.assertNotIn(r["agent"], ex.FREE_ANSWER_AGENTS)

    def test_validate_lets_a_sampled_decision_through_for_a_free_agent_repo_edit(self):
        """validate() must skip the ANSWER_ONLY_PROVIDER refusal when the router marked
        the job as SAMPLE, otherwise the auto path could never deliver a sampled repo edit."""
        self.prime(anthropic=99, tyumgu=3, openrouter=0)
        jid = ex.submit(self.root, self.repo_task(prompt="edit", ticket="RSE-1"))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual(spec["agent"], "tyumgu")
        self.assertEqual((spec.get("routing") or {}).get("decision"), "SAMPLE")


class SamplingKillSwitchTests(ExecBase):
    """AIYE_BALANCE=off and AIYE_SAMPLING both stop sampling when set."""

    def setUp(self):
        super().setUp()
        for target, value in (("not_ready_providers", set()),):
            p = mock.patch.object(ex, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(ex.block, "agents", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def test_aiye_sampling_off_skips_the_sample_pick_path(self):
        with mock.patch.dict(os.environ, {"AIYE_SAMPLING": "off"}):
            for _ in range(3):
                ex.route({"kind": "classification", "avoid": []}, self.root)
            r = ex.route({"kind": "classification", "avoid": []}, self.root)
        self.assertEqual(r["decision"], "ROUTE")

    def test_aiye_balance_off_does_not_change_sampling_itself(self):
        # AIYE_BALANCE kills the share-ordering pass, not the sampling pass: sampling is a
        # profile-building experiment and stays on regardless of the share reorder toggle.
        for _ in range(3):
            ex.route({"kind": "classification", "avoid": []}, self.root)
        with mock.patch.dict(os.environ, {"AIYE_BALANCE": "off"}):
            r = ex.route({"kind": "classification", "avoid": []}, self.root)
        self.assertEqual(r["decision"], "SAMPLE")


if __name__ == "__main__":
    unittest.main()


class GeminiSamplingTests(ExecBase):
    """Owner 2026-12-09: the Gemini CLI (free AI Studio key) is sampled like the other free providers instead of sitting idle."""

    def setUp(self):
        super().setUp()
        for target, value in (("not_ready_providers", set()),):
            p = mock.patch.object(ex, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(ex.block, "agents", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def test_gemini_has_a_sampling_entry_a_share_target_and_late_candidate_slots(self):
        rules = ex.json_read(ex.ROUTING_RULES)
        self.assertEqual(rules["sampling"]["gemini"]["model"], "gemini-3.5-flash-lite")
        self.assertGreater(rules["shares"]["gemini"], 0)
        for name in ("code_default", "reasoning_default", "classification_or_extraction"):
            rule = next(r for r in rules["rules"] if r["name"] == name)
            self.assertIn("gemini", [c["agent"] for c in rule["pick"]], name)

    def test_gemini_gets_every_third_eligible_job_when_the_other_sampled_providers_sit_out(self):
        avoid = ["anthropic", "tyumgu", "openrouter", "mai", "opencode"]
        got = [ex.route({"kind": "reasoning", "avoid": avoid}, self.root) for _ in range(6)]
        samples = [r for r in got if r["decision"] == "SAMPLE"]
        self.assertEqual(len(samples), 2)
        self.assertTrue(all(r["agent"] == "gemini" and r["model"] == "gemini-3.5-flash-lite" for r in samples))
