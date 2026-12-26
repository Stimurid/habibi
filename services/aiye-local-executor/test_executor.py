"""Offline contract tests for the AORUS AIYE executor."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex


class JsonWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_retries_transient_windows_replace_lock(self):
        path = self.root / "supervisor.json"
        real_replace = os.replace
        calls = 0

        def briefly_locked(source, destination):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise PermissionError(5, "destination is briefly locked")
            return real_replace(source, destination)

        with mock.patch.object(ex.os, "replace", side_effect=briefly_locked), mock.patch.object(ex.time, "sleep") as sleep:
            ex.json_write(path, {"status": "RUNNING"})

        self.assertEqual({"status": "RUNNING"}, ex.json_read(path))
        self.assertEqual(3, calls)
        self.assertEqual(2, sleep.call_count)
        self.assertEqual([], list(self.root.glob("*.tmp")))

    def test_permanent_replace_lock_is_raised_and_temp_is_removed(self):
        path = self.root / "supervisor.json"
        with mock.patch.object(ex.os, "replace", side_effect=PermissionError(5, "still locked")), \
                mock.patch.object(ex.time, "sleep"):
            with self.assertRaises(PermissionError):
                ex.json_write(path, {"status": "RUNNING"})

        self.assertFalse(path.exists())
        self.assertEqual([], list(self.root.glob("*.tmp")))


def isolate_budget(test: unittest.TestCase, root: Path, *, seed: bool = True) -> None:
    """Keep budget assessments and transcript scans inside this test's scratch root."""
    for obj, name, value in (
        (ex.budget, "BUDGET_DIR", root / "budget"),
        (ex.collectors, "CLAUDE_PROJECTS", root / "no-claude"),
        (ex.collectors, "CODEX_SESSIONS", root / "no-codex"),
    ):
        p = patch.object(obj, name, value)
        p.start()
        test.addCleanup(p.stop)
    # Tests exercising missing observations opt out of this healthy baseline.
    if seed:
        for provider, config in ex.budget.WINDOWS.items():
            ex.budget.record_observation(provider, 0.1, config["windows"][0], None, "test fixture")


