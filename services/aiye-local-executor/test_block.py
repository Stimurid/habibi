"""The owner's block on an executor: no new work, queued work re-routed, locked work cancelled, running work left alone."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import block
from test_executor import ExecBase


class BlockTests(ExecBase):
    def blocked(self, *names):
        block.set_blocked(self.root, list(names), ex.PROVIDERS, "test")

    def test_a_new_job_naming_a_blocked_executor_is_refused_with_a_typed_error(self):
        self.blocked("cursor")
        with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER: cursor"):
            ex.validate(self.spec(agent="cursor"), self.root)
        self.assertEqual(ex.validate(self.spec(agent="codex"), self.root)["agent"], "codex")           # others are untouched

    def test_auto_routing_and_the_pin_skip_a_blocked_executor(self):
        self.blocked("opencode")                                                                         # it leads code_default
        self.assertNotEqual(ex.validate(self.spec(agent="auto", kind="code"), self.root)["agent"], "opencode")
        import pin
        pin.set_pin(self.root, ["opencode"], "all", ex.PROVIDERS)
        self.assertNotEqual(ex.validate(self.spec(agent="cursor", role="implement", agent_locked=False), self.root)["agent"], "opencode")   # the pin cannot send work to a blocked one

    def test_releasing_the_block_restores_normal_routing(self):
        self.blocked("cursor")
        block.set_blocked(self.root, [], ex.PROVIDERS)
        self.assertEqual(ex.validate(self.spec(agent="cursor"), self.root)["agent"], "cursor")

    def test_a_job_already_queued_on_the_executor_is_rerouted_when_the_scheduler_reaches_it(self):
        jid = ex.submit(self.root, self.spec(agent="cursor", role="review", agent_locked=False,
                                             owner_approved="Queued reroute fixture"))
        self.blocked("cursor")
        with patch.object(ex, "_run_job") as run:
            started = ex.schedule(self.root, {})
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertNotEqual(spec["agent"], "cursor")
        self.assertEqual(spec["rerouted_from"], "cursor")
        self.assertIn(jid, started)
        self.assertIn("cursor", spec["avoid"])

    def test_queued_review_cannot_reroute_below_its_author(self):
        author_id = "jx-123456789abc"
        author = ex.job_dir(self.root, author_id)
        author.mkdir(parents=True)
        ex.json_write(author / "spec.json", {"agent": "codex", "model": "gpt-6-sol", "role": "implement"})
        jid = ex.submit(self.root, self.spec(agent="codex", role="review", kind="code-review",
                                             after=author_id, model="gpt-6-sol", agent_locked=False))
        folder = ex.job_dir(self.root, jid)
        original = ex.json_read(folder / "spec.json")
        # Sol 6 is a top model; every other top reviewer (cursor Opus 5.5, claude Opus) must be unavailable too, otherwise an equal reroute is legal.
        self.blocked("codex", "codex2", "cursor", "claude")
        with patch.object(ex, "_run_job") as run:
            started = ex.schedule(self.root, {})
        self.assertNotIn(jid, started)
        run.assert_not_called()
        self.assertEqual(ex.json_read(folder / "spec.json"), original)
        status = ex.json_read(folder / "status.json")
        self.assertEqual(status["state"], "CANCELLED")
        self.assertIn("REVIEWER_WEAKER_THAN_AUTHOR", status["reason"])

    def test_an_agent_locked_job_is_cancelled_with_the_reason_not_left_hanging(self):
        jid = ex.submit(self.root, self.spec(agent="cursor", agent_locked=True))
        self.blocked("cursor")
        with patch.object(ex, "_run_job"):
            ex.schedule(self.root, {})
        st = ex.json_read(ex.job_dir(self.root, jid) / "status.json")
        self.assertEqual(st["state"], "CANCELLED")
        self.assertIn("blocked by the owner", st["reason"])

    def test_bad_values_and_blocking_everything_are_refused(self):
        with self.assertRaises(ValueError):
            block.set_blocked(self.root, ["grok"], ex.PROVIDERS)
        with self.assertRaisesRegex(ValueError, "at least one"):
            block.set_blocked(self.root, list(ex.PROVIDERS), ex.PROVIDERS)



class NamedModelBlockTests(ExecBase):
    def named(self):
        block.set_blocked(self.root, ["cursor:named"], ex.PROVIDERS, "test")

    def test_named_models_are_refused_but_the_cheap_auto_pool_stays_open(self):
        self.named()
        with self.assertRaisesRegex(ValueError, "named models of cursor are blocked"):
            ex.validate(self.spec(agent="cursor", model_tier="premium"), self.root)
        ok = ex.validate(self.spec(agent="cursor", role="analyze", model_tier="cheap"), self.root)
        self.assertEqual(ok["agent"], "cursor")                                                  # composer: the open Auto pool
        self.assertEqual(ex.validate(self.spec(agent="codex"), self.root)["agent"], "codex")

    def test_auto_routing_drops_the_named_cursor_candidates_only(self):
        self.named()
        r = ex.route({"kind": "code-review"}, self.root)                                         # its first candidate is cursor opus
        self.assertNotEqual(r["agent"], "cursor")

    def test_a_queued_cursor_review_is_moved_off_the_blocked_named_model(self):
        jid = ex.submit(self.root, self.spec(agent="cursor", role="review", model_tier="premium",
                                              agent_locked=False, owner_approved="Named model reroute fixture"))
        self.named()
        with patch.object(ex, "_run_job"):
            ex.schedule(self.root, {})
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertFalse(spec["agent"] == "cursor" and spec["model"] != ex.cheap_model_of("cursor"), spec["agent"] + "/" + spec["model"])
        self.assertEqual(spec["rerouted_from"], "cursor")

    def test_only_the_named_suffix_is_accepted(self):
        with self.assertRaises(ValueError):
            block.set_blocked(self.root, ["cursor:everything"], ex.PROVIDERS)
        with self.assertRaises(ValueError):
            block.set_blocked(self.root, ["grok:named"], ex.PROVIDERS)



class MaiGateRegistryTests(ExecBase):
    """Qwen MAI sits behind the same owner-gate block as TyumGU (HUB-MAI-GATE-001)."""

    def test_mai_is_listed_as_a_gated_hub_agent(self):
        self.assertEqual(block.GATED_AGENTS.get("mai"), "mai")
        self.assertIn("mai", block.closed_gates())


class TyumguGateTests(ExecBase):
    """The university server is a hub executor that exists only while the owner's gate is open."""

    def open_gate(self):
        from aorus_llm import gates
        gates.open_gate("tyumgu", 1, "test", "pytest")

    def test_a_closed_gate_blocks_it_like_a_manual_stop(self):
        self.assertIn("tyumgu", block.agents(self.root))
        with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER: tyumgu"):
            ex.validate(self.spec(agent="tyumgu"), self.root)
        self.assertNotEqual(ex.route({"kind": "classification"}, self.root)["agent"], "tyumgu")

    def test_an_open_gate_lets_jobs_through_with_the_qwen_model(self):
        self.open_gate()
        self.assertNotIn("tyumgu", block.agents(self.root))
        clean = ex.validate(self.spec(agent="tyumgu", role="classify"), self.root)
        self.assertEqual((clean["agent"], clean["model"]), ("tyumgu", "tyumgu/qwen3.8-27b-w4a16-awq"))

    def test_the_agent_gets_only_the_local_adapter_never_the_token(self):
        env = ex.agent_env("tyumgu")
        import json
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        opts = cfg["provider"]["tyumgu"]["options"]
        self.assertTrue(opts["baseURL"].startswith("http://127.0.0.1:"))
        self.assertEqual(opts["apiKey"], "local")
        self.assertNotIn("TYUMGU_QUEUE_TOKEN", env)
        self.assertNotIn("195.19.195.23", env["OPENCODE_CONFIG_CONTENT"])               # the university address is only inside the adapter

    def test_a_job_queued_while_the_gate_was_open_is_moved_when_the_gate_closes(self):
        self.open_gate()
        jid = ex.submit(self.root, self.spec(agent="tyumgu", role="classify", agent_locked=False))
        from aorus_llm import gates
        gates.close_gate("tyumgu", "pytest")
        with patch.object(ex, "_run_job"):
            ex.schedule(self.root, {})
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertNotEqual(spec["agent"], "tyumgu")
        self.assertEqual(spec["rerouted_from"], "tyumgu")

    def test_one_job_at_a_time_on_the_shared_server(self):
        self.assertEqual(ex.DEFAULT_SLOTS["per_agent"]["tyumgu"], 1)



