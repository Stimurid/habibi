"""local_torch.py (job tool local-torch, owner 2026-11-28): registry entry, wrapper, GPU_BUSY, the same wiring on every agent CLI."""

import test_support  # noqa: F401  (hermetic AIYE_* environment)
import argparse
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import executor as ex  # noqa: E402
import job_tools  # noqa: E402
import local_mm  # noqa: E402
import local_torch  # noqa: E402

NO_HOME = Path("Z:/no-such-codex-home")


def ns(**kw):
    base = dict(model="florence2-large", prompt=None, image=None, audio=None, task=None, doc=None, max_tokens=64)
    base.update(kw)
    return argparse.Namespace(**base)


class Registry(unittest.TestCase):
    def test_entry_is_a_flag_only_cli_tool(self):
        srv = job_tools.registry()["local-torch"]
        self.assertEqual(srv["type"], "cli")
        self.assertEqual(srv["attach"], "flag")
        self.assertNotIn("mention", srv)                 # slow models never attach by themselves
        self.assertTrue(srv["usage"].startswith('"{python}" "{services}/aiye-local-executor/local_torch.py"'))
        self.assertIn(r"C:\AI\llm\venv-torch-cand\Scripts\python.exe", srv["files"])

    def test_description_names_every_model_and_says_research_is_slow(self):
        desc = job_tools.registry()["local-torch"]["description"]
        for name in local_torch.M:
            self.assertIn(name, desc)
        self.assertIn("only for comparisons", desc)
        self.assertIn("GPU_BUSY", desc)

    def test_available_follows_files(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "x.py"
            reg = {"local-torch": {"type": "cli", "files": [str(f)], "usage": "u", "description": "d", "attach": "flag"}}
            with patch.object(job_tools, "registry", return_value=reg):
                self.assertFalse(job_tools.available("local-torch")[0])
                f.write_text("", encoding="utf-8")
                self.assertEqual(job_tools.available("local-torch"), (True, "files present"))

    def test_select_only_on_request(self):
        for agent in sorted(job_tools.WIRED_AGENTS):
            chosen, _ = job_tools.select({"agent": agent, "mode": "audit"}, "распознай скан, картинку и аудио")
            self.assertNotIn("local-torch", chosen, agent)
            chosen, _ = job_tools.select({"agent": agent, "mode": "audit", "tools": ["local-torch"]}, "x")
            self.assertIn("local-torch", chosen, agent)

    def test_note_has_the_command(self):
        text = job_tools.note(["local-torch"], "audit")
        self.assertIn("- local-torch:", text)
        self.assertIn(sys.executable, text)
        self.assertIn("aiye-local-executor/local_torch.py", text)

    def test_not_wired_as_mcp_on_any_cli(self):
        self.assertEqual(job_tools.mcp_only(["local-torch", "local-mm"]), [])
        self.assertIn('{"mcpServers":{}}', job_tools.claude_args(Path("."), ["local-torch"], "audit"))
        self.assertEqual(job_tools.codex_args(["local-torch"], "audit", NO_HOME), ["-c", "features.apps=false"])
        self.assertEqual(job_tools.opencode_config(["local-torch"], "audit"), {})
        with tempfile.TemporaryDirectory() as t:
            ws, home = Path(t) / "ws", Path(t) / "cursorhome"
            ws.mkdir(), home.mkdir()
            with patch.object(job_tools, "CURSOR_HOME", home):
                job_tools.cursor_prepare(ws, ["local-torch"], "audit")()
            self.assertFalse((ws / ".cursor").exists())
        for agent in job_tools.OPENCODE_FAMILY:
            if agent in ("anthropic", "openrouter"):
                continue
            cfg = json.loads(ex.agent_env(agent, "audit", [], {"agent": agent, "job_tools": ["local-torch"]})["OPENCODE_CONFIG_CONTENT"])
            self.assertNotIn("mcp", cfg, agent)


class Wrapper(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.lock = Path(self.t.name) / "gpu.lock"
        self.p = [patch.object(local_mm, "LOCK", self.lock)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.t.cleanup()

    def test_one_call_in_the_venv_offline(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, env=kw["env"])
            self.assertTrue(self.lock.exists())             # the GPU lock is held during the call
            return subprocess.CompletedProcess(cmd, 0, stdout="noise\nANSWER:" + json.dumps("Счёт № 4817") + "\n", stderr="")
        with patch.object(local_mm, "free_vram_gb", return_value=11.0), patch.object(local_torch.subprocess, "run", fake_run):
            self.assertEqual(local_torch.call(ns()), "Счёт № 4817")
        self.assertEqual(seen["cmd"][0], str(local_torch.VENV5))
        self.assertEqual(seen["cmd"][2], "--_inner")
        self.assertEqual(json.loads(seen["cmd"][3])["model"], "florence2-large")
        self.assertEqual(seen["env"]["HF_HUB_OFFLINE"], "1")
        self.assertTrue(seen["env"]["HF_HOME"].endswith("cand-florence2-large"))
        self.assertFalse(self.lock.exists())                # released after

    def test_ouro_runs_in_the_transformers_4_venv(self):
        self.assertEqual(local_torch.python_for("ouro-2.6b"), local_torch.VENV4)
        self.assertEqual(local_torch.python_for("pythia-2.8b"), local_torch.VENV5)

    def test_gpu_busy(self):
        with patch.object(local_mm, "free_vram_gb", return_value=2.0), \
                patch.object(local_torch.subprocess, "run", side_effect=AssertionError("must not start")):
            with self.assertRaises(SystemExit) as cm:
                local_torch.call(ns(model="gemma3n-e2b"))
        self.assertTrue(str(cm.exception.code).startswith("GPU_BUSY: 2.0 GB VRAM free, gemma3n-e2b needs ~11.1 GB"))
        self.assertFalse(self.lock.exists())

    def test_busy_when_another_call_holds_the_lock(self):
        self.lock.write_text("", encoding="utf-8")
        with patch.object(local_torch.time, "sleep"), patch.object(local_mm, "free_vram_gb", return_value=11.0):
            with self.assertRaises(SystemExit) as cm:
                local_torch.call(ns())
        self.assertIn("BUSY", str(cm.exception.code))

    def test_failed_model_reports_stderr(self):
        fake = subprocess.CompletedProcess([], 1, stdout="", stderr="CUDA out of memory")
        with patch.object(local_mm, "free_vram_gb", return_value=11.0), patch.object(local_torch.subprocess, "run", return_value=fake):
            with self.assertRaises(SystemExit) as cm:
                local_torch.call(ns())
        self.assertIn("CUDA out of memory", str(cm.exception.code))

    def test_every_model_has_a_known_kind_and_vram(self):
        for name, m in local_torch.M.items():
            self.assertIn(m["kind"], {"text", "rwkv", "florence", "gemma3n", "pplx", "pleias"}, name)
            self.assertGreater(m["gb"], 0, name)
            self.assertTrue(m["use"], name)


if __name__ == "__main__":
    unittest.main()
