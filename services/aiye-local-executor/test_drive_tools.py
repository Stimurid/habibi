"""Google Drive tools for hub job agents (owner 2026-11-26): the MCP server (with a fake Google) and the hub wiring."""

import test_support  # noqa: F401  (hermetic AIYE_* environment)
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "drive-fetch"))
import diagnose  # noqa: E402
import drive_mcp  # noqa: E402
import drive_tools  # noqa: E402
import job_tools  # noqa: E402
import executor as ex  # noqa: E402
from test_executor import ExecBase  # noqa: E402

DOC = "1DtPuyY3IJDluQUxyn7_5hlGOPM0yJidyBo6t9X5kLAY"
ZIP = "1ZipIdAbCdEfGhIjKlMnOpQrStUvW"
FOLDER = "1FolderIdAbCdEfGhIjKlMnOpQrSt"
BAD = "1BrokenIdBrokenIdBrokenIdBroken"


class NotFound(Exception):
    def __init__(self) -> None:
        super().__init__("nf")
        self.resp = type("R", (), {"status": 404})()
        self.content = json.dumps({"error": {"message": "File not found: " + BAD}}).encode()


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a/one.txt", "one")
        zf.writestr("two.md", "two")
    return buf.getvalue()


class FakeGoogle:
    def __init__(self) -> None:
        self.downloads: list[str] = []
        self.files = {
            DOC: {"id": DOC, "name": "Passport", "mimeType": "application/vnd.google-apps.document", "modifiedTime": "2026-10-08T00:00:00Z"},
            ZIP: {"id": ZIP, "name": "rc13.zip", "mimeType": "application/zip", "modifiedTime": "2026-11-20T00:00:00Z", "size": "200"},
            FOLDER: {"id": FOLDER, "name": "EJC", "mimeType": drive_mcp.FOLDER_MIME},
        }
        self.bodies = {DOC: ("# Passport\n" + "x" * 100).encode(), ZIP: _zip()}

    def meta(self, fid):
        if fid not in self.files:
            raise NotFound()
        return dict(self.files[fid])

    def list(self, q, limit, order=None):
        self.last_q = q
        if f"'{FOLDER}' in parents" in q:
            return [dict(self.files[DOC]), dict(self.files[ZIP])]
        return [dict(self.files[DOC])]

    def download_to(self, fid, export_mime, fh):
        self.downloads.append(f"{fid}|{export_mime}")
        fh.write(self.bodies[fid])

    def writer(self, api, version):
        return drive_mcp.Google.writer(drive_mcp.Google(), api, version)


def call(name, **args):
    res = drive_mcp.call_tool(name, args)
    text = res["content"][0]["text"]
    return res.get("isError", False), (text if res.get("isError") else json.loads(text))


class ServerTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.fake = FakeGoogle()
        for p in (patch.object(drive_mcp, "GOOGLE", self.fake), patch.object(drive_mcp, "CACHE_DIR", base / "cache"),
                  patch.object(drive_mcp, "WRITE_TOKEN_FILE", base / "no-token-write.json")):
            p.start()
            self.addCleanup(p.stop)
        self.cwd = os.getcwd()
        os.chdir(base)

    def tearDown(self):
        os.chdir(self.cwd)
        for p in Path(self.tmp.name).rglob("*"):
            try:
                os.chmod(p, 0o666)
            except OSError:
                pass
        self.tmp.cleanup()

    def test_ids_from_links(self):
        for ref in (DOC, "drive:" + DOC, f"https://docs.google.com/document/d/{DOC}/edit?tab=t.0",
                    f"https://drive.google.com/file/d/{DOC}/view", f"https://drive.google.com/open?id={DOC}",
                    f"https://drive.google.com/drive/u/0/folders/{DOC}?usp=sharing"):
            self.assertEqual(drive_mcp.drive_id(ref), DOC, ref)
        err, text = call("drive_get", file="https://example.com/x")
        self.assertTrue(err)
        self.assertIn("not a Google Drive id", text)

    def test_read_pages_and_caches(self):
        err, r = call("drive_read", file=DOC, max_chars=10)
        self.assertFalse(err)
        self.assertEqual((r["text"], r["next_offset"], r["total_chars"]), ("# Passport", 10, 111))
        err, r2 = call("drive_read", file=DOC, offset=10, max_chars=1000)
        self.assertIsNone(r2["next_offset"])
        self.assertEqual(self.fake.downloads, [f"{DOC}|text/markdown"], "second read of the same revision is served from the cache")

    def test_read_binary_points_to_download(self):
        err, text = call("drive_read", file=ZIP)
        self.assertTrue(err)
        self.assertIn("drive_download", text)

    def test_download_zip_unpacks_and_hardlinks(self):
        err, r = call("drive_download", file=f"https://drive.google.com/file/d/{ZIP}/view")
        self.assertFalse(err, r)
        dest = Path(r["local_path"])
        self.assertEqual(dest, Path(self.tmp.name) / "_drive" / "rc13.zip")
        self.assertEqual(r["unzipped"]["files"], 2)
        self.assertEqual((dest.parent / "rc13.zip_unzipped" / "a" / "one.txt").read_text(), "one")
        err, r2 = call("drive_download", file=ZIP)
        self.assertEqual((r2["cache"], r2["placed_as"]), ("hit", "hardlink"))
        self.assertEqual(len(self.fake.downloads), 1)

    def test_list_folder_and_search(self):
        err, r = call("drive_list_folder", folder=f"https://drive.google.com/drive/folders/{FOLDER}")
        self.assertEqual([i["path"] for i in r["items"]], ["Passport", "rc13.zip"])
        err, r = call("drive_search", query="Pass'port")
        self.assertIn("name contains 'Pass\\'port'", r["query"])
        err, r = call("drive_search", query=f"'{FOLDER}' in parents")
        self.assertEqual(r["query"], f"'{FOLDER}' in parents")

    def test_not_found_is_an_error_text(self):
        err, text = call("drive_read", file=BAD)
        self.assertTrue(err)
        self.assertIn("HTTP 404", text)

    def test_edit_without_write_token_says_so(self):
        err, text = call("drive_doc_append_text", file=DOC, text="x")
        self.assertTrue(err)
        self.assertTrue(text.startswith("WRITE_TOKEN_MISSING"))

    def test_readonly_hides_edit_tools(self):
        with patch.dict(os.environ, {"DRIVE_MCP_READONLY": "1"}):
            names = [t["name"] for t in drive_mcp.visible_tools()]
            self.assertNotIn("drive_doc_replace_text", names)
            self.assertTrue(drive_mcp.call_tool("drive_doc_append_text", {"file": DOC, "text": "x"})["isError"])
        self.assertIn("drive_doc_replace_text", [t["name"] for t in drive_mcp.visible_tools()])

    def test_error_text_has_no_token(self):
        self.assertNotIn("abc", drive_mcp.describe_error(RuntimeError("refresh_token=abc ya29.abc")))

    def test_jsonrpc_session(self):
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "drive_get", "arguments": {"file": DOC}}}]
        out = io.StringIO()
        drive_mcp.serve(io.StringIO("\n".join(json.dumps(x) for x in lines) + "\n"), out)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("drive_read", [t["name"] for t in replies[1]["result"]["tools"]])
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"])["name"], "Passport")


