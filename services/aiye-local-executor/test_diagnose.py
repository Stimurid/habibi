"""Diagnosis of failed / suspicious jobs. Cases are taken from real receipts of 2026-10-11."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diagnose as dg  # noqa: E402

SPEC = {"agent": "claude", "model": "", "max_seconds": 900}


def cls(state="FAILED", code=1, out="", err="", chars=1900, spec=None, secs=60):
    d = dg.classify(spec or SPEC, state, code, out, err, secs, chars)
    return d["class"] if d else None


class ClassifyTests(unittest.TestCase):
    def test_healthy_success_has_no_diagnosis(self):
        self.assertIsNone(cls("SUCCEEDED", 0, out="x" * 500))
        self.assertIsNone(cls("SUCCEEDED", 0, out="READY", chars=80))   # tiny smoke prompt: short answer is fine
        self.assertIsNone(cls("CANCELLED", 1))

    def test_short_correct_json_classification_is_not_empty(self):
        spec = {"agent": "tyumgu", "role": "classify", "kind": "extraction", "mode": "audit"}
        for out in ('{"contradictions":[["A","B"]]}',
                    '{"labels":[{"id":"A","category":"data_loss"}]}',
                    '{"monday_visitors":37,"tuesday_visitors":52}'):
            with self.subTest(out=out):
                self.assertIsNone(cls("SUCCEEDED", 0, out=out, chars=799, spec=spec))

    def test_short_correct_json_extraction_and_empty_result_are_not_empty(self):
        spec = {"agent": "mai", "role": "extract", "kind": "extraction", "mode": "audit"}
        self.assertIsNone(cls("SUCCEEDED", 0, out='{"contradictions":[]}', chars=645, spec=spec))
        self.assertIsNone(cls("SUCCEEDED", 0, out='[{"id":"A","risk":"privacy"}]', chars=645, spec=spec))
        f = chr(96) * 3
        self.assertIsNone(cls("SUCCEEDED", 0, out=f+'json\n{"ids":["A","B"]}\n'+f, chars=799, spec=spec))
        self.assertIsNone(cls("SUCCEEDED", 0, out='<think>plan</think>\n{"ids":["A"]}', chars=700, spec=spec))

    def test_json_compact_gate_does_not_mark_unrelated_work_completed(self):
        spec = {"agent": "cursor", "role": "review", "kind": "review", "mode": "audit"}
        self.assertEqual(cls("SUCCEEDED", 0, out='{"ids":["A"]}', chars=1000, spec=spec), "suspect_empty")
        code = {"agent": "cursor", "role": "classify", "kind": "classification", "mode": "code"}
        self.assertEqual(cls("SUCCEEDED", 0, out='{"ids":["A"]}', chars=1000, spec=code), "suspect_empty")

    def test_json_compact_gate_rejects_invalid_empty_or_error_only_payloads(self):
        spec = {"agent": "tyumgu", "role": "classify", "kind": "extraction", "mode": "audit"}
        for out in ('{"items":[', '{}', '[]', '{"answer":null}', '{"answer":""}',
                    '{"error":"provider declined"}', '{"status":"error"}',
                    '"ok"', '42', 'null', 'Starting with discovery.',
                    '{"ids":["A"]}\nAdditional notes'):
            with self.subTest(out=out):
                self.assertEqual(cls("SUCCEEDED", 0, out=out, chars=900, spec=spec), "suspect_empty")

    def test_json_compact_gate_does_not_hide_reasoning_only_output(self):
        spec = {"agent": "tyumgu", "role": "classify", "kind": "extraction", "mode": "audit"}
        self.assertEqual(cls("SUCCEEDED", 0, out='<think>I will extract now.',
                             chars=800, spec=spec), "suspect_empty")

    def test_max_turns_is_not_retried(self):
        d = dg.classify(SPEC, "FAILED", 1, "Error: Reached max turns (72)", "", 1315, 5000)
        self.assertEqual((d["class"], d["outcome"], d["quality"], d["autorepair"], d["max_turns"]),
                         ("max_turns", "resumable_stop", "INCOMPLETE", "none", 72))

    def test_native_mini_agent_max_turns_trailer_is_a_resumable_stop(self):
        trailer = "tyumgu mini-agent: 25 turns, 28 tool calls, protocol=native, stop=max_turns"
        d = dg.classify(SPEC, "FAILED", 1, "", trailer, 1315, 5000)
        self.assertEqual((d["class"], d["outcome"], d["quality"], d["autorepair"]),
                         ("max_turns", "resumable_stop", "INCOMPLETE", "none"))
        self.assertEqual((d["max_turns"], d["tool_calls"], d["protocol"], d["runner"]),
                         (25, 28, "native", "tyumgu"))

    def test_model_prose_about_native_stop_marker_is_not_a_runner_trailer(self):
        prose = "The bug report says tyumgu mini-agent: 25 turns, 28 tool calls, protocol=native, stop=max_turns."
        self.assertEqual(cls(out=prose, err="actual provider failure"), "agent_error")

    def test_max_turns_with_loop_trace_names_the_pattern(self):
        d = dg.classify(SPEC, "FAILED", 1, "Error: Reached max turns (90)", "", 100, 5000,
                        trace={"loop_suspect": True, "loop_pattern": "Read foo.py",
                               "edits_count": 0, "tests_run_count": 0, "from_stream": True})
        self.assertEqual(d["class"], "max_turns")
        self.assertIn("looped on Read foo.py", d["fix"])

    def test_max_turns_with_distinct_work_says_the_task_is_too_big(self):
        d = dg.classify(SPEC, "FAILED", 1, "Error: Reached max turns (90)", "", 100, 5000,
                        trace={"loop_suspect": False, "edits_count": 4, "tests_run_count": 2,
                               "from_stream": True})
        self.assertIn("used all 90 turns on distinct work (4 files written, 2 test runs)", d["fix"])
        self.assertIn("split it", d["fix"])

    def test_reasoning_only_success_is_suspect_and_retried_elsewhere(self):
        spec = {"agent": "opencode", "model": "minimax/MiniMax-M3"}
        d = dg.classify(spec, "SUCCEEDED", 0, "<think>\nThe user wants a review. Let me start...", "", 19, 1916)
        self.assertEqual((d["class"], d["quality"], d["autorepair"]), ("suspect_empty", "SUSPECT_EMPTY", "retry_next_provider"))
        self.assertIn("reasoning", d["explanation"])

    def test_one_line_intro_for_a_big_task_is_suspect(self):
        self.assertEqual(cls("SUCCEEDED", 0, out="I'll execute the review. Starting with discovery.", chars=1916), "suspect_empty")

    def test_closed_think_block_with_real_answer_is_fine(self):
        self.assertIsNone(cls("SUCCEEDED", 0, out="<think>plan</think>\n" + "Finding 1: ..." * 40, chars=1900))

    def test_success_that_could_not_run_tests_is_incomplete(self):
        d = dg.classify(SPEC, "SUCCEEDED", 0,
                        "Done editing. " * 30 + "If you enable shell approval in Cursor, I can run the suite, commit.", "", 225, 900)
        self.assertEqual((d["class"], d["quality"], d["autorepair"]), ("needs_approval", "INCOMPLETE", "human"))

    def test_clean_exit_with_opencode_auto_rejection_is_a_permission_block(self):
        spec = {"agent": "opencode", "model": "minimax/MiniMax-M3", "mode": "code",
                "allow_edits": True, "repo": "R"}
        no_deliverable = {"has_code_deliverable": False}
        for event in ("auto-rejecting bash permission request",
                      "The user rejected permission to use this specific tool call"):
            d = dg.classify(spec, "SUCCEEDED", 0, event, "", 4, 1900, no_deliverable)
            self.assertEqual((d["class"], d["quality"], d["autorepair"]),
                             ("needs_approval", "INCOMPLETE", "human"), event)

    def test_permission_marker_quoted_in_review_prose_is_not_a_live_event(self):
        prose = ("The test covers `The user rejected permission to use this specific tool call`; "
                 "the implementation recognizes that event without treating this review as one. " * 5)
        self.assertIsNone(dg.classify(SPEC, "SUCCEEDED", 0, prose, "", 4, 1900))

    def test_limit_auth_transient_timeout_missing(self):
        self.assertEqual(cls(err="Error: 429 Too Many Requests"), "limit")
        self.assertEqual(cls(err="Claude AI usage limit reached"), "limit")
        self.assertEqual(cls(err="Authentication required. Run 'agent login'"), "auth")
        self.assertEqual(cls(err="read ECONNRESET"), "transient_network")
        self.assertEqual(cls(err="Error: Unexpected error\n\ndatabase is locked"), "transient_network")      # two opencode processes on one SQLite file
        self.assertEqual(cls("TIMED_OUT", -1), "timeout")
        self.assertEqual(cls(code=127, err="FileNotFoundError: ..."), "cli_missing")
        self.assertEqual(cls(err="Workspace Trust Required"), "workspace_trust")

    def test_idle_watchdog_timeout_is_not_called_wall_clock(self):
        spec = {**SPEC, "max_seconds": 10800}
        idle = dg.classify(spec, "TIMED_OUT", -1, "", "", 750, 2000)
        self.assertIn("idle watchdog", idle["explanation"])
        self.assertNotIn("wall-clock limit without finishing", idle["explanation"])
        wall = dg.classify(spec, "TIMED_OUT", -1, "", "", 10801, 2000)
        self.assertIn("wall-clock limit without finishing", wall["explanation"])

    def test_autorepair_verdicts(self):
        v = lambda **k: dg.classify(SPEC, k.pop("state", "FAILED"), 1, k.get("out", ""), k.get("err", ""), 10, 2000)["autorepair"]
        self.assertEqual(v(err="429 rate limit"), "retry_next_provider")
        self.assertEqual(v(err="ECONNRESET"), "retry_same")
        self.assertEqual(v(err="database is locked"), "retry_same")
        self.assertEqual(v(err="Authentication required"), "human")  # target auth vs CLI login is ambiguous; do not bypass
        self.assertEqual(v(out="Error: Reached max turns (80)"), "none")
        self.assertEqual(v(err="shell approval required"), "human")

    def test_windows_apps_pwsh_classified(self):
        err = r'exec_command failed: Rejected("C:\\Users\\<user>\\AppData\\Local\\Microsoft\\WindowsApps\\pwsh.exe" blocked by policy")'
        d = dg.classify(SPEC, "FAILED", 0, "", err, 12, 1000)
        self.assertEqual(d["class"], "codex_windows_shell_stub")

    def test_unknown_failure_keeps_the_last_stderr_line(self):
        d = dg.classify(SPEC, "FAILED", 2, "", "noise\nTraceback: boom", 3, 100)
        self.assertEqual((d["class"], d["evidence"]), ("agent_error", "Traceback: boom"))

    def test_strip_reasoning(self):
        self.assertEqual(dg.strip_reasoning("<think>a</think>answer"), "answer")
        self.assertEqual(dg.strip_reasoning("<think>never closed"), "")

    # --- real 2026-10-18/19 refusals + negatives (provider-limit detector fix) -----------------

    ANTHROPIC_LIMIT_ERR = (
        "--- a/services/drive-writer/test_mcp_server.py\n"
        "+++ b/services/drive-writer/test_mcp_server.py\n"
        "@@ -109,8 +109,24 @@\n"
        "   1,\\n  404, 429, ACCESS_TOKEN_SCOPE_INSUFFICIENT).\\n- `test_audit.py`\n"
        "+        self.assertEqual(tools, {\"drive_writer_append\": {\"doc\"}})\n"
        "\x1b[91m\x1b[1mError: \x1b[0mYou have reached your specified API usage limits. "
        "You will regain access on 2026-11-01 at 00:00 UTC.\n"
    )
    TYUMGU_OVERFLOW_ERR = (
        "\x1b[91m\x1b[1mError: \x1b[0m{'upstream_status_code': 400, 'elapsed_seconds': 0.089, "
        "'response': {'error': {'message': \"This model's maximum context length is 32768 tokens. "
        "However, you requested 2557 output tokens and your prompt contains at least 30212 input tokens, "
        "for a total of at least 32769 tokens. Please reduce the length of the input prompt or the number "
        "of requested output tokens. (parameter=input_tokens, value=30212)\", "
        "'type': 'BadRequestError', 'param': 'input_tokens', 'code': 400}}}\n"
    )

    def test_anthropic_usage_limit_uses_error_line_and_parses_reset(self):
        d = dg.classify({"agent": "anthropic", "model": "anthropic/claude-sonnet-5-5"},
                        "FAILED", 1, "", self.ANTHROPIC_LIMIT_ERR, 1117, 5000)
        self.assertEqual(d["class"], "limit")
        self.assertIn("regain access on 2026-11-01", d["evidence"])
        self.assertNotIn("429", d["evidence"])
        self.assertEqual(d["resets_at"], "2026-11-01T00:00:00+00:00")

    def test_tyumgu_context_overflow_is_not_a_limit(self):
        prose = ("Concluded this is a provider-side billing/quota rejection, **not a Hub code bug** — "
                 "the model never even started producing output.\n")
        d = dg.classify({"agent": "tyumgu", "model": "tyumgu/qwen3.8-27b-w4a16-awq"},
                        "FAILED", 1, prose, self.TYUMGU_OVERFLOW_ERR, 116, 5000)
        self.assertEqual(d["class"], "context_overflow")
        self.assertEqual(d["outcome"], "recoverable_technical")
        self.assertEqual(d["autorepair"], "retry_next_provider")
        self.assertIn("maximum context length", d["evidence"])

    def test_stdout_quota_prose_with_fine_stderr_is_not_limit(self):
        d = dg.classify(SPEC, "FAILED", 1,
                        "This looks like a provider-side billing/quota rejection.\n",
                        "Traceback: ValueError: bad path\n", 10, 2000)
        self.assertNotEqual(d["class"], "limit")

    def test_diff_containing_429_is_not_limit(self):
        err = ("--- a/x.py\n+++ b/x.py\n@@ -1,3 +1,4 @@\n"
               "-    codes = (404, 429, ACCESS_TOKEN_SCOPE_INSUFFICIENT)\n"
               "+    codes = (404, 429, 500)\n")
        d = dg.classify(SPEC, "FAILED", 1, "", err, 10, 2000)
        self.assertNotEqual(d["class"], "limit")

    def test_quoted_429_inside_fence_is_not_limit(self):
        err = ("Here is the snippet:\n```\nError: 429 Too Many Requests\n```\n"
               "Traceback: boom\n")
        d = dg.classify(SPEC, "FAILED", 1, "", err, 10, 2000)
        self.assertNotEqual(d["class"], "limit")

    def test_parse_resets_at_shapes(self):
        from datetime import datetime, timezone
        now = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(dg.parse_resets_at("regain access on 2026-11-01 at 00:00 UTC"),
                         "2026-11-01T00:00:00+00:00")
        self.assertEqual(dg.parse_resets_at("Retry-After: 120", now=now),
                         "2026-10-19T12:02:00+00:00")
        self.assertEqual(dg.parse_resets_at("please retry after 30 seconds", now=now),
                         "2026-10-19T12:00:30+00:00")
        self.assertEqual(dg.parse_resets_at("try again in 2 hours", now=now),
                         "2026-10-19T14:00:00+00:00")
        self.assertIsNone(dg.parse_resets_at("usage limit reached, no reset given"))


class JsonOnlyContractTests(unittest.TestCase):
    """Bug-01MAC2B08JWX: exit 0 + planning preamble must not pass when the prompt demands JSON only."""
    PROMPT = "Read two files. Produce one article. Return JSON only with schema=X and all required fields. Do not edit files."
    PREAMBLE = ("I'll start by reading the contract.\nNow let me check the directory structure:\n"
                "The validate_article.py file is key. Let me read it:")
    SPEC = {"agent": "mai", "model": "mai/qwen3.8-27b", "role": "classify", "mode": "audit"}

    def run_cls(self, out, prompt=None):
        d = dg.classify(self.SPEC, "SUCCEEDED", 0, out, "", 260, 700, prompt_text=self.PROMPT if prompt is None else prompt)
        return d

    def test_preamble_without_json_is_suspect_empty(self):
        d = self.run_cls(self.PREAMBLE * 2)
        self.assertEqual(d["class"], "suspect_empty")
        self.assertEqual(d["quality"], "SUSPECT_EMPTY")
        self.assertEqual(d["reason_code"], "answer_missing_requested_json")

    def test_real_json_answer_passes_bare_fenced_and_after_prose(self):
        body = '{"schema":"X","title":"A","claims":[{"unit_ids":["u1"],"text":"' + 'x' * 260 + '"}]}'
        for out in (body, "```json\n" + body + "\n```", "Here is the article:\n" + body):
            with self.subTest(out=out[:20]):
                self.assertIsNone(self.run_cls(out))

    def test_no_json_demand_keeps_old_behaviour(self):
        self.assertIsNone(self.run_cls(self.PREAMBLE * 2, prompt="Summarize the repo structure in prose. " * 20))

    def test_empty_json_does_not_count(self):
        self.assertEqual(self.run_cls("Result: {} " + self.PREAMBLE)["class"], "suspect_empty")

    def test_russian_demand(self):
        d = self.run_cls(self.PREAMBLE * 2, prompt="Прочитай файлы и верни JSON только по схеме Y.")
        self.assertEqual(d["class"], "suspect_empty")


if __name__ == "__main__":
    unittest.main()
