"""Gemini CLI as a hub executor (owner 2026-12-08): two keys with fallback, exact token accounting per key, health line, command shape.

The real CLI is replaced by a fake script that answers per key; no network, no real key, no money."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import dashboard  # noqa: E402
import executor as ex  # noqa: E402
import gemini_run as gr  # noqa: E402

KEY1, KEY2 = "AIzaSyFAKE_key_number_one_0123456789abcd", "AIzaSyFAKE_key_number_two_0123456789abcd"

FAKE_CLI = textwrap.dedent("""
    import json, os, sys
    plan = json.loads(os.environ["FAKE_GEMINI_PLAN"])
    key = os.environ["GEMINI_API_KEY"]
    assert "GEMINI_API_KEY_2" not in os.environ          # the child only ever sees the one key it was given
    behaviour = plan[key]
    open(os.environ["FAKE_GEMINI_LOG"], "a").write(json.dumps({"key": key, "argv": sys.argv[1:]}) + "\\n")
    if behaviour == "ok":
        print(json.dumps({"session_id": "s", "response": "pong", "stats": {"models": {"gemini-3.5-flash-lite": {
            "api": {"totalRequests": 2, "totalErrors": 0, "totalLatencyMs": 900},
            "tokens": {"input": 80, "prompt": 100, "candidates": 7, "total": 130, "cached": 20, "thoughts": 3, "tool": 0}}}}}, indent=2))
        sys.exit(0)
    msg = {"limit": '{"error":{"code":429,"message":"You exceeded your current quota","status":"RESOURCE_EXHAUSTED"}} ' + key,
           "location": '{"error":{"code":400,"message":"User location is not supported for the API use.","status":"FAILED_PRECONDITION"}}',
           "auth": '{"error":{"code":400,"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT","details":[{"reason":"API_KEY_INVALID"}]}}',
           "overloaded": '{"error":{"code":503,"message":"This model is currently experiencing high demand.","status":"UNAVAILABLE"}}'}[behaviour]
    sys.stderr.write("Warning: Basic terminal detected (TERM=dumb)\\nError when talking to Gemini API: " + msg + "\\n")
    sys.exit(1)
