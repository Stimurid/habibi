"""Job tool registry (job_tools.json / job_tools.py): selection and the same servers on every agent CLI (owner 2026-11-26)."""

import test_support  # noqa: F401  (hermetic AIYE_* environment)
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import drive_tools  # noqa: E402
import executor as ex  # noqa: E402
import job_tools  # noqa: E402
from test_executor import ExecBase  # noqa: E402

NO_HOME = Path("Z:/no-such-codex-home")


def fake_openclaw(t: Path) -> Path:
    path = t / "openclaw.json"
    path.write_text(json.dumps({"mcp": {"servers": {
        "proteus": {"command": sys.executable, "args": ["C:/x/proteus-mcp/mcp_server.py"]},
        "paper-search": {"command": sys.executable, "args": [], "env": {"PYTHONUTF8": "1"}},
        "scihub": {"command": sys.executable, "args": ["sci.py"]},
        "indago-port": {"command": sys.executable, "args": ["-c", "pass"], "env": {"PYTHONPATH": "C:/projects/indago"}},
        "transcribe": {"command": "C:/missing/python.exe", "args": ["t.py"]}}}}), encoding="utf-8")
    return path


class Registry(unittest.TestCase):
    def test_every_server_is_complete(self):
        for name, srv in job_tools.registry().items():
            self.assertTrue(srv.get("description"), name)
            self.assertIn(srv.get("attach"), ("auto", "flag"), name)
            if srv.get("type", "mcp") == "mcp":
                self.assertTrue(srv.get("command") or srv.get("openclaw"), name)
            elif srv["type"] == "cli":         # a command the agent runs itself; available while its files exist
                self.assertTrue(srv.get("files") and srv.get("usage"), name)
            else:
                self.assertTrue(srv.get("health") and srv.get("usage"), name)
            self.assertTrue(set(srv.get("modes") or []) <= {"audit", "code"}, name)

    def test_normalize_request(self):
        self.assertEqual(job_tools.normalize_request(["Proteus", "scihub, indago", "proteus"]), ["proteus", "scihub", "indago"])
        self.assertEqual(job_tools.normalize_request(None), [])
        with self.assertRaises(ValueError):
            job_tools.normalize_request(["nope"])

    def test_select_auto_flag_and_agents(self):
        sel = job_tools.select
        self.assertEqual(sel({"agent": "codex", "mode": "audit"}, "plain code task"), ([], {}))
        self.assertEqual(sel({"agent": "codex", "mode": "audit"}, "сделай world resolve AORUS")[0], ["proteus"])
        self.assertEqual(sel({"agent": "opencode", "mode": "code"}, "find arXiv papers on X")[0], ["paper-search"])
        self.assertEqual(sel({"agent": "cursor", "mode": "audit", "tools": ["indago", "transcribe"]}, "x")[0], ["indago", "transcribe"])
        self.assertEqual(sel({"agent": "claude", "mode": "audit"}, "run an indago hunt")[0], [])          # flag-only servers never auto-attach
        self.assertEqual(sel({"agent": "mai", "mode": "audit", "tools": ["scihub"]}, "x"),
                         ([], {"scihub": "agent mai cannot load MCP servers"}))
        self.assertEqual(sel({"agent": "codex", "mode": "audit", "tools": ["drive"]}, "x")[0], ["drive"])
        self.assertEqual(sel({"agent": "codex", "mode": "audit", "drive_tools": False, "tools": ["drive"]}, "x")[0], [])

    def test_entry_from_openclaw_with_overrides(self):
        with tempfile.TemporaryDirectory() as t, patch.object(job_tools, "OPENCLAW", fake_openclaw(Path(t))):
            e = job_tools.entry("indago", "audit")
            self.assertEqual(e["env"]["PYTHONPATH"], "C:/projects/indago")
            self.assertEqual(job_tools.entry("proteus", "audit")["env"]["PYTHONUTF8"], "1")
            self.assertEqual(job_tools.available("transcribe")[0], False)
            self.assertEqual(job_tools.available("scihub"), (True, "OK"))
        d = job_tools.entry("drive", "audit")
        self.assertEqual(d["env"]["DRIVE_MCP_READONLY"], "1")
        self.assertTrue(d["args"][0].endswith("drive_mcp.py"))
        self.assertNotIn("DRIVE_MCP_READONLY", job_tools.entry("drive", "code")["env"])

    def test_note_lists_the_servers(self):
        text = job_tools.note(["drive", "proteus"], "audit")
        self.assertIn("=== GOOGLE DRIVE ===", text)
        self.assertIn("- proteus: Proteus shared memory", text)
        self.assertEqual(job_tools.note([], "audit"), "")


