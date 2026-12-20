"""The Anthropic API agent (owner 2026-10-15): opencode on Claude Sonnet 5.5 only, behind the owner's gate and a hub-side spend cap."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import block
import executor as ex
import spendcap
from test_executor import ExecBase


def fake_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("create table message (id integer primary key, time_created integer, data text)")
    for i, (provider, cost, role) in enumerate(rows):
        con.execute("insert into message (time_created, data) values (?, ?)", (2_000_000_000_000 + i, json.dumps(
            {"role": role, "providerID": provider, "cost": cost, "tokens": {"input": 100, "output": 20, "reasoning": 0, "cache": {"write": 0, "read": 5}}}, separators=(",", ":"))))
    con.commit()
    con.close()


class AnthropicAgentTests(ExecBase):
    def test_the_agent_gets_the_key_from_the_broker_and_a_model_with_a_price(self):
        with mock.patch("aorus_llm.secrets.resolve", return_value="sk-ant-test") as res:
            env = ex.agent_env("anthropic")
        res.assert_called_once_with(ex.ANTHROPIC_KEY_URI)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-test")
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        model = cfg["provider"]["anthropic"]["models"]["claude-sonnet-5-5"]
        self.assertEqual((model["cost"]["input"], model["cost"]["output"]), (2, 10))
        self.assertEqual([cfg["agent"]["build"]["permission"][k] for k in ("skill", "todowrite", "todoread")], ["deny"] * 3)
        self.assertNotIn("ANTHROPIC_API_KEY", ex.agent_env("opencode"))
        self.assertEqual(ex.tool_path("anthropic"), ex.tool_path("opencode"))

    def test_only_sonnet_5_5_is_accepted_for_this_agent(self):
        with mock.patch("aorus_llm.gates.is_open", return_value=True):
            ok = ex.validate(self.spec(agent="anthropic", mode="audit"), self.root)
            self.assertEqual(ok["model"], ex.ANTHROPIC_MODEL)
            with self.assertRaises(ValueError) as cm:
                ex.validate(self.spec(agent="anthropic", mode="audit", model="anthropic/claude-opus-5-5"), self.root)
        self.assertIn("accepts only", str(cm.exception))
        with mock.patch("aorus_llm.gates.is_open", return_value=False), self.assertRaises(ValueError) as cm2:
            ex.validate(self.spec(agent="anthropic", mode="audit"), self.root)
        self.assertIn("BLOCKED_BY_OWNER", str(cm2.exception))                      # the closed gate stops it before anything is queued

    def test_the_budget_ledger_knows_the_credit_as_anthropic_api(self):
        self.assertEqual(ex.budget_key_of("anthropic", ex.ANTHROPIC_MODEL), "anthropic_api")

    def test_a_closed_owner_gate_blocks_the_agent_and_an_open_one_does_not(self):
        with mock.patch("aorus_llm.gates.is_open", side_effect=lambda g: g == "anthropic_api"):
            self.assertNotIn("anthropic", block.agents(self.root))
        with mock.patch("aorus_llm.gates.is_open", return_value=False):
            self.assertIn("anthropic", block.agents(self.root))


class SpendCapTests(ExecBase):
    def setUp(self):
        super().setUp()
        self.db = self.root / "opencode.db"
        fake_db(self.db, [("anthropic", 3.25, "assistant"), ("anthropic", 4.5, "assistant"), ("anthropic", 99, "user"), ("minimax", 50, "assistant")])
        p = mock.patch("aorus_llm.gates.is_open", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def test_the_cost_of_the_agents_messages_is_added_up_and_the_cap_blocks_at_the_limit(self):
        spendcap.set_cap(self.root, "anthropic", 10, "test")
        state = json.loads((self.root / spendcap.FILE).read_text(encoding="utf-8"))
        state["anthropic"]["since_ms"] = 0
        (self.root / spendcap.FILE).write_text(json.dumps(state), encoding="utf-8")
        rec = spendcap.refresh(self.root, "anthropic", self.db)
        self.assertEqual((rec["spent_usd"], rec["requests"], rec["tokens"]), (7.75, 2, 240))          # other providers and user rows are not counted
        self.assertNotIn("anthropic", block.agents(self.root))
        spendcap.set_cap(self.root, "anthropic", 7.75, "test")
        state = json.loads((self.root / spendcap.FILE).read_text(encoding="utf-8"))
        state["anthropic"]["since_ms"] = 0
        (self.root / spendcap.FILE).write_text(json.dumps(state), encoding="utf-8")
        spendcap.refresh(self.root, "anthropic", self.db)
        self.assertIn("anthropic", block.agents(self.root))                                           # reached: blocked like a manual stop

    def test_an_unreadable_database_keeps_the_old_numbers_and_no_cap_means_no_block(self):
        self.assertFalse(spendcap.exceeded(self.root, "anthropic"))
        spendcap.set_cap(self.root, "anthropic", 10, "test")
        self.assertEqual(spendcap.refresh(self.root, "anthropic", self.root / "missing.db")["spent_usd"], 0.0)
        with self.assertRaises(ValueError):
            spendcap.set_cap(self.root, "claude", 10)
        with self.assertRaises(ValueError):
            spendcap.set_cap(self.root, "anthropic", 0)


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


class AnthropicSamplingTests(ExecBase):
    def test_every_third_eligible_job_goes_to_sonnet_while_the_gate_is_open(self):
        with mock.patch("aorus_llm.gates.is_open", return_value=True), mock.patch.object(ex, "not_ready_providers", return_value=set()), \
                _without_sampled("opencode"):
            picks = [ex.route({"kind": "reasoning", "avoid": []}, self.root)["agent"] for _ in range(6)]
        self.assertEqual([i for i, a in enumerate(picks) if a == "anthropic"], [2, 5])
        with mock.patch("aorus_llm.gates.is_open", return_value=False), mock.patch.object(ex, "not_ready_providers", return_value=set()):
            self.assertNotIn("anthropic", [ex.route({"kind": "reasoning", "avoid": []}, self.root)["agent"] for _ in range(6)])


if __name__ == "__main__":
    unittest.main()
