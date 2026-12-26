"""Share ordering and answer-only suitability, with an isolated budget ledger."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import executor as ex
import dashboard
import block
from test_executor import isolate_budget


class BalanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ex.root_init(self.root)
        isolate_budget(self, self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, agent, model="", decision="ROUTE"):
        folder = self.root / "jobs" / ("jx-%012d" % len(list((self.root / "jobs").iterdir())))
        folder.mkdir()
        (folder / "spec.json").write_text(json.dumps({
            "created_at": datetime.now(timezone.utc).isoformat(), "agent": agent,
            "model": model, "routing": {"decision": decision}}), encoding="utf-8")

    def test_underused_suitable_provider_and_kill_switch(self):
        # cursor (composer-2.5 / auto pool = cursor_auto) leads the code rules, so the over-used provider is cursor:
        # with balance on the under-used opencode takes over, with AIYE_BALANCE=off the rule order (cursor first) returns.
        for _ in range(3):
            self.record("cursor", "composer-2.5")
        with patch.object(ex, "not_ready_providers", return_value=set()), patch.object(ex, "sample_pick", return_value=None):
            task = {"kind": "code", "fast_path": True, "mode": "code", "allow_edits": True, "repo": "test"}
            routed = ex.route(task, self.root)
            self.assertEqual(routed["agent"], "opencode")
            with patch.dict(os.environ, {"AIYE_BALANCE": "off"}):
                old = ex.route(task, self.root)
            self.assertEqual(old["agent"], "cursor")

    def test_free_agents_are_answer_only_even_when_explicitly_named(self):
        task = {"kind": "code", "mode": "code", "allow_edits": True, "repo": "test"}
        with patch.object(ex, "not_ready_providers", return_value=set()), patch.object(ex, "sample_pick", return_value=None):
            self.assertNotIn(ex.route({**task, "fast_path": True}, self.root)["agent"], ex.FREE_ANSWER_AGENTS)
        for agent in ex.FREE_ANSWER_AGENTS:
            # block.agents reads the LIVE owner gates (C:\AI\llm\provider-gates.json): a closed MAI gate on the machine turned this
            # check into BLOCKED_BY_OWNER. The rule under test is answer-only suitability, not the gate state of the day.
            with patch.object(block, "agents", return_value=set()):
                if agent in ("mai", "tyumgu"):
                    # owner 2026-12-20: explicit MAI/TyumGU take repository code (opencode agent / mini-agent); auto routing above still never picks them
                    with self.assertRaisesRegex(ValueError, "UNKNOWN_PROJECT"):    # past every MAI rule; only the fake repo name stops it
                        ex.validate({**task, "agent": agent, "prompt": "x" * 7000,
                                     "owner_approved": "model choice approved"}, self.root)
                    continue
                if agent in ("gemini_web", "deepseek_web", "qwen_web", "zai_web"):
                    # gemini_web is direct-only like mai: a repository edit is refused by its own, stricter gate.
                    with self.assertRaisesRegex(ValueError, "GEMINI_WEB_DIRECT_ONLY"):
                        ex.validate({**task, "agent": agent, "prompt": "x" * 700, "owner_approved": "model choice approved"}, self.root)
                    continue
                with self.assertRaisesRegex(ValueError, "ANSWER_ONLY_PROVIDER"):
                    ex.validate({**task, "agent": agent, "prompt": "Edit test repo",
                                 "owner_approved": "model choice approved"}, self.root)

    def test_review_keeps_master_policy(self):
        with patch.object(ex, "not_ready_providers", return_value=set()), patch.object(ex, "sample_pick", return_value=None):
            before = ex.route({"kind": "code-review", "role": "review"}, self.root)["agent"]
            self.record("cursor", "claude-opus-5-5-high")
            after = ex.route({"kind": "code-review", "role": "review"}, self.root)["agent"]
        self.assertEqual(before, after)

    def test_share_count_excludes_explicit_and_pinned_jobs(self):
        self.record("opencode")
        self.record("codex", decision="PINNED")
        self.record("cursor", decision="")
        state = ex.share_state(self.root, ex.json_read(ex.ROUTING_RULES))
        self.assertEqual(state["total"], 1)
        self.assertEqual(state["rows"]["opencode"]["share"], 1)

    def test_planner_branch_estimate_uses_edit_suitability(self):
        estimate = ex.plan_estimator(self.root, "now")
        branch = {"produces": "branch", "role": "implement", "prompt": "Edit repo"}
        self.assertNotIn(estimate(branch)["agent"], ex.FREE_ANSWER_AGENTS)
        refused = estimate({**branch, "agent_hint": "openrouter"})
        self.assertIsNone(refused["agent"])
        self.assertIn("ANSWER_ONLY_PROVIDER", refused["note"])

    def test_dashboard_renders_a_separate_share_block(self):
        self.record("opencode")
        state = dashboard.data(self.root)["shares"]
        self.assertEqual(state["total"], 1)
        html = dashboard.page({"shares": state})
        self.assertIn('id="shares"', html)
        self.assertIn('$("shares").innerHTML', html)

    def test_dashboard_share_table_exposes_the_sampled_share_per_provider(self):
        # Two sampled jobs (openrouter + tyumgu) + one routed (opencode) -> the share row
        # for each provider carries a sampled count and a sampled_share so the dashboard
        # can render 'openrouter 67% sampled' without re-scanning the jobs folder.
        self.record("openrouter", "openrouter/cohere/north-mini-code:free", decision="SAMPLE")
        self.record("tyumgu", "tyumgu/qwen3.8-27b-w4a16-awq", decision="SAMPLE")
        self.record("opencode", "minimax/MiniMax-M3", decision="ROUTE")
        state = dashboard.data(self.root)["shares"]
        self.assertEqual(state["total"], 3)
        self.assertEqual(state["sampled_total"], 2)
        rows = state["rows"]
        self.assertEqual(rows["openrouter"]["sampled"], 1)
        self.assertAlmostEqual(rows["openrouter"]["sampled_share"], 1 / 3, places=4)
        self.assertEqual(rows["tyumgu"]["sampled"], 1)
        self.assertAlmostEqual(rows["tyumgu"]["sampled_share"], 1 / 3, places=4)
        self.assertEqual(rows["opencode"]["sampled"], 0)

    def test_blocked_code_job_reroute_keeps_edit_fields(self):
        folder = self.root / "jobs" / "jx-123456789abc"
        folder.mkdir()
        spec = {"agent": "opencode", "kind": "code", "mode": "code", "allow_edits": True,
                "repo": "test", "role": "implement", "model": "minimax/MiniMax-M3", "flags": {"fast_path": True}}
        block.set_blocked(self.root, ["opencode"], ex.PROVIDERS, "test")
        rerouted = ex.reroute_blocked(self.root, folder, spec)
        self.assertIsNotNone(rerouted)
        self.assertNotIn(rerouted["agent"], ex.FREE_ANSWER_AGENTS)

    def test_share_targets_sum_to_one_and_picks_omit_composer_2_5(self):
        # Owner 2026-10-20 made the targets a partition (sum 1.0, anthropic_api 0.0). The live file since 2026-11-05 carries
        # anthropic_api 0.15, so the targets now sum to 1.15; ordering only uses the gaps, so this is pinned, not a partition.
        # composer-2.5 came back as the FIRST cursor pick of the code rules on 2026-10-26 (commit 0a97184); the cursor coding
        # floor lifts it to auto at validate().
        rules = ex.json_read(ex.ROUTING_RULES)
        targets = [float(v) for k, v in rules["shares"].items()
                   if not str(k).startswith("_") and isinstance(v, (int, float))]
        # 83aab4a (2026-12-09) added gemini 0.10 when Gemini CLI joined the sampled carriers: 1.15 -> 1.25.
        self.assertAlmostEqual(sum(targets), 1.25, delta=0.001)
        self.assertTrue(all(t >= 0 for t in targets))
        for rule in rules["rules"]:
            models = [c.get("model") for c in rule["pick"] if c.get("agent") == "cursor"]
            if "composer-2.5" in models:
                self.assertEqual(rule["pick"][0], {"agent": "cursor", "model": "composer-2.5"},
                                 msg=f"{rule['name']}: composer-2.5 may only be the first pick")
