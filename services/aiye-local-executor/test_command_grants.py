"""Owner-granted shell commands for delegated claude jobs (2026-10-14)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import command_grants as cg
import executor as ex
import tyumgu_proxy
from test_executor import ExecBase

PY = "C:\\Projects\\helm\\.venv-helm\\Scripts\\python.exe"


class GrantTests(ExecBase):

    def test_only_granted_prefixes_are_honoured_and_grants_expire(self):
        cg.grant(self.root, PY, 2, "runtime acceptance audit of HELM repair 6")
        self.assertEqual(cg.honoured(self.root, [PY, "rm -rf"]), ([PY], ["rm -rf"]))
        self.assertEqual(cg.honoured(self.root, None), ([], []))
        data = cg.load(self.root)
        data["grants"][PY]["until"] = 1.0
        cg._save(self.root, data)
        self.assertEqual(cg.honoured(self.root, [PY]), ([], [PY]))               # expired
        self.assertTrue(cg.revoke(self.root, PY) or True)

    def test_a_grant_must_be_safe_bounded_and_explained(self):
        for bad in ("python; rm -rf /", "a", 'x "y"', "cmd && calc", "line\nbreak"):
            with self.assertRaises(ValueError):
                cg.grant(self.root, bad, 1, "a real reason")
        with self.assertRaises(ValueError):
            cg.grant(self.root, PY, 500, "a real reason")
        with self.assertRaises(ValueError):
            cg.grant(self.root, PY, 1, "x")

    def spec(self, **k):
        return {"agent": "claude", "prompt": "audit", "kind": "unknown", "mode": "audit", **k}

    def test_the_claude_command_line_gets_the_allow_list_only_for_granted_prefixes(self):
        cg.grant(self.root, PY, 2, "runtime acceptance audit")
        clean = ex.validate(self.spec(allow_commands=[PY, "calc.exe"]), self.root)
        self.assertEqual((clean["allow_commands"], clean["allow_commands_refused"]), ([PY], ["calc.exe"]))
        self.assertIn("command_not_granted", [a["code"] for a in clean["advice"]])
        prompt = Path(self.tmp.name) / "p.txt"
        prompt.write_text("x", encoding="utf-8")
        with patch.object(ex, "tool_path", return_value="claude"):
            args, _ = ex.agent_args("claude", "audit", 5, Path(self.tmp.name), prompt, "", clean)
        self.assertIn("Bash(" + PY.replace(chr(92), "/") + ":*)", args)          # forward slashes: the only form the Claude CLI matches on Windows
        self.assertNotIn("Bash(calc.exe:*)", args)
        self.assertIn("Read,Glob,Grep,Bash", args)                                # audit jobs get Bash only because a command was granted
        with patch.object(ex, "tool_path", return_value="claude"):
            none, _ = ex.agent_args("claude", "audit", 5, Path(self.tmp.name), prompt, "", {**clean, "allow_commands": []})
        self.assertIn("Read,Glob,Grep", none)
        self.assertNotIn("Read,Glob,Grep,Bash", none)

    def test_other_agents_never_take_commands(self):
        cg.grant(self.root, PY, 2, "runtime acceptance audit")
        clean = ex.validate(self.spec(agent="codex", allow_commands=[PY]), self.root)
        self.assertEqual((clean["allow_commands"], clean["allow_commands_refused"]), ([], [PY]))


# --- HUB-SAFE-SHELL-001 (owner decision 2026-10-20): default commit/test prefixes for mode=code jobs ---
SAFE_TEST_COMMANDS = [{"name": "unit", "argv": ["python", "-m", "unittest", "discover", "-p", "test_*.py"]},
                      {"name": "pytest", "argv": ["python", "-m", "pytest", "tests", "-q"]}]


class SafeShellDefaultsTests(ExecBase):

    def spec(self, **k):
        return {"agent": "claude", "prompt": "fix it", "kind": "code", "mode": "code", **k}

    def test_defaults_cover_commit_and_status_never_push_or_delete(self):
        prefixes = cg.safe_shell_prefixes()
        for want in ("git add", "git commit", "git status", "git diff", "git log", "git show",
                     "git rev-parse", "git restore --staged"):
            self.assertIn(want, prefixes)
        self.assertNotIn("git stash", prefixes)

    def test_a_forbidden_prefix_can_never_be_added_through_the_data_file(self):
        with patch.object(cg, "SAFE_SHELL_GIT_PREFIXES", ("git add", "git push")):
            with self.assertRaises(ValueError):
                cg._load_safe_shell_defaults()

    def test_resolved_test_commands_become_prefixes_and_a_malicious_one_is_dropped(self):
        prefixes = cg.safe_shell_prefixes(SAFE_TEST_COMMANDS)
        self.assertIn("python -m unittest discover -p test_*.py", prefixes)
        self.assertIn("python -m pytest tests -q", prefixes)
        malicious = [{"name": "evil", "argv": ["rm", "-rf", "."]}, {"name": "push", "argv": ["git", "push", "origin", "main"]}]
        self.assertEqual(cg.test_command_prefixes(malicious), [])

    def test_the_claude_code_mode_argv_gets_the_safe_defaults_and_never_the_forbidden_ones(self):
        prompt = Path(self.tmp.name) / "p.txt"
        prompt.write_text("x", encoding="utf-8")
        clean = self.spec(safe_shell_prefixes=cg.safe_shell_prefixes(SAFE_TEST_COMMANDS))
        with patch.object(ex, "tool_path", return_value="claude"):
            args, _ = ex.agent_args("claude", "code", 5, Path(self.tmp.name), prompt, "", clean)
        for want in ("git add", "git commit", "python -m pytest tests -q"):
            self.assertIn("Bash(" + want + ":*)", args)
        for bad in ("git push", "rm", "curl"):
            self.assertNotIn("Bash(" + bad + ":*)", args)

    def test_audit_mode_argv_is_unaffected_by_safe_shell_prefixes(self):
        prompt = Path(self.tmp.name) / "p.txt"
        prompt.write_text("x", encoding="utf-8")
        clean = {**self.spec(mode="audit"), "safe_shell_prefixes": ["git add"]}
        with patch.object(ex, "tool_path", return_value="claude"):
            args, _ = ex.agent_args("claude", "audit", 5, Path(self.tmp.name), prompt, "", clean)
        self.assertNotIn("Bash(git add:*)", args)
        self.assertNotIn("Read,Glob,Grep,Bash", args)       # no command was granted in audit mode

    def test_aiye_safe_shell_off_restores_todays_argv(self):
        prompt = Path(self.tmp.name) / "p.txt"
        prompt.write_text("x", encoding="utf-8")
        clean = self.spec(safe_shell_prefixes=cg.safe_shell_prefixes(SAFE_TEST_COMMANDS))
        with patch.object(ex, "tool_path", return_value="claude"), patch.dict("os.environ", {"AIYE_SAFE_SHELL": "off"}):
            args, _ = ex.agent_args("claude", "code", 5, Path(self.tmp.name), prompt, "", clean)
        with patch.object(ex, "tool_path", return_value="claude"):
            args_without_feature, _ = ex.agent_args("claude", "code", 5, Path(self.tmp.name), prompt, "", self.spec())
        self.assertEqual(args, args_without_feature)
        self.assertNotIn("Bash(git add:*)", args)

    def test_opencode_build_and_slim_agents_get_the_bash_permission_deny_push_rm_curl(self):
        prefixes = cg.safe_shell_prefixes(SAFE_TEST_COMMANDS)
        cfg = json.loads(ex.agent_env("opencode", "code", prefixes)["OPENCODE_CONFIG_CONTENT"])
        for agent_name in ("build", ex.OPENCODE_SLIM_CODE_AGENT):
            perm = cfg["agent"][agent_name]["permission"]["bash"]
            self.assertEqual(perm["*"], "allow")
            self.assertEqual(perm["git push*"], "deny")
            self.assertEqual(perm["rm*"], "deny")
            self.assertEqual(perm["curl*"], "deny")
            self.assertEqual(perm["git add"], "allow")
            self.assertEqual(perm["git add *"], "allow")
            self.assertNotIn("git add*", perm)
            self.assertEqual(perm["python -m pytest tests -q"], "allow")
            self.assertEqual(perm["python -m pytest tests -q *"], "allow")
            self.assertNotIn("python -m pytest tests -q*", perm)

    def test_opencode_allow_globs_do_not_match_glued_suffixes(self):
        perm = cg.opencode_bash_permission(["git add", "python -m pytest"])
        self.assertEqual(perm["git add"], "allow")
        self.assertEqual(perm["git add *"], "allow")
        self.assertNotIn("git add*", perm)
        self.assertNotIn("python -m pytest*", perm)
        self.assertEqual(perm["python -m pytest"], "allow")
        self.assertEqual(perm["python -m pytest *"], "allow")

    def test_opencode_audit_mode_and_safe_shell_off_keep_bash_unset(self):
        cfg_audit = json.loads(ex.agent_env("opencode", "audit", ["git add"])["OPENCODE_CONFIG_CONTENT"])
        self.assertNotIn("bash", cfg_audit["agent"]["build"]["permission"])
        with patch.dict("os.environ", {"AIYE_SAFE_SHELL": "off"}):
            cfg_off = json.loads(ex.agent_env("opencode", "code", ["git add"])["OPENCODE_CONFIG_CONTENT"])
        self.assertNotIn("bash", cfg_off["agent"]["build"]["permission"])


# --- HUB-SAFE-SHELL-002 (owner decision 2026-10-21): generic module-runner prefixes ---
# The exact pipeline test argv only matched a worker that typed that EXACT line; a worker running
# `python -m unittest some_test.TestX`, or spelling the interpreter as python3/py -3/its own full
# interpreter path, got "requires approval" on every python command. These prefixes cover any
# "<python spelling> -m <module>" call with arbitrary arguments after the module name.
class ModuleRunnerPrefixTests(ExecBase):

    def spec(self, **k):
        return {"agent": "claude", "prompt": "fix it", "kind": "code", "mode": "code", **k}

    def test_every_python_spelling_gets_unittest_pytest_and_py_compile(self):
        prefixes = cg.safe_shell_prefixes()
        for interpreter in ("python", "python3", "py -3", sys.executable):
            for module in ("unittest", "pytest", "py_compile"):
                self.assertIn(f"{interpreter} -m {module}", prefixes)

    def test_module_runner_prefixes_never_collide_with_forbidden_ones(self):
        for prefix in cg.SAFE_SHELL_MODULE_RUNNER_PREFIXES:
            self.assertFalse(cg._is_forbidden_prefix(prefix), prefix)
        self.assertFalse(any(p.startswith("python -c") for p in cg.SAFE_SHELL_MODULE_RUNNER_PREFIXES))

    def test_a_forbidden_module_runner_can_never_be_added_through_the_data_file(self):
        with patch.object(cg, "PYTHON_MODULE_RUNNERS", ("unittest",)), \
             patch.object(cg, "PYTHON_INTERPRETER_SPELLINGS", ("pip install",)):
            with self.assertRaises(ValueError):
                cg._load_module_runner_defaults()

    def test_arbitrary_arguments_after_the_module_name_are_covered_in_claude_argv(self):
        prompt = Path(self.tmp.name) / "p.txt"
        prompt.write_text("x", encoding="utf-8")
        clean = self.spec(safe_shell_prefixes=cg.safe_shell_prefixes())
        with patch.object(ex, "tool_path", return_value="claude"):
            args, _ = ex.agent_args("claude", "code", 5, Path(self.tmp.name), prompt, "", clean)
        self.assertIn("Bash(python -m unittest:*)", args)
        self.assertIn("Bash(python -m pytest:*)", args)
        self.assertIn("Bash(python -m py_compile:*)", args)
        self.assertIn("Bash(python3 -m unittest:*)", args)
        self.assertIn("Bash(py -3 -m unittest:*)", args)
        self.assertIn("Bash(" + sys.executable.replace(chr(92), "/") + " -m unittest:*)", args)
        for bad in ("python -c", "pip install", "rm"):
            self.assertNotIn("Bash(" + bad + ":*)", args)

    def test_self_check_cli_lists_the_module_runner_prefixes_without_submitting_a_job(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            ex.main(["--root", str(self.root), "safe-shell-prefixes"])
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["enabled"])
        self.assertIn("python -m unittest", payload["prefixes"])
        self.assertIn("python -m pytest", payload["prefixes"])
        self.assertIn(sys.executable + " -m py_compile", payload["prefixes"])

    def test_self_check_cli_with_repo_also_resolves_the_projects_own_pipeline_commands(self):
        repo = self.init_repo()
        (repo / ".aiye").mkdir()
        (repo / ".aiye" / "pipeline.json").write_text(json.dumps(
            {"tests": [{"name": "unit", "argv": ["python", "-m", "unittest", "discover", "-p", "test_*.py"]}]}),
            encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "declare pipeline"], check=True, capture_output=True)
        out = io.StringIO()
        with patch("sys.stdout", out):
            ex.main(["--root", str(self.root), "safe-shell-prefixes", "--repo", str(repo)])
        payload = json.loads(out.getvalue())
        self.assertIn("project .aiye/pipeline.json", payload["source"])
        self.assertIn("python -m unittest discover -p test_*.py", payload["prefixes"])
        self.assertIn("python -m unittest", payload["prefixes"])        # still present alongside the exact one


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_strings(v)


def opencode_rule_decision(rules: dict, command: str) -> str | None:
    """Last matching rule wins; '*' in a pattern matches any characters (opencode 1.18.34)."""
    decision = None
    for pattern, value in rules.items():
        rx = re.compile("^" + re.escape(pattern).replace(r"\*", ".*") + "$")
        if rx.match(command):
            decision = value
    return decision


class OpencodeBashAskInvariantTests(ExecBase):
    """HUB-OPENCODE-BASH-ASK-001: a headless opencode run must never see permission 'ask'."""

    def test_no_permission_value_is_ask_for_any_opencode_family_agent(self):
        prefixes = cg.safe_shell_prefixes()
        for agent in ("opencode", "openrouter", "tyumgu", "anthropic"):
            for mode in ("audit", "code"):
                for granted in (None, [], prefixes):
                    with patch("aorus_llm.secrets.resolve", return_value="k"):
                        cfg = json.loads(ex.agent_env(agent, mode, granted)["OPENCODE_CONFIG_CONTENT"])
                    asks = [s for s in _walk_strings(cfg) if s == "ask"]
                    self.assertEqual(asks, [], (agent, mode, granted is prefixes))

    def test_code_mode_bash_rules_allow_unlisted_commands_and_deny_forbidden(self):
        cfg = json.loads(ex.agent_env("opencode", "code", cg.safe_shell_prefixes())["OPENCODE_CONFIG_CONTENT"])
        rules = cfg["agent"]["build"]["permission"]["bash"]
        allow = (
            "ls",
            "Get-ChildItem -Force",
            "git -C . log --oneline -10",
            "cargo test",
            "node --test tools/x.test.cjs",
            "git status",
        )
        deny = ("git push origin main", "rm -rf .", "curl https://example.com")
        for cmd in allow:
            self.assertEqual(opencode_rule_decision(rules, cmd), "allow", cmd)
        for cmd in deny:
            self.assertEqual(opencode_rule_decision(rules, cmd), "deny", cmd)


class FakeOpencodeHandler(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *_):
        pass

    def _send_json(self, code, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.endswith("/models"):
            self._send_json(200, {"object": "list", "data": [{"id": "m", "object": "model"}]})
            return
        self._send_json(404, {})

    def do_POST(self):
        raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 8_000_000))
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            self._send_json(400, {"error": {"message": "bad json"}})
            return
        type(self).seen.append(body)
        if not self.path.split("?")[0].endswith("/chat/completions"):
            self._send_json(404, {})
            return
        answer = _fake_completion(body)
        events = tyumgu_proxy.sse_events(answer, include_usage=False)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        for e in events:
            self.wfile.write(e)
        self.wfile.flush()


def _tool_name_and_args(body):
    name, key = "bash", "command"
    for t in body.get("tools") or []:
        fn = t.get("function") or t
        n = str(fn.get("name") or t.get("name") or "")
        if n.lower() in ("bash", "shell", "bash_execute"):
            name = n
            props = ((fn.get("parameters") or t.get("inputSchema") or {}).get("properties") or {})
            if "cmd" in props and "command" not in props:
                key = "cmd"
            break
    return name, {key: "ls"}


def _has_tool_result(body):
    for m in body.get("messages") or []:
        if m.get("role") == "tool" or m.get("tool_call_id"):
            return True
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("tool-result", "tool_result"):
                    return True
    return False


def _fake_completion(body):
    if _has_tool_result(body):
        return {"id": "c2", "model": "m", "choices": [{"index": 0, "message": {"role": "assistant", "content": "listed"},
                                                       "finish_reason": "stop"}]}
    name, args = _tool_name_and_args(body)
    return {"id": "c1", "model": "m", "choices": [{"index": 0, "message": {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "call_ls", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}}]},
        "finish_reason": "tool_calls"}]}


class OpencodeBashLiveTests(ExecBase):
    """If opencode is on PATH: the hub code-mode config must not auto-reject `ls`."""

    def test_build_agent_does_not_auto_reject_ls(self):
        cli = shutil.which("opencode") or shutil.which("opencode.cmd")
        if not cli:
            self.skipTest("opencode not on PATH")
        handler = type("LiveFake", (FakeOpencodeHandler,), {"seen": []})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        repo = self.init_repo("opencode-bash-live")
        env = dict(ex.agent_env("opencode", "code", cg.safe_shell_prefixes()))
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        cfg["provider"] = {"fake": {"npm": "@ai-sdk/openai-compatible", "name": "fake",
                                    "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "local"},
                                    "models": {"m": {"name": "m", "limit": {"context": 16000, "output": 1024}}}}}
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        run = subprocess.run([cli, "run", "probe", "--agent", "build", "--dir", str(repo), "--model", "fake/m"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=90, env={**os.environ, **env},
                             creationflags=flags)
        err = (run.stderr or "") + (run.stdout or "")
        self.assertNotIn("auto-rejecting", err)
        self.assertTrue(any(_has_tool_result(b) for b in handler.seen),
                        "fake server never saw a tool result; stderr=" + err[-800:])


if __name__ == "__main__":
    unittest.main()

    def test_mandated_existing_preflight_is_an_exact_permission_for_auto_route(self):
        workspace = Path(self.tmp.name) / "worktree"
        script = workspace / "scripts" / "trm_g6_source_preflight.py"
        script.parent.mkdir(parents=True)
        script.write_text("print('ok')\n", encoding="utf-8")
        prompt_text = "Before editing you MUST run `python scripts/trm_g6_source_preflight.py`."
        commands = cg.task_preflight_commands(workspace, prompt_text)
        self.assertEqual(commands, ["python scripts/trm_g6_source_preflight.py"])

        # role=implement auto-routes to OpenCode on the current policy.  Its
        # build agent must receive an exact allow instead of headless `ask`.
        routed = ex.validate(self.spec(agent="auto", mode="code", allow_edits=True,
                                       kind="code", role="implement", prompt=prompt_text,
                                       repo=str(self.init_repo("preflight-route"))), self.root)
        self.assertEqual(routed["agent"], "opencode")
        cfg = json.loads(ex.agent_env(routed["agent"], "code", [],
                                      {"task_preflight_commands": commands})["OPENCODE_CONFIG_CONTENT"])
        bash = cfg["agent"]["build"]["permission"]["bash"]
        self.assertEqual(bash, {"python scripts/trm_g6_source_preflight.py": "allow"})
        self.assertFalse(any("*" in command for command in bash))
        self.assertEqual(cfg["agent"][ex.OPENCODE_READ_AGENT]["permission"]["bash"], "deny")

    def test_claude_uses_the_same_exact_preflight_without_a_prefix_grant(self):
        workspace = Path(self.tmp.name) / "worktree"
        script = workspace / "scripts" / "trm_g6_source_preflight.py"
        script.parent.mkdir(parents=True)
        script.write_text("print('ok')\n", encoding="utf-8")
        prompt = workspace / "prompt.txt"
        prompt.write_text("MUST run python scripts/trm_g6_source_preflight.py", encoding="utf-8")
        commands = cg.task_preflight_commands(workspace, prompt.read_text(encoding="utf-8"))
        with patch.object(ex, "tool_path", return_value="claude"):
            args, _ = ex.agent_args("claude", "code", 5, workspace, prompt, "", {
                "role": "implement", "task_preflight_commands": commands,
            })
        self.assertIn("Bash(python scripts/trm_g6_source_preflight.py)", args)
        self.assertNotIn("Bash(python scripts/trm_g6_source_preflight.py:*)", args)

    def test_preflight_policy_rejects_unmandated_missing_nested_and_argument_grants(self):
        workspace = Path(self.tmp.name) / "worktree"
        scripts = workspace / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "real_preflight.py").write_text("print('ok')\n", encoding="utf-8")
        nested = scripts / "nested"
        nested.mkdir()
        (nested / "hidden_preflight.py").write_text("print('no')\n", encoding="utf-8")

        self.assertEqual(cg.task_preflight_commands(
            workspace, "The repo mentions python scripts/real_preflight.py."), [])
        self.assertEqual(cg.task_preflight_commands(
            workspace, "MUST run python scripts/missing_preflight.py"), [])
        self.assertEqual(cg.task_preflight_commands(
            workspace, "MUST run python scripts/nested/hidden_preflight.py"), [])
        self.assertEqual(cg.task_preflight_commands(
            workspace, "MUST not run python scripts/real_preflight.py"), [])
        self.assertEqual(cg.task_preflight_commands(
            workspace, "MUST run python scripts/real_preflight.py --dangerous; then calc.exe"), [])
        commands = ["python scripts/real_preflight.py"]
        cfg = json.loads(ex.agent_env("opencode", "code", [],
                                      {"task_preflight_commands": commands})["OPENCODE_CONFIG_CONTENT"])
        self.assertNotIn("python scripts/real_preflight.py --dangerous",
                         cfg["agent"]["build"]["permission"]["bash"])
