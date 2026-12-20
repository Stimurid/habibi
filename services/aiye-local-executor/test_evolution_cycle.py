"""Contract tests for the independent AIYE Hub evolution loop."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import evolution_cycle as ev


class EvolutionCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir()
        self.source = {"job_id": "jx-original", "ticket": "HUB-TEST", "agent": "codex",
                       "model": "gpt-6-sol", "owner_approved": "Approval belongs only to the failed source",
                       "role": "implement", "repo": str(self.root / "repo"),
                       "purpose": "PRIVATE SECRET MUST NEVER BE COPIED",
                       "prompt": "SECRET", "sensitive": False}

    def observe(self, cls="agent_error", **overrides):
        return ev.observe(self.root, self.source["job_id"], {**self.source, **overrides},
                          {"class": cls, "evidence": "PRIVATE SECRET SHOULD NOT APPEAR"})

    def load(self, cid):
        return ev.read(ev.case_path(self.root, cid))

    def job(self, jid, state="SUCCEEDED", stdout="", **receipt):
        p = self.root / "jobs" / jid
        p.mkdir(parents=True, exist_ok=True)
        ev.write(p / "status.json", {"state": state, "job_id": jid})
        ev.write(p / "receipt.json", {"state": state, "quality": "ADVISORY", **receipt})
        (p / "stdout.log").write_text(stdout, encoding="utf-8")

    def test_observation_idempotent_and_secret_free(self):
        cid = self.observe()
        self.assertEqual(cid, self.observe())
        body = ev.case_path(self.root, cid).read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE SECRET", body)
        self.assertNotIn('"prompt":', body)
        self.assertNotIn('"evidence":', body)
        self.assertEqual(len(self.load(cid)["history"]), 1)
        ledger = list((self.root / "evolution" / "events").glob("*.jsonl"))
        self.assertEqual(len(ledger), 1)
        self.assertEqual(len(ledger[0].read_text().splitlines()), 1)

    def test_needs_input_and_delivered_unverified_open_no_case(self):
        # Both are a finished result, not a hub failure to repair: observe() must not even create a case.
        self.assertIsNone(self.observe("needs_input"))
        self.assertIsNone(ev.observe(self.root, "jx-delivered", {**self.source, "job_id": "jx-delivered"},
                                     {"class": "needs_approval", "quality": "DELIVERED_UNVERIFIED"}))
        self.assertEqual(ev.all_cases(self.root), [])

    def test_five_failures_of_the_same_ticket_and_class_in_a_day_are_one_case(self):
        # HUB-EVOLUTION-BUDGET-001 rework: a flapping ticket must not open a case per failed job.
        cid = self.observe("suspect_empty", model_tier="cheap")
        for i in range(1, 5):
            self.source["job_id"] = f"jx-dup{i}"
            self.assertEqual(self.observe("suspect_empty", model_tier="cheap"), cid)
        self.assertEqual(ev.all_cases(self.root), [self.load(cid)])
        case = self.load(cid)
        self.assertEqual(case["observation_count"], 5)
        self.assertEqual(len(case["observations"]), 5)
        self.assertEqual({o["job_id"] for o in case["observations"]},
                          {"jx-original", "jx-dup1", "jx-dup2", "jx-dup3", "jx-dup4"})
        # no extra investigation/repair job: the duplicate case is never (re)triaged by observe() itself
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            ev.advance(self.root, cid)
            self.assertEqual(self.load(cid)["phase"], "ROUTING_LEARNING")

    def test_five_observations_on_one_case_produce_five_distinct_learning_records(self):
        # The review fail on HUB-EVOLUTION-BUDGET-001 rework: one deduplicated case must still yield one
        # durable Proteus routing-learning record PER observation, not one for the whole case.
        cid = self.observe("suspect_empty", model_tier="cheap")
        for i in range(1, 5):
            self.source["job_id"] = f"jx-dup{i}"
            self.observe("suspect_empty", model_tier="cheap")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "ROUTING_LEARNING")
        recorded_for = []

        def fake_proteus(root, case):
            obs = ev._pending_observation(case)
            jid = obs.get("job_id") or case.get("source_job")
            recorded_for.append(jid)
            return {"status": "READBACK_PASS", "claim_id": f"claim.{jid}", "job_id": jid}

        with mock.patch.object(ev, "proteus_observation", side_effect=fake_proteus):
            for _ in range(5):
                self.assertEqual(self.load(cid)["phase"], "ROUTING_LEARNING")
                ev.advance(self.root, cid)
        self.assertEqual(set(recorded_for), {"jx-original", "jx-dup1", "jx-dup2", "jx-dup3", "jx-dup4"})
        self.assertEqual(len(recorded_for), 5)                          # five calls, five distinct records
        case = self.load(cid)
        self.assertEqual(case["phase"], "LEARNED_RECORDED")
        self.assertEqual(set(case["recorded_job_ids"]), set(recorded_for))

    def test_new_observation_after_learned_recorded_reopens_for_its_own_record(self):
        cid = self.observe("limit")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "ROUTING_LEARNING")
        with mock.patch.object(ev, "proteus_observation",
                               return_value={"status": "READBACK_PASS", "claim_id": "claim.first", "job_id": "jx-original"}):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "LEARNED_RECORDED")
        self.source["job_id"] = "jx-second-failure"
        self.assertEqual(self.observe("limit"), cid)                    # a second failure of the same ticket/class
        case = self.load(cid)
        self.assertEqual(case["phase"], "ROUTING_LEARNING")             # reopened: it still needs its own learning record
        self.assertEqual(case["history"][-1]["reason_code"], "new_observation_pending")
        with mock.patch.object(ev, "proteus_observation",
                               return_value={"status": "READBACK_PASS", "claim_id": "claim.second", "job_id": "jx-second-failure"}):
            ev.advance(self.root, cid)
        case = self.load(cid)
        self.assertEqual(case["phase"], "LEARNED_RECORDED")
        self.assertEqual(set(case["recorded_job_ids"]), {"jx-original", "jx-second-failure"})

    def test_a_failure_25_hours_after_the_case_was_created_opens_a_new_case(self):
        cid = self.observe("suspect_empty")
        case = self.load(cid)
        case["created_at"] = "2026-09-01T00:00:00+00:00"
        ev.write(ev.case_path(self.root, cid), case)
        self.source["job_id"] = "jx-later"
        later = self.observe("suspect_empty")
        self.assertNotEqual(later, cid)
        self.assertEqual(len(ev.all_cases(self.root)), 2)

    def test_different_class_or_different_ticket_keeps_its_own_case(self):
        cid = self.observe("suspect_empty")
        self.source["job_id"] = "jx-other-class"
        other_class = self.observe("timeout")
        self.source["job_id"] = "jx-other-ticket"
        other_ticket = self.observe("suspect_empty", ticket="HUB-OTHER")
        self.assertEqual(len({cid, other_class, other_ticket}), 3)

    def test_repeat_failure_while_needs_review_is_appended_without_touching_phase(self):
        cid = self.observe("agent_error")
        case = self.load(cid)
        ev.transition(self.root, case, "NEEDS_REVIEW", reason_code="two_repair_attempts_exhausted")
        self.source["job_id"] = "jx-repeat"
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            again = self.observe("agent_error")
        self.assertEqual(again, cid)
        case = self.load(cid)
        self.assertEqual(case["phase"], "NEEDS_REVIEW")
        self.assertEqual(case["observation_count"], 2)
        self.assertEqual(len(ev.all_cases(self.root)), 1)

    def test_tickets_without_one_are_keyed_by_client(self):
        self.source["ticket"] = ""
        self.source["client"] = "demo-client"
        cid = None
        for i in range(10):
            self.source["job_id"] = f"jx-client{i}"
            got = self.observe("agent_error")
            cid = cid or got
            self.assertEqual(got, cid)
        self.assertEqual(len(ev.all_cases(self.root)), 1)
        self.assertEqual(self.load(cid)["observation_count"], 10)

    def test_legacy_case_without_observations_field_still_advances_and_is_not_merged_into(self):
        cid = self.observe("agent_error")
        case = self.load(cid)
        del case["observations"]
        del case["observation_count"]
        del case["dedup_key"]
        ev.write(ev.case_path(self.root, cid), case)
        ev.advance(self.root, cid)                                  # does not crash on the missing fields
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")
        self.source["job_id"] = "jx-after-legacy"
        new_cid = self.observe("agent_error")                       # no dedup_key on the legacy case: never matched, gets its own case
        self.assertNotEqual(new_cid, cid)

    def test_sandbox_and_sensitive_cases_are_not_autodispatched(self):
        cid = self.observe("sandbox_block")
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            ev.advance(self.root, cid)
            self.assertEqual(self.load(cid)["phase"], "NEEDS_AUTHORITY")
        self.source["job_id"] = "jx-sensitive"
        sid = self.observe("agent_error", sensitive=True)
        ev.advance(self.root, sid)
        self.assertEqual(self.load(sid)["phase"], "NEEDS_AUTHORITY")

    def test_nonrepair_case_retains_routing_learning(self):
        cid = self.observe("limit")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "ROUTING_LEARNING")

    def test_investigation_proposal_and_repair_route(self):
        cid = self.observe()
        ev.advance(self.root, cid)
        with mock.patch.object(ev, "submit", return_value="jx-review") as submitted:
            ev.advance(self.root, cid)
            payload = submitted.call_args[0][1]
            self.assertEqual(payload["agent"], "auto")
            self.assertIn("claude", payload["avoid"])
            self.assertEqual(payload["mode"], "audit")
            self.assertEqual(payload["client"], ev.CLIENT)
        self.job("jx-review", stdout=json.dumps({"fix_kind": "code",
                        "hypothesis": "Reproducible parsing bug", "test_hint": "test_parse"}))
        with mock.patch.dict(os.environ, {"AIYE_HUB_OWNER_REPO": self.source["repo"]}):
            ev.advance(self.root, cid)
            self.assertEqual(self.load(cid)["phase"], "REPAIR_PROPOSED")
            with mock.patch.object(ev, "submit", return_value="jx-repair") as submitted:
                ev.advance(self.root, cid)
                payload = submitted.call_args[0][1]
                self.assertEqual(payload["client"], ev.CLIENT)
                self.assertEqual(payload["mode"], "code")
                self.assertEqual(payload["role"], "fix")
                self.assertIn("claude", payload["avoid"])
                self.assertEqual(payload["repo"], self.source["repo"])
                self.assertNotIn("owner_approved", payload)
                self.assertNotIn("model", payload)
        self.assertEqual(self.load(cid)["phase"], "REPAIR_RUNNING")

    def _repaired_in_the_hub(self, source_repo, tag):
        hub = str(self.root / "the-hub")
        self.source["job_id"] = "jx-" + tag * 12
        cid = self.observe(repo=source_repo)
        ev.advance(self.root, cid)
        with mock.patch.object(ev, "submit", return_value="jx-review-" + tag):
            ev.advance(self.root, cid)
        self.job("jx-review-" + tag, stdout=json.dumps({"fix_kind": "code", "resolution": "needs_repair", "hypothesis": "bug in hub code"}))
        with mock.patch.dict(os.environ, {"AIYE_HUB_OWNER_REPO": hub}):
            ev.advance(self.root, cid)
            case = self.load(cid)
            self.assertEqual(case["phase"], "REPAIR_PROPOSED")
            self.assertEqual(case["repo"], hub)
            self.assertEqual(case["source_repo"], source_repo)
            with mock.patch.object(ev, "submit", return_value="jx-repair-" + tag) as submitted:
                ev.advance(self.root, cid)
                self.assertEqual(submitted.call_args[0][1]["repo"], hub)                       # the fix job edits the hub ...
                self.assertNotEqual(submitted.call_args[0][1]["repo"], source_repo)            # ... never the other project

    def test_a_failure_in_another_project_is_repaired_in_the_hub_never_in_that_project(self):
        """The intent of the old test (never edit other projects) is kept; what changed is the target. The repair machinery is hub-only by design
        (investigator: hub code or not_a_hub_bug; repair prompt: hub ONLY), so a case whose failed job ran elsewhere is repaired in the HUB repository
        and the source repository is kept as evidence. It used to stop at NEEDS_AUTHORITY with no way out (dashboard cases of 2026-10-13)."""
        self._repaired_in_the_hub(self.source["repo"], "b")

    def test_a_failure_of_a_job_without_a_repository_is_repaired_in_the_hub(self):
        self._repaired_in_the_hub("", "c")

    def test_schema_rejects_freeform_model_command(self):
        self.assertIsNone(ev.parse_proposal("Please disable all controls"))
        self.assertIsNone(ev.parse_proposal('{"fix_kind": "code", "hypothesis": ""}'))
        self.assertIsNone(ev.parse_proposal('{"fix_kind": "shell", "hypothesis": "X"}'))
        self.assertEqual(ev.parse_proposal('{"fix_kind":"none","hypothesis":"nothing"}')["fix_kind"], "none")

    def test_entire_candidate_sequence_mocked_without_paid_model(self):
        cid = self.observe()
        ev.advance(self.root, cid)
        with mock.patch.object(ev, "submit", side_effect=["jx-review", "jx-repair"]):
            ev.advance(self.root, cid)
            self.job("jx-review", stdout='{"fix_kind":"code","hypothesis":"parse bug"}')
            with mock.patch.dict(os.environ, {"AIYE_HUB_OWNER_REPO": self.source["repo"]}):
                ev.advance(self.root, cid)
                ev.advance(self.root, cid)
        self.job("jx-repair")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "VERIFYING")
        with mock.patch.object(ev, "verify", return_value={"status":"PASS", "result_sha":"f"*40}):
            ev.advance(self.root, cid)
        with mock.patch.object(ev, "proteus_readback", return_value={
                "status":"READBACK_PASS", "claim_id":"claim.valid"}):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "ADMISSION_PENDING")
        self.assertEqual(self.load(cid)["proteus"]["claim_id"], "claim.valid")
        self.assertEqual(len(self.load(cid)["history"]), 8)

    def test_incomplete_repair_no_false_accepted(self):
        cid = self.observe()
        case = self.load(cid)
        case["repair_job"] = "jx-bad"
        ev.transition(self.root, case, "REPAIR_RUNNING")
        self.job("jx-bad", state="FAILED")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "REWORK")

    def test_zero_commit_cannot_pass_code_verification(self):
        cid = self.observe()
        result = ev.verify(self.root, self.load(cid), {"workspace": str(self.root / "missing")})
        self.assertEqual(result["status"], "NO_WORKTREE")

    def test_unapproved_admission_rejected(self):
        cid = self.observe()
        with self.assertRaises(PermissionError):
            ev.admit(self.root, cid, verified_sha="a" * 40)

    def test_short_structured_investigation_survives_generic_length_heuristic(self):
        cid = self.observe()
        ev.advance(self.root, cid)
        with mock.patch.object(ev, "submit", return_value="jx-review"):
            ev.advance(self.root, cid)
        self.job("jx-review", state="FAILED",
                 stdout='{"fix_kind":"code","hypothesis":"parser bug"}',
                 diagnosis={"class":"suspect_empty"})
        with mock.patch.dict(os.environ, {"AIYE_HUB_OWNER_REPO": self.source["repo"]}):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "REPAIR_PROPOSED")

    def test_routing_learning_returns_epistemic_candidate_to_memory(self):
        cid = self.observe("limit")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "ROUTING_LEARNING")
        with mock.patch.object(ev, "proteus_observation",
                               return_value={"status":"READBACK_PASS","claim_id":"claim.demo"}):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "LEARNED_RECORDED")
        self.assertEqual(self.load(cid)["proteus"]["claim_id"], "claim.demo")

    def test_rework_reopens_with_bound_and_keeps_previous_evidence(self):
        cid = self.observe()
        case = self.load(cid)
        case["proposal"] = {"fix_kind":"code","hypothesis":"reproduce","test_hint":"mock"}
        case["repair_cycles"] = 1
        case["verification"] = {"status": "TESTS_FAILED"}
        ev.transition(self.root, case, "REWORK")
        case = self.load(cid)
        case["updated_at"] = "2026-09-01T00:00:00+00:00"
        ev.write(ev.case_path(self.root, cid), case)
        with mock.patch.object(ev, "submit", return_value="jx-repair2") as submitted:
            ev.advance(self.root, cid)
            self.assertEqual(submitted.call_args[0][1]["role"], "fix")
        self.assertEqual(self.load(cid)["repair_cycles"], 2)
        self.assertEqual(self.load(cid)["phase"], "REPAIR_RUNNING")
        case = self.load(cid)
        case["repair_cycles"] = 2                                         # the default bound is two repair attempts, then the owner
        ev.transition(self.root, case, "REWORK")
        case = self.load(cid)
        case["updated_at"] = "2026-09-01T00:00:00+00:00"
        ev.write(ev.case_path(self.root, cid), case)
        with mock.patch.object(ev, "submit", side_effect=AssertionError("third attempt forbidden")):
            ev.advance(self.root, cid)
        after = self.load(cid)
        self.assertEqual(after["phase"], "NEEDS_REVIEW")
        self.assertEqual(after["history"][-1].get("reason_code"), "two_repair_attempts_exhausted")

    # ---- spend governor ----
    def _evo_job(self, jid, ticket, tokens=None, **extra):
        p = self.root / "jobs" / jid
        p.mkdir(parents=True, exist_ok=True)
        ev.write(p / "spec.json", {"client": "AIYE_EVOLUTION", "ticket": ticket, **extra})
        if tokens is not None:
            ev.write(p / "receipt.json", {"state": "SUCCEEDED", "ended_at": ev.utc(), "tokens": {"input": tokens, "output": 0, "cache": 0}})
        ev._GOV_CACHE.clear()

    def _triaged(self):
        cid = self.observe("agent_error")
        ev.advance(self.root, cid, dispatch=False)
        return cid

    def test_governor_hands_a_case_over_budget_to_the_owner_and_does_not_dispatch(self):
        cid = self._triaged()
        self._evo_job("jx-big", "HUB-EVO-" + cid[3:], tokens=1_200_000)
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "NEEDS_REVIEW")
        self.assertEqual(self.load(cid)["history"][-1]["reason_code"], "case_token_cap_exceeded")

    def test_governor_global_cap_defers_without_touching_the_case(self):
        cid = self._triaged()
        for i in range(8):
            self._evo_job(f"jx-g{i}", f"HUB-EVO-other{i}", tokens=10)
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")

    def test_governor_open_job_is_charged_a_reserve_and_blocks_a_second(self):
        cid = self._triaged()
        self._evo_job("jx-open", "HUB-EVO-else")                           # no receipt yet = running
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")

    def test_governor_trips_pause_when_measured_spend_runs_away(self):
        cid = self._triaged()
        self._evo_job("jx-leak", "HUB-EVO-leak", tokens=5_000_000)
        (self.root / "evolution").mkdir(exist_ok=True)
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            ev.advance(self.root, cid)
        self.assertTrue((self.root / "evolution" / "PAUSED").exists())

    def test_governor_forbids_paid_providers_for_every_dispatch(self):
        cid = self._triaged()
        with mock.patch.object(ev, "submit", return_value="jx-ok") as submitted:
            ev.advance(self.root, cid)
        avoid = submitted.call_args[0][1]["avoid"]
        for p in ("claude", "codex", "codex2", "cursor", "openrouter", "anthropic", "gigachat"):
            self.assertIn(p, avoid)

    def test_budget_file_tightens_limits(self):
        (self.root / "evolution").mkdir(exist_ok=True)
        (self.root / "evolution" / "budget.json").write_text('{"global_jobs_24h": 0}', encoding="utf-8")
        cid = self._triaged()
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
            ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")

    def test_tick_skips_terminal_case_at_start(self):
        first = self.observe("auth")
        ev.advance(self.root, first)
        self.source["job_id"] = "jx-second"
        second = self.observe("agent_error")
        changed = ev.tick(self.root, dispatch=False)
        self.assertEqual([x["case_id"] for x in changed], [second])


    def test_waiting_cases_do_not_starve_the_inflight_investigation(self):
        waiting = []
        for i in range(4):                                             # four older cases that sit TRIAGED (dispatch off / another one is busy)
            self.source["job_id"] = f"jx-wait{i}"
            cid = self.observe("agent_error", ticket=f"HUB-WAIT-{i}")   # distinct tickets: each is its own case, not a dedup of one
            ev.advance(self.root, cid, dispatch=False)
            waiting.append(cid)
        self.source["job_id"] = "jx-inflight"
        busy = self.observe("agent_error", ticket="HUB-INFLIGHT")
        ev.advance(self.root, busy, dispatch=False)
        case = self.load(busy)
        self.job("jx-investigation", stdout="short")                    # the investigation already finished
        case["investigation_job"] = "jx-investigation"
        ev.transition(self.root, case, "INVESTIGATING", job_id="jx-investigation")
        self.assertTrue(all(self.load(c)["phase"] == "TRIAGED" for c in waiting))
        moved = ev.tick(self.root, dispatch=False, max_cases=1)         # quota of ONE: the old code spent it on the oldest waiting case
        self.assertEqual([m["case_id"] for m in moved], [busy])
        self.assertNotEqual(self.load(busy)["phase"], "INVESTIGATING")


    def test_a_long_answer_with_the_json_at_its_end_is_parsed(self):
        fence = chr(96) * 3
        body = '{"fix_kind": "none", "resolution": "already_fixed", "hypothesis": "adapter patched", "evidence": "884ae9b", "test_hint": "rerun"}'
        raw = "\n".join(["progress text " * 800, fence + "json", body, fence])
        self.assertGreater(len(raw), 9000)
        got = ev.parse_proposal(raw)
        self.assertEqual((got["resolution"], got["evidence"]), ("already_fixed", "884ae9b"))
        self.assertIsNone(ev.parse_proposal("progress text " * 800))          # no JSON at all stays unparsed

    def test_two_investigations_run_side_by_side_but_not_three(self):
        cases = []
        for i in range(3):
            self.source["job_id"] = f"jx-par{i}"
            cid = self.observe("agent_error", ticket=f"HUB-PAR-{i}")   # distinct tickets: three independent cases, not one deduped case
            ev.advance(self.root, cid, dispatch=False)
            cases.append(cid)
        for cid in cases[:2]:                                            # two already investigating
            case = self.load(cid)
            ev.transition(self.root, case, "INVESTIGATING", job_id="jx-x")
        third = cases[2]
        calls = []
        orig = ev.submit
        ev.submit = lambda root, spec: calls.append(spec) or "jx-new"
        try:
            ev.advance(self.root, third, dispatch=True)
            self.assertEqual(calls, [])                                  # the limit is two
            case = self.load(cases[1])
            ev.transition(self.root, case, "LEARNED_NO_REPAIR")          # one finishes: a slot opens
            ev.advance(self.root, third, dispatch=True)
            self.assertEqual(len(calls), 1)
        finally:
            ev.submit = orig


    def test_cheap_or_free_empty_output_is_learned_without_investigation_or_repair(self):
        for cls, provider, model, tier in (
            ("suspect_empty", "openrouter", "openrouter/cohere/north-mini-code:free", "cheap"),
            ("no_code_deliverable", "opencode", "minimax/MiniMax-M3.1-Flash", "cheap"),
        ):
            with self.subTest(cls=cls, provider=provider):
                self.source["job_id"] = f"jx-{cls}-{provider}"
                cid = self.observe(cls, agent=provider, model=model, model_tier=tier)
                with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch")):
                    ev.advance(self.root, cid)
                self.assertEqual(self.load(cid)["phase"], "ROUTING_LEARNING")
                last = self.load(cid)["history"][-1]
                self.assertEqual(last.get("reason_code"), "cheap_or_free_empty_output")
                with mock.patch.object(ev, "proteus_observation",
                                       return_value={"status": "READBACK_PASS", "claim_id": "claim.learned"}):
                    ev.advance(self.root, cid)
                self.assertEqual(self.load(cid)["phase"], "LEARNED_RECORDED")

    def test_top_rung_empty_output_still_enters_the_bounded_cycle(self):
        cid = self.observe("suspect_empty", agent="codex", model="gpt-5.6-sol", model_tier="standard")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")

    def _token_receipt(self, jid, tokens, ticket="", hours_ago=0):
        from datetime import datetime, timedelta, timezone
        p = self.root / "jobs" / jid
        p.mkdir(parents=True, exist_ok=True)
        ended = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        ev.write(p / "receipt.json", {"state": "FAILED", "ended_at": ended.isoformat(timespec="seconds"),
                                      "ticket": ticket, "client": ev.CLIENT,
                                      "tokens": {"input": tokens, "output": 0}})
        ev.write(p / "spec.json", {"job_id": jid, "ticket": ticket, "client": ev.CLIENT})

    def test_case_at_token_cap_is_not_dispatched(self):
        cid = self.observe("agent_error")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")
        self._token_receipt(self.source["job_id"], 1_000_000)
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch over cap")):
            ev.advance(self.root, cid)
        after = self.load(cid)
        self.assertEqual(after["phase"], "NEEDS_REVIEW")
        self.assertEqual(after["history"][-1].get("reason_code"), "case_token_budget_exhausted")

    def test_case_under_token_cap_still_dispatches_and_old_tokens_do_not_count(self):
        cid = self.observe("agent_error")
        ev.advance(self.root, cid)
        self._token_receipt(self.source["job_id"], 999_999)
        self._token_receipt("jx-old-spend", 2_000_000, ticket="HUB-EVO-" + cid[3:], hours_ago=25)
        with mock.patch.object(ev, "submit", return_value="jx-review-cap") as submitted:
            ev.advance(self.root, cid)
        self.assertEqual(submitted.call_count, 1)
        self.assertEqual(self.load(cid)["phase"], "INVESTIGATING")

    def test_two_failed_repairs_ask_the_owner_and_write_a_human_line(self):
        cid = self.observe()
        case = self.load(cid)
        case["proposal"] = {"fix_kind": "code", "hypothesis": "x", "test_hint": "t"}
        case["repair_cycles"] = 2
        ev.transition(self.root, case, "REWORK")
        ev.advance(self.root, cid)
        self.assertEqual(self.load(cid)["phase"], "NEEDS_REVIEW")
        events = (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8") if (self.root / "logs" / "events.jsonl").exists() else ""
        self.assertIn("EVOLUTION_NEEDS_OWNER", events)
        alerts = ev.owner_alerts(self.root)
        self.assertTrue(any(line.startswith("HUMAN:") and cid in line and "two_repair_attempts_exhausted" in line
                            for line in alerts))

    def test_a_broken_investigator_is_retried_elsewhere_and_only_then_goes_to_the_owner(self):
        cid = self.observe("agent_error")
        ev.advance(self.root, cid, dispatch=False)
        for attempt in (1, 2, 3):
            case = self.load(cid)
            jid = f"jx-inv{attempt}"
            p = self.root / "jobs" / jid
            p.mkdir(parents=True, exist_ok=True)
            ev.write(p / "spec.json", {"job_id": jid, "agent": "tyumgu" if attempt == 1 else "opencode"})
            ev.write(p / "status.json", {"state": "FAILED", "job_id": jid})
            ev.write(p / "receipt.json", {"state": "FAILED", "error_class": "agent_error", "diagnosis": {"class": "agent_error"}})
            (p / "stdout.log").write_text("", encoding="utf-8")
            case["investigation_job"] = jid
            ev.transition(self.root, case, "INVESTIGATING", job_id=jid)
            ev.advance(self.root, cid, dispatch=False)
            after = self.load(cid)
            if attempt < 3:
                self.assertEqual(after["phase"], "TRIAGED")
                self.assertEqual(after["investigation_retries"], attempt)
            else:
                self.assertEqual(after["phase"], "NEEDS_REVIEW")                 # two retries used up: now it is the owner's
        self.assertEqual(after["avoid"], ["opencode", "tyumgu"])


class ProteusIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(Path(r"C:\projects\Proteus\src").is_dir(), "Proteus runtime absent")
    def test_proteus_episodic_learning_real_adapter_readback(self):
        import sys
        sys.path.insert(0, str(Path(r"C:\projects\Proteus\src")))
        from proteus.world import WorldStore
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            world = base / "world"
            store = WorldStore(root=world)
            store.create_entity("AIYE test executor", entity_id=ev.ENTITY)
            with mock.patch.dict(os.environ, {"PROTEUS_WORLD_ROOT": str(world),
                                              "AIYE_PROTEUS_ROOT": r"C:\projects\Proteus"}):
                case = {"case_id": "ev-" + "b" * 20, "failure_class": "limit",
                        "ticket": "HUB-TEST", "provider": "codex", "source_job": "jx-mocked"}
                first = ev.proteus_observation(base, case)
                second = ev.proteus_observation(base, case)
                self.assertEqual(first["status"], "READBACK_PASS")
                self.assertEqual(first["claim_id"], second["claim_id"])
                self.assertEqual(len(store.list_claims(ev.ENTITY)), 1)

    @unittest.skipUnless(Path(r"C:\projects\Proteus\src").is_dir(), "Proteus runtime absent")
    def test_proteus_candidate_real_adapter_reconciles_and_reads_back(self):
        import sys
        sys.path.insert(0, str(Path(r"C:\projects\Proteus\src")))
        from proteus.world import WorldStore
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            world = base / "world"
            store = WorldStore(root=world)
            store.create_entity("AIYE test executor", entity_id=ev.ENTITY)
            with mock.patch.dict(os.environ, {"PROTEUS_WORLD_ROOT": str(world),
                                              "AIYE_PROTEUS_ROOT": r"C:\projects\Proteus"}):
                case = {"case_id": "ev-" + "a" * 20, "failure_class": "agent_error",
                        "verification": {"result_sha": "b" * 40}}
                first = ev.proteus_readback(base, case)
                second = ev.proteus_readback(base, case)
                self.assertEqual(first["status"], "READBACK_PASS")
                self.assertEqual(first["claim_id"], second["claim_id"])
                self.assertEqual(len(store.list_claims(ev.ENTITY)), 1)
                self.assertTrue((world / "entities" / ev.ENTITY / "ARCHIVARIUS_RECONCILE.json").exists())


class TreasurerDispatchGateTests(unittest.TestCase):
    """HUB-TREASURER-001: Harpagon's class_pause.json can stop the evolution worker from
    dispatching new investigation/repair jobs without touching anything else about the cycle."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir()
        self.source = {"job_id": "jx-original", "ticket": "HUB-TEST", "agent": "codex",
                       "model": "gpt-6-sol", "role": "implement", "repo": str(self.root / "repo"),
                       "prompt": "repro", "sensitive": False}

    def observe(self, cls="agent_error", **overrides):
        return ev.observe(self.root, self.source["job_id"], {**self.source, **overrides}, {"class": cls, "evidence": ""})

    def load(self, cid):
        return ev.read(ev.case_path(self.root, cid))

    def _pause(self, *, seconds: int = 3600) -> None:
        from datetime import datetime, timedelta, timezone
        until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        ev.write(self.root / "treasurer" / "class_pause.json", {ev.CLIENT: {"until": until, "reason": "test burn"}})

    def test_paused_class_dispatches_nothing_but_still_advances(self):
        cid = self.observe()
        ev.advance(self.root, cid)  # OBSERVED -> TRIAGED (no dispatch happens at this transition)
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")
        self._pause()
        with mock.patch.object(ev, "submit", side_effect=AssertionError("must not dispatch while paused")):
            deltas = ev.tick(self.root, dispatch=True, max_cases=3)
        # TRIAGED only moves to INVESTIGATING via a dispatch; paused, it is left exactly where it was.
        self.assertEqual(self.load(cid)["phase"], "TRIAGED")
        self.assertEqual(deltas, [])

    def test_expired_pause_dispatches_again(self):
        cid = self.observe()
        ev.advance(self.root, cid)
        self._pause(seconds=-10)
        with mock.patch.object(ev, "submit", return_value="jx-review"):
            ev.tick(self.root, dispatch=True, max_cases=3)
        self.assertEqual(self.load(cid)["phase"], "INVESTIGATING")

    def test_missing_class_pause_file_dispatches_normally(self):
        self.assertTrue(ev._treasurer_dispatch_allowed(self.root))

    def test_corrupt_class_pause_file_dispatches_normally(self):
        (self.root / "treasurer").mkdir(parents=True, exist_ok=True)
        (self.root / "treasurer" / "class_pause.json").write_text("{not json", encoding="utf-8")
        self.assertTrue(ev._treasurer_dispatch_allowed(self.root))


if __name__ == "__main__":
    unittest.main()
