"""Hermetic tests for tyumgu_agent.py: tool dispatch, path confinement, history compaction, <think> stripping,
no-progress stop, text-protocol fallback, context-overflow handling, a closed-gate-style refusal, and the
executor.py wiring (including the AIYE_TYUMGU_MINIAGENT kill switch). No live network, no real TyumGU call."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex  # noqa: E402
import tyumgu_agent as ta  # noqa: E402
from test_executor import ExecBase  # noqa: E402


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _resp(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return 200, {"id": "x", "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": {}}


class ScriptedServer(BaseHTTPRequestHandler):
    script = []
    seen = []

    def log_message(self, *_):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        state = type(self)
        state.seen.append(body)
        idx = min(len(state.seen) - 1, len(state.script) - 1)
        status, data = state.script[idx](body)
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ScriptedServerCase(unittest.TestCase):
    """Fixture: a real local HTTP server speaking the OpenAI chat protocol, scripted turn by turn."""

    def start(self, script):
        cls = type("Case" + str(id(script)), (ScriptedServer,), {"script": script, "seen": []})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), cls)
        self.addCleanup(self.srv.server_close)
        t = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(self.srv.shutdown)      # addCleanup runs LIFO: shutdown (stop the loop) must fire before join (wait for it)
        self.handler_cls = cls
        return f"http://127.0.0.1:{self.srv.server_address[1]}"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)


class AgentLoopHttpTests(ScriptedServerCase):
    def test_a_full_tool_loop_ends_in_done_and_the_file_is_written(self):
        base = self.start([
            lambda b: _resp(tool_calls=[_tool_call("c1", "write_file", {"path": "a.txt", "content": "hi"})]),
            lambda b: _resp(tool_calls=[_tool_call("c2", "done", {"summary": "wrote a.txt"})]),
        ])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("write hi into a.txt")
        self.assertEqual(result["stop_reason"], "done")
        self.assertEqual(result["answer"], "wrote a.txt")
        self.assertEqual(result["turns"], 2)
        self.assertEqual((self.ws / "a.txt").read_text(encoding="utf-8"), "hi")

    def test_no_progress_is_detected_when_the_same_call_repeats(self):
        base = self.start([lambda b: _resp(tool_calls=[_tool_call("c", "list_dir", {"path": "."})])])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("look around forever")
        self.assertEqual(result["stop_reason"], "no_progress")
        self.assertEqual(result["turns"], 2)

    def test_text_protocol_fallback_when_native_tool_calls_are_absent(self):
        text = '<tool_call>{"name": "done", "arguments": {"summary": "ok via text"}}</tool_call>'
        base = self.start([lambda b: _resp(content=text)])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("say done via text protocol")
        self.assertEqual((result["stop_reason"], result["answer"], result["protocol"]), ("done", "ok via text", "text"))

    def test_context_overflow_shrinks_the_output_budget_and_retries(self):
        overflow = (400, {"error": {"message": "... the prompt contains at least 30000 input tokens "
                                                "(parameter=input_tokens, value=30000)"}})
        base = self.start([
            lambda b: overflow,
            lambda b: _resp(tool_calls=[_tool_call("c", "done", {"summary": "ok"})]),
        ])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("task")
        self.assertEqual(result["stop_reason"], "done")
        seen = self.handler_cls.seen
        self.assertEqual(len(seen), 2)
        self.assertLess(seen[1]["max_tokens"], seen[0]["max_tokens"])

    def test_a_closed_gate_style_refusal_stops_cleanly_without_retrying(self):
        base = self.start([lambda b: (503, {"error": {"message": "owner gate 'tyumgu' is closed"}})])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("task")
        self.assertEqual(result["stop_reason"], "http_error")
        self.assertEqual(len(self.handler_cls.seen), 1)
        self.assertIn("gate", result["answer"])

    def test_think_blocks_are_stripped_from_the_final_answer(self):
        base = self.start([lambda b: _resp(content="<think>reasoning the model should not be billed twice for</think>Actual answer")])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("task")
        self.assertEqual(result["answer"], "Actual answer")

    def test_an_unparseable_reply_twice_in_a_row_gives_up(self):
        base = self.start([lambda b: _resp(content="")])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("task")
        self.assertEqual(result["stop_reason"], "unparseable")

    def test_extra_tool_calls_in_one_turn_are_refused(self):
        extras = [_tool_call(f"c{i}", "list_dir", {"path": f"p{i}"}) for i in range(ta.MAX_CALLS_PER_TURN + 3)]
        extras.append(_tool_call("d", "done", {"summary": "ok"}))
        base = self.start([
            lambda b: _resp(tool_calls=extras),
            lambda b: _resp(tool_calls=[_tool_call("d2", "done", {"summary": "ok"})]),
        ])
        agent = ta.TyumguAgent(self.ws, "m", base)
        result = agent.run("task")
        self.assertEqual(result["stop_reason"], "done")
        tool_msgs = [m for body in self.handler_cls.seen for m in body["messages"] if m.get("role") == "tool"]
        refused = [m for m in tool_msgs if "too many tool calls" in str(m.get("content"))]
        self.assertEqual(len(refused), 4)   # 3 extra list_dir plus the done that landed past the cap

    def test_max_turns_is_respected(self):
        # alternate the search path so consecutive calls never look identical (no_progress must not fire first)
        counter = {"n": 0}

        def handler(_body):
            counter["n"] += 1
            return _resp(tool_calls=[_tool_call(f"c{counter['n']}", "list_dir", {"path": f"nope{counter['n'] % 3}"})])

        base = self.start([handler])
        agent = ta.TyumguAgent(self.ws, "m", base, max_turns=5)
        result = agent.run("task")
        self.assertEqual(result["stop_reason"], "max_turns")
        self.assertEqual(result["turns"], 5)


class ToolDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "sub").mkdir()
        (self.root / "sub" / "f.py").write_text("\n".join(f"line{i}" for i in range(1, 11)), encoding="utf-8")

    def test_list_dir(self):
        self.assertIn("sub/", ta.tool_list_dir(self.root, {}))

    def test_read_file_line_range(self):
        out = ta.tool_read_file(self.root, {"path": "sub/f.py", "start": 2, "end": 4})
        self.assertEqual(out, "2: line2\n3: line3\n4: line4")

    def test_read_file_missing(self):
        self.assertIn("error", ta.tool_read_file(self.root, {"path": "nope.py"}))

    def test_search_finds_a_match_with_file_and_line(self):
        out = ta.tool_search(self.root, {"pattern": "line7"})
        self.assertIn("sub/f.py:7: line7", out)

    def test_search_bad_regex(self):
        self.assertIn("error", ta.tool_search(self.root, {"pattern": "("}))

    def test_edit_file_unique_replace(self):
        self.assertEqual(ta.tool_edit_file(self.root, {"path": "sub/f.py", "old": "line5", "new": "FIVE"}), "ok")
        self.assertIn("FIVE", (self.root / "sub" / "f.py").read_text(encoding="utf-8"))

    def test_edit_file_not_found(self):
        self.assertIn("not found", ta.tool_edit_file(self.root, {"path": "sub/f.py", "old": "nope", "new": "x"}))

    def test_edit_file_not_unique(self):
        (self.root / "dup.txt").write_text("a a a", encoding="utf-8")
        self.assertIn("not unique", ta.tool_edit_file(self.root, {"path": "dup.txt", "old": "a", "new": "b"}))

    def test_write_file_creates_parents(self):
        self.assertEqual(ta.tool_write_file(self.root, {"path": "new/dir/x.txt", "content": "hi"}), "ok")
        self.assertEqual((self.root / "new" / "dir" / "x.txt").read_text(encoding="utf-8"), "hi")

    def test_write_file_too_large_is_refused(self):
        out = ta.tool_write_file(self.root, {"path": "big.txt", "content": "x" * (ta.WRITE_CAP_CHARS + 1)})
        self.assertIn("error", out)
        self.assertFalse((self.root / "big.txt").exists())

    def test_path_escape_is_refused_for_every_tool(self):
        for fn, args in ((ta.tool_list_dir, {"path": "../"}), (ta.tool_read_file, {"path": "../x"}),
                         (ta.tool_search, {"pattern": "x", "path": "../"}),
                         (ta.tool_edit_file, {"path": "../x", "old": "a", "new": "b"}),
                         (ta.tool_write_file, {"path": "../x", "content": "x"})):
            with self.assertRaises(ta.PathEscape):
                fn(self.root, args)

    def test_dispatch_turns_path_escape_into_an_error_string_not_an_exception(self):
        agent = ta.TyumguAgent(self.root, "m", "http://x")
        self.assertIn("error", agent._dispatch("read_file", {"path": "../../etc"}))

    def test_dispatch_turns_bad_tool_arguments_into_an_error_string(self):
        agent = ta.TyumguAgent(self.root, "m", "http://x")
        self.assertIn("error", agent._dispatch("read_file", {"path": "sub/f.py", "start": "nope"}))
        self.assertIn("error", agent._dispatch("edit_file", {"path": "sub/f.py", "old": 1, "new": "x"}))
        self.assertIn("error", agent._dispatch("write_file", {"path": "sub", "content": "x"}))
        self.assertIn("error", agent._dispatch("write_file", {"path": "surr.txt", "content": "\ud800"}))
        self.assertIn("error", agent._dispatch("read_file", ["not", "a", "dict"]))

    def test_non_dict_tool_arguments_are_coerced_to_empty(self):
        native = ta._extract_tool_calls({"tool_calls": [{"id": "c", "function": {"name": "list_dir", "arguments": "[1,2]"}}]})
        self.assertEqual(native[0]["arguments"], {})
        text = ta._parse_text_tool_calls('<tool_call>{"name": "list_dir", "arguments": [1, 2]}</tool_call>')
        self.assertEqual(text[0]["arguments"], {})

    def test_edit_file_preserves_lf_newlines(self):
        target = self.root / "lf.txt"
        target.write_bytes(b"alpha\nbeta\n")
        self.assertEqual(ta.tool_edit_file(self.root, {"path": "lf.txt", "old": "beta", "new": "BETA"}), "ok")
        self.assertEqual(target.read_bytes(), b"alpha\nBETA\n")

    def test_search_does_not_materialize_the_whole_rglob_tree(self):
        git = self.root / ".git"
        git.mkdir()
        (git / "HEAD").write_text("secret-match", encoding="utf-8")
        (self.root / "ok.py").write_text("secret-match", encoding="utf-8")
        with mock.patch.object(Path, "rglob", side_effect=AssertionError("rglob would sort .git")):
            out = ta.tool_search(self.root, {"pattern": "secret-match"})
        self.assertIn("ok.py", out)
        self.assertNotIn(".git", out)

    def test_run_tests_runs_an_allowlisted_command_by_name(self):
        allow = {"source": "test", "commands": [{"name": "say-hi", "argv": [sys.executable, "-c", "print('hi')"], "timeout": 20}]}
        agent = ta.TyumguAgent(self.root, "m", "http://x", allowlist=allow)
        out = agent._dispatch("run_tests", {"name": "say-hi"})
        self.assertIn("exit=0", out)
        self.assertIn("hi", out)

    def test_run_tests_rejects_an_unlisted_name(self):
        agent = ta.TyumguAgent(self.root, "m", "http://x", allowlist={"source": "test", "commands": []})
        out = agent._dispatch("run_tests", {"name": "whatever"})
        self.assertIn("none declared", out)


class HistoryCompactionTests(unittest.TestCase):
    def _history(self, n_groups):
        history = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "TASK"}]
        for i in range(n_groups):
            history.append({"role": "assistant", "content": None,
                            "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": f"f{i}.py"})}}]})
            history.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i}" * 50})
        return history

    def test_everything_fits_when_the_budget_is_large(self):
        history = self._history(3)
        out = ta.compact_history(history, keep_full_turns=4, max_chars=1_000_000)
        self.assertEqual(out, history)

    def test_older_turns_are_summarized_and_recent_ones_kept_verbatim(self):
        history = self._history(6)
        out = ta.compact_history(history, keep_full_turns=2, max_chars=1_000_000)
        self.assertEqual(out[0], history[0])
        self.assertEqual(out[1], history[1])
        summaries = [m for m in out if m["role"] == "user" and "[earlier step]" in str(m.get("content"))]
        self.assertEqual(len(summaries), 4)
        self.assertEqual(out[-4:], history[-4:])

    def test_a_tiny_budget_still_returns_at_least_the_head(self):
        history = self._history(5)
        out = ta.compact_history(history, keep_full_turns=4, max_chars=10)
        self.assertEqual(out[0], history[0])
        self.assertEqual(out[1], history[1])
        self.assertTrue(all("[earlier step]" in str(m.get("content")) for m in out[2:]))

    def test_summarize_group_truncates_large_write_arguments(self):
        big = json.dumps({"path": "f.py", "content": "x" * 30000})
        group = [{"role": "assistant", "content": None,
                  "tool_calls": [{"function": {"name": "write_file", "arguments": big}}]}]
        summary = ta._summarize_group(group)["content"]
        self.assertLess(len(summary), 200)
        self.assertIn("write_file", summary)

    def test_compact_history_shrinks_large_write_even_when_no_full_turns_remain(self):
        history = [{"role": "system", "content": "S"}, {"role": "user", "content": "T"},
                   {"role": "assistant", "content": None,
                    "tool_calls": [{"id": "c", "type": "function",
                                    "function": {"name": "write_file",
                                                 "arguments": json.dumps({"content": "z" * 30000})}}]},
                   {"role": "tool", "tool_call_id": "c", "content": "ok"}]
        out = ta.compact_history(history, keep_full_turns=0, max_chars=500)
        self.assertLess(ta._chars(out), 500)

    def test_strip_think_removes_the_block(self):
        self.assertEqual(ta.strip_think("<think>secret plan</think>final text"), "final text")
        self.assertEqual(ta.strip_think("no think here"), "no think here")


class EligibilityTests(unittest.TestCase):
    def test_small_prompt_few_files_is_eligible(self):
        self.assertTrue(ta.eligible({}, "Fix the bug in calc.py so square(3) returns 9."))

    def test_oversized_prompt_is_not_eligible(self):
        self.assertFalse(ta.eligible({}, "x" * (ta._limits()["max_prompt_chars"] + 1)))

    def test_too_many_named_files_is_not_eligible(self):
        text = "touch " + " ".join(f"file{i}.py" for i in range(ta._limits()["max_files"] + 1))
        self.assertFalse(ta.eligible({}, text))

    def test_named_files_counts_distinct_path_like_tokens(self):
        self.assertEqual(ta.named_files("edit a.py and b.py, not a.py again"), {"a.py", "b.py"})

    def test_a_job_that_needs_ecosystem_context_is_not_eligible(self):
        # this path skips the ecology cold entry entirely; a job that actually needs it stays on the opencode CLI
        for spec in ({"project_target": "HYDRA"}, {"actor_mount": "HESTIA"}, {"goal_doc": "x"}):
            self.assertFalse(ta.eligible(spec, "Fix the bug in calc.py."), spec)

    def test_routing_rules_json_carries_the_data_driven_limits(self):
        cfg = json.loads(ta.ROUTING_RULES.read_text(encoding="utf-8"))["tyumgu_miniagent"]
        self.assertEqual((cfg["max_prompt_chars"], cfg["max_files"]), (6000, 5))


class WiringTests(ExecBase):
    def test_a_small_tyumgu_code_job_runs_the_miniagent_with_the_raw_prompt(self):
        folder = self.root / "jobs" / "jx-x"
        folder.mkdir(parents=True)
        prompt = self.root / "p.txt"
        prompt.write_text("Fix the off-by-one in seq.py.", encoding="utf-8")
        argv, feed = ex.agent_args("tyumgu", "code", 10, folder, prompt, "tyumgu/qwen3.8-27b-w4a16-awq", {})
        self.assertTrue(argv[1].endswith("tyumgu_agent.py"), argv)
        self.assertEqual(argv[argv.index("--model") + 1], "qwen3.8-27b-w4a16-awq")
        self.assertEqual(feed.decode("utf-8"), "Fix the off-by-one in seq.py.")      # no ecology preface, no policy block
        self.assertFalse((folder / "AIYE_EXECUTOR_TASK.md").exists())

    def test_the_jobs_own_turn_budget_reaches_the_miniagent_loop(self):
        """Regression: argv() never passed --max-turns, so every tyumgu job ran 25 turns whatever the spec said."""
        folder = self.root / "jobs" / "jx-t"
        folder.mkdir(parents=True)
        prompt = self.root / "pt.txt"
        prompt.write_text("Fix the off-by-one in seq.py.", encoding="utf-8")
        argv, _ = ex.agent_args("tyumgu", "code", 10, folder, prompt, "tyumgu/qwen3.8-27b-w4a16-awq", {"max_turns": 100})
        self.assertEqual(argv[argv.index("--max-turns") + 1], "100")
        argv, _ = ex.agent_args("tyumgu", "code", 10, folder, prompt, "tyumgu/qwen3.8-27b-w4a16-awq", {})
        self.assertEqual(argv[argv.index("--max-turns") + 1], str(ta.MAX_TURNS_DEFAULT))
        capped = ta.argv("m", folder, {"max_turns": 9999})
        self.assertEqual(capped[capped.index("--max-turns") + 1], "200")

    def test_sampling_never_picks_a_model_the_catalogue_no_longer_has(self):
        """Regression jx-a8cd9e2cdb79: sample_pick sent work to openrouter/cohere/north-mini-code:free, gone from the CLI."""
        rules = ex.json_read(ex.ROUTING_RULES)
        only_openrouter = {**rules, "sampling": {"openrouter": rules["sampling"]["openrouter"]}}
        task = {"kind": "classification", "prompt_chars": 100}
        model = ex.sample_model_for(only_openrouter["sampling"]["openrouter"], "classification", "")
        with mock.patch.object(ex, "sampling_enabled", return_value=True), \
             mock.patch.object(ex.models_check, "missing_ids", return_value={model}):
            picks = [ex.sample_pick(self.root, task, only_openrouter, set(), set()) for _ in range(12)]
        self.assertEqual(picks, [None] * 12)

    def test_the_kill_switch_reverts_an_eligible_job_to_opencode(self):
        folder = self.root / "jobs" / "jx-y"
        folder.mkdir(parents=True)
        prompt = self.root / "p2.txt"
        prompt.write_text("Fix the off-by-one in seq.py.", encoding="utf-8")
        with mock.patch.dict(ex.os.environ, {"AIYE_TYUMGU_MINIAGENT": "off"}):
            argv, _ = ex.agent_args("tyumgu", "code", 10, folder, prompt, "tyumgu/qwen3.8-27b-w4a16-awq", {})
        self.assertEqual(argv[argv.index("--agent") + 1], ex.OPENCODE_SLIM_CODE_AGENT)

    def test_repo_and_base_ref_are_forwarded_for_the_run_tests_allowlist(self):
        folder = self.root / "jobs" / "jx-z"
        folder.mkdir(parents=True)
        prompt = self.root / "p3.txt"
        prompt.write_text("Fix the off-by-one in seq.py.", encoding="utf-8")
        argv, _ = ex.agent_args("tyumgu", "code", 10, folder, prompt, "tyumgu/qwen3.8-27b-w4a16-awq",
                                {"repo": r"C:\projects\demo", "base_sha": "deadbeef"})
        self.assertEqual(argv[argv.index("--repo") + 1], r"C:\projects\demo")
        self.assertEqual(argv[argv.index("--base-ref") + 1], "deadbeef")

    def test_audit_mode_never_uses_the_miniagent(self):
        folder = self.root / "jobs" / "jx-w"
        folder.mkdir(parents=True)
        prompt = self.root / "p4.txt"
        prompt.write_text("Summarize this.", encoding="utf-8")
        argv, _ = ex.agent_args("tyumgu", "audit", 10, folder, prompt, "tyumgu/qwen3.8-27b-w4a16-awq", {})
        self.assertFalse(argv[1].endswith("tyumgu_agent.py"))


class CliMainTests(unittest.TestCase):
    def test_main_exits_zero_only_when_the_agent_called_done(self):
        fake_stdin = mock.Mock(buffer=mock.Mock(read=lambda: b"task"))
        for stop_reason, want in (("done", 0), ("max_turns", 1), ("no_progress", 1)):
            with mock.patch.object(sys, "argv", ["tyumgu_agent.py", "--workspace", ".", "--model", "m"]), \
                 mock.patch.object(sys, "stdin", fake_stdin), \
                 mock.patch.object(ta.TyumguAgent, "run", return_value={"answer": "x", "stop_reason": stop_reason, "turns": 1, "tool_calls": 0, "protocol": "native"}):
                self.assertEqual(ta.main(), want, stop_reason)


if __name__ == "__main__":
    unittest.main()