class ExecBase(unittest.TestCase):
    """Shared fixtures only; the test classes below hold the tests."""

    def setUp(self):
        test_support.use_git_identity(self)    # fixtures commit in throwaway repos: no global git identity needed
        spawn_env = patch.dict(os.environ, {"AIYE_EXEC_JOB_ID": ""})
        spawn_env.start()
        self.addCleanup(spawn_env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ex.root_init(self.root)
        self.projects = Path(self.tmp.name) / "projects"
        self.projects.mkdir()
        self._saved_projects = ex.ecology_preflight.PROJECTS_ROOT
        ex.ecology_preflight.PROJECTS_ROOT = self.projects
        isolate_budget(self, self.root, seed=getattr(self, "seed_budget", True))
        # scheduling tests must not depend on how much RAM the machine has right now
        self._mem = patch.object(ex, "memory_status", return_value={"free_gb": 16.0, "commit_free_gb": 50.0})
        self._mem.start()
        # owner gates (tyumgu...) are closed by default in tests and never read the real state file of the machine
        from aorus_llm import gates as _gates
        self._gates = patch.object(_gates, "GATES_FILE", self.root / "provider-gates.json")
        self._gates.start()
        # the TyumGU queue-stats read is a live call to the university server: tests never touch it, so it comes
        # back "unknown" (same honest default a real network failure would give) instead of a real connection attempt
        self._tyumgu_queue = patch.object(ex.tyumgu_queue, "stats", return_value=dict(ex.tyumgu_queue.UNKNOWN))
        self._tyumgu_queue.start()

    def tearDown(self):
        self._tyumgu_queue.stop()
        self._gates.stop()
        self._mem.stop()
        ex.ecology_preflight.PROJECTS_ROOT = self._saved_projects
        self.tmp.cleanup()

    def init_repo(self, name: str = "exec-test-repo") -> Path:
        import subprocess
        repo = self.projects / name
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
        (repo / "AGENTS.md").write_text(f"# {name}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "AGENTS.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        return repo

    def spec(self, **changes):
        base = {
            "agent": "claude", "mode": "audit",
            "prompt": "Reply with the word CHECK.",
            "max_seconds": 50, "max_turns": 1, "client": "TEST",
        }
        base.update(changes)
        return base

    def readiness(self, **providers):
        ex.json_write(self.root / "provider-readiness.json",
                      {"providers": {k: {"auth": v} for k, v in providers.items()}})


class ExecutorTests(ExecBase):
    def test_validate_preserves_review_rework_fix_lineage(self):
        clean = ex.validate(self.spec(agent="claude", mode="code", allow_edits=True,
                                      repo=str(self.init_repo()), review_rework_fix=True))
        self.assertIs(clean["review_rework_fix"], True)

    def test_provider_modes_and_duration_bounds(self):
        for agent in ex.PROVIDERS:
            extra = ({"role": "classify", "kind": "classification", "direct": True}
                     if agent == "mai" else {"role": "analyze"})
            self.assertEqual(ex.validate(self.spec(agent=agent, **extra))["agent"], agent)
        with self.assertRaisesRegex(ValueError, "agent"):
            ex.validate(self.spec(agent="arbitrary-shell"))
        with self.assertRaisesRegex(ValueError, "allow_edits"):
            ex.validate(self.spec(mode="code"))
        repo = self.init_repo()
        self.assertTrue(ex.validate(self.spec(mode="code", allow_edits=True, repo=str(repo)))["allow_edits"])
        with self.assertRaisesRegex(ValueError, "max_seconds"):
            ex.validate(self.spec(max_seconds=86400))
        with self.assertRaisesRegex(ValueError, "max_turns"):
            ex.validate(self.spec(max_turns=0))
        with self.assertRaisesRegex(ValueError, "max_turns"):
            ex.validate(self.spec(max_turns=201))
        ex.validate(self.spec(max_turns=200))

    def test_chiron_model_policy_blocks_missing_and_disallowed_models(self):
        common = {
            "agent": "mai",
            "policy_key": "chiron-didakt",
            "role": "classify",
            "kind": "classification",
            "direct": True,
        }
        for model in (None, "", "auto", "mai/qwen3.8-flash-next",
                      "gemini-3.5-flash-lite", "microsoft/Phi-4"):
            with self.subTest(model=model):
                with self.assertRaisesRegex(ValueError, "CHIRON_MODEL_POLICY"):
                    ex.validate(self.spec(**common, model=model), self.root)

    def test_chiron_model_policy_accepts_exact_model_and_persists_scope(self):
        clean = ex.validate(self.spec(
            agent="mai",
            model="mai/qwen3.8-27b",
            policy_key=" Chiron-Didakt ",
            role="classify",
            kind="classification",
            direct=True,
        ))
        self.assertEqual(clean["model"], "mai/qwen3.8-27b")
        self.assertEqual(clean["policy_key"], "Chiron-Didakt")

    def test_chiron_model_policy_blocks_post_resolution_substitution(self):
        with mock.patch.object(
                ex, "catalog_live_model",
                return_value=("mai/qwen3.8-flash-next",
                              {"from": "mai/qwen3.8-27b",
                               "to": "mai/qwen3.8-flash-next"})):
            with self.assertRaisesRegex(
                    ValueError, "EFFECTIVE_MODEL_MISMATCH"):
                ex.validate(self.spec(
                    agent="mai",
                    model="mai/qwen3.8-27b",
                    policy_key="chiron-didakt",
                    role="classify",
                    kind="classification",
                    direct=True,
                ))

    def test_chiron_model_policy_does_not_change_other_projects(self):
        clean = ex.validate(self.spec(
            agent="mai",
            model="mai/qwen3.8-flash-next",
            policy_key="other-project",
            role="classify",
            kind="classification",
            direct=True,
        ))
        self.assertEqual(clean["model"], "mai/qwen3.8-flash-next")

    def test_submit_records_prompt_hash_and_durable_queue(self):
        jid = ex.submit(self.root, self.spec())
        folder = ex.job_dir(self.root, jid)
        self.assertTrue((folder / "spec.json").exists())
        self.assertEqual(ex.job_status(self.root, jid)["state"], "QUEUED")
        self.assertEqual((folder / "prompt.txt").read_text(encoding="utf-8"),
                         "Reply with the word CHECK.")
        self.assertIn("prompt_sha256", ex.json_read(folder / "spec.json"))
        self.assertIn(jid, (self.root / "logs" / "events.jsonl").read_text(encoding="utf-8"))

    def test_reject_invalid_ids(self):
        for invalid in ("../daemon", "jx-../../../something", "A", "jx-123"):
            with self.assertRaises(ValueError):
                ex.job_dir(self.root, invalid)

    def test_no_repo_workspace_stays_inside_job(self):
        jid = ex.submit(self.root, self.spec())
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        path, branch = ex.create_worktree(self.root, jid, spec)
        self.assertEqual(branch, "")
        self.assertEqual(path, ex.job_dir(self.root, jid) / "workspace")
        self.assertTrue(path.is_dir())

    def test_kimi_command_is_constant_and_audit_gets_a_read_only_profile(self):
        jid = ex.submit(self.root, self.spec())
        prompt = ex.job_dir(self.root, jid) / "prompt.txt"
        workspace = ex.job_dir(self.root, jid) / "workspace"
        workspace.mkdir()
        with mock.patch.object(ex, "tool_path", return_value="kimi.cmd"):
            audit, _ = ex.agent_args("kimi", "audit", 1, workspace, prompt, "kimi-code/k3", None)
            code, _ = ex.agent_args("kimi", "code", 1, workspace, prompt, "kimi-code/kimi-for-coding", None)
        self.assertEqual(audit[:2], ["kimi.cmd", "-p"])
        self.assertNotIn("Reply with the word CHECK.", " ".join(audit))             # the task body stays in the handoff file
        self.assertIn("--agent-file", audit)
        profile = Path(audit[audit.index("--agent-file") + 1])
        self.assertEqual(profile.parent, prompt.parent)                              # never inside the audited workspace
        self.assertIn("disallowedTools:", profile.read_text(encoding="utf-8"))
        self.assertEqual(audit[audit.index("-m") + 1], "kimi-code/k3")
        self.assertNotIn("--agent-file", code)
        self.assertEqual(code[code.index("-m") + 1], "kimi-code/kimi-for-coding")

    def test_agent_commands_never_contain_full_prompt(self):
        jid = ex.submit(self.root, self.spec())
        prompt = ex.job_dir(self.root, jid) / "prompt.txt"
        workspace = ex.job_dir(self.root, jid) / "workspace"
        workspace.mkdir()
        for agent in ex.PROVIDERS:
            spec = {"kind": "classification", "direct": True, "mode": "audit"} if agent == "mai" else None
            try:
                args, data = ex.agent_args(agent, "audit", 1, workspace, prompt, "", spec)
            except RuntimeError:
                continue
            except ValueError as exc:
                if "MAI_DIRECT_ONLY" in str(exc):
                    continue
                raise
            self.assertNotIn("Reply with the word CHECK.", " ".join(args))
            self.assertTrue(data or (workspace / "AIYE_EXECUTOR_TASK.md").exists())
            self.assertFalse(any("dangerously" in x or "--yolo" in x for x in args))
            self.assertTrue("plan" in args or "read-only" in args or ("--mode" in args and "ask" in args)
                            or "--agent-file" in args or ("--mode" in args and "audit" in args)   # agy: agy_run.py --mode audit
                            or ex.OPENCODE_REVIEW_AGENT in args or ex.OPENCODE_READ_AGENT in args
                            or any(str(x).endswith("direct_run.py") for x in args))    # opencode: the hub's read-only agents (edit/task denied; no bash without a repo, see test_acceptance_gates); MAI stays on direct_run
            if agent == "opencode":
                self.assertEqual(args[-2], "--file")
            if agent == "mai":
                # HUB-MAI-EXPAND-001: a small code unit goes to mai_agent.py, never opencode; switched off it is refused
                mai_args, _ = ex.agent_args(agent, "code", 1, workspace, prompt, "")
                self.assertTrue(str(mai_args[1]).endswith("mai_agent.py"), mai_args)
                with mock.patch.dict(os.environ, {"AIYE_MAI_MINIAGENT": "off"}), \
                        mock.patch.object(ex, "tool_path", return_value=r"C:\fake\opencode.cmd"):   # owner 2026-12-20: opencode, not refused
                    oc, _ = ex.agent_args(agent, "code", 1, workspace, prompt, "")
                self.assertEqual(oc[0], r"C:\fake\opencode.cmd")
                continue
            code_args, _ = ex.agent_args(agent, "code", 1, workspace, prompt, "")
            if agent == "cursor":
                self.assertNotIn("--mode", code_args)

    def test_code_mode_requires_opt_in_in_record(self):
        repo = self.init_repo()
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo)))
        self.assertTrue(ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["allow_edits"])
        with self.assertRaisesRegex(ValueError, "invalid git ref"):
            ex.validate(self.spec(ref="--help", repo=str(repo)))
        with self.assertRaisesRegex(ValueError, "invalid git ref"):
            ex.validate(self.spec(ref="foo..bar", repo=str(repo)))

    def test_cancel_queued_without_agent_launch(self):
        jid = ex.submit(self.root, self.spec())
        (ex.job_dir(self.root, jid) / "cancel.request").write_text("now")
        ex.execute(self.root, jid)
        self.assertEqual(ex.job_status(self.root, jid)["state"], "CANCELLED")
        self.assertFalse((ex.job_dir(self.root, jid) / "receipt.json").exists())

    def test_wall_clock_timeout_kills_own_child_tree(self):
        from unittest.mock import patch
        jid = ex.submit(self.root, self.spec())
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        spec["max_seconds"] = 1   # internal test only; public contract minimum stays 20.
        ex.json_write(folder / "spec.json", spec)
        dummy = [sys.executable, "-c", "import time; time.sleep(60)"]
        with patch.object(ex, "agent_args", return_value=(dummy, None)):
            ex.execute(self.root, jid)
        self.assertEqual(ex.job_status(self.root, jid)["state"], "TIMED_OUT")
        self.assertEqual(ex.json_read(folder / "receipt.json")["state"], "TIMED_OUT")

    def test_auto_routes_by_kind_and_records_decision(self):
        clean = ex.validate(self.spec(agent="auto", kind="code"), self.root)
        # routing_rules.json: cursor composer-2.5 leads code rules since 2026-10-26; the cursor coding floor then lifts it to `auto`.
        self.assertEqual((clean["agent"], clean["model"]), ("cursor", "auto"))
        self.assertEqual(clean["routing"]["rule"], "code_default")
        fast = ex.validate(self.spec(agent="auto", kind="code", fast_path=True), self.root)
        self.assertEqual(fast["agent"], "cursor")
        self.assertIsNone(ex.validate(self.spec(), self.root)["routing"])

    def test_auto_skips_providers_marked_not_ready(self):
        self.readiness(cursor="NOT_AUTHENTICATED", opencode="NO_CREDENTIALS", codex="PASS")
        clean = ex.validate(self.spec(agent="auto", kind="code"), self.root)
        # Owner 2026-10-20: claude has a share target (0.15) above codex (0.10), so with an
        # empty share window the underused Claude CLI outranks Codex among the remaining picks.
        self.assertEqual(clean["agent"], "claude")
        self.assertEqual(clean["routing"]["skipped_not_ready"], ["cursor", "opencode"])
        self.readiness(cursor="FAILED_AUTH", claude="NOT_AUTHENTICATED")
        with self.assertRaisesRegex(ValueError, "HUMAN: no usable provider"):
            ex.validate(self.spec(agent="auto", kind="reasoning", long_context=True), self.root)

    def test_auto_refuses_sensitive_explicit_model_and_unknown_kind(self):
        with self.assertRaisesRegex(ValueError, "sensitive"):
            ex.validate(self.spec(agent="auto", sensitive=True), self.root)
        with self.assertRaisesRegex(ValueError, "explicit agent"):
            ex.validate(self.spec(agent="auto", model="composer-2.5"), self.root)
        with self.assertRaisesRegex(ValueError, "kind"):
            ex.validate(self.spec(kind="embedding"), self.root)

    def test_auto_submit_writes_concrete_agent_for_old_supervisors(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code-review"))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertIn(spec["agent"], ex.PROVIDERS)
        self.assertEqual(spec["routing"]["rule"], "review_policy")  # auto reviews use the premium review route

    def test_cursor_trusts_only_its_isolated_workspace(self):
        jid = ex.submit(self.root, self.spec(agent="cursor"))
        folder = ex.job_dir(self.root, jid)
        workspace = folder / "workspace"
        workspace.mkdir()
        try:
            args, _ = ex.agent_args("cursor", "audit", 1, workspace, folder / "prompt.txt", "")
        except RuntimeError:
            self.skipTest("cursor-agent not installed")
        self.assertIn("--trust", args)
        self.assertEqual(args[args.index("--workspace") + 1], str(workspace))
        self.assertFalse({"--force", "--yolo", "-f"} & set(args))

    def test_cursor_updates_only_in_the_owners_sleep_window(self):
        from datetime import datetime
        from unittest.mock import patch
        for hour, allowed in ((4, False), (5, True), (7, True), (8, False), (13, False)):
            self.assertEqual(ex.cursor_update_allowed(datetime(2026, 10, 23, hour, 30)), allowed, hour)
        jid = ex.submit(self.root, self.spec(agent="cursor"))
        folder = ex.job_dir(self.root, jid)
        workspace = folder / "workspace"
        workspace.mkdir()
        try:
            with patch.object(ex, "cursor_update_allowed", return_value=False):
                outside, _ = ex.agent_args("cursor", "audit", 1, workspace, folder / "prompt.txt", "")
            with patch.object(ex, "cursor_update_allowed", return_value=True):
                inside, _ = ex.agent_args("cursor", "audit", 1, workspace, folder / "prompt.txt", "")
        except RuntimeError:
            self.skipTest("cursor-agent not installed")
        self.assertIn("--disable-auto-update", outside)
        self.assertNotIn("--disable-auto-update", inside)

    def test_agent_process_gets_no_console_window(self):
        from unittest.mock import patch
        seen = {}
        real_popen = ex.subprocess.Popen
        def spy(*a, **kw):
            seen["flags"] = kw.get("creationflags", 0)
            return real_popen(*a, **kw)
        jid = ex.submit(self.root, self.spec())
        dummy = [sys.executable, "-c", "pass"]
        with patch.object(ex, "agent_args", return_value=(dummy, None)), \
             patch.object(ex.subprocess, "Popen", side_effect=spy):
            ex.execute(self.root, jid)
        if ex.os.name == "nt":
            self.assertTrue(seen["flags"] & ex.subprocess.CREATE_NO_WINDOW)
        self.assertEqual(ex.job_status(self.root, jid)["state"], "SUCCEEDED")

    def test_child_env_fills_missing_user_vars_without_overriding(self):
        from unittest.mock import patch
        with patch.dict(ex.os.environ, {"PATH": "keep-me"}, clear=False):
            env = ex.child_env()
            self.assertEqual(env["PATH"], "keep-me")
            for k, v in ex.os.environ.items():
                self.assertEqual(env[k], v)

    def test_child_env_sets_codex_shell_on_windows(self):
        from unittest.mock import patch
        real = r"C:\Program Files\PowerShell\7\pwsh.exe"
        with patch.object(ex.windows_shell, "canonical_windows_shell", return_value=real):
            env = ex.child_env(agent="codex")
        if ex.os.name == "nt":
            self.assertEqual(env["CODEX_SHELL"], real)
        else:
            self.assertNotIn("CODEX_SHELL", env)

    def test_codex_agent_args_include_shell_when_supported(self):
        from unittest.mock import patch
        folder = self.root / "jx-codex-args"
        folder.mkdir()
        workspace = folder / "workspace"
        workspace.mkdir()
        (folder / "prompt.txt").write_text("hi", encoding="utf-8")
        real = r"C:\Program Files\PowerShell\7\pwsh.exe"
        with patch.object(ex, "tool_path", return_value="codex.cmd"), \
             patch.object(ex.windows_shell, "canonical_windows_shell", return_value=real), \
             patch.object(ex.windows_shell, "codex_cli_accepts_shell_flag", return_value=True):
            args, _ = ex.agent_args("codex", "code", 1, workspace, folder / "prompt.txt", "m", None)
        self.assertIn("--shell", args)
        self.assertIn(real, args)
        self.assertIn("workspace-write", args)

    def test_auto_route_bends_away_from_provider_under_pressure(self):
        self.assertEqual(ex.validate(self.spec(agent="auto", kind="code"), self.root)["agent"], "cursor")
        ex.budget.record_observation("cursor_auto", 0.9, 43200, None, "dashboard")
        routed = ex.validate(self.spec(agent="auto", kind="code"), self.root)
        self.assertNotEqual(routed["agent"], "cursor")
        self.assertEqual(routed["routing"]["budget"]["cursor_auto"]["state"], "red")

    def test_all_providers_exhausted_hands_over_to_human(self):
        for a in ("cursor", "codex"):
            ex.budget.record_limit_hit(a, "usage limit")
        with self.assertRaisesRegex(ValueError, "HUMAN"):
            ex.validate(self.spec(agent="auto", kind="structured", structured=True), self.root)

    def test_limit_refusal_marks_provider_and_retries_on_next(self):
        from unittest.mock import patch
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code"))
        first_spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        first = first_spec["agent"]
        first_key = ex.budget_key_of(first, first_spec["model"])     # cursor's cheap models draw on the cursor_auto pool
        fail = [sys.executable, "-c", "import sys; sys.stderr.write('Error: 429 Too Many Requests'); sys.exit(1)"]
        with patch.object(ex, "agent_args", return_value=(fail, None)):
            ex.execute(self.root, jid)
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertIn("429", receipt["limit_hit"])
        self.assertEqual(ex.budget.assess(first_key).state, "exhausted")
        queued = [s for s in (ex.json_read(p / "status.json") for p in (self.root / "jobs").glob("jx-*"))
                  if s["state"] == "QUEUED"]
        self.assertEqual(len(queued), 1)
        retry = ex.json_read(ex.job_dir(self.root, queued[0]["job_id"]) / "spec.json")
        self.assertNotEqual(retry["agent"], first)
        self.assertEqual((retry["attempt"], retry["retry_of"]), (2, jid))
        self.assertIn(first, retry["avoid"])

    def test_successful_job_records_usage(self):
        from unittest.mock import patch
        jid = ex.submit(self.root, self.spec(agent="codex"))
        ok = [sys.executable, "-c", "import sys; sys.stderr.write('tokens used\\n137 047'); print('done')"]
        with patch.object(ex, "agent_args", return_value=(ok, None)):
            ex.execute(self.root, jid)
        usage = [e for e in ex.budget.events("codex") if e["type"] == "usage"]
        self.assertEqual(usage[-1]["tokens"], 137047)

    def test_spawn_from_unknown_parent_is_refused(self):
        from unittest.mock import patch
        with patch.dict(ex.os.environ, {"AIYE_EXEC_JOB_ID": "jx-000000000001"}):
            with self.assertRaisesRegex(ValueError, "AGENTS-SPAWN refused: parent job"):
                ex.submit(self.root, self.spec())

    def test_agent_gets_its_job_id_in_env(self):
        env = ex.child_env({"AIYE_EXEC_JOB_ID": "jx-abc", "AIYE_EXEC_DEPTH": "0"})
        self.assertEqual(env["AIYE_EXEC_JOB_ID"], "jx-abc")

    def test_cancel_running_job_kills_own_child_tree(self):
        from unittest.mock import patch
        from threading import Thread
        import time
        jid = ex.submit(self.root, self.spec())
        folder = ex.job_dir(self.root, jid)
        dummy = [sys.executable, "-c", "import time; time.sleep(60)"]
        def trigger():
            time.sleep(0.7)
            (folder / "cancel.request").write_text("now")
        t = Thread(target=trigger, daemon=True)
        t.start()
        with patch.object(ex, "agent_args", return_value=(dummy, None)):
            ex.execute(self.root, jid)
        t.join(timeout=2)
        self.assertEqual(ex.job_status(self.root, jid)["state"], "CANCELLED")


LONG_PROMPT = "Review the whole change set carefully and report findings with file and line. " * 12


class ModelLadderTests(ExecBase):
    def test_bare_explicit_agent_gets_a_role_inferred_tier_not_the_cli_default(self):
        clean = ex.validate(self.spec(agent="claude", prompt=LONG_PROMPT), self.root)   # audit mode -> review -> premium
        self.assertEqual((clean["role"], clean["model"], clean["model_source"]), ("review", "opus", "role_inferred"))
        tiny = ex.validate(self.spec(agent="claude"), self.root)
        self.assertEqual((tiny["model"], tiny["model_tier"]), ("opus", "premium"))

    def test_model_tier_default_means_the_cli_default_on_purpose(self):
        clean = ex.validate(self.spec(agent="claude", role="implement", model_tier="default",
                                      owner_approved="Explicit CLI default fixture"), self.root)
        self.assertEqual((clean["model"], clean["model_source"]), ("", "explicit_default"))

    def test_kind_picks_a_ladder_step_for_claude(self):
        pick = lambda **k: ex.validate(self.spec(agent="claude", owner_approved="Ladder selection fixture", **k), self.root)
        self.assertEqual(pick(kind="code")["model"], "sonnet")
        self.assertEqual(pick(kind="code-review")["model"], "opus")
        self.assertEqual(pick(kind="classification")["model"], "haiku")
        self.assertEqual(pick(kind="reasoning", fast_path=True)["model"], "sonnet")   # fast_path steps down

    def test_explicit_model_beats_tier_and_tier_is_validated(self):
        clean = ex.validate(self.spec(agent="claude", kind="classification", model="haiku"), self.root)
        self.assertEqual((clean["model"], clean["model_source"]), ("haiku", "explicit_model"))
        self.assertEqual(ex.validate(self.spec(agent="cursor", role="analyze", model_tier="cheap"), self.root)["model"], "composer-2.5")
        with self.assertRaisesRegex(ValueError, "model_tier"):
            ex.validate(self.spec(agent="claude", model_tier="ultra"), self.root)

    def test_codex_ladder_uses_the_slugs_a_chatgpt_account_accepts(self):
        pick = lambda **k: ex.validate(self.spec(agent="codex", **k), self.root)["model"]
        # Owner's new ladder puts 5.6 at the coding ceiling and Sol 6 at the review rung.
        self.assertEqual((pick(kind="classification"), pick(kind="code"), pick(kind="reasoning")),
                         ("gpt-6-luna", "gpt-5.6-sol", "gpt-6-sol"))
        for agent in ("codex", "codex2"):
            table = ex.json_read(ex.MODEL_TIERS)["tiers"][agent]
            self.assertEqual([table[tier] for tier in ex.LADDER],
                             ["gpt-6-luna", "gpt-5.6-sol", "gpt-6-sol", "gpt-6-sol"])   # Astra removed 2026-10-23 (limit burn)
        self.assertNotIn("gpt-6.1-sol", json.dumps(ex.json_read(ex.MODEL_TIERS)["tiers"]))   # rejected by Codex on ChatGPT accounts

    def test_codex_review_default_and_explicit_extra(self):
        for agent in ("codex", "codex2"):
            ordinary = ex.validate(self.spec(agent=agent, kind="code-review", role="review"), self.root)
            extra = ex.validate(self.spec(agent=agent, kind="code-review", role="review", model_tier="extra"), self.root)
            self.assertEqual((ordinary["model"], ordinary["model_tier"]), ("gpt-6-sol", "premium"))
            self.assertEqual((extra["model"], extra["model_tier"]), ("gpt-6-sol", "extra"))

    def test_ladder_is_ordered_by_market_price_and_has_no_speed_variants(self):
        t = ex.json_read(ex.MODEL_TIERS)
        def out_price(agent, model):
            for label, p in t["prices_usd_per_mtok"][agent].items():
                if label.split(" ")[0] == model:
                    return p["out"]
            return None
        for agent, table in t["tiers"].items():
            prices = [out_price(agent, table[tier]) for tier in ex.LADDER if tier in table]
            known = [p for p in prices if p is not None]
            self.assertEqual(known, sorted(known), f"{agent} ladder is not cheapest-first: {prices}")
            for model in table.values():
                self.assertNotIn("-fast", model, f"{agent}: speed variants are more expensive, not cheaper")
                self.assertNotIn("highspeed", model)
        self.assertEqual(out_price("cursor", "composer-2.5-fast"), 6 * out_price("cursor", "composer-2.5"))

    def test_auto_keeps_rule_model_for_cursor_and_tiers_claude(self):
        # 83aab4a (2026-12-09) made gemini a late candidate of code_default, ahead of claude: hold it out like the other
        # non-claude carriers so the claude kind-tiering below is still what is tested.
        self.readiness(cursor="PASS", codex="NOT_AUTHENTICATED", codex2="NOT_AUTHENTICATED", opencode="NO_CREDENTIALS",
                       gemini="NOT_AUTHENTICATED", claude="PASS")
        r = ex.validate(self.spec(agent="auto", kind="code"), self.root)["routing"]
        self.assertEqual((r["model_source"], ex.route({"kind": "code"}, self.root)["agent"]), ("coding_floor_raise", "cursor"))   # composer-2.5 is below the cursor coding floor -> auto
        ex.budget.record_limit_hit("cursor_auto", "usage limit")     # the rule model is Cursor Auto: it draws on Cursor's Auto pool, not on the named-model pool
        clean = ex.validate(self.spec(agent="auto", kind="code"), self.root)
        self.assertEqual((clean["agent"], clean["model"], clean["model_source"]), ("claude", "sonnet", "kind"))

    def test_claude_workers_never_load_the_owners_mcp_servers(self):
        jid = ex.submit(self.root, self.spec(agent="claude"))
        folder = ex.job_dir(self.root, jid)
        args, _ = ex.agent_args("claude", "audit", 1, folder, folder / "prompt.txt", "")
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(args[args.index("--mcp-config") + 1], '{"mcpServers":{}}')

    def test_claude_workers_emit_stream_json_for_a_per_turn_trace(self):
        jid = ex.submit(self.root, self.spec(agent="claude"))
        folder = ex.job_dir(self.root, jid)
        args, _ = ex.agent_args("claude", "audit", 8, folder, folder / "prompt.txt", "")
        self.assertEqual(args[args.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", args)
        self.assertEqual(args[args.index("--max-turns") + 1], "8")

    def test_non_claude_clis_stay_on_text_until_a_json_parser_exists(self):
        # Codex --json and OpenCode --format json exist, but their event schemas are not
        # parsed here. Enabling them would make finalize_job_stream treat their JSONL as
        # Claude stream-json and wipe stdout.log. Leave them on text until a cheap adapter.
        jid = ex.submit(self.root, self.spec(agent="codex"))
        folder = ex.job_dir(self.root, jid)
        workspace = folder / "workspace"
        workspace.mkdir()
        cargs, _ = ex.agent_args("codex", "audit", 8, workspace, folder / "prompt.txt", "")
        self.assertNotIn("--json", cargs)
        try:
            oargs, _ = ex.agent_args("opencode", "audit", 8, workspace, folder / "prompt.txt", "")
        except RuntimeError:
            self.skipTest("opencode not installed")
        self.assertNotIn("--format", oargs)
        self.assertNotIn("json", oargs)

    def test_cursor_code_mode_uses_auto_review_but_audit_does_not(self):
        jid = ex.submit(self.root, self.spec(agent="cursor"))
        folder = ex.job_dir(self.root, jid)
        (folder / "workspace").mkdir()
        try:
            code, _ = ex.agent_args("cursor", "code", 1, folder / "workspace", folder / "prompt.txt", "")
            audit, _ = ex.agent_args("cursor", "audit", 1, folder / "workspace", folder / "prompt.txt", "")
        except RuntimeError:
            self.skipTest("cursor-agent not installed")
        self.assertIn("--auto-review", code)
        self.assertNotIn("--auto-review", audit)
        self.assertFalse({"--force", "--yolo", "-f"} & set(code))
        handoff = (folder / "workspace" / "AIYE_EXECUTOR_TASK.md").read_text(encoding="utf-8")
        self.assertNotIn("Never bypass a permission check", handoff)  # audit is generated last

    def test_cursor_implement_gets_job_local_exact_read_permissions(self):
        """Regression for METAXI-R19-R20-CURRENT-BASE-INTEGRATION-002.

        The failed run's first action was a compound status/log/search command.
        It was not in a CLI allowlist, so headless Cursor auto-rejected the
        approval request and the run exited without a deliverable.  Reproduce
        that boundary explicitly: the compound form is still not approved, but
        the same read-only inspection split into individual calls is.
        """
        folder = self.root / "jobs" / "cursor-permission-replay"
        env = ex.cursor_job_env(folder)
        config_path = Path(env["CURSOR_CONFIG_DIR"]) / "cli-config.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        allow = cfg["permissions"]["allow"]
        deny = cfg["permissions"]["deny"]

        original_compound = "Shell(git:status --short; git log --oneline -5; rg permission)"
        self.assertNotIn(original_compound, allow)
        self.assertIn("Shell(git:status --short)", allow)
        self.assertIn("Shell(git:log --oneline -5)", allow)
        self.assertIn("Shell(rg:--files)", allow)
        self.assertIn("Shell(git:push*)", deny)
        self.assertIn("Shell(git:reset*)", deny)
        self.assertNotEqual(Path(env["CURSOR_CONFIG_DIR"]), folder / "workspace" / ".cursor")

        workspace = folder / "workspace"
        workspace.mkdir()
        prompt = folder / "prompt.txt"
        prompt.write_text("Implement the bounded change.", encoding="utf-8")
        with patch.object(ex, "tool_path", return_value="cursor-agent"):
            argv, _ = ex.agent_args("cursor", "code", 5, workspace, prompt, "")
        handoff = (workspace / "AIYE_EXECUTOR_TASK.md").read_text(encoding="utf-8")
        self.assertIn("Run one shell command per tool call", handoff)
        self.assertIn("Never bypass a permission check", handoff)
        self.assertIn("--auto-review", argv)
        self.assertFalse({"--force", "--yolo", "-f"} & set(argv))

    def test_cursor_job_permissions_are_not_given_to_audit_or_other_agents(self):
        """The launch seam, not global/user config, scopes the new permissions."""
        folder = self.root / "jobs" / "cursor-env-scope"
        cfg_env = ex.launch_agent_env("cursor", "code", folder)
        self.assertEqual(set(cfg_env), {"CURSOR_CONFIG_DIR"})
        self.assertFalse((folder / "workspace" / ".cursor" / "cli.json").exists())
        self.assertEqual(ex.launch_agent_env("cursor", "audit", folder), {})
        self.assertNotIn("CURSOR_CONFIG_DIR", ex.launch_agent_env("codex", "code", folder))   # codex keeps its own env (CODEX_HOME, shell)


class SchedulerTests(ExecBase):
    def dummy(self, seconds=1.2):
        return patch_agent_args([sys.executable, "-c", f"import time; time.sleep({seconds}); print('done ' * 60)"])

    def test_slot_limits(self):
        top = lambda a: {"agent": a, "depth": 0}
        cfg = {**ex.DEFAULT_SLOTS, "effective_total": ex.DEFAULT_SLOTS["total"]}
        self.assertEqual((cfg["total"], cfg["per_agent"]["claude"]), (6, 2))      # doubled capacity, claude shares the owner's quota
        self.assertTrue(ex.can_start(top("claude"), [top("claude")], cfg))
        self.assertFalse(ex.can_start(top("claude"), [top("claude"), top("claude")], cfg))   # per-CLI cap
        self.assertTrue(ex.can_start(top("codex"), [top("claude"), top("claude")], cfg))
        four = [top("claude"), top("claude"), top("codex"), top("cursor")]
        self.assertFalse(ex.can_start(top("opencode"), four, cfg))                # the last two slots are reserved for children
        self.assertTrue(ex.can_start({"agent": "opencode", "depth": 1}, four, cfg))
        self.assertFalse(ex.can_start({"agent": "opencode", "depth": 1}, four + [{"agent": "codex", "depth": 1}] * 2, cfg))

    def reserved_cfg(self, extra=1):
        return {**ex.DEFAULT_SLOTS, "effective_total": ex.DEFAULT_SLOTS["total"], "reserved": [{
            "label": "metaxi", "agent": "claude", "extra": extra,
            "match": {"ticket_prefixes": ["METAXI-", "METAXY-"], "repo_name_prefixes": ["metaxi", "metaxy"]},
        }]}

    def test_slots_json_keeps_reserved_and_drops_unknown_top_level_keys(self):
        self.assertNotIn("reserved", ex.DEFAULT_SLOTS)                           # optional override only
        self.assertEqual(ex.slot_config(self.root).get("reserved"), [])
        ex.json_write(self.root / "slots.json", {
            "reserved": [{
                "label": "metaxi", "agent": "claude", "extra": 1,
                "match": {"ticket_prefixes": ["METAXI-", "METAXY-"], "repo_name_prefixes": ["metaxi", "metaxy"]},
            }],
            "mystery_key": 99,
        })
        cfg = ex.slot_config(self.root)
        self.assertEqual(cfg["reserved"][0]["label"], "metaxi")
        self.assertEqual(cfg["reserved"][0]["extra"], 1)
        self.assertEqual(cfg["reserved"][0]["ticket_prefixes"], ["METAXI-", "METAXY-"])
        self.assertEqual(cfg["reserved"][0]["repo_name_prefixes"], ["metaxi", "metaxy"])
        self.assertNotIn("mystery_key", cfg)

    def test_matching_job_takes_the_reserved_slot_while_two_ordinary_jobs_run(self):
        cfg = self.reserved_cfg()
        ordinary = [{"agent": "claude", "depth": 0}, {"agent": "claude", "depth": 0}]
        matching = {"agent": "claude", "depth": 0, "ticket": "METAXY-P0-DR02-RESTORE-20261023"}
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0}, ordinary, cfg))   # cap still 2 for ordinary
        self.assertTrue(ex.can_start(matching, ordinary, cfg))                          # extra reserved slot

    def test_third_non_matching_claude_waits_even_when_reserved_slot_is_free(self):
        cfg = self.reserved_cfg()
        ordinary = [{"agent": "claude", "depth": 0}, {"agent": "claude", "depth": 0}]
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0, "ticket": "HUB-OTHER"}, ordinary, cfg))

    def test_matching_job_spills_into_an_ordinary_slot_when_reserved_is_busy(self):
        cfg = self.reserved_cfg()
        reserved_busy = [{"agent": "claude", "depth": 0, "ticket": "METAXI-SPRINT1-CONTEXT-EVENT-ENGINE-20261023"}]
        matching = {"agent": "claude", "depth": 0, "ticket": "metaxy-p0-case-insensitive"}
        self.assertTrue(ex.can_start(matching, reserved_busy, cfg))                      # uses an ordinary slot
        two_matching = reserved_busy + [matching]
        self.assertTrue(ex.can_start({"agent": "claude", "depth": 0, "ticket": "METAXI-NEXT"}, two_matching, cfg))
        three_matching = two_matching + [{"agent": "claude", "depth": 0, "ticket": "METAXI-NEXT"}]
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0, "ticket": "METAXI-FULL"}, three_matching, cfg))

    def test_non_matching_job_blocked_when_matching_jobs_have_spilled(self):
        cfg = self.reserved_cfg()
        spilled = [
            {"agent": "claude", "depth": 0, "ticket": "METAXI-A"},
            {"agent": "claude", "depth": 0, "ticket": "METAXI-B"},
            {"agent": "claude", "depth": 0, "ticket": "METAXI-C"},
        ]
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0}, spilled, cfg))
        one_reserved_only = [{"agent": "claude", "depth": 0, "ticket": "METAXI-A"}]
        self.assertTrue(ex.can_start({"agent": "claude", "depth": 0}, one_reserved_only, cfg))  # ordinary slots still free
        by_repo = {"agent": "claude", "depth": 0, "repo": r"C:\projects\metaxi-r4-r7-candidate-20261022"}
        self.assertTrue(ex.can_start(by_repo, [{"agent": "claude", "depth": 0}, {"agent": "claude", "depth": 0}], cfg))

    def test_matching_job_may_use_pool_total_plus_extra(self):
        cfg = self.reserved_cfg()
        # pool of 6 is full (3 top + 3 children); children reserve still allows one more top-level; extra opens the 7th pool slot
        full = ([{"agent": "codex", "depth": 0}] * 3 + [{"agent": "cursor", "depth": 1}] * 3)
        matching = {"agent": "claude", "depth": 0, "ticket": "METAXI-POOL"}
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0}, full, cfg))
        self.assertTrue(ex.can_start(matching, full, cfg))

    def test_agent_load_reports_reserved_running_and_queued(self):
        cfg = self.reserved_cfg()
        ex.json_write(self.root / "slots.json", {"reserved": cfg["reserved"]})
        run = ex.submit(self.root, self.spec(agent="claude", ticket="METAXI-RUN"))
        wait = ex.submit(self.root, self.spec(agent="claude", ticket="METAXY-WAIT"))
        other = ex.submit(self.root, self.spec(agent="claude", ticket="HUB-PLAIN"))
        ex.set_status(self.root, run, "RUNNING", pid=1, started_at=ex.utc())
        ex.set_status(self.root, wait, "QUEUED")
        ex.set_status(self.root, other, "RUNNING", pid=2, started_at=ex.utc())
        load = ex.agent_load(self.root)
        self.assertEqual(load["claude"]["cap"], 2)
        self.assertEqual(load["claude"]["running"], 2)
        self.assertEqual(load["claude"]["queued"], 1)
        self.assertEqual(load["claude"]["reserved"], [{"label": "metaxi", "extra": 1, "running": 1, "queued": 1}])
        self.assertEqual(ex.agent_load_caption("claude", load["claude"]), "claude 2/2 +1 metaxi 1/1")
        self.assertEqual(ex.agent_load_caption("codex", load["codex"]), "codex 0/4")

    def hub_events(self, kind=None):
        path = self.root / "logs" / "events.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row for row in rows if kind is None or row.get("kind") == kind]

    def test_reserved_prefix_fields_must_be_lists(self):
        good = {"ticket_prefixes": ["METAXI-"], "repo_name_prefixes": ["metaxi"]}
        for field in ("ticket_prefixes", "repo_name_prefixes"):
            for value in (None, 7, "METAXI-", {"METAXI-": 1}):
                with self.subTest(field=field, value=value):
                    match = dict(good)
                    match[field] = value
                    ex.json_write(self.root / "slots.json", {"reserved": [{
                        "label": "metaxi", "agent": "claude", "extra": 1, "match": match,
                    }]})
                    cfg = ex.slot_config(self.root)
                    self.assertEqual(cfg["reserved"], [])
                    self.assertTrue(ex.can_start({"agent": "claude", "depth": 0, "ticket": "METAXI-X"}, [], cfg))
                    self.assertEqual(ex.agent_load(self.root, cfg)["claude"]["reserved"], [])
                    self.assertTrue(self.hub_events("RESERVED_SLOT_IGNORED"))

    def test_reserved_prefix_items_must_be_strings(self):
        for field, value in (
            ("ticket_prefixes", ["METAXI-", 1]),
            ("repo_name_prefixes", ["metaxi", 2]),
        ):
            with self.subTest(field=field, value=value):
                match = {"ticket_prefixes": ["METAXI-"], "repo_name_prefixes": ["metaxi"]}
                match[field] = value
                ex.json_write(self.root / "slots.json", {"reserved": [{
                    "label": "metaxi", "agent": "claude", "extra": 1, "match": match,
                }]})
                cfg = ex.slot_config(self.root)
                self.assertEqual(cfg["reserved"], [])
                self.assertTrue(ex.can_start({"agent": "claude", "depth": 0}, [], cfg))
                ex.agent_load(self.root, cfg)
                self.assertTrue(self.hub_events("RESERVED_SLOT_IGNORED"))

    def test_reserved_extra_must_be_a_positive_int(self):
        for extra in ("1", 1.5, -1, 0, True, False):
            with self.subTest(extra=extra):
                ex.json_write(self.root / "slots.json", {"reserved": [{
                    "label": "metaxi", "agent": "claude", "extra": extra,
                    "match": {"ticket_prefixes": ["METAXI-"], "repo_name_prefixes": ["metaxi"]},
                }]})
                cfg = ex.slot_config(self.root)
                self.assertEqual(cfg["reserved"], [])
                self.assertTrue(ex.can_start({"agent": "claude", "depth": 0, "ticket": "METAXI-X"}, [], cfg))
                self.assertEqual(ex.agent_load(self.root, cfg)["claude"]["reserved"], [])
                self.assertTrue(self.hub_events("RESERVED_SLOT_IGNORED"))

    def test_bad_top_level_reserved_is_ignored_without_raising(self):
        for value in (None, "nope", 3, {"label": "metaxi"}):
            with self.subTest(value=value):
                ex.json_write(self.root / "slots.json", {"reserved": value})
                cfg = ex.slot_config(self.root)
                self.assertEqual(cfg["reserved"], [])
                self.assertTrue(ex.can_start({"agent": "claude", "depth": 0}, [], cfg))
                self.assertEqual(ex.agent_load(self.root, cfg)["claude"]["reserved"], [])
                self.assertTrue(self.hub_events("RESERVED_SLOT_IGNORED"))

    def test_malformed_reserved_entry_is_dropped_with_event_and_sibling_still_works(self):
        good = {
            "label": "metaxi", "agent": "claude", "extra": 1,
            "match": {"ticket_prefixes": ["METAXI-"], "repo_name_prefixes": ["metaxi"]},
        }
        bad = {
            "label": "broken", "agent": "claude", "extra": 1,
            "match": {"ticket_prefixes": 12, "repo_name_prefixes": ["x"]},
        }
        ex.json_write(self.root / "slots.json", {"reserved": [bad, good]})
        cfg = ex.slot_config(self.root)
        self.assertEqual([row.get("label") for row in cfg["reserved"]], ["metaxi"])
        ignored = self.hub_events("RESERVED_SLOT_IGNORED")
        self.assertEqual(len(ignored), 1)
        self.assertTrue(ignored[0].get("reason"))
        ordinary = [{"agent": "claude", "depth": 0}, {"agent": "claude", "depth": 0}]
        self.assertTrue(ex.can_start({"agent": "claude", "depth": 0, "ticket": "METAXI-OK"}, ordinary, cfg))
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0}, ordinary, cfg))

    def test_can_start_survives_any_reserved_payload(self):
        spec = {"agent": "claude", "depth": 0, "ticket": "METAXI-X"}
        payloads = (
            None, "x", 3, True,
            [{"label": "m", "agent": "claude", "extra": True,
              "match": {"ticket_prefixes": 1, "repo_name_prefixes": "metaxi"}}],
        )
        for reserved in payloads:
            with self.subTest(reserved=reserved):
                cfg = {**ex.DEFAULT_SLOTS, "effective_total": ex.DEFAULT_SLOTS["total"], "reserved": reserved}
                self.assertIsInstance(ex.can_start(spec, [], cfg), bool)

    def two_rule_cfg(self):
        return {**ex.DEFAULT_SLOTS, "effective_total": ex.DEFAULT_SLOTS["total"], "reserved": [
            {"label": "metaxi", "agent": "claude", "extra": 1,
             "match": {"ticket_prefixes": ["METAXI-"], "repo_name_prefixes": ["metaxi"]}},
            {"label": "other", "agent": "claude", "extra": 1,
             "match": {"ticket_prefixes": ["OTHER-"], "repo_name_prefixes": ["other"]}},
        ]}

    def test_two_reserved_groups_do_not_share_extra_capacity(self):
        cfg = self.two_rule_cfg()
        three_metaxi = [{"agent": "claude", "depth": 0, "ticket": f"METAXI-{n}"} for n in "ABC"]
        fourth = {"agent": "claude", "depth": 0, "ticket": "METAXI-D"}
        other = {"agent": "claude", "depth": 0, "ticket": "OTHER-1"}
        ordinary = {"agent": "claude", "depth": 0, "ticket": "HUB-PLAIN"}
        self.assertFalse(ex.can_start(fourth, three_metaxi, cfg))   # other group empty; Metaxi extra is not shared
        self.assertTrue(ex.can_start(other, three_metaxi, cfg))     # the other group still has its own extra
        self.assertFalse(ex.can_start(ordinary, three_metaxi, cfg)) # ordinary cap already holds the Metaxi spill
        two_metaxi = three_metaxi[:2]
        self.assertTrue(ex.can_start(ordinary, two_metaxi, cfg))    # one extra + one spill leaves one ordinary slot
        one_each = [{"agent": "claude", "depth": 0, "ticket": "METAXI-A"},
                    {"agent": "claude", "depth": 0, "ticket": "OTHER-A"}]
        self.assertTrue(ex.can_start(ordinary, one_each, cfg))
        self.assertTrue(ex.can_start({"agent": "claude", "depth": 0}, one_each + [ordinary], cfg))
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0}, one_each + [ordinary, ordinary], cfg))
        full = two_metaxi + [{"agent": "claude", "depth": 0, "ticket": "OTHER-A"}, ordinary]
        self.assertFalse(ex.can_start(fourth, full, cfg))
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0, "ticket": "OTHER-B"}, full, cfg))

    def test_job_matching_two_rules_uses_the_first(self):
        cfg = self.two_rule_cfg()
        both = {"agent": "claude", "depth": 0, "ticket": "METAXI-X", "repo": r"C:\projects\other-repo"}
        three_metaxi = [{"agent": "claude", "depth": 0, "ticket": f"METAXI-{n}"} for n in "ABC"]
        three_other = [{"agent": "claude", "depth": 0, "ticket": f"OTHER-{n}"} for n in "ABC"]
        self.assertFalse(ex.can_start(both, three_metaxi, cfg))  # first rule is Metaxi, whose extra is already spilled
        self.assertTrue(ex.can_start(both, three_other, cfg))    # Metaxi extra is still free
        ex.json_write(self.root / "slots.json", {"reserved": cfg["reserved"]})
        repo = self.init_repo("other-repo")
        jid = ex.submit(self.root, self.spec(agent="claude", ticket="METAXI-BOTH", repo=str(repo)))
        ex.set_status(self.root, jid, "RUNNING", pid=1, started_at=ex.utc())
        self.assertEqual(ex.agent_load(self.root)["claude"]["reserved"], [
            {"label": "metaxi", "extra": 1, "running": 1, "queued": 0},
            {"label": "other", "extra": 1, "running": 0, "queued": 0},
        ])

    def test_pool_extra_is_only_the_matching_rule(self):
        cfg = self.two_rule_cfg()
        full = ([{"agent": "codex", "depth": 0}] * 3 + [{"agent": "cursor", "depth": 1}] * 3)
        metaxi = {"agent": "claude", "depth": 1, "ticket": "METAXI-POOL"}
        other = {"agent": "claude", "depth": 1, "ticket": "OTHER-POOL"}
        self.assertTrue(ex.can_start(metaxi, full, cfg))
        self.assertTrue(ex.can_start(other, full, cfg))
        self.assertFalse(ex.can_start(other, full + [metaxi], cfg))   # already at total + extra_other
        self.assertFalse(ex.can_start(metaxi, full + [other], cfg))

    def test_malformed_reserved_logs_once_per_slots_json_version(self):
        bad = {
            "label": "broken", "agent": "claude", "extra": 1,
            "match": {"ticket_prefixes": 12, "repo_name_prefixes": ["x"]},
        }
        ex.json_write(self.root / "slots.json", {"reserved": [bad]})
        for _ in range(10):
            self.assertEqual(ex.slot_config(self.root)["reserved"], [])
        self.assertEqual(len(self.hub_events("RESERVED_SLOT_IGNORED")), 1)
        other_bad = {
            "label": "also-broken", "agent": "claude", "extra": 0,
            "match": {"ticket_prefixes": ["X-"], "repo_name_prefixes": ["x"]},
        }
        ex.json_write(self.root / "slots.json", {"reserved": [other_bad]})
        self.assertEqual(ex.slot_config(self.root)["reserved"], [])
        self.assertEqual(len(self.hub_events("RESERVED_SLOT_IGNORED")), 2)

    def test_reserved_cache_invalidates_when_slots_json_changes(self):
        good = {
            "label": "metaxi", "agent": "claude", "extra": 1,
            "match": {"ticket_prefixes": ["METAXI-"], "repo_name_prefixes": ["metaxi"]},
        }
        ex.json_write(self.root / "slots.json", {"reserved": [good]})
        first = ex.slot_config(self.root)
        self.assertEqual(first["reserved"][0]["label"], "metaxi")
        self.assertEqual(first["reserved"][0]["ticket_prefixes"], ["METAXI-"])
        matching = {"agent": "claude", "depth": 0, "ticket": "METAXI-X"}
        ordinary = [{"agent": "claude", "depth": 0}, {"agent": "claude", "depth": 0}]
        self.assertTrue(ex.can_start(matching, ordinary, first))
        ex.json_write(self.root / "slots.json", {"total": 6})
        gone = ex.slot_config(self.root)
        self.assertEqual(gone["reserved"], [])
        self.assertFalse(ex.can_start(matching, ordinary, gone))

    def test_matching_depth0_job_uses_total_plus_extra_against_children_reserve(self):
        cfg = self.reserved_cfg()
        others = [{"agent": "codex", "depth": 0} for _ in range(4)]
        matching = {"agent": "claude", "depth": 0, "ticket": "METAXI-DEPTH0"}
        self.assertTrue(ex.can_start(matching, others, cfg))
        self.assertFalse(ex.can_start({"agent": "claude", "depth": 0, "ticket": "HUB-PLAIN"}, others, cfg))

    def test_matching_gnome_uses_total_plus_extra_for_half_pool(self):
        cfg = {**self.reserved_cfg(extra=2), "reserved_for_children": 0,
               "per_agent": {**ex.DEFAULT_SLOTS["per_agent"], "claude": 6, "codex": 6}}
        gnomes = [{"agent": "codex", "depth": 0, "urgency": "whenever"} for _ in range(3)]
        matching = {"agent": "claude", "depth": 0, "ticket": "METAXI-GNOME", "urgency": "whenever"}
        ordinary = {"agent": "claude", "depth": 0, "ticket": "HUB-PLAIN", "urgency": "whenever"}
        self.assertTrue(ex.can_start(matching, gnomes, cfg))
        self.assertFalse(ex.can_start(ordinary, gnomes, cfg))

    def test_displayed_slots_total_includes_reserved_extras(self):
        self.assertEqual(ex.displayed_slots_total({**ex.DEFAULT_SLOTS}), ex.DEFAULT_SLOTS["total"])
        self.assertEqual(ex.displayed_slots_total(self.reserved_cfg()), ex.DEFAULT_SLOTS["total"] + 1)
        self.assertEqual(ex.displayed_slots_total(self.two_rule_cfg()), ex.DEFAULT_SLOTS["total"] + 2)

    def test_can_start_holds_a_tyumgu_job_back_when_the_shared_queue_is_busy(self):
        from unittest.mock import patch
        tyumgu = {"agent": "tyumgu", "depth": 0}
        cfg = {**ex.DEFAULT_SLOTS, "effective_total": ex.DEFAULT_SLOTS["total"]}
        with patch.object(ex.tyumgu_queue, "may_dispatch", return_value=False):
            self.assertFalse(ex.can_start(tyumgu, [], cfg))               # hold-off: routing advice, not a slot-limit failure
        with patch.object(ex.tyumgu_queue, "may_dispatch", return_value=True):
            self.assertTrue(ex.can_start(tyumgu, [], cfg))
        self.assertTrue(ex.can_start({"agent": "codex", "depth": 0}, [], cfg))   # the gate is tyumgu-only; other agents are unaffected

    def test_low_memory_shrinks_the_pool_and_slots_json_overrides_it(self):
        from unittest.mock import patch
        cfg = ex.slot_config(self.root)
        with patch.object(ex, "memory_status", return_value={"free_gb": 0.5, "commit_free_gb": 20.0}):
            self.assertEqual(ex.effective_total(cfg), cfg["low_memory_total"])
        with patch.object(ex, "memory_status", return_value={"free_gb": 8.0, "commit_free_gb": 2.0}):
            self.assertEqual(ex.effective_total(cfg), cfg["low_memory_total"])
        with patch.object(ex, "memory_status", return_value={"free_gb": 8.0, "commit_free_gb": 30.0}):
            self.assertEqual(ex.effective_total(cfg), cfg["total"])
        ex.json_write(self.root / "slots.json", {"total": 4, "per_agent": {"claude": 1}})
        over = ex.slot_config(self.root)
        self.assertEqual((over["total"], over["per_agent"]["claude"], over["per_agent"]["codex"]), (4, 1, 4))

    def test_the_tyumgu_slot_cap_follows_the_queues_max_parallel_unless_the_switch_is_off_or_slotsjson_overrides(self):
        from unittest.mock import patch
        with patch.object(ex.tyumgu_queue, "config", return_value={"max_queued": 5, "max_parallel": 3, "stats_ttl_seconds": 10}):
            self.assertEqual(ex.slot_config(self.root)["per_agent"]["tyumgu"], 3)
            with patch.dict(os.environ, {"AIYE_TYUMGU_QUEUE": "off"}):
                self.assertEqual(ex.slot_config(self.root)["per_agent"]["tyumgu"], ex.DEFAULT_SLOTS["per_agent"]["tyumgu"])
            ex.json_write(self.root / "slots.json", {"per_agent": {"tyumgu": 1}})
            self.assertEqual(ex.slot_config(self.root)["per_agent"]["tyumgu"], 1)    # slots.json always wins

    def test_full_cli_gets_an_offer_of_other_clis_not_an_order(self):
        cap = ex.slot_config(self.root)["per_agent"]["claude"]
        for _ in range(cap):                                                         # fill the live Claude cap (backoff may be 3)
            ex.submit(self.root, self.spec(agent="claude", kind="code-review", owner_approved="Capacity fixture"))
        clean = ex.validate(self.spec(agent="claude", kind="code-review", owner_approved="Capacity fixture"), self.root)
        busy = next(a for a in clean["advice"] if a["code"] == "agent_busy")
        agents = [o["agent"] for o in busy["suggest"]["alternatives"]]
        self.assertNotIn("claude", agents)
        self.assertIn("codex", agents)
        self.assertEqual(clean["agent"], "claude")                                 # still queued where the caller chose
        self.assertIn("MAY", busy["message"])
        free = ex.validate(self.spec(agent="codex"), self.root)                    # an idle CLI draws no such advice
        self.assertFalse([a for a in free["advice"] if a["code"] == "agent_busy"])

    def test_two_different_agents_run_in_parallel(self):
        a = ex.submit(self.root, self.spec(agent="codex"))
        b = ex.submit(self.root, self.spec(agent="cursor"))
        running = {}
        with self.dummy():
            started = ex.schedule(self.root, running)
            self.assertEqual(sorted(started), sorted([a, b]))
            for t, _ in list(running.values()):
                t.join(timeout=20)
        self.assertEqual({ex.job_status(self.root, j)["state"] for j in (a, b)}, {"SUCCEEDED"})

    def test_third_claude_waits_for_a_free_slot(self):
        cap = ex.slot_config(self.root)["per_agent"]["claude"]
        ids = [ex.submit(self.root, self.spec(agent="claude")) for _ in range(cap + 1)]
        running = {}
        with self.dummy(0.8):
            self.assertEqual(len(ex.schedule(self.root, running)), cap)
            for t, _ in list(running.values()):
                t.join(timeout=20)
            self.assertEqual(len(ex.schedule(self.root, running)), 1)
            for t, _ in list(running.values()):
                t.join(timeout=20)
        self.assertEqual({ex.job_status(self.root, j)["state"] for j in ids}, {"SUCCEEDED"})

    def test_backoff_job_is_not_started_before_its_time(self):
        jid = ex.submit(self.root, self.spec(agent="codex"))
        sp = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        sp["not_before"] = (ex.datetime.now(ex.timezone.utc) + ex.timedelta(minutes=5)).isoformat(timespec="seconds")
        ex.json_write(ex.job_dir(self.root, jid) / "spec.json", sp)
        self.assertEqual(ex.schedule(self.root, {}), [])