class Wiring(unittest.TestCase):
    def test_wanted(self):
        self.assertTrue(drive_tools.wanted({"agent": "claude"}, f"see https://docs.google.com/document/d/{DOC}/edit"))
        self.assertTrue(drive_tools.wanted({"agent": "codex"}, "архив лежит в гугл диске"))
        self.assertTrue(drive_tools.wanted({"agent": "cursor", "goal_refs": [f"drive:{DOC}"]}, "x"))
        self.assertFalse(drive_tools.wanted({"agent": "claude"}, "plain code task"))
        self.assertFalse(drive_tools.wanted({"agent": "mai"}, f"https://drive.google.com/file/d/{DOC}"))
        self.assertFalse(drive_tools.wanted({"agent": "claude", "drive_tools": False}, f"https://drive.google.com/file/d/{DOC}"))
        self.assertTrue(drive_tools.wanted({"agent": "claude", "drive_tools": True}, "x"))

    def test_health_is_cached_and_reports_failure(self):
        calls = []

        def run(*a, **k):
            calls.append(1)
            return type("P", (), {"returncode": 3, "stdout": "DRIVE_UNAVAILABLE: token missing: token.json\n", "stderr": ""})()
        with patch.dict(drive_tools._health, {}, clear=True):
            self.assertEqual(drive_tools.health(run=run), (False, "DRIVE_UNAVAILABLE: token missing: token.json"))
            drive_tools.health(run=run)
        self.assertEqual(len(calls), 1)

    def test_codex_args_are_toml(self):
        args = job_tools.codex_args(["drive"], "audit", Path("Z:/no-such-home"))
        self.assertEqual(args[0], "-c")
        self.assertTrue(any(a.startswith('mcp_servers.drive.command="') and "\\" not in a for a in args))
        self.assertIn('"DRIVE_MCP_READONLY" = "1"', " ".join(args))
        self.assertIn('mcp_servers.drive.default_tools_approval_mode="approve"', args)
        self.assertNotIn("DRIVE_MCP_READONLY", " ".join(job_tools.codex_args(["drive"], "code", Path("Z:/no-such-home"))))

    def test_cursor_overlay_merges_and_restores(self):
        with tempfile.TemporaryDirectory() as t, patch.object(job_tools, "CURSOR_HOME", Path(t) / "home"):
            ws = Path(t) / "ws"
            ws.mkdir()
            restore = job_tools.cursor_prepare(ws, ["drive"], "audit")
            self.assertIn("drive", json.loads((ws / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"])
            restore()
            self.assertFalse((ws / ".cursor").exists())
            (ws / ".cursor").mkdir()
            (ws / ".cursor" / "mcp.json").write_text('{"mcpServers": {"own": {"command": "x"}}}', encoding="utf-8")
            restore = job_tools.cursor_prepare(ws, ["drive"], "code")
            self.assertEqual(set(json.loads((ws / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]), {"own", "drive"})
            restore()
            self.assertEqual((ws / ".cursor" / "mcp.json").read_text(encoding="utf-8"), '{"mcpServers": {"own": {"command": "x"}}}')

    def test_agent_args_per_cli(self):
        with tempfile.TemporaryDirectory() as t:
            folder = Path(t)
            ws = folder / "ws"
            ws.mkdir()
            prompt = folder / "prompt.txt"
            prompt.write_text("read the doc", encoding="utf-8")
            spec = {"drive_tools": True, "agent": "claude", "mode": "audit"}
            with patch.object(ex, "tool_path", return_value="CLI"):
                argv, _ = ex.agent_args("claude", "audit", 10, ws, prompt, "", spec)
                cfg = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text(encoding="utf-8"))
                self.assertEqual(cfg["mcpServers"]["drive"]["env"]["DRIVE_MCP_READONLY"], "1")
                self.assertIn("mcp__drive", argv)
                argv, _ = ex.agent_args("claude", "audit", 10, ws, prompt, "", {"agent": "claude"})
                self.assertIn('{"mcpServers":{}}', argv)
                argv, _ = ex.agent_args("codex", "audit", 10, ws, prompt, "", {**spec, "agent": "codex"})
                self.assertTrue(any(a.startswith("mcp_servers.drive.command=") for a in argv))
                argv, _ = ex.agent_args("cursor", "audit", 10, ws, prompt, "", {**spec, "agent": "cursor"})
                self.assertIn("--approve-mcps", argv)
            env = ex.agent_env("opencode", "audit", [], spec)
            self.assertIn("drive", json.loads(env["OPENCODE_CONFIG_CONTENT"])["mcp"])
            self.assertNotIn("mcp", json.loads(ex.agent_env("opencode", "audit", [], {})["OPENCODE_CONFIG_CONTENT"]))

    def test_diagnosis_never_retries(self):
        d = diagnose.classify({"agent": "claude"}, "FAILED", None, "", "SOURCE_UNAVAILABLE: Google Drive tools unavailable: x\n", 1.0, 10)
        self.assertEqual((d["class"], d["autorepair"]), ("source_unavailable", "none"))


class ExecuteIntegration(ExecBase):
    DRIVE_PROMPT = f"summarise https://docs.google.com/document/d/{DOC}/edit"

    def test_broken_drive_fails_before_the_agent(self):
        jid = ex.submit(self.root, self.spec(prompt=self.DRIVE_PROMPT))
        with patch.object(drive_tools, "health", return_value=(False, "DRIVE_UNAVAILABLE: token invalid: token.json")), \
                patch.object(ex, "agent_args") as aa:
            ex.execute(self.root, jid)
        aa.assert_not_called()
        st = ex.job_status(self.root, jid)
        self.assertEqual(st["state"], "FAILED")
        self.assertTrue(st["reason"].startswith("SOURCE_UNAVAILABLE: Google Drive tools unavailable"), st["reason"])
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")["drive_tools"]["attached"], False)

    def test_drive_job_gets_note_and_flag(self):
        jid = ex.submit(self.root, self.spec(prompt=self.DRIVE_PROMPT))
        seen = {}

        def fake_args(agent, mode, turns, workdir, prompt_path, model, spec):
            seen.update(prompt=Path(prompt_path).read_text(encoding="utf-8"), flag=spec.get("drive_tools"),
                        ignore=(Path(workdir) / "_drive" / ".gitignore").read_text())
            return [sys.executable, "-c", "print('ok')"], None
        with patch.object(drive_tools, "health", return_value=(True, "OK")), patch.object(ex, "agent_args", side_effect=fake_args):
            ex.execute(self.root, jid)
        self.assertTrue(seen["flag"])
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")["tools"], {"attached": ["drive"]})
        self.assertIn("=== GOOGLE DRIVE ===", seen["prompt"])
        self.assertIn("summarise https://docs.google.com", seen["prompt"])
        self.assertEqual(seen["ignore"], "*\n")
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")["drive_tools"], {"attached": True, "health": "OK"})

    def test_job_without_drive_is_untouched(self):
        jid = ex.submit(self.root, self.spec(prompt="plain"))
        with patch.object(drive_tools, "health", side_effect=AssertionError("no health check expected")), \
                patch.object(ex, "agent_args", return_value=([sys.executable, "-c", "print('ok')"], None)):
            ex.execute(self.root, jid)
        self.assertIsNone(ex.json_read(ex.job_dir(self.root, jid) / "receipt.json").get("drive_tools"))


if __name__ == "__main__":
    unittest.main()