class CursorAutoPoolTests(ExecBase):
    """The dashboard row 'Cursor Auto/Composer' has its own stop: it blocks only the cheap Auto pool, named models stay open."""

    def auto(self):
        block.set_blocked(self.root, ["cursor_auto"], ex.PROVIDERS, "test")

    def test_the_cheap_rung_and_the_default_are_refused_named_models_still_pass(self):
        self.auto()
        with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER"):
            ex.validate(self.spec(agent="cursor", model_tier="cheap"), self.root)
        with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER"):
            ex.validate(self.spec(agent="cursor", model="auto"), self.root)
        ok = ex.validate(self.spec(agent="cursor", model_tier="premium"), self.root)
        self.assertEqual(ok["agent"], "cursor")                                                   # the named pool is not touched

    def test_both_pools_blocked_means_cursor_is_closed_completely(self):
        block.set_blocked(self.root, ["cursor_auto", "cursor:named"], ex.PROVIDERS, "test")
        for tier in ("cheap", "standard", "premium"):
            with self.assertRaises(ValueError):
                ex.validate(self.spec(agent="cursor", model_tier=tier), self.root)

    def test_auto_routing_skips_the_blocked_auto_candidates_only(self):
        self.auto()
        r = ex.route({"kind": "code"}, self.root)                                                # code_default offers cursor/auto among others
        self.assertFalse(r["agent"] == "cursor" and r["model"] in ("composer-2.5", "auto", ""))


if __name__ == "__main__":
    unittest.main()
