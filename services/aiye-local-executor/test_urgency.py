"""Urgency: cheaper rungs and fewer slots for work that can wait; never blocks, never lowers an explicit choice."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
from test_executor import ExecBase


class UrgencyTests(ExecBase):
    def code(self, **kw):
        # opencode has no coding floor (HUB-CODING-FLOOR-001): codex's floor and
        # ceiling both sit at "standard", so coding on codex can no longer land
        # on "cheap" at all, which would collapse the "steps down to cheap" test.
        repo = getattr(self, "_repo", None) or self.init_repo()
        self._repo = repo
        return ex.validate(self.spec(agent="opencode", mode="code", allow_edits=True, repo=str(repo), role="implement", **kw), self.root)

    def test_default_is_now_with_a_hint_to_say_otherwise(self):
        clean = self.code()
        self.assertEqual((clean["urgency"], clean["urgency_given"]), ("now", False))
        self.assertIn("urgency_unspecified", [a["code"] for a in clean["advice"]])
        self.assertNotIn("urgency_unspecified", [a["code"] for a in self.code(urgency="now")["advice"]])

    def test_whenever_steps_implement_down_to_the_cheap_rung_and_says_why(self):
        big = "x" * 13000                                     # a large spec escalates implement to the standard rung
        now, late = self.code(urgency="now", prompt=big), self.code(urgency="whenever", prompt=big)
        self.assertEqual(now["model_tier"], "standard")
        self.assertEqual(late["model_tier"], "cheap")
        self.assertIn("urgency", late["model_source"])

    def test_by_morning_gets_a_deliver_by_and_caps_premium_at_standard(self):
        clean = self.code(urgency="by_morning", model_tier="premium", owner_approved="owner trial")
        self.assertTrue(clean["deliver_by"])
        self.assertEqual(clean["model_tier"], "premium")                    # an explicit tier is honoured
        now = ex.validate(self.spec(agent="codex", role="plan"), self.root)
        late = ex.validate(self.spec(agent="codex", urgency="by_morning", role="plan"), self.root)
        self.assertEqual((now["model_tier"], late["model_tier"]), ("premium", "standard"))   # planning that can wait does not need the top rung

    def test_unknown_urgency_is_refused(self):
        with self.assertRaisesRegex(ValueError, "urgency"):
            self.code(urgency="asap")

    def test_gnomes_never_take_more_than_half_the_pool(self):
        cfg = {**ex.DEFAULT_SLOTS, "per_agent": {"codex": 6}, "effective_total": 6, "reserved_for_children": 0}
        gnome = {"agent": "codex", "depth": 0, "urgency": "whenever"}
        running = [dict(gnome) for _ in range(3)]
        self.assertFalse(ex.can_start(dict(gnome), running, cfg))                       # 3 of 6 already
        self.assertTrue(ex.can_start({"agent": "codex", "depth": 0, "urgency": "now"}, running, cfg))   # urgent still fits

    def test_a_non_urgent_job_close_to_its_deadline_is_promoted(self):
        soon = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        self.assertEqual(ex.urgency_rank({"urgency": "whenever", "deliver_by": soon}), 1)
        self.assertEqual(ex.urgency_rank({"urgency": "whenever"}), 3)



class AgentEnvAndSizeTests(ExecBase):
    def test_opencode_may_read_the_ecosystem_entry_and_nothing_else_outside(self):
        cfg = json.loads(ex.agent_env("opencode")["OPENCODE_CONFIG_CONTENT"])
        rules = cfg["permission"]["external_directory"]
        self.assertEqual(list(rules.values()), ["deny", "allow"])                      # catch-all deny FIRST (opencode takes the last match), then the one allowed directory
        self.assertEqual(list(rules)[0], "*")
        self.assertTrue(list(rules)[1].endswith(".aiye/world/bootstrap/**"))
        self.assertEqual(ex.agent_env("claude"), {})
        env2 = ex.agent_env("codex2")
        self.assertIn("CODEX_HOME", env2)
        self.assertNotIn("windowsapps", env2["PATH"].lower())          # the Store alias pwsh.exe cannot be started by the restricted-token sandbox

    def test_codex2_gets_a_sandbox_config_that_needs_no_elevation_without_touching_an_existing_one(self):
        from unittest.mock import patch
        home = self.root / "codex-home-2"
        home.mkdir()
        with patch.object(ex, "CODEX2_HOME", home):
            ex.agent_env("codex2")
            self.assertIn('sandbox = "unelevated"', (home / "config.toml").read_text(encoding="utf-8"))
            (home / "config.toml").write_text("model = 'x'", encoding="utf-8")
            ex.agent_env("codex2")
            self.assertEqual((home / "config.toml").read_text(encoding="utf-8"), "model = 'x'")

    def test_codex_agents_are_told_not_to_commit_and_not_to_stop_because_of_it(self):
        folder = self.root / "ws"
        folder.mkdir()
        (self.root / "p.txt").write_text("do the work, and first make a git commit", encoding="utf-8")
        for agent in ("codex", "codex2"):
            try:
                _, feed = ex.agent_args(agent, "code", 1, folder, self.root / "p.txt", "gpt-6-luna")
            except RuntimeError:
                self.skipTest("codex CLI not installed")
            self.assertIn("DO NOT try them and do NOT stop", feed.decode("utf-8"))
        _, audit_feed = ex.agent_args("codex", "audit", 1, folder, self.root / "p.txt", "gpt-6-luna")
        self.assertNotIn("HUB NOTE", audit_feed.decode("utf-8"))

    def test_the_default_turn_budget_does_not_trigger_the_oversized_advice(self):
        spec = self.spec(agent="codex", role="analyze", model_tier="cheap", max_seconds=600)
        spec.pop("max_turns", None)
        clean = ex.validate(spec, self.root)
        self.assertEqual(clean["max_turns"], 100)
        self.assertNotIn("oversized_job", [a["code"] for a in clean["advice"]])

    def test_a_huge_single_job_gets_the_oversized_advice_but_a_plan_step_does_not(self):
        codes = lambda c: [a["code"] for a in c["advice"]]
        big = ex.validate(self.spec(agent="codex", role="analyze", model_tier="cheap", max_seconds=7200, max_turns=80), self.root)
        self.assertIn("oversized_job", codes(big))
        small = ex.validate(self.spec(agent="codex", role="analyze", model_tier="cheap", max_seconds=600, max_turns=8), self.root)
        self.assertNotIn("oversized_job", codes(small))
        step = ex.validate(self.spec(agent="codex", role="analyze", model_tier="cheap", max_seconds=7200, max_turns=80,
                                     order_id="pl-abcdef123456"), self.root)
        self.assertNotIn("oversized_job", codes(step))
        for rung in ("standard", "premium"):                      # B3b: long budget warns on every tier
            long = ex.validate(self.spec(agent="codex", role="analyze", model_tier=rung, max_seconds=7200, max_turns=80), self.root)
            self.assertIn("oversized_job", codes(long), rung)



def _without_sampled(*agents):
    """routing_rules.json as it is, minus the named `sampling` entries. HUB-SUBQ-001 (2026-12-14) samples EVERY eligible
    non-top job to opencode/subq-savant (every=1, first in the dict), which hides the provider this test is about; the
    SubQ entry is the owner's live config and stays untouched there."""
    real = ex.json_read

    def read(path, *a, **k):
        data = real(path, *a, **k)
        if Path(path) == Path(ex.ROUTING_RULES):
            data = {**data, "sampling": {n: v for n, v in (data.get("sampling") or {}).items() if n not in agents}}
        return data
    return mock.patch.object(ex, "json_read", read)