class HttpTools(unittest.TestCase):
    def test_embeddings_is_note_only(self):
        self.assertEqual(job_tools.select({"agent": "codex", "mode": "audit"}, "посчитай эмбеддинги для 100 строк")[0], ["embeddings"])
        self.assertIn("how: POST http://127.0.0.1:11434/api/embed", job_tools.note(["embeddings"], "audit"))
        self.assertEqual(job_tools.codex_args(["embeddings"], "audit", NO_HOME), ["-c", "features.apps=false"])
        self.assertEqual(job_tools.opencode_config(["embeddings"], "audit"), {})
        self.assertIn('{"mcpServers":{}}', job_tools.claude_args(Path("."), ["embeddings"], "audit"))
        with patch("tool_inventory._http", return_value=(False, "URLError")):
            self.assertFalse(job_tools.available("embeddings")[0])


class Inventory(unittest.TestCase):
    def test_every_entry_is_complete(self):
        import tool_inventory
        ids = set()
        for e in tool_inventory.tools():
            for key in ("id", "name", "type", "where", "does", "status", "source"):
                self.assertTrue(e.get(key), (e.get("id"), key))
            self.assertIn(e["status"], ("live", "configured", "candidate", "tried"))
            self.assertNotIn(e["id"], ids)
            ids.add(e["id"])
            for a in e.get("agents") or []:
                self.assertIn(a, job_tools.registry())

    def test_tick_is_daily_and_merges(self):
        import tool_inventory
        with tempfile.TemporaryDirectory() as t, patch.object(tool_inventory, "run_checks",
                                                              return_value={"ollama": {"status": "configured", "detail": "down"}}) as rc:
            root = Path(t)
            self.assertIsNotNone(tool_inventory.tick(root, now=1000.0))
            self.assertIsNone(tool_inventory.tick(root, now=2000.0))
            self.assertIsNotNone(tool_inventory.tick(root, now=1000.0 + tool_inventory.EVERY_SECONDS + 1))
            self.assertEqual(rc.call_count, 2)
            row = [e for e in tool_inventory.merged(root) if e["id"] == "ollama"][0]
            self.assertEqual((row["status"], row["detail"]), ("configured", "down"))
            self.assertEqual(tool_inventory.summary(root)["total"], len(tool_inventory.tools()))

    def test_probes(self):
        import tool_inventory
        self.assertIsNone(tool_inventory.probe({"status": "candidate", "check": {"http": "http://x"}}, None, {}))
        self.assertEqual(tool_inventory.probe({"status": "live", "check": {"ollama": "bge-m3:latest"}}, None, {"ollama": {"bge-m3:latest"}}),
                         (True, "listed"))
        ok, msg = tool_inventory.mcp_handshake(sys.executable, [str(HERE.parent / "drive-fetch" / "drive_mcp.py")], {"DRIVE_MCP_READONLY": "1"})
        self.assertTrue(ok, msg)


