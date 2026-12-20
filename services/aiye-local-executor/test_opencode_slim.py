"""opencode lists every skill and a todo tool in each request (~26k tokens for a trivial task, measured 2026-10-14). TyumGU's 32k window needs the slim setup."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import command_grants
import executor as ex
from test_executor import ExecBase


class OpencodeSlimTests(ExecBase):
    def cfg(self, agent):
        return json.loads(ex.agent_env(agent)["OPENCODE_CONFIG_CONTENT"])

    def test_every_opencode_family_agent_denies_skills_and_the_todo_tools(self):
        for agent in ("opencode", "openrouter", "tyumgu"):
            with mock.patch("aorus_llm.secrets.resolve", return_value="k"):
                c = self.cfg(agent)
            for name in (ex.OPENCODE_REVIEW_AGENT, "build", ex.OPENCODE_SLIM_CODE_AGENT):
                perm = c["agent"][name]["permission"]
                self.assertEqual([perm.get(k) for k in ("skill", "todowrite", "todoread")], ["deny"] * 3, (agent, name))

    def test_the_slim_code_agent_has_no_web_no_subagents_and_keeps_editing(self):
        perm = self.cfg("tyumgu")["agent"][ex.OPENCODE_SLIM_CODE_AGENT]["permission"]
        self.assertEqual((perm["webfetch"], perm["task"]), ("deny", "deny"))
        self.assertNotIn("edit", perm)                                   # editing stays allowed: it is a code agent

    def test_only_tyumgu_code_jobs_run_the_slim_agent(self):
        """A tyumgu code job big enough to miss tyumgu_agent.eligible() (see test_tyumgu_agent.py for the small-unit
        path) still falls back to the opencode CLI's slim agent, same as before 2026-10-20."""
        folder = self.root / "jobs" / "jx-x"
        folder.mkdir(parents=True)
        big = "do it " + "x" * 7000
        (self.root / "p.txt").write_text(big, encoding="utf-8")
        for agent, mode, want in (("tyumgu", "code", ex.OPENCODE_SLIM_CODE_AGENT), ("opencode", "code", "build"), ("tyumgu", "audit", ex.OPENCODE_READ_AGENT)):
            argv, _ = ex.agent_args(agent, mode, 5, folder, self.root / "p.txt", "x/y", {})
            self.assertEqual(argv[argv.index("--agent") + 1], want, (agent, mode))

    def test_the_owners_claude_code_files_are_not_read_by_a_worker(self):
        for agent in ("opencode", "openrouter", "tyumgu"):
            with mock.patch("aorus_llm.secrets.resolve", return_value="k"):
                self.assertEqual(ex.agent_env(agent)["OPENCODE_DISABLE_CLAUDE_CODE"], "1", agent)

    def test_paths_outside_the_workspace_are_denied_by_rule_not_left_to_ask(self):
        """An unlisted external path is 'ask', headless auto-rejects it and opencode then ENDS the session with no answer (reproduced with a fake model). A rule denial
        lets the model carry on. opencode takes the LAST matching rule, so the catch-all deny must come first and the bootstrap allow after it."""
        for agent in ("opencode", "openrouter", "tyumgu", "anthropic"):
            with mock.patch("aorus_llm.secrets.resolve", return_value="k"):
                ext = json.loads(ex.agent_env(agent)["OPENCODE_CONFIG_CONTENT"])["permission"]["external_directory"]
            keys = list(ext)
            self.assertEqual((keys[0], ext["*"]), ("*", "deny"), agent)
            self.assertEqual([ext[k] for k in keys[1:]], ["allow"], agent)

    def test_opencode_declares_ladder_minimax_models_as_openai_compatible(self):
        """A MiniMax id missing from the owner's global opencode.jsonc falls back to models.dev
        Anthropic protocol against api.minimaxi.chat/v1/messages (404). Overlay every ladder +
        coding MiniMax id so opencode speaks OpenAI-compatible chat (HUB-OPENCODE-FLASH-404-001)."""
        table = ex.json_read(ex.MODEL_TIERS)
        ids = set()
        for mid in list(table["tiers"]["opencode"].values()) + list(table["coding_ceiling"]["opencode"]["models"]):
            if isinstance(mid, str) and mid.startswith("minimax/"):
                ids.add(mid.split("/", 1)[1])
        self.assertTrue(ids)
        for raw in (ex.agent_env("opencode")["OPENCODE_CONFIG_CONTENT"],
                    ex.agent_env("opencode", "code", command_grants.safe_shell_prefixes())["OPENCODE_CONFIG_CONTENT"]):
            self.assertNotIn("apiKey", raw)
            cfg = json.loads(raw)
            mm = cfg["provider"]["minimax"]
            self.assertEqual(mm["npm"], "@ai-sdk/openai-compatible")
            self.assertEqual(mm["options"]["baseURL"], ex.MINIMAX_BASE_URL)
            for mid in ids:
                self.assertIn(mid, mm["models"])
                self.assertEqual(mm["models"][mid]["name"], mid)
        for agent in ("openrouter", "anthropic", "tyumgu"):
            with mock.patch("aorus_llm.secrets.resolve", return_value="k"):
                cfg = json.loads(ex.agent_env(agent)["OPENCODE_CONFIG_CONTENT"])
            self.assertNotIn("minimax", cfg.get("provider", {}))


if __name__ == "__main__":
    unittest.main()