class OpenRouterTier4Tests(ExecBase):
    def test_only_free_models_are_accepted_so_the_hub_can_never_spend_money(self):
        ok = ex.validate(self.spec(agent="openrouter", role="classify"), self.root)
        self.assertTrue(ok["model"].startswith("openrouter/") and ok["model"].endswith(":free"))
        with self.assertRaisesRegex(ValueError, "FREE models"):
            ex.validate(self.spec(agent="openrouter", model="openrouter/anthropic/claude-sonnet-5"), self.root)
        with self.assertRaisesRegex(ValueError, "FREE models"):
            ex.validate(self.spec(agent="openrouter", model="openrouter/auto"), self.root)          # the router that can pick paid models
        free = ex.validate(self.spec(agent="openrouter", role="classify", model="openrouter/cohere/north-mini-code:free"), self.root)
        self.assertEqual(free["model"], "openrouter/cohere/north-mini-code:free")

    def test_the_key_reaches_only_this_agents_process_from_the_broker(self):
        from unittest.mock import patch
        with patch("aorus_llm.secrets.resolve", return_value="sk-test") as res:
            env = ex.agent_env("openrouter")
        res.assert_called_once_with(ex.OPENROUTER_KEY_URI)
        self.assertEqual(env["OPENROUTER_API_KEY"], "sk-test")
        self.assertIn("OPENCODE_CONFIG_CONTENT", env)
        self.assertNotIn("OPENROUTER_API_KEY", ex.agent_env("opencode"))
        self.assertEqual(ex.tool_path("openrouter"), ex.tool_path("opencode"))                   # the same CLI

    def test_small_classification_prefers_the_free_router_and_the_ladder_is_free_all_the_way(self):
        with _without_sampled("opencode"):     # this test is about the ordinary rule, not about sampling
            r = ex.route({"kind": "classification"}, self.root)
        self.assertEqual((r["agent"], r["rule"]), ("openrouter", "classification_or_extraction"))
        tiers = ex.json_read(ex.MODEL_TIERS)["tiers"]["openrouter"]
        self.assertTrue(all(m.startswith("openrouter/") and m.endswith(":free") for m in tiers.values()))


    def test_a_tiny_code_task_without_an_order_gets_the_goals_not_tasks_advice(self):
        codes = lambda c: [a["code"] for a in c["advice"]]
        repo = str(self.init_repo())
        tiny = ex.validate(self.spec(agent="codex", mode="code", allow_edits=True, repo=repo, role="implement", prompt="rename foo to bar in utils.py"), self.root)
        self.assertIn("micro_task", codes(tiny))
        self.assertIn("executor_order", [a for a in tiny["advice"] if a["code"] == "micro_task"][0]["message"])
        for kw in ({"prompt": "x" * 800}, {"order_id": "od-abcdef123456"}):
            c = ex.validate(self.spec(agent="codex", mode="code", allow_edits=True, repo=repo, **{"role": "implement", "prompt": "rename foo to bar", **kw}), self.root)
            self.assertNotIn("micro_task", codes(c), kw)
        review = ex.validate(self.spec(agent="codex", mode="audit", allow_edits=False,
                                       role="review", prompt="rename foo to bar"), self.root)
        self.assertNotIn("micro_task", codes(review))


if __name__ == "__main__":
    unittest.main()
