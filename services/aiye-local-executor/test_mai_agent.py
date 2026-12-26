"""Qwen MAI hub agent (HUB-MAI-GATE-001): direct answer-only provider, owner-gated, SecretRef only."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import block
import direct
import direct_run
import executor as ex
from test_executor import ExecBase


FAKE_KEY = "sk-mai-test-key-not-real"


class MaiAgentTests(ExecBase):
    def open_gate(self):
        from aorus_llm import gates
        gates.open_gate("mai", 1, "test", "pytest")

    def test_mai_is_a_provider_with_two_slots(self):
        self.assertIn("mai", ex.PROVIDERS)
        self.assertEqual(ex.DEFAULT_SLOTS["per_agent"]["mai"], 2)
        self.assertIn("mai", ex.FREE_ANSWER_AGENTS)

    def test_a_closed_gate_blocks_submit_and_auto_never_picks_mai(self):
        self.assertIn("mai", block.agents(self.root))
        with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER: mai"):
            ex.validate(self.spec(agent="mai", role="classify"), self.root)
        self.assertNotEqual(ex.route({"kind": "classification"}, self.root)["agent"], "mai")

    def test_an_open_or_default_open_gate_lets_the_agent_through(self):
        self.open_gate()
        self.assertNotIn("mai", block.agents(self.root))
        clean = ex.validate(self.spec(agent="mai", role="classify", kind="classification",
                                      direct=True, model="mai/qwen3.8-flash-next"), self.root)
        self.assertEqual(clean["agent"], "mai")
        from aorus_llm import gates
        gates.close_gate("mai", "pytest")
        gates.set_default("mai", True, "owner: MAI is open by default", "pytest")
        self.assertNotIn("mai", block.agents(self.root))

    def test_classification_and_extraction_are_direct_eligible(self):
        self.assertIn("mai", direct.DIRECT_AGENTS)
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "classification", "direct": True}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "extraction", "direct": True}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "classification"}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "reasoning"}))
        self.assertTrue(direct.eligible("mai", "audit", {"kind": "code-review", "role": "review"}))

    def test_repo_code_project_or_opt_out_are_not_direct(self):
        self.assertFalse(direct.eligible("mai", "code", {"kind": "classification"}))
        self.assertFalse(direct.eligible("mai", "audit", {"kind": "classification", "repo": r"C:\r"}))
        self.assertFalse(direct.eligible("mai", "audit", {"kind": "classification", "project_target": "HYDRA"}))
        self.assertFalse(direct.eligible("mai", "audit", {"kind": "classification", "actor_mount": "HESTIA"}))
        self.assertFalse(direct.eligible("mai", "audit", {"kind": "classification", "direct": False}))
        self.assertFalse(direct.eligible("mai", "audit", {"direct": True}, prompt_chars=direct.MAX_PROMPT_CHARS + 1))

    def test_explicit_mai_takes_repository_work_but_not_sensitive(self):  # owner 2026-12-20: MAI is an ordinary opencode worker; only sensitive work is refused
        self.open_gate()
        repo = self.init_repo()
        huge = "Fix " + " ".join(f"file{i}.py" for i in range(8)) + " now."
        clean = ex.validate(self.spec(agent="mai", mode="code", allow_edits=True, repo=str(repo),
                                      role="implement", kind="code", prompt=huge), self.root)
        self.assertEqual((clean["agent"], clean["mode"]), ("mai", "code"))
        clean = ex.validate(self.spec(agent="mai", mode="audit", repo=str(repo), role="review",
                                      kind="code-review"), self.root)
        self.assertEqual(clean["agent"], "mai")
        with self.assertRaisesRegex(ValueError, "sensitive"):
            ex.validate(self.spec(agent="mai", mode="audit", repo=str(repo), role="review",
                                  kind="code-review", sensitive=True), self.root)

    def test_agent_env_never_carries_the_broker_key(self):
        with mock.patch("aorus_llm.secrets.resolve", return_value=FAKE_KEY) as res:
            env = ex.agent_env("mai")
        res.assert_not_called()
        blob = json.dumps(env, ensure_ascii=False)
        self.assertNotIn(FAKE_KEY, blob)
        self.assertIn("{env:AIYE_MAI_OPENCODE_KEY}", blob)   # a placeholder: the key is added at launch, opencode path only
        self.assertNotIn(ex.MAI_KEY_URI, blob)

    def test_the_key_never_lands_in_spec_launch_or_inherited_child_env(self):
        self.open_gate()
        captured = {}
        real_child_env = ex.child_env

        def wrap(job_vars=None):
            env = real_child_env(job_vars)
            captured.update(env)
            return env

        with mock.patch.dict(os.environ, {"QUINTA_MAI_API_KEY": FAKE_KEY, "MAI_API_KEY": FAKE_KEY}, clear=False), \
                mock.patch("aorus_llm.secrets.resolve", return_value=FAKE_KEY), \
                mock.patch.object(ex, "child_env", wrap):
            jid = ex.submit(self.root, self.spec(agent="mai", role="classify", kind="classification",
                                                 direct=True, model="mai/qwen3.8-flash-next"))
            folder = ex.job_dir(self.root, jid)
            workspace = folder / "workspace"
            workspace.mkdir()
            argv, feed = ex.agent_args("mai", "audit", 1, workspace, folder / "prompt.txt",
                                       "mai/qwen3.8-flash-next",
                                       {"mode": "audit", "kind": "classification", "direct": True})
            self.assertTrue(argv[1].endswith("direct_run.py"))
            self.assertEqual(argv[argv.index("--agent") + 1], "mai")
            self.assertNotIn(FAKE_KEY, feed.decode("utf-8"))
            env = ex.scrub_agent_secrets("mai", wrap({"AIYE_EXEC_JOB_ID": jid, **ex.agent_env("mai")}))
            self.assertNotIn(FAKE_KEY, json.dumps(env, ensure_ascii=False))
            self.assertNotIn("QUINTA_MAI_API_KEY", env)
            self.assertNotIn("MAI_API_KEY", env)
            spec_text = (folder / "spec.json").read_text(encoding="utf-8")
            self.assertNotIn(FAKE_KEY, spec_text)
            self.assertNotIn(FAKE_KEY, (folder / "prompt.txt").read_text(encoding="utf-8"))
            ex.json_write(folder / "launch.json", {
                "command": [Path(argv[0]).name] + argv[1:],
                "cwd": str(workspace), "agent": "mai", "mode": "audit",
            })
            self.assertNotIn(FAKE_KEY, (folder / "launch.json").read_text(encoding="utf-8"))

    def test_sensitive_work_refuses_the_external_server(self):
        self.open_gate()
        with self.assertRaisesRegex(ValueError, "sensitive"):
            ex.validate(self.spec(agent="mai", sensitive=True, role="classify",
                                  model="mai/qwen3.8-flash-next"), self.root)
        from aorus_llm import gates
        gates.open_gate("tyumgu", 1, "test", "pytest")
        with self.assertRaisesRegex(ValueError, "sensitive"):
            ex.validate(self.spec(agent="tyumgu", sensitive=True, role="classify"), self.root)

    def test_the_ladder_maps_kinds_to_the_owner_models(self):
        self.assertEqual(ex.json_read(ex.MODEL_TIERS)["tiers"]["mai"],
                         {"cheap": "mai/qwen3.8-flash-next", "standard": "mai/qwen3.8-27b",
                          "premium": "mai/qwen3.8-27b"})
        sampling = ex.json_read(ex.ROUTING_RULES)["sampling"]["mai"]
        self.assertEqual(set(sampling["kinds"]), {"classification", "extraction", "reasoning", "code-review"})
        self.assertEqual(sampling["every"], 5)
        self.assertEqual(ex.sample_model_for(sampling, "classification"), "mai/qwen3.8-flash-next")
        self.assertEqual(ex.sample_model_for(sampling, "extraction"), "mai/qwen3.8-flash-next")
        self.assertEqual(ex.sample_model_for(sampling, "reasoning", "analyze"), "mai/qwen3.8-27b")
        self.assertEqual(ex.sample_model_for(sampling, "code-review", "review"), "mai/qwen3.8-27b")

    def test_sampling_does_not_claim_to_replace_the_hestia_15_minute_scheduler(self):
        rules = ex.json_read(ex.ROUTING_RULES)
        note = rules["sampling"]["mai"].get("_cadence") or ""
        self.assertIn("does not replace", note.lower())
        self.assertIn("15-minute", note.lower())
        self.assertIn("hestia", note.lower())
        blob = json.dumps(rules["sampling"]["mai"], ensure_ascii=False).lower()
        self.assertNotIn("satisfies cadence", blob)
        self.assertNotIn("replaces the", blob)

    def test_a_same_agent_retry_adds_a_nonce_so_the_proxy_cache_cannot_replay(self):
        self.open_gate()
        jid = ex.submit(self.root, self.spec(agent="mai", role="classify", kind="classification",
                                             direct=True, model="mai/qwen3.8-flash-next"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        (folder / "stdout.log").write_text("x", encoding="utf-8")
        (folder / "stderr.log").write_text("", encoding="utf-8")
        retry = ex.autorepair(self.root, jid, folder, spec,
                              {"class": "transient_network", "autorepair": "retry_same",
                               "outcome": "recoverable_technical"})
        self.assertTrue(retry)
        retry_prompt = (ex.job_dir(self.root, retry) / "prompt.txt").read_text(encoding="utf-8")
        original = (folder / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("[HUB_RETRY_NONCE ", retry_prompt)
        self.assertNotEqual(retry_prompt, original)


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


class MaiSourceAcceptanceTests(ExecBase):
    """HUB-MAI-EXPAND-001: answer-only classify/analyze/review; code and context stay refused."""

    def open_gate(self):
        from aorus_llm import gates
        gates.open_gate("mai", 1, "test", "pytest")

    def test_validate_rejects_classification_when_direct_is_false(self):
        # Reproduced 2026-10-25: validate(agent=mai, kind=classification, direct=false,
        # mode=audit, no repo) accepted.
        self.open_gate()
        clean = ex.validate(self.spec(agent="mai", kind="classification", direct=False, mode="audit",
                                      role="classify", model="mai/qwen3.8-flash-next"), self.root)  # owner 2026-12-20: MAI is an ordinary opencode worker; only sensitive work is refused
        self.assertEqual(clean["agent"], "mai")

    def test_validate_accepts_explicit_mai_classification_when_direct_is_omitted(self):
        self.open_gate()
        clean = ex.validate(self.spec(agent="mai", kind="classification", mode="audit",
                                      role="classify", model="mai/qwen3.8-flash-next"), self.root)
        self.assertEqual(clean["agent"], "mai")

    def test_validate_accepts_answer_only_analyze_and_review(self):
        self.open_gate()
        analyze = ex.validate(self.spec(agent="mai", kind="reasoning", mode="audit",
                                        role="analyze", model="mai/qwen3.8-27b"), self.root)
        review = ex.validate(self.spec(agent="mai", kind="code-review", mode="audit",
                                       role="review", model="mai/qwen3.8-27b"), self.root)
        self.assertEqual((analyze["agent"], analyze["model"]), ("mai", "mai/qwen3.8-27b"))
        self.assertEqual((review["agent"], review["model"]), ("mai", "mai/qwen3.8-27b"))

    def test_validate_rejects_unknown_code_structured_even_with_direct(self):
        self.open_gate()
        for kind, role in (("unknown", "plan"), ("code", "implement"), ("structured", "analyze")):
            with self.subTest(kind=kind):
                clean = ex.validate(self.spec(agent="mai", kind=kind, direct=True, mode="audit",
                                              role=role, model="mai/qwen3.8-flash-next"), self.root)  # owner 2026-12-20: MAI is an ordinary opencode worker; only sensitive work is refused
                self.assertEqual(clean["agent"], "mai")

    def test_validate_rejects_project_or_actor_target_even_when_direct(self):
        self.open_gate()
        for extra in ({"actor_mount": "HESTIA"},):   # a project_target needs a repo path (ecology preflight), not a MAI rule
            with self.subTest(extra=extra):
                clean = ex.validate(self.spec(agent="mai", kind="classification", direct=True,
                                              mode="audit", role="classify",
                                              model="mai/qwen3.8-flash-next", **extra), self.root)  # owner 2026-12-20: MAI is an ordinary opencode worker; only sensitive work is refused
                self.assertEqual(clean["agent"], "mai")

    def test_agent_args_refuses_non_direct_mai_instead_of_opencode(self):
        # Reproduced 2026-10-25: agent_args returned opencode.cmd run --model mai/...
        # Never launch the CLI; mock tool_path and inspect that it is not called.
        ws = self.root / "ws"
        ws.mkdir()
        prompt = ws / "p.txt"
        prompt.write_text("Classify: overdue", encoding="utf-8")
        fake_cli = r"C:\fake\opencode.cmd"
        with mock.patch.object(ex, "tool_path", return_value=fake_cli) as tp:
            ws2 = self.root / "ws2"
            ws2.mkdir()
            oc, _ = ex.agent_args("mai", "audit", 1, ws2, prompt, "mai/qwen3.8-flash-next",
                                  {"mode": "audit", "kind": "classification", "direct": False})  # owner 2026-12-20: MAI is an ordinary opencode worker; only sensitive work is refused
            self.assertEqual(oc[0], fake_cli)
            self.assertEqual(oc[oc.index("--model") + 1], "mai/qwen3.8-flash-next")
            tp.reset_mock()
            argv, feed = ex.agent_args("mai", "audit", 1, ws, prompt, "mai/qwen3.8-27b",
                                       {"mode": "audit", "kind": "reasoning", "role": "analyze"})
        self.assertTrue(argv[1].endswith("direct_run.py"))
        self.assertEqual(feed.decode("utf-8"), "Classify: overdue")
        tp.assert_not_called()
        self.assertFalse((ws / "AIYE_EXECUTOR_TASK.md").exists())

    def test_sampling_sends_analyze_and_review_to_standard_and_premium(self):
        self.open_gate()
        with mock.patch.object(ex, "not_ready_providers", return_value=set()), \
                mock.patch.object(ex.block, "agents", return_value=set()), _without_sampled("opencode"):
            ex.json_write(self.root / "sampling.json",
                          {"anthropic": 99, "tyumgu": 0, "openrouter": 0, "mai": 4})
            analyze = ex.route({"kind": "reasoning", "role": "analyze", "avoid": [],
                                "mode": "audit", "prompt_chars": 80}, self.root)
            self.assertEqual((analyze["decision"], analyze["agent"], analyze["model"]),
                             ("SAMPLE", "mai", "mai/qwen3.8-27b"))
            ex.json_write(self.root / "sampling.json",
                          {"anthropic": 99, "tyumgu": 0, "openrouter": 0, "mai": 4})
            review = ex.route({"kind": "code-review", "role": "review", "avoid": [],
                               "mode": "audit", "prompt_chars": 80}, self.root)
            self.assertEqual((review["decision"], review["agent"], review["model"]),
                             ("SAMPLE", "mai", "mai/qwen3.8-27b"))
            skipped = ex.route({"kind": "classification", "avoid": [], "mode": "audit",
                                "direct": False, "prompt_chars": 80}, self.root)
            self.assertNotEqual((skipped.get("decision"), skipped.get("agent")), ("SAMPLE", "mai"))
            for banned in ({"kind": "code", "role": "implement", "repo": r"C:\r"},
                           {"kind": "reasoning", "structured": True},
                           {"kind": "reasoning", "actor_mount": "HESTIA"},
                           {"kind": "reasoning", "prompt_chars": 9000}):
                ex.json_write(self.root / "sampling.json",
                              {"anthropic": 99, "tyumgu": 0, "openrouter": 0, "mai": 4})
                r = ex.route({"avoid": [], "mode": "audit", **banned}, self.root)
                self.assertNotEqual((r.get("decision"), r.get("agent")), ("SAMPLE", "mai"), banned)

    def test_premium_author_is_not_reviewed_by_mai_alone(self):
        self.open_gate()
        author_id = "jx-123456789abc"
        folder = ex.job_dir(self.root, author_id)
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({
            "agent": "claude", "model": "opus", "role": "implement",
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "REVIEWER_WEAKER_THAN_AUTHOR"):
            ex.validate(self.spec(agent="mai", kind="code-review", role="review", mode="audit",
                                  after=author_id, model="mai/qwen3.8-27b"), self.root)
        with mock.patch.object(ex, "not_ready_providers", return_value=set()), \
                mock.patch.object(ex.block, "agents", return_value=set()):
            ex.json_write(self.root / "sampling.json",
                          {"anthropic": 99, "tyumgu": 0, "openrouter": 0, "mai": 4})
            r = ex.route({"kind": "code-review", "role": "review", "avoid": [], "mode": "audit",
                          "prompt_chars": 80, "after": author_id}, self.root)
            self.assertNotEqual((r.get("decision"), r.get("agent")), ("SAMPLE", "mai"))

    def test_accepted_direct_classification_still_validates_and_launches_direct_run(self):
        self.open_gate()
        clean = ex.validate(self.spec(agent="mai", kind="classification", direct=True,
                                      role="classify", model="mai/qwen3.8-flash-next"), self.root)
        self.assertEqual(clean["agent"], "mai")
        self.assertIs(clean.get("direct"), True)
        ws = self.root / "ws"
        ws.mkdir()
        prompt = ws / "p.txt"
        prompt.write_text("Classify: overdue", encoding="utf-8")
        argv, feed = ex.agent_args("mai", "audit", 1, ws, prompt, "mai/qwen3.8-flash-next",
                                   {"mode": "audit", "kind": "classification", "direct": True})
        self.assertTrue(argv[1].endswith("direct_run.py"))
        self.assertNotIn("opencode", " ".join(str(part).lower() for part in argv))
        self.assertEqual(feed.decode("utf-8"), "Classify: overdue")


class MaiFakeServerTests(ExecBase):
    """Hermetic stand-in for api-ai.mai.ru. Never contacts the real host."""

    def setUp(self):
        super().setUp()
        self.hits = []
        this = self
        self.hang = False

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                this.hits.append({"path": self.path, "host": self.headers.get("Host", ""),
                                  "auth": self.headers.get("Authorization", ""),
                                  "body": raw.decode("utf-8", "replace")})
                if this.hang:
                    time.sleep(5)
                    return
                payload = json.dumps({
                    "id": "chatcmpl-fake",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "PONG"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.fake_url = f"http://127.0.0.1:{self.port}/v1"

    def open_gate(self):
        from aorus_llm import gates
        gates.open_gate("mai", 1, "test", "pytest")

    def test_closed_gate_refuses_submit_and_auto_never_picks_mai(self):
        with mock.patch.object(ex, "MAI_BASE_URL", self.fake_url), \
                mock.patch.object(direct_run, "MAI_BASE_URL", self.fake_url):
            with self.assertRaisesRegex(ValueError, "BLOCKED_BY_OWNER: mai"):
                ex.submit(self.root, self.spec(agent="mai", role="classify", model="mai/qwen3.8-flash-next"))
            self.assertNotEqual(ex.route({"kind": "classification"}, self.root)["agent"], "mai")
        self.assertEqual(self.hits, [])

    def test_open_gate_direct_job_talks_only_to_the_fake_openai_server(self):
        self.open_gate()
        captured = {}

        def fake_launch(_transport, *, argv, feed, workdir, folder, max_seconds, env, on_start, stop_tree):
            captured.update(env)
            captured["_argv"] = list(argv)
            on_start(1)
            self.assertTrue(any(str(part).endswith("direct_run.py") for part in argv))
            with mock.patch.object(direct_run, "MAI_BASE_URL", self.fake_url), \
                    mock.patch("aorus_llm.secrets.resolve", return_value=FAKE_KEY):
                text, _usage = direct_run.run_agent(
                    argv[argv.index("--agent") + 1], argv[argv.index("--model") + 1],
                    (feed or b"").decode("utf-8"))
            (folder / "stdout.log").write_text(text + "\n", encoding="utf-8")
            (folder / "stderr.log").write_text("direct run: mai/qwen3.8-flash-next\n", encoding="utf-8")
            return ex.remote_transport.LaunchResult(pid=1, exit_code=0, status="SUCCEEDED", reason="exit=0")

        with mock.patch.dict(os.environ, {"QUINTA_MAI_API_KEY": FAKE_KEY}, clear=False), \
                mock.patch.object(ex.remote_transport.LocalTransport, "launch", fake_launch), \
                mock.patch.object(ex, "finalize_accounting", return_value=None):
            jid = ex.submit(self.root, self.spec(agent="mai", role="classify", kind="classification",
                                                 direct=True, model="mai/qwen3.8-flash-next"))
            ex.execute(self.root, jid)
        folder = ex.job_dir(self.root, jid)
        self.assertEqual(ex.job_status(self.root, jid)["state"], "SUCCEEDED")
        self.assertIn("PONG", (folder / "stdout.log").read_text(encoding="utf-8"))
        self.assertEqual(len(self.hits), 1)
        self.assertTrue(self.hits[0]["path"].endswith("/chat/completions"))
        self.assertIn("127.0.0.1", self.hits[0]["host"])
        self.assertEqual(self.hits[0]["auth"], "Bearer " + FAKE_KEY)
        body = json.loads(self.hits[0]["body"])
        self.assertEqual(body["model"], "qwen3.8-flash-next")
        env_blob = json.dumps({k: v for k, v in captured.items() if k != "_argv"}, ensure_ascii=False)
        self.assertNotIn(FAKE_KEY, env_blob)
        self.assertNotIn("QUINTA_MAI_API_KEY", captured)
        for name in ("spec.json", "launch.json", "prompt.txt", "stdout.log", "stderr.log"):
            text = (folder / name).read_text(encoding="utf-8") if (folder / name).exists() else ""
            self.assertNotIn(FAKE_KEY, text, name)
            self.assertNotIn("api-ai.mai.ru", text, name)
        launch = ex.json_read(folder / "launch.json")
        self.assertTrue(any(str(part).endswith("direct_run.py") for part in launch["command"]))

    def test_direct_timeout_against_a_hanging_openai_server(self):
        self.hang = True
        with self.assertRaises(SystemExit) as ctx:
            direct_run.post(self.fake_url + "/chat/completions",
                            {"Authorization": "Bearer " + FAKE_KEY},
                            {"model": "qwen3.8-flash-next", "messages": []},
                            timeout=0.2)
        self.assertIn("timeout", str(ctx.exception).lower() + str(ctx.exception.__cause__ or "").lower()
                      + str(getattr(ctx.exception, "args", "")))

    def test_default_open_puts_mai_among_auto_candidates(self):
        from aorus_llm import gates
        gates.set_default("mai", True, "owner: MAI is open by default", "pytest")
        with mock.patch.object(ex, "not_ready_providers", return_value=set()), \
                mock.patch.object(ex.block, "agents", return_value=set()):
            r = ex.route({"kind": "classification", "avoid": []}, self.root)
        self.assertTrue(any(c["agent"] == "mai" for c in r["candidates"]))


class _RejectingMaiHandler(BaseHTTPRequestHandler):
    """Upstream that rejects the call and echoes the credentials back in its error body."""
    status = 400
    error_body = None

    def log_message(self, *_):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        custom = type(self).error_body
        if custom is not None:
            payload = custom if isinstance(custom, bytes) else custom.encode("utf-8")
        else:
            auth = self.headers.get("Authorization") or ""
            xkey = self.headers.get("x-api-key") or ""
            bare = auth.split(None, 1)[-1] if auth.lower().startswith("bearer ") else ""
            payload = f"rejected auth={auth} key={bare or xkey}".encode("utf-8")
        self.send_response(type(self).status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class DirectRunRedactionTests(ExecBase):
    """a1713ccb/bf600ff0 (refs/archive/merge/mai-gate-20261024): post() errors never carry a request credential."""

    def start_fake(self, status=400, error_body=None):
        handler = type("H", (_RejectingMaiHandler,), {"status": status, "error_body": error_body})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def test_http_400_redacts_authorization_and_bare_key_from_systemexit(self):
        base = self.start_fake(status=400)
        with self.assertRaises(SystemExit) as cm:
            direct_run.post(base + "/chat/completions", {"Authorization": "Bearer " + FAKE_KEY}, {"model": "x"})
        msg = str(cm.exception)
        self.assertNotIn(FAKE_KEY, msg)
        self.assertNotIn("Bearer " + FAKE_KEY, msg)
        self.assertIn("HTTP 400", msg)
        self.assertIn("[REDACTED]", msg)

    def test_http_401_redacts_x_api_key_from_systemexit(self):
        base = self.start_fake(status=401)
        with self.assertRaises(SystemExit) as cm:
            direct_run.post(base + "/chat/completions", {"x-api-key": FAKE_KEY}, {"model": "x"})
        msg = str(cm.exception)
        self.assertNotIn(FAKE_KEY, msg)
        self.assertIn("HTTP 401", msg)

    def test_urlerror_text_containing_the_key_is_redacted(self):
        key = "mai-SECRETKEY-0123456789abcdef"
        err = urllib.error.URLError("connection refused token=" + key)
        with mock.patch.object(direct_run.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(SystemExit) as cm:
                direct_run.post("http://127.0.0.1:9/v1/x", {"Authorization": "Bearer " + key}, {"model": "x"})
        msg = str(cm.exception)
        self.assertNotIn(key, msg)
        self.assertIn("[REDACTED]", msg)
        self.assertIn("upstream unreachable", msg)

    def test_http_401_redacts_key_before_truncating_so_no_six_char_fragment_survives(self):
        key = "mai-SECRETKEY-0123456789abcdef"
        headers = {"Authorization": "Bearer " + key}
        frags = [key[i:i + 6] for i in range(len(key) - 5)]

        def post_401(body: str) -> str:
            base = self.start_fake(status=401, error_body=body)
            with self.assertRaises(SystemExit) as cm:
                direct_run.post(base + "/chat/completions", headers, {"model": "x"})
            return str(cm.exception)

        def assert_no_key_fragment(msg: str) -> None:
            self.assertIn("HTTP 401", msg)
            for frag in frags:
                self.assertNotIn(frag, msg, f"leaked {frag!r} in {msg!r}")

        assert_no_key_fragment(post_401(key + ("A" * 700)))
        # 9 key chars fall inside the first 600 body bytes (reproduced leak: 'mai-SECRE').
        assert_no_key_fragment(post_401(("B" * 584) + "Bearer " + key + ("C" * 80)))
        assert_no_key_fragment(post_401(("D" * 591) + key + ("E" * 80)))
        short_msg = post_401("denied-plain token=" + key)
        assert_no_key_fragment(short_msg)
        self.assertIn("denied-plain token=[REDACTED]", short_msg)


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def _resp(content=None, tool_calls=None, usage=None):
    msg = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return 200, {"id": "x", "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                 "usage": usage or {"prompt_tokens": 4, "completion_tokens": 2}}


class MaiMiniagentTests(ExecBase):
    """HUB-MAI-EXPAND-001 milestone 3: small code units through mai_agent.py; key never exposed."""

    SMALL = "Fix add.py so add(2, 2) returns 4."

    def open_gate(self):
        from aorus_llm import gates
        gates.open_gate("mai", 1, "test", "pytest")

    def test_routing_rules_carry_mai_miniagent_limits(self):
        import mai_agent as ma
        cfg = json.loads(ma.ROUTING_RULES.read_text(encoding="utf-8"))["mai_miniagent"]
        self.assertEqual((cfg["max_prompt_chars"], cfg["max_files"]), (6000, 5))
        self.assertTrue(ma.eligible({}, self.SMALL))
        self.assertFalse(ma.eligible({}, "x" * (cfg["max_prompt_chars"] + 1)))
        self.assertFalse(ma.eligible({}, "touch " + " ".join(f"f{i}.py" for i in range(6))))
        self.assertFalse(ma.eligible({"project_target": "HYDRA"}, self.SMALL))
        self.assertFalse(ma.eligible({"actor_mount": "HESTIA"}, self.SMALL))
        self.assertFalse(ma.eligible({"sensitive": True}, self.SMALL))

    def test_validate_accepts_a_small_code_unit_and_refuses_an_oversized_one(self):
        self.open_gate()
        repo = self.init_repo()
        clean = ex.validate(self.spec(agent="mai", mode="code", allow_edits=True, repo=str(repo),
                                      role="implement", kind="code", model="mai/qwen3.8-27b",
                                      prompt=self.SMALL), self.root)
        self.assertEqual((clean["agent"], clean["mode"]), ("mai", "code"))
        # an oversized unit (or the mini agent switched off) now runs the opencode agent instead of being refused ; owner 2026-12-20: MAI is an ordinary opencode worker; only sensitive work is refused
        big = ex.validate(self.spec(agent="mai", mode="code", allow_edits=True, repo=str(repo),
                                    role="implement", kind="code", prompt="x" * 7000), self.root)
        self.assertEqual(big["agent"], "mai")
        with mock.patch.dict(os.environ, {"AIYE_MAI_MINIAGENT": "off"}):
            off = ex.validate(self.spec(agent="mai", mode="code", allow_edits=True, repo=str(repo),
                                        role="implement", kind="code", prompt=self.SMALL), self.root)
        self.assertEqual(off["agent"], "mai")

    def test_agent_args_sends_a_small_unit_to_mai_agent_with_the_raw_prompt(self):
        self.open_gate()
        folder = self.root / "jobs" / "jx-aaaaaaaaaaaa"
        folder.mkdir(parents=True)
        prompt = self.root / "p.txt"
        prompt.write_text(self.SMALL, encoding="utf-8")
        argv, feed = ex.agent_args("mai", "code", 10, folder, prompt, "mai/qwen3.8-27b",
                                   {"mode": "code", "kind": "code", "role": "implement",
                                    "repo": r"C:\r", "base_sha": "deadbeef"})
        self.assertTrue(argv[1].endswith("mai_agent.py"), argv)
        self.assertEqual(argv[argv.index("--model") + 1], "qwen3.8-27b")
        self.assertEqual(argv[argv.index("--repo") + 1], r"C:\r")
        self.assertEqual(feed.decode("utf-8"), self.SMALL)
        self.assertNotIn(FAKE_KEY, " ".join(str(p) for p in argv))
        self.assertNotIn("api-ai.mai.ru", " ".join(str(p) for p in argv))
        self.assertFalse((folder / "AIYE_EXECUTOR_TASK.md").exists())
        with mock.patch.dict(os.environ, {"AIYE_MAI_MINIAGENT": "off"}), \
                mock.patch.object(ex, "tool_path", return_value=r"C:\fake\opencode.cmd"):  # owner 2026-12-20: MAI is an ordinary opencode worker; only sensitive work is refused
            oc, _ = ex.agent_args("mai", "code", 10, folder, prompt, "mai/qwen3.8-27b",
                                  {"mode": "code", "kind": "code"})
        self.assertEqual(oc[0], r"C:\fake\opencode.cmd")

    def test_tool_loop_edits_runs_tests_and_never_leaks_the_key(self):
        import mai_agent as ma
        script = [
            lambda _b: _resp(tool_calls=[_tool_call("c1", "write_file",
                                                    {"path": "add.py", "content": "def add(a, b):\n    return a + b\n"})]),
            lambda _b: _resp(tool_calls=[_tool_call("c2", "run_tests", {"name": "add-ok"})]),
            lambda _b: _resp(tool_calls=[_tool_call("c3", "done", {"summary": "add.py returns 4"})]),
        ]
        seen = []

        def post(url, headers, body, timeout=30):
            seen.append({"url": url, "auth": headers.get("Authorization", ""), "body": body})
            idx = min(len(seen) - 1, len(script) - 1)
            return script[idx](body)

        allow = {"source": "test", "commands": [
            {"name": "add-ok", "argv": [sys.executable, "-c",
                                        "import add; assert add.add(2, 2) == 4"], "timeout": 20}]}
        ws = self.root / "ws"
        ws.mkdir()
        agent = ma.MaiAgent(ws, "qwen3.8-27b", "http://127.0.0.1:9/v1", FAKE_KEY,
                            allowlist=allow, post=post)
        result = agent.run(self.SMALL)
        self.assertEqual(result["stop_reason"], "done")
        self.assertEqual(result["answer"], "add.py returns 4")
        self.assertIn("def add", (ws / "add.py").read_text(encoding="utf-8"))
        self.assertGreaterEqual(result["tool_calls"], 3)
        self.assertEqual(result["usage"]["input"], 12)
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0]["auth"], "Bearer " + FAKE_KEY)
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(FAKE_KEY, blob)
        self.assertNotIn("api-ai.mai.ru", blob)

    def test_miniagent_execute_snapshots_a_commit_without_exposing_the_key(self):
        import mai_agent as ma
        self.open_gate()
        repo = self.init_repo("mai-mini")
        (repo / "add.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        import subprocess
        subprocess.run(["git", "-C", str(repo), "add", "add.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add stub"], check=True, capture_output=True)
        captured = {}

        def fake_launch(_transport, *, argv, feed, workdir, folder, max_seconds, env, on_start, stop_tree):
            captured.update(env)
            captured["_argv"] = list(argv)
            on_start(1)
            self.assertTrue(any(str(part).endswith("mai_agent.py") for part in argv))
            script = [
                lambda _b: _resp(tool_calls=[_tool_call("c1", "write_file",
                                                        {"path": "add.py",
                                                         "content": "def add(a, b):\n    return a + b\n"})]),
                lambda _b: _resp(tool_calls=[_tool_call("c2", "run_tests", {"name": "add-ok"})]),
                lambda _b: _resp(tool_calls=[_tool_call("c3", "done", {"summary": "fixed add.py"})]),
            ]
            hits = []

            def post(url, headers, body, timeout=30):
                hits.append(headers.get("Authorization", ""))
                return script[min(len(hits) - 1, len(script) - 1)](body)

            allow = {"source": "test", "commands": [
                {"name": "add-ok", "argv": [sys.executable, "-c",
                                            "import add; assert add.add(2, 2) == 4"], "timeout": 20}]}
            with mock.patch("aorus_llm.secrets.resolve", return_value=FAKE_KEY):
                agent = ma.MaiAgent(Path(workdir), "qwen3.8-27b", "http://127.0.0.1:9/v1",
                                    FAKE_KEY, allowlist=allow, post=post)
                result = agent.run((feed or b"").decode("utf-8"))
            (folder / "stdout.log").write_text(result["answer"] + "\n", encoding="utf-8")
            (folder / "stderr.log").write_text("mai mini-agent: done\n", encoding="utf-8")
            captured["_hits"] = hits
            return ex.remote_transport.LaunchResult(pid=1, exit_code=0, status="SUCCEEDED", reason="exit=0")

        with mock.patch.dict(os.environ, {"QUINTA_MAI_API_KEY": FAKE_KEY, "MAI_API_KEY": FAKE_KEY}, clear=False), \
                mock.patch.object(ex.remote_transport.LocalTransport, "launch", fake_launch):
            jid = ex.submit(self.root, self.spec(
                agent="mai", mode="code", allow_edits=True, repo=str(repo),
                role="implement", kind="code", model="mai/qwen3.8-27b", prompt=self.SMALL))
            ex.execute(self.root, jid)
        folder = ex.job_dir(self.root, jid)
        receipt = ex.json_read(folder / "receipt.json")
        self.assertEqual(ex.job_status(self.root, jid)["state"], "SUCCEEDED")
        self.assertTrue(receipt.get("git_evidence", {}).get("committed_delta")
                        or receipt.get("outcome", {}).get("snapshot_by_hub")
                        or receipt.get("code_deliverable"))
        env_blob = json.dumps({k: v for k, v in captured.items() if k not in ("_argv", "_hits")},
                              ensure_ascii=False)
        self.assertNotIn(FAKE_KEY, env_blob)
        self.assertNotIn("QUINTA_MAI_API_KEY", captured)
        self.assertNotIn("MAI_API_KEY", captured)
        self.assertEqual(captured.get("_hits"), ["Bearer " + FAKE_KEY] * 3)
        for name in ("spec.json", "launch.json", "prompt.txt", "stdout.log", "stderr.log"):
            text = (folder / name).read_text(encoding="utf-8") if (folder / name).exists() else ""
            self.assertNotIn(FAKE_KEY, text, name)
            self.assertNotIn("api-ai.mai.ru", text, name)
        launch = ex.json_read(folder / "launch.json")
        self.assertTrue(any(str(part).endswith("mai_agent.py") for part in launch["command"]))

    def test_closed_gate_refuses_the_miniagent_process(self):
        import mai_agent as ma
        fake_stdin = mock.Mock(buffer=mock.Mock(read=lambda: self.SMALL.encode()))
        with mock.patch.object(sys, "argv", ["mai_agent.py", "--workspace", str(self.root),
                                             "--model", "qwen3.8-27b"]), \
                mock.patch.object(sys, "stdin", fake_stdin), \
                mock.patch("aorus_llm.secrets.resolve", return_value=FAKE_KEY):
            self.assertEqual(ma.main(), 1)


if __name__ == "__main__":
    unittest.main()
