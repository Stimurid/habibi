"""Swarm free lane (owner 2026-12-26): swarm orders of ChatGPT leave the paid limits (swarm_lane.py)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import swarm_lane
from test_executor import ExecBase

PAID = {"codex", "codex2", "claude", "cursor", "anthropic"}


class SwarmLaneTests(ExecBase):
    def setUp(self):
        super().setUp()
        # the live hub state on 2026-12-26: gates of tyumgu/mai are closed in tests by default, the owner blocked opencode/kimi on the panel
        for target in (patch.object(ex, "not_ready_providers", return_value=set()),
                       patch.object(ex.block, "agents", return_value={"opencode", "kimi"})):
            target.start()
            self.addCleanup(target.stop)

    def v(self, **kw):
        base = dict(client="CHATGPT", ticket="SG26-R2-08-10", kind="reasoning", role="analyze", agent="codex", model="", agent_locked=True)
        base.update(kw)
        return ex.validate(self.spec(**base), self.root)

    def test_codex_locked_swarm_order_moves_to_free_lane(self):
        clean = self.v()
        self.assertNotIn(clean["agent"], PAID)
        self.assertFalse(clean["agent_locked"])
        self.assertTrue(PAID <= set(clean["avoid"]))
        lane = clean["swarm_lane"]
        self.assertEqual((lane["from_agent"], lane["from_model"], lane["rewritten"]), ("codex", "", True))
        self.assertIn("swarm_free_lane", [a["code"] for a in clean["advice"]])

    def test_client_case_is_ignored_and_scigit_prefix_counts(self):
        clean = self.v(client="ChatGPT", ticket="SCIGIT-2612-04")
        self.assertNotIn(clean["agent"], PAID)

    def test_escalation_reason_keeps_paid(self):
        clean = self.v(escalation_reason="jx-aaaaaaaaaaaa: tyumgu failed the tests")
        self.assertEqual(clean["agent"], "codex")
        self.assertFalse(clean["swarm_lane"]["rewritten"])
        self.assertNotIn("swarm_free_lane", [a["code"] for a in clean["advice"]])

    def test_paid_ok_keeps_paid_and_is_recorded(self):
        clean = self.v(paid_ok="needs gpt-6 for the proof")
        self.assertEqual(clean["agent"], "codex")
        self.assertEqual(clean["paid_ok"], "needs gpt-6 for the proof")

    def test_sensitive_and_experiment_are_not_rewritten(self):
        self.assertEqual(self.v(sensitive=True)["agent"], "codex")
        self.assertEqual(self.v(experiment="model probe")["agent"], "codex")

    def test_non_swarm_ticket_and_other_clients_are_untouched(self):
        for kw in ({"ticket": "WORLD-T44-01"}, {"ticket": "PROJECTD-RC24-02"}, {"client": "AIYE"}, {"client": "ORDER"}):
            with self.subTest(kw=kw):
                clean = self.v(**kw)
                self.assertEqual(clean["agent"], "codex")
                self.assertIsNone(clean.get("swarm_lane"))

    def test_free_executor_named_is_untouched(self):
        clean = self.v(agent="tyumgu", model="", kind="reasoning")
        self.assertEqual(clean["agent"], "tyumgu")
        self.assertIsNone(clean.get("swarm_lane"))

    def test_switch_in_config_turns_rule_off(self):
        (self.root / swarm_lane.FILE).write_text(json.dumps({"enabled": False}), encoding="utf-8")
        clean = self.v()
        self.assertEqual(clean["agent"], "codex")
        self.assertIsNone(clean.get("swarm_lane"))

    def test_config_changes_prefixes(self):
        (self.root / swarm_lane.FILE).write_text(json.dumps({"ticket_prefixes": ["ZZ-"]}), encoding="utf-8")
        self.assertEqual(self.v()["agent"], "codex")
        self.assertNotIn(self.v(ticket="ZZ-1")["agent"], PAID)

    def test_code_unit_goes_to_a_repository_editing_free_executor(self):
        repo = self.init_repo()
        clean = self.v(kind="code", role="implement", mode="code", allow_edits=True, repo=str(repo))
        self.assertNotIn(clean["agent"], PAID)
        self.assertIn(clean["agent"], swarm_lane.REPO_FREE | {"gemini"})   # gemini CLI (free AI Studio key) is the rule's own free pick

    def test_answer_only_review_may_take_a_web_chat_but_never_a_repo_review(self):
        picked = {self.v(prompt=f"review unit {i}", kind="code-review")["agent"] for i in range(1)}
        self.assertFalse(picked & PAID)
        repo = self.init_repo("rev-repo")
        clean = self.v(kind="code-review", repo=str(repo))
        self.assertNotIn(clean["agent"], ("gemini_web", "deepseek_web", "qwen_web", "zai_web"))
        self.assertNotIn(clean["agent"], PAID)

    def test_route_candidates_drop_paid_and_add_free(self):
        picks = [{"agent": "cursor", "model": "auto"}, {"agent": "codex", "model": ""}, {"agent": "opencode", "model": "m"}]
        out = swarm_lane.candidates(self.root, "code_default", picks, {})
        names = [c["agent"] for c in out]
        self.assertEqual(names[0], "opencode")
        self.assertTrue(set(names) >= {"tyumgu", "mai", "local"})
        self.assertFalse(set(names) & PAID)

    def test_all_free_refused_is_a_refusal_not_a_paid_fallback(self):
        with patch.object(ex, "not_ready_providers", return_value=set(ex.PROVIDERS)):
            with self.assertRaises(ValueError) as caught:
                self.v()
        self.assertIn("SWARM_FREE_LANE", str(caught.exception))
        self.assertIn("paid_ok", str(caught.exception))

    def test_hub_retry_that_lands_on_paid_is_put_back_on_the_lane(self):
        clean = self.v()
        retry = {**clean, "agent": "codex", "agent_locked": True, "model": "gpt-5.6-sol"}
        again = ex.validate(retry, self.root)
        self.assertNotIn(again["agent"], PAID)


class SwarmReviewTests(ExecBase):
    """Owner 2026-12-26: in the lane a free review after a paid author is allowed and labelled; paid_review off | on_demand | always."""

    def setUp(self):
        super().setUp()
        self.blocked = {"opencode", "kimi"}
        for target in (patch.object(ex, "not_ready_providers", return_value=set()),
                       patch.object(ex.block, "agents", side_effect=lambda root: set(self.blocked)),
                       patch.object(ex.block, "model_blocked", return_value=False)):
            target.start()
            self.addCleanup(target.stop)
        folder = ex.job_dir(self.root, "jx-123456789abc")
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "codex", "model": "gpt-6-sol", "role": "implement", "mode": "code"}), encoding="utf-8")

    def cfg(self, **kw):
        (self.root / swarm_lane.FILE).write_text(json.dumps(kw), encoding="utf-8")

    def review(self, **kw):
        base = dict(client="CHATGPT", ticket="SG26-R2-08-10", kind="code-review", role="review", agent="codex", model="", agent_locked=True,
                    after="jx-123456789abc", prompt="Review the unit SG26-R2-08-10")
        base.update(kw)
        return ex.validate(self.spec(**base), self.root)

    def test_free_reviewer_after_paid_author_is_allowed_and_labelled_in_the_lane(self):
        clean = self.review()
        self.assertNotIn(clean["agent"], PAID)
        self.assertEqual(clean["review_quality"], "degraded_free_after_paid")
        self.assertTrue(clean["swarm_member"])

    def test_outside_the_lane_the_old_refusal_stays(self):
        for kw in ({"ticket": "WORLD-T44-01"}, {"client": "AIYE"}):
            with self.subTest(kw=kw), self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR|REVIEW_MODEL_TOO_WEAK"):
                self.review(agent="tyumgu", **kw)

    def test_free_after_free_author_is_labelled_free(self):
        folder = ex.job_dir(self.root, "jx-123456789abd")
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": "tyumgu", "role": "implement", "mode": "code"}), encoding="utf-8")
        self.assertEqual(self.review(after="jx-123456789abd")["review_quality"], "free")

    def test_another_family_than_the_author_is_preferred(self):
        out = swarm_lane.candidates(self.root, "code_review", [], {"role": "review", "author_agent": "tyumgu"})
        self.assertNotEqual(swarm_lane.family_of(out[0]["agent"]), "qwen")
        self.assertEqual(swarm_lane.family_of(out[-1]["agent"]), "qwen")

    def test_paid_review_off_does_not_open_a_stopped_paid_reviewer(self):
        self.blocked |= {"codex", "codex2", "claude", "cursor", "anthropic"}
        clean = self.review(paid_review="the proof needs a strong reviewer")
        self.assertNotIn(clean["agent"], PAID)
        self.assertNotIn("paid_review_open", clean)

    def test_on_demand_opens_only_with_the_flag_and_only_for_review(self):
        self.cfg(paid_review="on_demand")
        self.blocked |= {"codex", "codex2", "claude", "cursor", "anthropic"}
        plain = self.review()                                   # no request: still free
        self.assertNotIn(plain["agent"], PAID)
        asked = self.review(paid_review="the proof needs a strong reviewer")
        self.assertEqual(asked["agent"], "codex")               # the stopped paid reviewer is allowed for this review
        self.assertIn("swarm_paid_review_open", [a["code"] for a in asked["advice"]])
        self.assertIsNone(asked["review_quality"])
        # the stop holds for every other role, flag or not
        with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER"):
            ex.validate(self.spec(client="CHATGPT", ticket="SG26-R2-08-10", kind="code", role="implement", mode="audit", agent="codex",
                                  paid_review="x", paid_ok="x", prompt="Do SG26-R2-08-10"), self.root)

    def test_on_demand_flag_without_reason_does_not_open(self):
        self.cfg(paid_review="on_demand")
        self.blocked |= {"codex", "codex2", "claude", "cursor", "anthropic"}
        self.assertNotIn(self.review(paid_review="true")["agent"], PAID)

    def test_always_makes_every_swarm_review_paid_even_when_stopped(self):
        self.cfg(paid_review="always")
        self.blocked |= {"codex"}
        clean = self.review()
        self.assertEqual(clean["agent"], "codex")
        self.assertEqual(clean["paid_review_open"]["mode"], "always")

    def test_the_switch_is_visible_in_dashboard_data(self):
        self.cfg(paid_review="on_demand")
        self.assertEqual(swarm_lane.status(self.root)["paid_review"], "on_demand")
        self.cfg(paid_review="nonsense")
        self.assertEqual(swarm_lane.status(self.root)["paid_review"], "off")

    def test_paid_review_bypass_holds_only_for_review_role(self):
        spec = {"paid_review_open": {"mode": "always"}, "role": "implement"}
        self.blocked |= {"codex"}
        self.assertIn("codex", ex.blocked_agents_for(self.root, spec))
        self.assertNotIn("codex", ex.blocked_agents_for(self.root, {**spec, "role": "review"}))
        self.assertIn("kimi", ex.blocked_agents_for(self.root, {**spec, "role": "review"}))


if __name__ == "__main__":
    unittest.main()
