"""Per-turn traces from Claude stream-json (HUB-TURN-TRACE-001)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import turn_trace as tt  # noqa: E402

# Recorded-shape Claude --output-format stream-json --verbose sample (not a live job).
# Tool results carry file bodies so the parser must drop them; only names + short args stay.
CLAUDE_STREAM = "\n".join((
    json.dumps({"type": "system", "subtype": "init", "cwd": "/secret/home", "tools": ["Read", "Bash", "Write"]}),
    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git status --short"}}]}}),
    json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "M executor.py\nAPI_TOKEN=super-secret", "is_error": False}]}}),
    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "reading the file"},
        {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "services/aiye-local-executor/executor.py"}}]}}),
    json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t2", "content": "def agent_args():\n    return SECRET=abc\n" * 40}]}}),
    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t3", "name": "Write", "input": {
            "file_path": "services/aiye-local-executor/note.py",
            "contents": "TOKEN=do-not-keep\n" * 20}}]}}),
    json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t3", "content": "wrote file", "is_error": False}]}}),
    json.dumps({"type": "result", "subtype": "error", "is_error": True, "num_turns": 90,
                "result": "Error: Reached max turns (90)"}),
)) + "\n"


class ParseStreamTests(unittest.TestCase):
    def test_recorded_claude_stream_keeps_result_text_and_safe_tool_events(self):
        parsed = tt.parse_stream(CLAUDE_STREAM)
        self.assertEqual(parsed.result_text, "Error: Reached max turns (90)")
        self.assertEqual(parsed.turns_used, 90)
        tools = [e for e in parsed.events if e.get("type") == "tool"]
        self.assertEqual([e["tool"] for e in tools], ["Bash", "Read", "Write"])
        self.assertEqual(tools[0]["args"], "git status --short")
        self.assertEqual(tools[1]["args"], "services/aiye-local-executor/executor.py")
        self.assertEqual(tools[2]["args"], "services/aiye-local-executor/note.py")
        blob = json.dumps(parsed.events)
        self.assertNotIn("super-secret", blob)
        self.assertNotIn("TOKEN=do-not-keep", blob)
        self.assertNotIn("def agent_args", blob)
        self.assertNotIn("/secret/home", blob)

    def test_garbage_input_falls_back_to_the_original_text(self):
        raw = "Error: Reached max turns (90)\n"
        parsed = tt.parse_stream(raw)
        self.assertEqual(parsed.result_text, raw)
        self.assertIsNone(parsed.turns_used)
        self.assertEqual(parsed.events, [])
        self.assertFalse(parsed.from_stream)

    def test_mixed_non_json_is_treated_as_plain_text(self):
        raw = "hello\n{not json\n"
        parsed = tt.parse_stream(raw)
        self.assertEqual(parsed.result_text, raw)
        self.assertFalse(parsed.from_stream)

    def test_trace_file_is_capped_and_marks_truncation(self):
        events = [{"type": "tool", "tool": "Read", "args": "x" * 200, "ok": True} for _ in range(20000)]
        parsed = tt.ParsedStream(result_text="ok", turns_used=3, events=events, from_stream=True)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            tt.write_artifacts(folder, parsed, cap_bytes=2048)
            data = (folder / "trace.jsonl").read_bytes()
            self.assertLessEqual(len(data), 2048 + 80)  # last marker may slightly exceed the last full event
            last = data.decode("utf-8").strip().splitlines()[-1]
            self.assertEqual(json.loads(last)["type"], "truncated")
            self.assertEqual((folder / "stdout.log").read_text(encoding="utf-8"), "ok")

    def test_finalize_replaces_stream_stdout_with_result_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "stdout.log").write_text(CLAUDE_STREAM, encoding="utf-8")
            summary = tt.finalize_job_stream(folder, "claude")
            self.assertEqual((folder / "stdout.log").read_text(encoding="utf-8"), "Error: Reached max turns (90)")
            lines = (folder / "trace.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(lines), 3)
            self.assertEqual(summary["turns_used"], 90)
            self.assertTrue((folder / "trace.jsonl").stat().st_size < 20_000)

    def test_finalize_leaves_plain_stdout_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "stdout.log").write_text("Error: Reached max turns (12)\n", encoding="utf-8")
            summary = tt.finalize_job_stream(folder, "claude")
            self.assertEqual((folder / "stdout.log").read_text(encoding="utf-8"), "Error: Reached max turns (12)\n")
            self.assertFalse((folder / "trace.jsonl").exists())
            self.assertIsNone(summary["turns_used"])


def _tool(name, args, ok=True, turn=1):
    return {"type": "tool", "tool": name, "args": args, "ok": ok, "turn": turn}


class LoopAndReceiptTests(unittest.TestCase):
    def test_identical_tool_args_five_times_is_a_loop(self):
        events = [_tool("Read", "foo.py", turn=i) for i in range(1, 6)]
        rec = tt.receipt_fields(events, turns_used=5, max_turns=90)
        self.assertTrue(rec["loop_suspect"])
        self.assertIn("Read", rec["loop_pattern"])

    def test_same_failing_command_four_times_is_a_loop(self):
        events = [_tool("Bash", "pytest -q", ok=False, turn=i) for i in range(1, 5)]
        rec = tt.receipt_fields(events, turns_used=4, max_turns=40)
        self.assertTrue(rec["loop_suspect"])
        self.assertIn("pytest -q", rec["loop_pattern"])

    def test_six_identical_failing_tests_without_write_are_a_loop(self):
        events = [_tool("Bash", "pytest -q", ok=False, turn=i) for i in range(1, 7)]
        rec = tt.receipt_fields(events, turns_used=6, max_turns=40)
        self.assertTrue(rec["loop_suspect"])

    def test_write_resets_identical_failing_test_counter(self):
        events = []
        for turn in range(1, 7):
            events.append(_tool("Bash", "pytest -q", ok=False, turn=turn * 2 - 1))
            events.append(_tool("Edit", "module.py", turn=turn * 2))
        rec = tt.receipt_fields(events, turns_used=12, max_turns=40)
        self.assertFalse(rec["loop_suspect"])
        self.assertIsNone(rec["loop_pattern"])

    def test_twelve_turns_without_a_write_is_a_loop(self):
        events = [_tool("Read", f"f{i}.py", turn=i) for i in range(1, 13)]
        rec = tt.receipt_fields(events, turns_used=12, max_turns=40)
        self.assertTrue(rec["loop_suspect"])
        self.assertIn("no file write", rec["loop_pattern"])

    def test_distinct_work_with_writes_is_not_a_loop(self):
        events = [
            _tool("Read", "a.py", turn=1),
            _tool("Write", "a.py", turn=2),
            _tool("Bash", "pytest test_a.py", turn=3),
            _tool("Read", "b.py", turn=4),
            _tool("Edit", "b.py", turn=5),
        ]
        rec = tt.receipt_fields(events, turns_used=5, max_turns=90)
        self.assertFalse(rec["loop_suspect"])
        self.assertIsNone(rec["loop_pattern"])
        self.assertEqual(rec["turns_used"], 5)
        self.assertEqual(rec["max_turns"], 90)
        self.assertEqual(rec["tool_counts"], {"Read": 2, "Write": 1, "Bash": 1, "Edit": 1})
        self.assertEqual(rec["edits_count"], 2)
        self.assertEqual(rec["tests_run_count"], 1)

    def test_four_identical_calls_are_not_yet_a_loop(self):
        events = [_tool("Read", "foo.py", turn=i) for i in range(1, 5)]
        rec = tt.receipt_fields(events, turns_used=4, max_turns=90)
        self.assertFalse(rec["loop_suspect"])

    def test_three_failing_commands_are_not_yet_a_loop(self):
        events = [_tool("Bash", "pytest -q", ok=False, turn=i) for i in range(1, 4)]
        rec = tt.receipt_fields(events, turns_used=3, max_turns=40)
        self.assertFalse(rec["loop_suspect"])

    def test_eleven_turns_without_a_write_are_not_yet_a_loop(self):
        events = [_tool("Read", f"f{i}.py", turn=i) for i in range(1, 12)]
        rec = tt.receipt_fields(events, turns_used=11, max_turns=40)
        self.assertFalse(rec["loop_suspect"])

    def test_command_args_are_truncated_to_80_chars(self):
        long_cmd = "pytest " + "x " * 200
        self.assertEqual(tt.summarize_args("Bash", {"command": long_cmd}), long_cmd[:80])
        self.assertEqual(len(tt.summarize_args("Bash", {"command": long_cmd})), 80)

    def test_command_args_strip_env_assignments_before_truncation(self):
        command = "API_TOKEN=dummy-value MODE=test pytest -q"
        self.assertEqual(tt.summarize_args("Bash", {"command": command}), "pytest -q")

    def test_secret_env_assignment_is_redacted_anywhere_in_the_command(self):
        # Leading NAME=value is still stripped (truncation budget). After a command
        # word the assignment stays, with the value replaced.
        cases = (
            ("env API_TOKEN=dummy-value pytest -q", True),
            ("API_TOKEN=dummy-value pytest -q", False),
            ("pytest -q API_TOKEN=dummy-value", True),
            ("export API_TOKEN=dummy-value && pytest -q", True),
            ("set API_TOKEN=dummy-value&& pytest -q", True),
            ("$env:API_TOKEN='dummy-value'; pytest -q", True),
            ('$env:API_TOKEN="dummy-value"; pytest -q', True),
            ('API_TOKEN="dummy-value" pytest -q', False),
        )
        for command, keep_name in cases:
            with self.subTest(command=command):
                summary = tt.summarize_args("Bash", {"command": command})
                self.assertNotIn("dummy-value", summary)
                self.assertIn("pytest -q", summary)
                if keep_name:
                    self.assertIn("API_TOKEN=***", summary)

    def test_non_secret_mid_command_assignment_is_kept(self):
        summary = tt.summarize_args("Bash", {"command": "pytest -q MODE=test"})
        self.assertEqual(summary, "pytest -q MODE=test")

    def test_command_args_redact_secret_shapes_before_truncation(self):
        cases = (
            ("curl -H 'Authorization: Bearer dummy-token' example.test", "Bearer ***"),
            ("client --token dummy-token run", "--token ***"),
            ("client --password=dummy-password run", "--password=***"),
            ("client -p dummy-password run", "-p ***"),
            ("client sk-dummy-token run", "client *** run"),
            ("client 0123456789abcdef0123456789abcdef run", "client *** run"),
            ("client YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4 run", "client *** run"),
        )
        for command, expected in cases:
            with self.subTest(command=command):
                summary = tt.summarize_args("Bash", {"command": command})
                self.assertIn(expected, summary)
                self.assertNotIn("dummy-token", summary)
                self.assertNotIn("dummy-password", summary)

    def test_empty_trace_receipt_fields_are_null_not_zeroed_guesses(self):
        rec = tt.receipt_fields([], turns_used=None, max_turns=90)
        self.assertIsNone(rec["turns_used"])
        self.assertEqual(rec["max_turns"], 90)
        self.assertEqual(rec["tool_counts"], {})
        self.assertEqual(rec["edits_count"], 0)
        self.assertEqual(rec["tests_run_count"], 0)
        self.assertFalse(rec["loop_suspect"])


if __name__ == "__main__":
    unittest.main()