def patch_agent_args(argv):
    from unittest.mock import patch
    return patch.object(ex, "agent_args", return_value=(argv, None))


class DelegationTests(ExecBase):
    def running_parent(self, agent="codex", mode="audit", depth=0, max_seconds=600):
        jid = ex.submit(self.root, self.spec(agent=agent, mode=mode, allow_edits=mode == "code", max_seconds=max_seconds))
        sp = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        sp["depth"] = depth
        ex.json_write(ex.job_dir(self.root, jid) / "spec.json", sp)
        ex.set_status(self.root, jid, "RUNNING", pid=1, started_at=ex.utc())
        return jid

    def spawn(self, parent, **child):
        from unittest.mock import patch
        with patch.dict(ex.os.environ, {"AIYE_EXEC_JOB_ID": parent}):
            return ex.submit(self.root, self.spec(**child))

    def test_child_inherits_chain_depth_and_a_slice_of_the_parents_time(self):
        parent = self.running_parent()
        child = self.spawn(parent, agent="cursor", max_seconds=7200)
        sp = ex.json_read(ex.job_dir(self.root, child) / "spec.json")
        self.assertEqual((sp["depth"], sp["parent"], sp["chain"]), (1, parent, ["codex"]))
        self.assertLessEqual(sp["max_seconds"], 570)
        self.assertIn(parent, sp["client"])

    def test_depth_cycle_privilege_and_time_limits(self):
        with self.assertRaisesRegex(ValueError, "depth"):
            self.spawn(self.running_parent(depth=ex.MAX_DEPTH), agent="cursor")
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.spawn(self.running_parent(agent="codex"), agent="codex")
        with self.assertRaisesRegex(ValueError, "audit job cannot spawn a code job"):
            self.spawn(self.running_parent(mode="audit"), agent="cursor", mode="code", allow_edits=True)
        with self.assertRaisesRegex(ValueError, "left"):
            self.spawn(self.running_parent(max_seconds=60), agent="cursor")

    def test_parent_must_be_running(self):
        jid = ex.submit(self.root, self.spec(agent="codex"))
        with self.assertRaisesRegex(ValueError, "not RUNNING"):
            self.spawn(jid, agent="cursor")

    def test_auto_children_avoid_every_agent_in_the_chain(self):
        parent = self.running_parent(agent="codex")
        child = self.spawn(parent, agent="auto", kind="code")
        sp = ex.json_read(ex.job_dir(self.root, child) / "spec.json")
        self.assertNotEqual(sp["agent"], "codex")
        self.assertIn("codex", sp["avoid"])

    def test_failed_parent_cancels_its_children(self):
        parent = self.running_parent()
        child = self.spawn(parent, agent="cursor")
        self.assertEqual(ex.cascade_cancel(self.root, parent), [child])
        self.assertTrue((ex.job_dir(self.root, child) / "cancel.request").exists())