class PerCli(unittest.TestCase):
    """Same attached set -> every CLI gets the same servers; foreign servers are switched off."""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)
        base = Path(self.t.name)
        p = patch.object(job_tools, "OPENCLAW", fake_openclaw(base))
        p.start()
        self.addCleanup(p.stop)
        self.folder = base / "job"
        self.ws = base / "ws"
        self.folder.mkdir()
        self.ws.mkdir()
        self.prompt = self.folder / "prompt.txt"
        self.prompt.write_text("task", encoding="utf-8")
        self.spec = {"job_tools": ["drive", "proteus"], "mode": "audit"}

    def args(self, agent, spec):
        with patch.object(ex, "tool_path", return_value="CLI"):
            return ex.agent_args(agent, "audit", 10, self.ws, self.prompt, "", {**spec, "agent": agent})[0]

    def test_claude(self):
        argv = self.args("claude", self.spec)
        self.assertIn("--strict-mcp-config", argv)
        cfg = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(set(cfg["mcpServers"]), {"drive", "proteus"})
        self.assertIn("mcp__proteus", argv)
        self.assertIn("mcp__proteus__proteus_candidate_write", argv[argv.index("--disallowedTools") + 1])
        argv = self.args("claude", {})
        self.assertIn('{"mcpServers":{}}', argv)

    def test_codex_attaches_and_disables_foreign(self):
        home = Path(self.t.name) / "codexhome"
        home.mkdir()
        (home / "config.toml").write_text('[mcp_servers.thoth]\ncommand = "x"\n[mcp_servers."Odd Name"]\nurl = "http://x"\n'
                                          '[mcp_servers.proteus]\ncommand = "own"\n', encoding="utf-8")
        args = job_tools.codex_args(["drive", "proteus"], "audit", home)
        self.assertIn("mcp_servers.thoth.enabled=false", args)
        self.assertIn("features.apps=false", args)
        self.assertIn('mcp_servers."Odd Name".enabled=false', args)
        self.assertNotIn("mcp_servers.proteus.enabled=false", args)      # ours replaces the home's own entry
        self.assertIn('mcp_servers.proteus.disabled_tools=["proteus_candidate_write"]', args)
        self.assertTrue(any(a.startswith("mcp_servers.drive.command=") for a in args))
        argv = self.args("codex", self.spec)
        self.assertTrue(any(a.startswith("mcp_servers.proteus.command=") for a in argv))
        self.assertTrue(any(a.startswith("mcp_servers.drive.command=") for a in argv))
        argv = self.args("codex2", {})
        self.assertFalse(any("mcp_servers.drive" in a for a in argv))

    def test_codex_args_parse_as_toml(self):
        import tomllib
        for a in job_tools.codex_args(["drive", "proteus", "indago"], "code", NO_HOME)[1::2]:
            key, _, value = a.partition("=")
            tomllib.loads("v = " + value)                      # each -c value is valid TOML

    def test_cursor(self):
        argv = self.args("cursor", self.spec)
        self.assertIn("--approve-mcps", argv)
        self.assertNotIn("--approve-mcps", self.args("cursor", {}))
        home = Path(self.t.name) / "cursorhome"
        home.mkdir()
        (home / "mcp.json").write_text(json.dumps({"mcpServers": {"Dropbox MCP": {}, "thoth": {}, "proteus": {}}}), encoding="utf-8")
        with patch.object(job_tools, "CURSOR_HOME", home):
            restore = job_tools.cursor_prepare(self.ws, ["drive", "proteus"], "audit")
            disabled = json.loads((home / "projects" / job_tools.cursor_slug(self.ws) / "mcp-disabled.json").read_text(encoding="utf-8"))
            self.assertEqual(disabled, ["Dropbox MCP", "thoth"])
            self.assertEqual(set(json.loads((self.ws / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]), {"drive", "proteus"})
            restore()
            self.assertFalse((self.ws / ".cursor").exists())
            job_tools.cursor_prepare(self.ws, [], "audit")()     # no tools: globals still switched off, no overlay
            self.assertFalse((self.ws / ".cursor").exists())

    def test_cursor_slug_matches_cursor(self):
        self.assertEqual(job_tools.cursor_slug(Path(r"C:\AI\llm\aiye-executor\worktrees\jx-09e0877fdce3")),
                         "C-AI-llm-aiye-executor-worktrees-jx-09e0877fdce3")

    def test_opencode_family(self):
        for agent in job_tools.OPENCODE_FAMILY:
            if agent in ("anthropic", "openrouter"):
                continue                                         # their env needs the broker key; same code path as opencode
            cfg = json.loads(ex.agent_env(agent, "audit", [], {**self.spec, "agent": agent})["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(set(cfg["mcp"]), {"drive", "proteus"}, agent)
            self.assertEqual(cfg["tools"], {"proteus_proteus_candidate_write": False})
        cfg = json.loads(ex.agent_env("opencode", "audit", [], {"agent": "opencode"})["OPENCODE_CONFIG_CONTENT"])
        self.assertNotIn("mcp", cfg)


class ExecuteIntegration(ExecBase):
    def run_job(self, prompt, **spec):
        jid = ex.submit(self.root, self.spec(prompt=prompt, **spec))
        seen = {}

        def fake_args(agent, mode, turns, workdir, prompt_path, model, spec):
            seen.update(prompt=Path(prompt_path).read_text(encoding="utf-8"), tools=spec.get("job_tools"))
            return [sys.executable, "-c", "print('ok')"], None
        with patch.object(drive_tools, "health", return_value=(True, "OK")), patch.object(ex, "agent_args", side_effect=fake_args), \
                patch.object(job_tools, "available", return_value=(True, "OK")):
            ex.execute(self.root, jid)
        return seen, ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")

    def test_requested_and_auto_tools_reach_agent_and_receipt(self):
        seen, receipt = self.run_job("check Proteus entity first", tools=["scihub"])
        self.assertEqual(seen["tools"], ["proteus", "scihub"])
        self.assertIn("=== HUB TOOLS ===", seen["prompt"])
        self.assertEqual(receipt["tools"], {"attached": ["proteus", "scihub"]})

    def test_plain_job_gets_empty_list(self):
        seen, receipt = self.run_job("plain")
        self.assertEqual(seen["tools"], [])
        self.assertNotIn("tools", receipt)
        self.assertNotIn("HUB TOOLS", seen["prompt"])

    def test_unknown_tool_is_refused_at_submit(self):
        with self.assertRaises(ValueError):
            ex.submit(self.root, self.spec(prompt="x", tools=["nope"]))


if __name__ == "__main__":
    unittest.main()