""")

OK_DOC = {"stats": {"models": {"m": {"api": {"totalRequests": 2, "totalErrors": 0}, "tokens": {"prompt": 100, "candidates": 7, "total": 130, "cached": 20, "thoughts": 3}}}}}


class GeminiCliBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.fake = self.dir / "fake_gemini.py"
        self.fake.write_text(FAKE_CLI, encoding="utf-8")
        self.log = self.dir / "calls.jsonl"
        self.cli = [sys.executable, str(self.fake)]
        self.keys = [(1, KEY1), (2, KEY2)]
        self.env = mock.patch.dict(os.environ, {"FAKE_GEMINI_LOG": str(self.log), "AIYE_GEMINI_RETRY_WAITS": "0,0"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def plan(self, one, two="ok"):
        os.environ["FAKE_GEMINI_PLAN"] = json.dumps({KEY1: one, KEY2: two})

    def calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []


class ParseTests(unittest.TestCase):
    def test_stats_split_adds_up_to_the_reported_total(self):
        s = gr.parse_stats(OK_DOC)
        self.assertEqual(s["total"], 130)
        self.assertEqual((s["input"], s["cache_write"], s["output"]), (100, 20, 10))      # 100 fresh+cached split, output = candidates + thoughts
        self.assertEqual(s["input"] + s["cache_write"] + s["output"], 130)
        self.assertEqual(s["requests"], 2)

    def test_stream_json_result_event_and_garbage(self):
        s = gr.parse_stats({"stats": {"total_tokens": 50, "input_tokens": 40, "output_tokens": 10, "cached": 5}})
        self.assertEqual((s["input"], s["output"], s["cache_write"], s["total"]), (35, 10, 5, 50))
        self.assertEqual(gr.parse_stats(None)["total"], 0)
        self.assertEqual(gr.parse_stats({"stats": "x"})["total"], 0)

    def test_error_classes(self):
        c = gr.classify_error
        self.assertEqual(c('"message": "User location is not supported for the API use."'), "location")
        self.assertEqual(c("RESOURCE_EXHAUSTED: You exceeded your current quota"), "limit")
        self.assertEqual(c("status 429 Too Many Requests"), "limit")
        self.assertEqual(c("API key not valid. API_KEY_INVALID"), "auth")
        self.assertEqual(c("503 This model is currently experiencing high demand"), "overloaded")
        self.assertEqual(c("404 gemini-2.5-flash is no longer available to new users"), "model_missing")
        self.assertEqual(c("segfault"), "agent_error")

    def test_secrets_are_scrubbed(self):
        self.assertNotIn(KEY1, gr.scrub("x " + KEY1 + " y", [KEY1]))
        self.assertNotIn("AIzaSyFAKE", gr.scrub("AIzaSyFAKE_key_number_one_0123456789abcd"))

    def test_discover_keys_reads_both_slots_from_an_env_mapping(self):
        self.assertEqual(gr.discover_keys({"GEMINI_API_KEY": "a", "GEMINI_API_KEY_2": "b"}), [(1, "a"), (2, "b")])
        self.assertEqual(gr.discover_keys({"GEMINI_API_KEY_2": "b"}), [(2, "b")])
        self.assertEqual(gr.discover_keys({}), [])

    def test_approval_mode_audit_is_plan_code_is_auto_edit_never_yolo(self):
        audit = gr.build_argv("do it", "gemini-3.5-flash-lite", "audit")
        code = gr.build_argv("do it", "", "code")
        self.assertEqual(audit[audit.index("--approval-mode") + 1], "plan")
        self.assertEqual(code[code.index("--approval-mode") + 1], "auto_edit")
        self.assertNotIn("-m", code)
        self.assertNotIn("--yolo", audit + code)
        self.assertEqual(audit[audit.index("--output-format") + 1], "json")


class FallbackTests(GeminiCliBase):
    def run_it(self):
        return gr.run_with_fallback(self.cli, ["-p", "hi"], self.keys, 60, sleep=lambda s: None)

    def test_quota_refusal_on_key_one_repeats_the_request_on_key_two(self):
        self.plan("limit", "ok")
        out = self.run_it()
        self.assertTrue(out["ok"])
        self.assertEqual(out["slot"], 2)
        self.assertEqual([c["key"] for c in self.calls()], [KEY1, KEY2])
        self.assertEqual([(a["provider"], a["cls"]) for a in out["attempts"]], [("gemini", "limit"), ("gemini_2", "")])
        self.assertEqual(out["final"]["response"], "pong")
        self.assertNotIn(KEY1, json.dumps(out))                                   # evidence is scrubbed before it is stored

    def test_key_one_ok_never_touches_key_two(self):
        self.plan("ok", "ok")
        out = self.run_it()
        self.assertEqual((out["ok"], out["slot"]), (True, 1))
        self.assertEqual(len(self.calls()), 1)

    def test_location_refusal_does_not_switch_keys(self):
        self.plan("location", "ok")
        out = self.run_it()
        self.assertFalse(out["ok"])
        self.assertEqual(out["final"]["cls"], "location")
        self.assertEqual(len(self.calls()), 1)

    def test_bad_key_falls_through_to_key_two_and_both_limited_ends_in_limit(self):
        self.plan("auth", "ok")
        self.assertTrue(self.run_it()["ok"])
        self.log.unlink()
        self.plan("limit", "limit")
        out = self.run_it()
        self.assertFalse(out["ok"])
        self.assertEqual(out["final"]["cls"], "limit")
        self.assertEqual(len(self.calls()), 2)

    def test_overloaded_is_retried_on_the_same_key_only(self):
        self.plan("overloaded", "ok")
        out = self.run_it()
        self.assertFalse(out["ok"])
        self.assertEqual([c["key"] for c in self.calls()], [KEY1] * 3)            # one call + two retries, never key 2

    def test_a_single_key_is_enough(self):
        self.plan("ok", "ok")
        out = gr.run_with_fallback(self.cli, ["-p", "hi"], [(2, KEY2)], 60, sleep=lambda s: None)
        self.assertEqual((out["ok"], out["slot"]), (True, 2))


class EntryPointTests(GeminiCliBase):
    def main(self, plan, keys=("1", "2"), mode="audit", job="jx-0a1b2c3d4e03"):
        self.plan(*plan)
        root = self.dir / "root"
        env = {"GEMINI_API_KEY": KEY1 if "1" in keys else "", "GEMINI_API_KEY_2": KEY2 if "2" in keys else ""}
        out, err = [], []
        with mock.patch.dict(os.environ, env), mock.patch.object(gr, "_registry_env", return_value=""), \
                mock.patch.object(gr, "_dotenv_values", return_value={}), \
                mock.patch("sys.stdout.write", side_effect=out.append), mock.patch("builtins.print", side_effect=lambda *a, **k: err.append(" ".join(map(str, a)))):
            code = gr.main(["--root", str(root), "--job", job, "--mode", mode, "--instruction", "Read the task", "--model", "gemini-3.5-flash-lite",
                            "--cli", str(self.fake), "--timeout", "60"])
        return code, "".join(out), "\n".join(err), root

    def test_success_on_key_two_writes_exact_usage_row_status_and_the_answer(self):
        code, out, err, root = self.main(("limit", "ok"))
        self.assertEqual((code, out.strip()), (0, "pong"))
        rows = [json.loads(x) for x in (root / "direct_usage.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)                                              # key 1 only refused: no tokens, no row
        r = rows[0]
        self.assertEqual((r["agent"], r["job"], r["key"], r["input"], r["output"], r["cache_write"], r["requests"]), ("gemini_2", "jx-0a1b2c3d4e03", 2, 100, 10, 20, 2))
        self.assertEqual(r["limit_hit"], ["gemini"])
        status = json.loads((root / "gemini_status.json").read_text())
        self.assertEqual(status["keys"]["gemini"]["last_error_class"], "limit")
        self.assertEqual(status["keys"]["gemini"]["limit_hits"], 1)
        self.assertEqual(status["keys"]["gemini_2"]["tokens"], 130)
        self.assertNotIn(KEY1, (root / "gemini_status.json").read_text() + (root / "direct_usage.jsonl").read_text())
        self.assertNotIn(KEY2, (root / "gemini_status.json").read_text() + (root / "direct_usage.jsonl").read_text())
        argv = self.calls()[-1]["argv"]
        self.assertEqual(argv[:2], ["-p", "Read the task"])
        self.assertIn("--skip-trust", argv)

    def test_failure_exits_one_with_a_classified_first_line_and_no_key_in_it(self):
        code, out, err, root = self.main(("location", "ok"))
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("GEMINI_FAILED class=location key=gemini"), err[:120])
        self.assertIn("location is not supported", err)
        self.assertNotIn(KEY1, err)

    def test_limit_on_both_keys_keeps_the_resource_exhausted_marker_for_the_hub_diagnosis(self):
        code, out, err, root = self.main(("limit", "limit"))
        self.assertEqual(code, 1)
        self.assertIn("RESOURCE_EXHAUSTED", err)
        self.assertNotIn(KEY1, err)
        import diagnose
        self.assertIsNotNone(diagnose.limit_stop_line("", err))

    def test_no_key_at_all(self):
        code, out, err, root = self.main(("ok", "ok"), keys=())
        self.assertEqual(code, 1)
        self.assertIn("class=no_key", err)


class HubIntegrationTests(ExecBase):
    def test_command_is_the_wrapper_with_a_constant_instruction(self):
        # role analyze: an audit job defaults to role review, and a review needs a PRICED premium model (same policy as for kimi)
        jid = ex.submit(self.root, {"agent": "gemini", "mode": "audit", "role": "analyze", "model": "gemini-3.5-flash-lite",
                                    "prompt": "Reply with the word CHECK.", "max_turns": 1, "max_seconds": 50, "client": "TEST"})
        prompt = ex.job_dir(self.root, jid) / "prompt.txt"
        ws = ex.job_dir(self.root, jid) / "workspace"
        ws.mkdir()
        with mock.patch.object(ex, "tool_path", return_value="gemini.cmd"):
            argv, feed = ex.agent_args("gemini", "audit", 1, ws, prompt, "gemini-3.5-flash-lite", None)
            code_argv, _ = ex.agent_args("gemini", "code", 1, ws, prompt, "", None)
        self.assertEqual(Path(argv[1]).name, "gemini_run.py")
        self.assertNotIn("Reply with the word CHECK.", " ".join(argv))              # task body stays in AIYE_EXECUTOR_TASK.md
        self.assertEqual(argv[argv.index("--root") + 1], str(self.root))
        self.assertEqual(argv[argv.index("--job") + 1], jid)
        self.assertEqual(argv[argv.index("--cli") + 1], "gemini.cmd")
        self.assertEqual(argv[argv.index("--approval-mode") + 1], "plan")                    # audit carries the explicit read-only marker
        self.assertEqual(code_argv[code_argv.index("--approval-mode") + 1], "auto_edit")
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-3.5-flash-lite")
        self.assertNotIn("--model", code_argv)
        self.assertIsNone(feed)
        self.assertTrue((ws / "AIYE_EXECUTOR_TASK.md").exists())

    def test_gemini_is_a_known_provider_sampled_since_2026_12_09(self):
        self.assertIn("gemini", ex.PROVIDERS)
        self.assertEqual(ex.budget_key_of("gemini", "gemini-3.5-flash-lite"), "gemini")
        rules = json.loads((Path(ex.__file__).parent / "routing_rules.json").read_text(encoding="utf-8"))
        # owner 2026-12-09: no longer explicit-only; it is sampled and a late candidate (see test_sampling.GeminiSamplingTests)
        self.assertIn("gemini", rules["sampling"])

    def _job_rows(self, jid, *rows):
        (self.root / "direct_usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def test_ledger_gets_one_row_per_key_and_a_refused_key_is_marked_limited(self):
        from aorus_llm import budget
        jid = "jx-0a1b2c3d4e01"
        self._job_rows(jid, {"agent": "gemini_2", "job": jid, "model": "gemini-3.5-flash-lite", "input": 100, "output": 10, "cache_write": 20, "requests": 2,
                             "seconds": 4.0, "limit_hit": ["gemini"]})
        folder = ex.job_dir(self.root, jid)
        folder.mkdir(parents=True)
        spec = {"agent": "gemini", "model": "gemini-3.5-flash-lite", "job_id": jid}
        ex.finalize_accounting(folder, spec, "SUCCEEDED", 0, 4.0)
        ex.finalize_accounting(folder, spec, "SUCCEEDED", 0, 4.0)                  # idempotent
        two = [e for e in budget.events("gemini_2") if e["type"] == "usage"]
        self.assertEqual([(e["tokens"], e["requests"], e["ref"], e["source"]) for e in two], [(130, 2, jid, "gemini_run")])
        self.assertEqual([e for e in budget.events("gemini") if e["type"] == "usage"], [])
        self.assertTrue([e for e in budget.events("gemini") if e["type"] == "limit_hit"])
        import direct_usage
        tokens = direct_usage.tokens_for_job(self.root, jid)                        # what the receipt of the job gets
        self.assertEqual((tokens["input"], tokens["output"], tokens["cache"], tokens["source"]), (100, 10, 20, "measured"))

    def test_job_without_wrapper_row_books_a_zero_row_on_key_one(self):
        from aorus_llm import budget
        jid = "jx-0a1b2c3d4e02"
        folder = ex.job_dir(self.root, jid)
        folder.mkdir(parents=True)
        ex.finalize_accounting(folder, {"agent": "gemini", "model": "", "job_id": jid}, "FAILED", 1, 1.0)
        self.assertEqual([e["tokens"] for e in budget.events("gemini") if e["type"] == "usage"], [0])


class PanelTests(ExecBase):
    def test_panel_lists_gemini_agent_both_keys_in_tokens_and_limits_with_per_key_usage(self):
        from aorus_llm import budget
        budget.record_usage("gemini", tokens=130, requests=2, ref="jx-p1", source="gemini_run", model="gemini-3.5-flash-lite")
        budget.record_usage("gemini_2", tokens=70, requests=1, ref="jx-p2", source="gemini_run", model="gemini-3.5-flash-lite")
        with mock.patch.object(gr, "key_presence", return_value={1: True, 2: False}):
            d = dashboard.data(self.root)
        self.assertIn("gemini", dashboard.AGENTS)
        self.assertEqual((d["tokens"]["gemini"]["day"], d["tokens"]["gemini"]["jobs_day"]), (130, 1))
        self.assertEqual((d["tokens"]["gemini_2"]["day"], d["tokens"]["gemini_2"]["jobs_day"]), (70, 1))
        rows = {r["provider"]: r for r in d["limits"]}
        self.assertEqual(rows["gemini"]["name"], "Gemini CLI · ключ 1")
        self.assertEqual([h["code"] for h in rows["gemini"]["health"] if h["code"].startswith(("no_", "gemini_"))], [])
        self.assertIn("no_key2", [h["code"] for h in rows["gemini_2"]["health"]])

    def test_health_shows_the_last_error_until_a_newer_success(self):
        (self.root / "gemini_status.json").write_text(json.dumps({"keys": {"gemini": {
            "last_error_class": "location", "last_error_at": "2026-12-08T12:00:00+0300", "last_ok_at": "2026-12-07T21:00:00+0300"}}}), encoding="utf-8")
        with mock.patch.object(gr, "key_presence", return_value={1: True, 2: True}):
            self.assertEqual([h["code"] for h in gr.health(self.root, "gemini")], ["gemini_location"])
            st = json.loads((self.root / "gemini_status.json").read_text())
            st["keys"]["gemini"]["last_ok_at"] = "2026-12-08T12:05:00+0300"
            (self.root / "gemini_status.json").write_text(json.dumps(st), encoding="utf-8")
            self.assertEqual(gr.health(self.root, "gemini"), [])
        with mock.patch.object(gr, "key_presence", return_value={1: False, 2: False}):
            self.assertEqual([h["code"] for h in gr.health(self.root, "gemini")], ["no_auth"])


if __name__ == "__main__":
    unittest.main()