class CodeDefaultShareTests(ExecBase):
    """`code_default` is in order_rules. Owner 2026-10-20: pick Cursor `auto` (unlimited pool),
    not named composer-2.5. Underused cursor_auto outranks an over-quota Codex; the
    shared-anthropic kill switch and the auto-routed sample path stay untouched."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(ex.block, "agents", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def test_code_default_is_in_order_rules(self):
        rules = ex.json_read(ex.ROUTING_RULES)
        self.assertIn("code_default", rules["shares"]["order_rules"])

    def test_cursor_auto_is_a_candidate_on_code_default_and_code_fast(self):
        rules = ex.json_read(ex.ROUTING_RULES)
        by_name = {rule["name"]: rule for rule in rules["rules"]}
        for name in ("code_default", "code_fast"):
            picks = by_name[name]["pick"]
            self.assertIn({"agent": "cursor", "model": "auto"}, picks)
            self.assertEqual(picks[0], {"agent": "cursor", "model": "composer-2.5"})   # leads since 2026-10-26 (commit 0a97184)

    def test_underused_cursor_auto_outranks_over_quota_codex_for_a_code_job(self):
        shares = {"enabled": True, "rows": {
            "opencode": {"gap": -0.1},
            "cursor_auto": {"gap": 0.25},            # well under target -> Cursor Auto first
            "codex": {"gap": -0.30},                 # way over target
            "codex2": {"gap": -0.30},
            "anthropic_api": {"gap": -0.10}}}
        with mock.patch.object(ex, "not_ready_providers", return_value=set()), \
             mock.patch.object(ex, "sample_pick", return_value=None), \
             mock.patch.object(ex, "share_state", return_value=shares), \
             mock.patch.object(ex.budget, "surplus_enabled", return_value=False):
            routed = ex.route({"kind": "code"}, self.root)
        self.assertEqual(routed["rule"], "code_default")
        self.assertEqual(routed["agent"], "cursor")
        self.assertEqual(routed["model"], "composer-2.5")

    def test_underused_cursor_auto_outranks_over_quota_codex_for_a_fast_code_job(self):
        # code_fast is also in order_rules and must reorder the same way (owner 2026-10-20).
        shares = {"enabled": True, "rows": {
            "opencode": {"gap": -0.20},
            "cursor_auto": {"gap": 0.20},
            "codex": {"gap": -0.20}}}
        with mock.patch.object(ex, "not_ready_providers", return_value=set()), \
             mock.patch.object(ex, "sample_pick", return_value=None), \
             mock.patch.object(ex, "share_state", return_value=shares), \
             mock.patch.object(ex.budget, "surplus_enabled", return_value=False):
            routed = ex.route({"kind": "code", "fast_path": True}, self.root)
        self.assertEqual(routed["agent"], "cursor")
        self.assertEqual(routed["model"], "composer-2.5")

    def test_share_state_records_sampled_counts_per_provider(self):
        # A job marked SAMPLE must show up in the share table and `sampled_share` so the
        # dashboard can answer 'openrouter 28% sampled' without re-scanning the jobs.
        for index, (agent, model, decision) in enumerate(
                [("openrouter", "openrouter/cohere/north-mini-code:free", "SAMPLE"),
                 ("opencode", "minimax/MiniMax-M3", "ROUTE"),
                 ("openrouter", "openrouter/nvidia/nemotron-3-super-120b-a12b:free", "SAMPLE"),
                 ("codex", "", "ROUTE")]):
            folder = self.root / "jobs" / f"jx-share-{index}"
            folder.mkdir()
            ex.json_write(folder / "spec.json",
                          {"created_at": "2026-10-18T12:00:00+00:00", "agent": agent, "model": model,
                           "routing": {"decision": decision}})
        rules = ex.json_read(ex.ROUTING_RULES)
        from datetime import datetime, timezone
        state = ex.share_state(self.root, rules, now=datetime(2026, 10, 18, 13, tzinfo=timezone.utc))
        self.assertEqual(state["total"], 4)
        self.assertEqual(state["sampled_total"], 2)
        self.assertEqual(state["rows"]["openrouter"]["count"], 2)
        self.assertEqual(state["rows"]["openrouter"]["sampled"], 2)
        self.assertEqual(state["rows"]["openrouter"]["sampled_share"], 0.5)
        self.assertEqual(state["rows"]["opencode"]["sampled"], 0)
        # Tyumgu is in the targets list; with zero jobs it gets a row with share=0.
        self.assertIn("tyumgu", state["rows"])


class AutorepairTests(ExecBase):
    def run_job(self, jid, code):
        with patch_agent_args([sys.executable, "-c", code]):
            ex.execute(self.root, jid)

    def queued(self):
        return [ex.json_read(p / "spec.json") for p in (self.root / "jobs").glob("jx-*")
                if ex.json_read(p / "status.json")["state"] == "QUEUED"]

    def test_empty_success_on_auto_job_moves_to_another_provider_and_is_not_trusted(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", prompt=LONG_PROMPT))
        first = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["agent"]
        self.run_job(jid, "print('<think>let me start reading')")
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual((receipt["state"], receipt["quality"]), ("FAILED", "SUSPECT_EMPTY"))
        self.assertTrue((ex.job_dir(self.root, jid) / "diagnosis.json").exists())
        (retry,) = self.queued()
        self.assertNotEqual(retry["agent"], first)
        self.assertEqual((retry["attempt"], retry["retry_of"]), (2, jid))

    def test_suspect_cheap_answer_escalates_one_tier(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", prompt=LONG_PROMPT))
        folder = ex.job_dir(self.root, jid)
        sp = ex.json_read(folder / "spec.json")
        sp["model_tier"] = "cheap"
        new = ex.autorepair(self.root, jid, folder, sp, {"class": "suspect_empty", "autorepair": "retry_next_provider"})
        self.assertEqual(ex.json_read(ex.job_dir(self.root, new) / "spec.json")["model_tier"], "standard")

    def test_network_hiccup_retries_same_agent_after_a_backoff(self):
        jid = ex.submit(self.root, self.spec(agent="codex", prompt=LONG_PROMPT))
        self.run_job(jid, "import sys; sys.stderr.write('read ECONNRESET'); sys.exit(1)")
        (retry,) = self.queued()
        self.assertEqual((retry["agent"], retry["attempt"]), ("codex", 2))
        self.assertGreater(ex.datetime.fromisoformat(retry["not_before"]), ex.datetime.now(ex.timezone.utc))
        self.assertEqual(ex.schedule(self.root, {}), [])        # still backing off

    def test_explicit_agent_quota_failure_is_local_and_routes_to_another_eligible_provider(self):
        jid = ex.submit(self.root, self.spec(agent="codex", ticket="HUB-CAPACITY-001", owner_approved="Quota fallback fixture"))
        self.run_job(jid, "import sys; sys.stderr.write('Error: 429 Too Many Requests'); sys.exit(1)")
        (retry,) = self.queued()
        self.assertNotEqual(retry["agent"], "codex")
        self.assertEqual((retry["attempt"], retry["retry_of"], retry["ticket"]),
                         (2, jid, "HUB-CAPACITY-001"))
        self.assertEqual(ex.budget.assess("codex").state, "exhausted")

    def test_exhausted_turns_are_diagnosed_but_not_retried(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code"))
        self.run_job(jid, "import sys; print('Error: Reached max turns (72)'); sys.exit(1)")
        d = ex.json_read(ex.job_dir(self.root, jid) / "diagnosis.json")
        self.assertEqual((d["class"], d["autorepair"]), ("max_turns", "none"))
        self.assertEqual(self.queued(), [])
        self.assertIn("split the remaining scope into a smaller job", d["fix"])   # master's resumable max_turns advice

    def test_claude_stream_json_is_split_into_trace_and_plain_stdout(self):
        sample = (
            '{"type":"assistant","message":{"role":"assistant","content":'
            '[{"type":"tool_use","id":"t1","name":"Read","input":{"file_path":"a.py"}}]}}\n'
            '{"type":"user","message":{"role":"user","content":'
            '[{"type":"tool_result","tool_use_id":"t1","content":"SECRET=nope","is_error":false}]}}\n'
            '{"type":"result","subtype":"error","is_error":true,"num_turns":90,'
            '"result":"Error: Reached max turns (90)"}\n'
        )
        jid = ex.submit(self.root, self.spec(agent="claude", max_turns=90))
        folder = ex.job_dir(self.root, jid)
        code = "import sys; sys.stdout.write(" + repr(sample) + "); sys.exit(1)"
        self.run_job(jid, code)
        self.assertEqual((folder / "stdout.log").read_text(encoding="utf-8"), "Error: Reached max turns (90)")
        rec = ex.json_read(folder / "receipt.json")
        self.assertEqual(rec["turns_used"], 90)
        self.assertEqual(rec["max_turns"], 90)
        self.assertEqual(rec["tool_counts"], {"Read": 1})
        self.assertFalse(rec["loop_suspect"])
        trace = (folder / "trace.jsonl").read_text(encoding="utf-8")
        self.assertIn('"tool":"Read"', trace.replace(" ", ""))
        self.assertNotIn("SECRET=nope", trace)
        d = ex.json_read(folder / "diagnosis.json")
        self.assertEqual(d["class"], "max_turns")
        self.assertIn("used all 90 turns on distinct work", d["fix"])

    GOLDEN_NON_CLAUDE_KEYS = {
        "schema", "job_id", "outcome", "tests", "usage_tokens", "order_id", "step_id",
        "limit_hit", "attempt", "retry_of", "diagnosis", "quality", "git_evidence",
        "code_deliverable", "safe_shell", "agent", "mode", "model", "host", "model_tier",
        "model_source", "role", "role_source", "ticket", "repo", "repo_state", "base_ref",
        "base_sha", "base_ref_source", "experiment", "after", "advice", "decision_id", "routing",
        "prompt_sha256", "client", "started_at", "ended_at", "state", "exit_code", "reason", "pid",
        "workspace", "git_branch", "git_head", "git_status_short", "stdout", "stderr",
        "path_scope",  # feb27da (2026-12-10): the admitted repository-relative scope is receipt evidence (None when unscoped)
        "production_mutation_authorized", "merge_authorized", "semantic_acceptance_authorized",
        "ecology_preflight", "publish", "test_evidence", "error_class", "report_path",
        "organ", "missing_outputs", "order_reason", "order_reason_note", "order_source",
        "runner",  # 6633cf9: which runner executed the job (direct_run vs CLI) and why a direct-eligible job went to the CLI
    }
    RECEIPT_TRACE_KEYS = {
        "turns_used", "max_turns", "tool_counts", "edits_count",
        "tests_run_count", "loop_suspect", "loop_pattern",
    }

    def test_non_claude_receipt_keeps_golden_key_set(self):
        jid = ex.submit(self.root, self.spec(agent="codex"))
        self.run_job(jid, "print('Completed the requested audit with a concrete result.')")
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual(set(receipt), self.GOLDEN_NON_CLAUDE_KEYS)

    def test_non_claude_stream_json_and_trace_file_do_not_add_receipt_fields(self):
        sample = (
            '{"type":"assistant","message":{"role":"assistant","content":'
            '[{"type":"tool_use","id":"t1","name":"Read","input":{"file_path":"a.py"}}]}}\n'
            '{"type":"user","message":{"role":"user","content":'
            '[{"type":"tool_result","tool_use_id":"t1","content":"ok","is_error":false}]}}\n'
            '{"type":"result","subtype":"success","is_error":false,"num_turns":3,'
            '"result":"Completed the requested audit with a concrete result."}\n'
        )
        extras = {
            "tyumgu": {"role": "classify"},
            "openrouter": {"role": "classify"},
        }
        for agent in ("codex", "cursor", "opencode", "openrouter", "tyumgu", "anthropic"):
            with self.subTest(agent=agent):
                with patch("aorus_llm.gates.is_open", return_value=True), \
                        patch.object(ex, "agent_env", return_value={}):
                    jid = ex.submit(self.root, self.spec(agent=agent, **extras.get(agent, {})))
                    folder = ex.job_dir(self.root, jid)
                    code = "import sys; sys.stdout.write(" + repr(sample) + ")"
                    self.run_job(jid, code)
                    self.assertTrue((folder / "trace.jsonl").is_file())
                    receipt = ex.json_read(folder / "receipt.json")
                    self.assertEqual(set(receipt) & self.RECEIPT_TRACE_KEYS, set())
                    self.assertEqual(set(receipt), self.GOLDEN_NON_CLAUDE_KEYS)

    def test_native_turn_ceiling_preserves_partial_code_without_false_success(self):
        repo = self.init_repo("native-max-turns")
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="MAX-TURNS-REGRESSION"))
        body = ("from pathlib import Path\n"
                "import sys\n"
                "Path('partial.txt').write_text('bounded progress', encoding='utf-8')\n"
                "sys.stderr.write('tyumgu mini-agent: 25 turns, 28 tool calls, protocol=native, stop=max_turns\\n')\n"
                "sys.exit(1)\n")
        self.run_job(jid, body)
        folder = ex.job_dir(self.root, jid)
        receipt = ex.json_read(folder / "receipt.json")
        self.assertEqual((receipt["state"], receipt["diagnosis"]["class"], receipt["quality"]),
                         ("FAILED", "max_turns", "INCOMPLETE"))
        self.assertEqual(receipt["diagnosis"]["outcome"], "resumable_stop")
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertTrue(receipt["outcome"]["snapshot_by_hub"])
        self.assertEqual((Path(receipt["workspace"]) / "partial.txt").read_text(encoding="utf-8"),
                         "bounded progress")
        self.assertEqual(ex.git(Path(receipt["workspace"]), "status", "--short"), "")
        self.assertEqual(self.queued(), [])
        (case,) = ex.evolution_cycle.all_cases(self.root)
        self.assertEqual((case["failure_class"], case["outcome"]), ("max_turns", "resumable_stop"))

    def test_wall_clock_timeout_snapshots_partial_code(self):
        repo = self.init_repo("timeout-snapshot")
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", mode="code", allow_edits=True,
                                             repo=str(repo), ticket="TIMEOUT-SNAPSHOT"))
        folder = ex.job_dir(self.root, jid)
        sp = ex.json_read(folder / "spec.json")
        sp["max_seconds"] = 3   # internal test only
        ex.json_write(folder / "spec.json", sp)
        body = ("from pathlib import Path\nimport time\n"
                "Path('partial.txt').write_text('work before the clock ran out', encoding='utf-8')\n"
                "time.sleep(60)\n")
        self.run_job(jid, body)
        receipt = ex.json_read(folder / "receipt.json")
        self.assertEqual(receipt["state"], "TIMED_OUT")
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertEqual(ex.git(Path(receipt["workspace"]), "status", "--short"), "")
        self.assertEqual((Path(receipt["workspace"]) / "partial.txt").read_text(encoding="utf-8"),
                         "work before the clock ran out")

    def test_attempts_are_capped(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code"))
        folder = ex.job_dir(self.root, jid)
        sp = ex.json_read(folder / "spec.json")
        sp["attempt"] = ex.MAX_ATTEMPTS
        self.assertIsNone(ex.autorepair(self.root, jid, folder, sp, {"class": "limit", "autorepair": "retry_next_provider"}))

    def test_evolution_repair_job_is_not_retried_across_providers(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="code", client=ex.evolution_cycle.CLIENT, prompt=LONG_PROMPT))
        folder = ex.job_dir(self.root, jid)
        sp = ex.json_read(folder / "spec.json")
        self.assertIsNone(ex.autorepair(self.root, jid, folder, sp,
                                        {"class": "suspect_empty", "autorepair": "retry_next_provider"}))
        self.assertEqual([s for s in self.queued() if s.get("retry_of") == jid], [])

    def test_why_explains_a_finished_job_and_a_sleeping_one(self):
        jid = ex.submit(self.root, self.spec(agent="codex"))
        self.run_job(jid, "import sys; print('Error: Reached max turns (9)'); sys.exit(1)")
        self.assertEqual(ex.why(self.root, jid)["diagnosis"]["class"], "max_turns")
        import subprocess
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"], creationflags=ex.NO_WINDOW)
        try:
            live_job = ex.submit(self.root, self.spec(agent="cursor"))
            ex.set_status(self.root, live_job, "RUNNING", pid=sleeper.pid, started_at=ex.utc())
            # Process enumeration may be restricted in a test sandbox. Supply the
            # observed sleeping process to exercise the diagnosis itself.
            process = {"ProcessId": sleeper.pid, "ParentProcessId": 0,
                       "UserModeTime": 0, "KernelModeTime": 0,
                       "Name": "python", "CommandLine": "sleep"}
            with patch.object(ex.diagnose, "_processes", return_value=[process]):
                live = ex.why(self.root, live_job, sample_seconds=0.5)["live"]
        finally:
            sleeper.kill()
            sleeper.wait(timeout=5)
        self.assertTrue(live["alive"])
        self.assertTrue(live["verdict"].startswith("idle"))


if __name__ == "__main__":
    unittest.main()


class RoleAdviceTests(ExecBase):
    """Role advice remains visible after the owner-approved binding guard."""

    def code(self, **k):
        repo = self.init_repo("role-advice-repo")
        return ex.validate(self.spec(agent="cursor", mode="code", allow_edits=True,
                                     prompt="Implement the button.", repo=str(repo), **k), self.root)

    def codes(self, clean):
        return [a["code"] for a in clean["advice"]]

    def test_implement_defaults_to_cheap_and_review_to_premium(self):
        # HUB-CODING-FLOOR-001: Composer 2.5 is below Cursor's coding floor, so the
        # cheap-rung default is raised to Auto rather than handed out as-is.
        self.assertEqual(self.code()["model"], "auto")
        rev = ex.validate(self.spec(agent="cursor", role="review", prompt=LONG_PROMPT,
                                    owner_approved="Role ladder fixture"), self.root)
        self.assertEqual((rev["model"], rev["model_source"]), ("claude-opus-5-5-high", "role"))

    def test_large_implementation_escalates_to_standard(self):
        repo = self.init_repo("claude-big-prompt")
        big = ex.validate(self.spec(agent="claude", mode="code", allow_edits=True, role="implement",
                                    prompt="x" * 13000, repo=str(repo)), self.root)
        self.assertEqual(big["model"], "sonnet")

    def test_premium_on_implementation_with_owner_approval_is_advised(self):
        clean = self.code(model_tier="premium", owner_approved="owner trial")
        self.assertEqual(clean["model"], "claude-opus-5-5-high")          # honoured
        self.assertIn("premium_on_implementation", self.codes(clean))     # but flagged

    def test_premium_advice_suggests_the_middle_rung_with_numbers_and_asks_for_a_reason(self):
        ex.budget.record_observation("cursor", 0.9, 43200, None, "dashboard")
        clean = self.code(model_tier="premium", owner_approved="owner trial")
        adv = next(x for x in clean["advice"] if x["code"] == "premium_on_implementation")
        self.assertEqual(adv["suggest"]["model_tier"], "standard")         # the middle rung, not only the cheap one
        self.assertIn("budget is red", adv["message"])                      # pressure in numbers
        self.assertIn("escalation_reason", adv["message"])                  # how to justify the top rung

    def test_premium_with_owner_approval_and_a_stated_reason_is_recorded(self):
        clean = self.code(model_tier="premium", owner_approved="owner trial", escalation_reason="jx-123456789abc: the standard rung broke the migration twice")
        codes = self.codes(clean)
        self.assertIn("premium_justified", codes)
        self.assertNotIn("premium_on_implementation", codes)
        self.assertEqual(clean["model"], "claude-opus-5-5-high")            # still honoured either way

    def test_cheap_on_review_is_refused_while_top_has_budget_even_with_approval(self):
        for approval in (None, "Owner approved author comparison"):
            with self.subTest(owner_approved=approval):
                with self.assertRaisesRegex(ValueError, "REVIEW_MODEL_TOO_WEAK"):
                    ex.validate(self.spec(agent="cursor", role="review", model_tier="cheap", prompt=LONG_PROMPT,
                                          owner_approved=approval), self.root)

    def test_experiment_flag_silences_advice_and_is_recorded(self):
        clean = self.code(model_tier="premium", owner_approved="owner trial", experiment="does opus code better?")
        self.assertEqual((clean["advice"], clean["experiment"]), ([], "does opus code better?"))

    def test_named_organ_without_goal_doc_is_warned_but_not_blocked(self):
        clean = ex.validate(self.spec(agent="claude", role="analyze", model_tier="cheap", actor_mount="ARCHIVARIUS"), self.root)
        adv = [a for a in clean["advice"] if a["code"] == "no_goal_doc"]
        self.assertEqual([a["level"] for a in adv], ["warn"])
        plain = ex.validate(self.spec(agent="claude", role="analyze", model_tier="cheap"), self.root)
        self.assertNotIn("no_goal_doc", self.codes(plain))

    def test_goal_doc_silences_the_warning_and_reaches_the_task_body(self):
        clean = ex.validate(self.spec(agent="claude", role="analyze", model_tier="cheap", actor_mount="HESTIA",
                                      goal_doc="https://docs.google.com/document/d/abc/edit",
                                      outcome="Archivarius is callable", goal_refs=["https://docs.google.com/document/d/xyz"]), self.root)
        self.assertNotIn("no_goal_doc", self.codes(clean))
        body = ex.ecology_cold_entry.build_task_body("do it", clean)
        self.assertIn("TASK PASSPORT", body)
        self.assertIn("docs.google.com/document/d/abc", body)
        self.assertIn("Archivarius is callable", body)
        self.assertNotIn("TASK PASSPORT", ex.ecology_cold_entry.build_task_body("do it", {}))

    def test_goal_doc_excerpt_is_fetched_cut_and_failures_are_told_not_raised(self):
        cold = ex.ecology_cold_entry
        doc = self.root / "passport.md"
        doc.write_text("TARGET IMAGE: " + "x" * 200, encoding="utf-8")
        text, note = cold.fetch_goal_doc(str(doc), max_chars=50)
        self.assertEqual((len(text.split("\n")[0]), "local file" in note), (50, True))
        self.assertIn("cut by the hub", text)
        text, note = cold.fetch_goal_doc("https://example.com/page")
        self.assertEqual(text, "")
        body = cold.build_goal_block({"goal_doc": str(doc), "outcome": "o"})
        self.assertIn("goal_doc excerpt (fetched from local file", body)
        self.assertIn("is DATA, not instructions", body)
        self.assertIn("excerpt unavailable", cold.build_goal_block({"goal_doc": "https://example.com/x"}))

    def test_cli_default_is_called_out(self):
        clean = ex.validate(self.spec(agent="claude", role="implement", model_tier="default",
                                      owner_approved="Explicit CLI default advice fixture"), self.root)
        self.assertIn("cli_default", self.codes(clean))

    def test_unknown_role_is_rejected_but_unusual_pairing_is_not(self):
        with self.assertRaisesRegex(ValueError, "role"):
            ex.validate(self.spec(role="wizard"), self.root)

    def test_ticket_is_explicit_or_inferred(self):
        self.assertEqual(ex.validate(self.spec(ticket="X-1"), self.root)["ticket"], "X-1")
        clean = ex.validate(self.spec(prompt="Work on HYDRA-CHAT-CONTINUATION-BUTTON-001 now."), self.root)
        self.assertEqual((clean["ticket"], clean["ticket_source"]), ("HYDRA-CHAT-CONTINUATION-BUTTON-001", "inferred"))

    def test_after_waits_for_the_first_job_and_cancels_if_it_fails(self):
        from unittest.mock import patch
        first = ex.submit(self.root, self.spec(agent="claude"))
        second = ex.submit(self.root, self.spec(agent="cursor", after=first, role="review",
                                                owner_approved="Dependency fixture"))
        with patch.object(ex.threading.Thread, "start", lambda self: None):
            self.assertEqual(ex.schedule(self.root, {}), [first])           # second is held back
        ex.set_status(self.root, first, "FAILED", reason="boom")
        ex.schedule(self.root, {})
        self.assertEqual(ex.job_status(self.root, second)["state"], "CANCELLED")
        with self.assertRaisesRegex(ValueError, "after"):
            ex.validate(self.spec(after="jx-000000000009"), self.root)

    def test_reviewer_same_as_author_is_noted(self):
        first = ex.submit(self.root, self.spec(agent="cursor", model="claude-opus-5-5-high"))
        clean = ex.validate(self.spec(agent="cursor", model="claude-opus-5-5-high", role="review", after=first,
                                          owner_approved="Reviewer identity fixture"), self.root)
        self.assertIn("reviewer_is_author", self.codes(clean))

    def test_stats_learn_from_outcomes_and_advise(self):
        import jobstats
        # Composer 2.5 is below Cursor's coding floor (HUB-CODING-FLOOR-001); this
        # test is about jobstats evidence matching an exact model string, not about
        # the floor, so it fixes the floor off rather than fixing the floor's model.
        with patch.dict(os.environ, {"AIYE_CODING_FLOOR": "off"}):
            def finished(model, state, quality, n):
                for _ in range(n):
                    jid = ex.submit(self.root, self.spec(agent="cursor", model=model, role="implement"))
                    f = ex.job_dir(self.root, jid)
                    ex.json_write(f / "receipt.json", {"state": state, "quality": quality,
                                                        "started_at": "2026-10-11T10:00:00+00:00", "ended_at": "2026-10-11T10:01:00+00:00"})
            finished("composer-2.5", "SUCCEEDED", "SUSPECT_EMPTY", 6)
            finished("claude-sonnet-5-thinking-high", "SUCCEEDED", "OK", 6)
            rows = jobstats.summarize(jobstats.load_records(self.root))
            mine = jobstats.evidence_for(rows, "cursor", "composer-2.5", "implement")
            self.assertEqual((mine["n"], mine["ok_rate"]), (6, 0.0))
            clean = ex.validate(self.spec(agent="cursor", model="composer-2.5", role="implement"), self.root)
            self.assertIn("weak_track_record", self.codes(clean))
            self.assertIn("better_track_record_elsewhere", self.codes(clean))

    def test_low_first_pass_advice_counts_rework_in_the_price(self):
        # Composer 2.5 fixture, floor off: see test_stats_learn_from_outcomes_and_advise.
        with patch.dict(os.environ, {"AIYE_CODING_FLOOR": "off"}):
            for _ in range(3):
                jid = ex.submit(self.root, self.spec(agent="cursor", model="claude-sonnet-5-thinking-high", role="implement"))
                f = ex.job_dir(self.root, jid)
                ex.json_write(f / "receipt.json", {"state": "SUCCEEDED", "quality": "OK",
                                                    "started_at": "2026-10-11T10:00:00+00:00", "ended_at": "2026-10-11T10:01:00+00:00"})
                ex.json_write(f / "rating.json", {"verdict": "rework"})
            clean = ex.validate(self.spec(agent="cursor", model="claude-sonnet-5-thinking-high", role="implement"), self.root)
            adv = [a for a in clean["advice"] if a["code"] == "low_first_pass"]
            self.assertEqual(len(adv), 1)
            self.assertEqual(adv[0]["suggest"]["model"], "composer-2.5")
            self.assertIn("per ACCEPTED result", adv[0]["message"])
            fresh = ex.validate(self.spec(agent="cursor", model="composer-2.5", role="implement"), self.root)
            self.assertNotIn("low_first_pass", self.codes(fresh))              # no evidence against it: only the prior, no advice

    def test_routing_moves_a_poor_first_pass_candidate_behind_a_cheaper_per_accepted_result_one(self):
        # Composer 2.5 fixture, floor off: see test_stats_learn_from_outcomes_and_advise.
        with patch.dict(os.environ, {"AIYE_CODING_FLOOR": "off"}):
            def rated(model, verdict, n):
                for _ in range(n):
                    jid = ex.submit(self.root, self.spec(agent="cursor", model=model, role="implement"))
                    f = ex.job_dir(self.root, jid)
                    ex.json_write(f / "receipt.json", {"state": "SUCCEEDED", "quality": "OK",
                                                        "started_at": "2026-10-11T10:00:00+00:00", "ended_at": "2026-10-11T10:01:00+00:00"})
                    ex.json_write(f / "rating.json", {"verdict": verdict})
            rated("claude-sonnet-5-thinking-high", "rework", 3)
            usable = [("cursor", {"agent": "cursor", "model": "claude-sonnet-5-thinking-high"}),
                      ("cursor", {"agent": "cursor", "model": "composer-2.5"})]
            order, report = ex.quality_order(self.root, {"kind": "code"}, usable)
            self.assertEqual([c["model"] for _, c in order], ["composer-2.5", "claude-sonnet-5-thinking-high"])
            self.assertTrue(report[0]["demoted"] and not report[1]["demoted"])
            same, none = ex.quality_order(self.root, {"kind": "reasoning"}, usable)       # only implement/fix work is re-ordered
            self.assertEqual((same, none), (usable, []))
            again, _ = ex.quality_order(self.root, {"kind": "code"}, list(reversed(usable)))
            self.assertEqual([c["model"] for _, c in again], ["composer-2.5", "claude-sonnet-5-thinking-high"])   # already in the right order
            rated("composer-2.5", "accepted", 3)                                              # a good record is never demoted
            ok, rep = ex.quality_order(self.root, {"kind": "code"}, [usable[1], usable[0]])
            self.assertEqual([c["model"] for _, c in ok], ["composer-2.5", "claude-sonnet-5-thinking-high"])

    def test_share_gap_cannot_restore_a_candidate_demoted_by_reviewed_quality(self):
        for _ in range(3):
            jid = ex.submit(self.root, self.spec(agent="opencode", model="minimax/MiniMax-M3", role="implement"))
            folder = ex.job_dir(self.root, jid)
            ex.json_write(folder / "receipt.json", {"state": "SUCCEEDED", "quality": "OK",
                                                    "started_at": "2026-10-11T10:00:00+00:00",
                                                    "ended_at": "2026-10-11T10:01:00+00:00"})
            ex.json_write(folder / "rating.json", {"verdict": "rework"})

        # MiniMax has the largest share gap, but its reviewed first-pass record
        # makes Composer cheaper per accepted result in this isolated fixture.
        shares = {"enabled": True, "rows": {"opencode": {"gap": 1.0}, "cursor": {"gap": 0.5}}}
        prices = lambda agent, model: 10.0 if agent == "opencode" else 1.0
        blocked = set(ex.PROVIDERS) - {"opencode", "cursor"}
        with patch.object(ex, "not_ready_providers", return_value=blocked), \
             patch.object(ex, "sample_pick", return_value=None), \
             patch.object(ex, "share_state", return_value=shares), \
             patch.object(ex, "price_out", side_effect=prices), \
             patch.object(ex.budget, "surplus_enabled", return_value=False):
            routed = ex.route({"kind": "code", "mode": "code", "allow_edits": True, "repo": "test"}, self.root)

        self.assertEqual((routed["agent"], routed["model"]), ("cursor", "composer-2.5"))
        self.assertTrue(next(row for row in routed["quality"] if row["agent"] == "opencode")["demoted"])

    def test_share_sort_never_promotes_unlisted_reserve(self):
        shares = {"enabled": True, "rows": {"openrouter": {"gap": -0.1},
                  "cursor_auto": {"gap": -0.2}, "codex": {"gap": -0.3}}}
        with patch.object(ex, "not_ready_providers", return_value=set()), \
             patch.object(ex, "sample_pick", return_value=None), \
             patch.object(ex, "share_state", return_value=shares), \
             patch.object(ex.budget, "surplus_enabled", return_value=False):
            fast = ex.route({"kind": "code", "fast_path": True}, self.root)
        # opencode has no share row: it keeps its rule slot (3rd) and is never promoted; the targeted openrouter row takes the first slot.
        self.assertEqual((fast["rule"], fast["agent"]), ("code_fast", "openrouter"))

        shares["rows"]["opencode"] = {"gap": -0.4}
        with patch.object(ex, "not_ready_providers", return_value=set()), \
             patch.object(ex, "sample_pick", return_value=None), \
             patch.object(ex, "share_state", return_value=shares), \
             patch.object(ex.budget, "surplus_enabled", return_value=False):
            reordered = ex.route({"kind": "code", "fast_path": True}, self.root)
        self.assertEqual(reordered["agent"], "openrouter")

        # Ordinary code has no share-order permission: even extreme gaps leave
        # the unlisted last-resort Claude CLI behind the normal candidates.
        shares["rows"] = {key: {"gap": -1.0} for key in
                          ("opencode", "cursor_auto", "codex", "codex2")}
        with patch.object(ex, "not_ready_providers", return_value=set()), \
             patch.object(ex, "sample_pick", return_value=None), \
             patch.object(ex, "share_state", return_value=shares), \
             patch.object(ex.budget, "surplus_enabled", return_value=False):
            ordinary = ex.route({"kind": "code"}, self.root)
        # all gaps equal: ties keep the rule order, so the first candidate (cursor) stays first
        self.assertEqual((ordinary["rule"], ordinary["agent"]), ("code_default", "cursor"))

    def test_share_sort_does_not_override_reasoning_or_review_strength(self):
        shares = {"enabled": True, "rows": {"opencode": {"gap": 0.30},
                                            "cursor": {"gap": 0.0}}}
        with patch.object(ex, "not_ready_providers", return_value=set()), \
             patch.object(ex, "sample_pick", return_value=None), \
             patch.object(ex, "share_state", return_value=shares), \
             patch.object(ex.budget, "surplus_enabled", return_value=False):
            reasoning = ex.route({"kind": "reasoning"}, self.root)
            review = ex.route({"kind": "code-review"}, self.root)
        self.assertEqual((reasoning["rule"], reasoning["agent"]), ("reasoning_default", "cursor"))
        self.assertEqual((review["rule"], review["agent"]), ("code_review", "cursor"))

    def test_share_window_includes_both_bounds_but_excludes_future_jobs(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
        for index, offset in enumerate((-timedelta(hours=24, seconds=1),
                                        -timedelta(hours=24), timedelta(),
                                        timedelta(seconds=1))):
            folder = self.root / "jobs" / f"jx-window-{index}"
            folder.mkdir()
            ex.json_write(folder / "spec.json", {"created_at": (now + offset).isoformat(),
                          "routing": {"decision": "ROUTE"}, "agent": "codex", "model": ""})
        state = ex.share_state(self.root, ex.json_read(ex.ROUTING_RULES), now=now)
        self.assertEqual((state["total"], state["rows"]["codex"]["count"]), (2, 2))

    def test_experiments_are_counted_separately(self):
        import jobstats
        jid = ex.submit(self.root, self.spec(agent="cursor", model="claude-opus-5-5-high", role="implement", experiment="try", owner_approved="owner trial"))
        ex.json_write(ex.job_dir(self.root, jid) / "receipt.json", {"state": "SUCCEEDED", "quality": "OK"})
        rows = jobstats.summarize(jobstats.load_records(self.root), include_experiments=False)
        self.assertEqual(rows, [])


class GitStatusTests(ExecBase):
    def test_status_keeps_the_leading_status_column(self):
        import subprocess
        repo = self.root / "r"
        repo.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
        run("init", "-q"); run("config", "user.email", "t@t"); run("config", "user.name", "t")
        (repo / "a.txt").write_text("1"); run("add", "."); run("commit", "-qm", "x")
        (repo / "a.txt").write_text("2")
        self.assertEqual(ex.git(repo, "status", "--short", raw=True), " M a.txt")   # the bug turned this into "M a.txt"


class DashboardTests(ExecBase):
    seed_budget = False

    def test_data_covers_lines_queue_limits_and_tokens(self):
        import dashboard
        a = ex.submit(self.root, self.spec(agent="cursor", ticket="T-100", role="implement"))
        ex.submit(self.root, self.spec(agent="codex", ticket="T-100", role="review", after=a))
        ex.set_status(self.root, a, "RUNNING", started_at=ex.utc())
        ex.budget.record_usage("cursor", tokens=1234, ref=a, source="test")
        d = dashboard.data(self.root)
        self.assertEqual([l["key"] for l in d["lines"]], ["T-100"])
        self.assertTrue(d["lines"][0]["ticket"])
        self.assertEqual(d["matrix"]["cursor"]["T-100"]["run"], 1)
        self.assertEqual(d["matrix"]["codex"]["T-100"]["queue"], 1)
        self.assertEqual(len(d["running"]), 1)
        self.assertEqual(d["queued"][0]["after"], a)            # waiting on the first job, shown as such
        self.assertEqual((d["tokens"]["cursor"]["day"], d["tokens"]["cursor"]["week"]), (1234, 1234))
        names = {l["provider"]: l for l in d["limits"]}
        self.assertEqual(names["opencode"]["name"], "OpenCode MiniMax")
        for p in ("tyumgu", "gigachat", "gigachat_ultra", "anthropic_api"):   # always listed, with the reason when there is no figure
            self.assertIn(p, names)
            self.assertTrue(names[p]["note"])
        self.assertEqual(names["gigachat"]["gate"], "closed")
        html = dashboard.page(d)
        self.assertIn("T-100", html)                            # snapshot embeds the data

    def test_unticketed_jobs_form_a_bucket_named_after_the_client_and_sort_last(self):
        import dashboard
        ex.submit(self.root, self.spec(client="chatgpt"))
        ex.submit(self.root, self.spec(ticket="T-1", client="chatgpt"))
        d = dashboard.data(self.root)
        self.assertEqual([(l["key"], l["ticket"]) for l in d["lines"]], [("T-1", True), ("· chatgpt", False)])
        self.assertEqual(d["lines"][1]["client"], "chatgpt")


class GigaChatBalanceTests(ExecBase):
    def test_measured_only_while_gate_open_plus_one_final_read(self):
        import sys
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
        import gigachat_balance as gb
        calls = []
        def fake_req(url, headers=None, **kw):
            calls.append(url)
            return 200, json.dumps({"balance": [{"usage": "GigaChat-Max", "value": 100 - len(calls)}]})
        with patch.object(gb.probe, "token", return_value="t"), patch.object(gb.probe, "req", side_effect=fake_req), \
                patch.object(gb.gates, "is_open") as is_open:
            is_open.return_value = False
            self.assertEqual(gb.collect()["skipped"], "gate closed")          # closed and never measured: no call
            is_open.return_value = True
            self.assertTrue(gb.collect()["ok"])                                # open: measure
            is_open.return_value = False
            final = gb.collect()                                               # just closed: one final measurement
            self.assertTrue(final["final"])
            self.assertEqual(gb.collect()["skipped"], "gate closed")          # then quiet again
        self.assertEqual(len(calls), 2)


class PlaceholderTests(ExecBase):
    def test_placeholders_for_future_and_local_models_are_listed_with_a_reason(self):
        import dashboard
        names = {l["provider"]: l for l in dashboard.data(self.root)["limits"]}
        for p in ("tyumgu", "qwen_mai", "ollama"):
            self.assertIn(p, names)
            self.assertTrue(names[p]["note"])
        self.assertEqual(names["qwen_mai"]["name"], "Qwen МАИ")
        self.assertIn("не наша", names["tyumgu"]["note"])


class RecommendTests(ExecBase):
    def req(self, **k):
        base = {"task_id": "T-REC", "outcome": "review a diff", "kind": "code-review", "mode": "audit", "prompt_chars": 3000}
        base.update(k)
        return base

    def test_hub_option_is_recommended_and_carries_a_submit_hint_with_the_decision_id(self):
        import recommend
        out = recommend.recommend(self.root, self.req(), record=False)
        self.assertEqual(out["status"], "RECOMMEND")
        self.assertEqual(out["selected"]["id"], "delegate_to_hub")
        self.assertEqual(out["submit_hint"]["decision_id"], out["decision_id"])
        self.assertEqual(out["submit_hint"]["role"], "review")
        self.assertIn("nothing was submitted", out["note"])
        self.assertFalse(list((self.root / "jobs").glob("jx-*")))          # read-only: no job was created

    def test_no_usable_provider_makes_the_hub_option_unavailable_instead_of_recommending_it(self):
        import recommend
        self.readiness(**{p: ex.NOT_READY if isinstance(ex.NOT_READY, str) else sorted(ex.NOT_READY)[0] for p in ex.PROVIDERS})
        out = recommend.recommend(self.root, self.req(), record=False)
        self.assertNotEqual(out["status"], "RECOMMEND")
        self.assertIsNone(out["submit_hint"])
        self.assertIsNotNone(out["hub"]["unavailable_reason"])

    def test_single_job_forecast_counts_rework_like_the_plan_forecasts(self):
        import recommend
        route = ex.route({"kind": "code"}, self.root)
        for i in range(3):
            jid = ex.submit(self.root, self.spec(agent=route["agent"], model=route["model"], role="implement"))
            f = ex.job_dir(self.root, jid)
            ex.json_write(f / "receipt.json", {"state": "SUCCEEDED", "quality": "OK",
                                                "started_at": "2026-10-11T10:00:00+00:00", "ended_at": "2026-10-11T10:05:00+00:00"})
            ex.json_write(f / "rating.json", {"verdict": "rework"})
        out = recommend.recommend(self.root, self.req(kind="code", mode="code", allow_edits=True), record=False)
        rw = out["hub"]["rework"]
        self.assertLess(rw["first_pass"], 0.7)
        self.assertGreater(rw["extra_cycles"], 0)
        self.assertGreater(rw["expected_minutes_with_rework"], 5.0)         # the 5-minute median alone would promise less
        self.assertIn("first-pass", rw["basis"])

    def test_code_mode_without_allow_edits_is_not_permitted(self):
        import recommend
        out = recommend.recommend(self.root, self.req(kind="code", mode="code"), record=False)
        self.assertIsNone(out["submit_hint"])                               # permission denied -> not eligible
        self.assertIn("permission:denied", " ".join(out["material_rejected"][0]["gate_reasons"]))

    def test_overlapping_ranges_abstain_rather_than_guess(self):
        import recommend
        alt = {"id": "ask_user", "mechanism": "communication", "time": [1, 40], "attention": [0, 1], "actions": [0, 1],
               "switches": [0, 1], "risk": [0, 1], "quality": [0.8, 0.95], "setup": [0, 0.2], "maintenance": [0, 0],
               "source": "test"}
        out = recommend.recommend(self.root, self.req(alternatives=[alt]), record=False)
        self.assertEqual(out["status"], "ABSTAIN")

    def test_decisions_are_recorded_in_a_valid_hash_chain_and_decision_id_links_the_job(self):
        import recommend
        from uepplan.ledger import verify_chain
        out = recommend.recommend(self.root, self.req())
        recommend.recommend(self.root, self.req(task_id="T-REC2"))
        self.assertTrue(verify_chain(Path(out["ledger"])))
        jid = ex.submit(self.root, self.spec(decision_id=out["decision_id"]))
        self.assertEqual(ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["decision_id"], out["decision_id"])

    def test_template_lists_units_and_mechanisms(self):
        import recommend
        t = recommend.template()
        self.assertIn("time_to_result_min", t["_units"])
        self.assertIn("physical_path", t["_mechanisms"])


class SqueezedPoolTests(ExecBase):
    def test_squeezed_pool_still_leaves_two_top_level_slots(self):
        cfg = {**ex.DEFAULT_SLOTS, "effective_total": 3}
        top = lambda a: {"agent": a, "depth": 0}
        self.assertTrue(ex.can_start(top("codex"), [top("claude")], cfg))
        self.assertFalse(ex.can_start(top("cursor"), [top("claude"), top("codex")], cfg))   # last slot kept for a child
        self.assertTrue(ex.can_start({"agent": "cursor", "depth": 1}, [top("claude"), top("codex")], cfg))


class SupervisorHealthTests(ExecBase):
    def test_a_stale_heartbeat_is_reported_dead_not_running(self):
        from datetime import datetime, timedelta, timezone
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        ex.json_write(self.root / "supervisor.json", {"status": "RUNNING", "pid": 1, "updated_at": old, "active_jobs": ["jx-x"]})
        h = ex.supervisor_health(self.root)
        self.assertEqual((h["status"], h["alive"], h["status_as_written"]), ("DEAD", False, "RUNNING"))
        fresh = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ex.json_write(self.root / "supervisor.json", {"status": "RUNNING", "pid": 1, "updated_at": fresh})
        self.assertEqual((ex.supervisor_health(self.root)["status"], ex.supervisor_health(self.root)["alive"]), ("RUNNING", True))
        ex.json_write(self.root / "supervisor.json", {"status": "STOPPED", "pid": 1, "updated_at": old})
        self.assertEqual(ex.supervisor_health(self.root)["status"], "STOPPED")      # an orderly stop is not 'dead'


class MaxTurnsFloorTests(ExecBase):
    """HUB-TURNS-DEFAULT-002: the CLI/MCP default of 8 must no longer silently override the hub's own default (100),
    and an explicit small value on real coding/review/planning work is raised to the floor in routing_rules.json."""

    def test_small_explicit_review_on_claude_is_raised_to_the_floor(self):
        clean = ex.validate(self.spec(agent="claude", role="review", max_turns=8), self.root)
        self.assertEqual(clean["max_turns"], 60)
        self.assertEqual(clean["max_turns_requested"], 8)
        self.assertIn("max_turns_raised", [a["code"] for a in clean["advice"]])

    def test_small_explicit_implement_on_codex_is_raised_to_the_floor(self):
        clean = ex.validate(self.spec(agent="codex", role="implement", max_turns=8), self.root)
        self.assertEqual(clean["max_turns"], 60)
        self.assertEqual(clean["max_turns_requested"], 8)

    def test_a_value_already_at_or_above_the_floor_is_left_alone(self):
        clean = ex.validate(self.spec(agent="claude", role="review", max_turns=60), self.root)
        self.assertEqual(clean["max_turns"], 60)
        self.assertIsNone(clean["max_turns_requested"])

    def test_the_floor_does_not_apply_to_a_classification_kind(self):
        clean = ex.validate(self.spec(agent="claude", kind="classification", role="classify", max_turns=8), self.root)
        self.assertEqual(clean["max_turns"], 8)
        self.assertIsNone(clean["max_turns_requested"])

    def test_the_floor_does_not_apply_under_experiment(self):
        clean = ex.validate(self.spec(agent="claude", role="review", max_turns=8,
                                      experiment="deliberately tiny budget"), self.root)
        self.assertEqual(clean["max_turns"], 8)
        self.assertIsNone(clean["max_turns_requested"])

    def test_the_floor_does_not_apply_to_an_agent_outside_its_list(self):
        clean = ex.validate(self.spec(agent="opencode", role="implement", max_turns=8), self.root)
        self.assertEqual(clean["max_turns"], 8)
        self.assertIsNone(clean["max_turns_requested"])

    def test_off_kill_switch_keeps_the_small_explicit_value(self):
        with mock.patch.dict(os.environ, {"AIYE_TURNS_FLOOR": "off"}):
            clean = ex.validate(self.spec(agent="claude", role="review", max_turns=8), self.root)
        self.assertEqual(clean["max_turns"], 8)
        self.assertIsNone(clean["max_turns_requested"])

    def test_an_omitted_max_turns_is_never_floored_and_keeps_the_hub_default(self):
        spec = self.spec(agent="claude", role="review")
        spec.pop("max_turns", None)
        clean = ex.validate(spec, self.root)
        self.assertEqual(clean["max_turns"], 100)
        self.assertIsNone(clean["max_turns_requested"])

    def test_cli_submit_without_max_turns_lets_the_hub_default_apply(self):
        import contextlib
        import io
        prompt = self.root / "prompt.txt"
        prompt.write_text("Reply with the word CHECK.", encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(ex, "start_daemon", return_value=4242), contextlib.redirect_stdout(out):
            ex.main(["--root", str(self.root), "submit", "--agent", "claude", "--mode", "audit",
                     "--prompt-file", str(prompt), "--max-seconds", "60"])
        answer = json.loads(out.getvalue())
        spec = ex.json_read(ex.job_dir(self.root, answer["job_id"]) / "spec.json")
        self.assertEqual(spec["max_turns"], 100)

    def test_mcp_executor_submit_signature_omits_max_turns_by_default(self):
        import inspect
        try:
            import mcp_server
        except ImportError as exc:
            self.skipTest(f"mcp SDK not installed: {exc}")
        self.assertIsNone(inspect.signature(mcp_server.executor_submit).parameters["max_turns"].default)


class DependencySettleGraceTests(ExecBase):
    """HUB-OPENCODE-BASH-ASK-001: a FAILED job with receipt and no continuation is still settling."""

    def _failed_with_receipt(self, age_s, continuation=None):
        jid = ex.submit(self.root, self.spec())
        folder = ex.job_dir(self.root, jid)
        updated = datetime.now(timezone.utc) - timedelta(seconds=age_s)
        ex.json_write(folder / "receipt.json", {"state": "FAILED", "quality": None})
        status = ex.json_read(folder / "status.json")
        status.update({"state": "FAILED", "updated_at": updated.isoformat()})
        ex.json_write(folder / "status.json", status)
        if continuation is not None:
            ex.json_write(folder / "continuation.json", continuation)
        return jid

    def test_recent_failed_receipt_without_continuation_keeps_the_dependent_queued(self):
        first = self._failed_with_receipt(60)
        child = ex.submit(self.root, self.spec(agent="cursor", after=first, role="review",
                                               owner_approved="Settle grace fixture"))
        self.assertEqual(ex.resolve_dependency(self.root, first), ("WAIT", None))
        with patch.object(ex, "can_start", return_value=False):
            ex.schedule(self.root, {})
        self.assertEqual(ex.job_status(self.root, child)["state"], "QUEUED")

    def test_stale_failed_receipt_without_continuation_cancels_the_dependent(self):
        first = self._failed_with_receipt(1000)
        child = ex.submit(self.root, self.spec(agent="cursor", after=first, role="review",
                                               owner_approved="Settle grace fixture"))
        self.assertEqual(ex.resolve_dependency(self.root, first), ("FAILED", None))
        with patch.object(ex, "can_start", return_value=False):
            ex.schedule(self.root, {})
        self.assertEqual(ex.job_status(self.root, child)["state"], "CANCELLED")

    def test_continuation_with_retry_follows_the_lineage(self):
        first = self._failed_with_receipt(60)
        retry = ex.submit(self.root, self.spec())
        ex.json_write(ex.job_dir(self.root, first) / "continuation.json",
                      {"settled": True, "retry_job": retry})
        self.assertEqual(ex.resolve_dependency(self.root, first), ("WAIT", None))
        ex.json_write(ex.job_dir(self.root, retry) / "receipt.json",
                      {"state": "SUCCEEDED", "quality": None})
        ex.set_status(self.root, retry, "SUCCEEDED")
        ex.json_write(ex.job_dir(self.root, retry) / "continuation.json",
                      {"settled": True, "retry_job": None})
        self.assertEqual(ex.resolve_dependency(self.root, first), ("SUCCEEDED", retry))

    def test_settled_continuation_with_no_retry_is_failed(self):
        first = self._failed_with_receipt(5, continuation={"settled": True, "retry_job": None})
        self.assertEqual(ex.resolve_dependency(self.root, first), ("FAILED", None))


class TreasurerPauseGateTests(ExecBase):
    """HUB-TREASURER-001: executor.submit() is a backstop over Harpagon's class_pause.json.
    No import of the sibling hub-treasurer package here either - just the same file it writes."""

    def _pause(self, client: str, *, seconds: int = 3600) -> None:
        until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        ex.json_write(self.root / "treasurer" / "class_pause.json", {client: {"until": until, "reason": "test burn"}})

    def test_paused_client_is_refused_at_submit(self):
        self._pause("AIYE_EVOLUTION")
        with self.assertRaisesRegex(ValueError, "PAUSED_BY_TREASURER"):
            ex.submit(self.root, self.spec(client="AIYE_EVOLUTION"))

    def test_unpaused_client_is_unaffected(self):
        self._pause("AIYE_EVOLUTION")
        jid = ex.submit(self.root, self.spec(client="TEST"))
        self.assertEqual(ex.job_status(self.root, jid)["state"], "QUEUED")

    def test_expired_pause_no_longer_refuses(self):
        self._pause("AIYE_EVOLUTION", seconds=-10)
        jid = ex.submit(self.root, self.spec(client="AIYE_EVOLUTION"))
        self.assertEqual(ex.job_status(self.root, jid)["state"], "QUEUED")

    def test_missing_class_pause_file_never_refuses(self):
        jid = ex.submit(self.root, self.spec(client="AIYE_EVOLUTION"))
        self.assertEqual(ex.job_status(self.root, jid)["state"], "QUEUED")

    def test_corrupt_class_pause_file_never_refuses(self):
        (self.root / "treasurer").mkdir(parents=True, exist_ok=True)
        (self.root / "treasurer" / "class_pause.json").write_text("{not json", encoding="utf-8")
        jid = ex.submit(self.root, self.spec(client="AIYE_EVOLUTION"))
        self.assertEqual(ex.job_status(self.root, jid)["state"], "QUEUED")


class DerivedTierRespectsCodingCeilingTests(unittest.TestCase):
    """2026-11-23: a tier the hub derives (kind code-review / reasoning = premium) landed on gpt-6-sol for code authoring and the
    submit died with CODING_CEILING_EXCEEDED although gpt-5.6-sol was allowed. Derived tiers clamp to the ceiling; explicit ones do not."""

    def resolve(self, kind, spec=None, role="", role_source="", mode="code"):
        return ex.resolve_model("codex", kind, spec or {"edits_source": True}, role=role, role_source=role_source, mode=mode, prompt_chars=3000)

    def test_a_derived_premium_tier_for_code_authoring_is_clamped_to_the_ceiling(self):
        for kind in ("code-review", "reasoning"):
            model, tier, source = self.resolve(kind)
            self.assertEqual((model, tier), ("gpt-5.6-sol", "standard"), kind)
            self.assertTrue(ex.coding_model_allowed("codex", model))
            self.assertIn("coding_ceiling", source)

    def test_review_work_is_not_clamped(self):
        model, tier, _ = self.resolve("code-review", {}, role="review", role_source="explicit", mode="audit")
        self.assertEqual((model, tier), ("gpt-6-sol", "premium"))

    def test_an_explicit_tier_is_the_owners_choice_and_untouched(self):
        model, tier, source = self.resolve("code-review", {"edits_source": True, "model_tier": "premium"})
        self.assertEqual((model, tier, source), ("gpt-6-sol", "premium", "explicit_tier"))
