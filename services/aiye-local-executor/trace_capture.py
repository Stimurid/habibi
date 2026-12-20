"""Per-turn trace capture for Claude Code's --output-format stream-json child processes.

Why (owner, 2026-10-23): with --output-format text --no-session-persistence a job that hits
--max-turns leaves exactly one line in stdout.log ("Error: Reached max turns (N)") and the hub
cannot tell whether the agent looped on the same command or legitimately used all N turns on
distinct work. Stream-json gives one JSON event per turn; this module turns that stream into a
small, safe trace (tool name + a truncated argument summary only -- never file contents, tool
output bodies, environment values or tokens) and a loop-suspect verdict, while still
reconstructing the exact text stdout.log would have held under --output-format text, so
diagnose.py's "Reached max turns (N)" match and report.py's final-message section keep working
unchanged for every caller that never asked for a trace.

Claude Code stream-json event shapes (one JSON object per line):
  {"type":"system","subtype":"init",...}
  {"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":...} |
                                                                {"type":"tool_use","id":...,"name":...,"input":{...}}]}}
  {"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":...,"is_error":bool,...}]}}
  {"type":"result","subtype":"success"|"error_max_turns"|...,"result":"<final text>","num_turns":N,"is_error":bool}
A line that fails to parse as JSON (a legacy plain-text line, e.g. a CLI-level error printed
outside the event stream) is never dropped: it is kept verbatim for stdout.log reconstruction.
"""
from __future__ import annotations

import contextlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, BinaryIO

TRACE_CAP_BYTES = 2 * 1024 * 1024
ARG_SUMMARY_CHARS = 80
LOOP_SAME_CALL_THRESHOLD = 5
LOOP_SAME_FAILURE_THRESHOLD = 4
LOOP_SILENT_TURNS_THRESHOLD = 12
WRITE_TOOLS = {"Edit", "Write", "NotebookEdit", "MultiEdit"}
TEST_COMMAND_RE = re.compile(
    r"\b(pytest|py\.test|python3?\s+-m\s+pytest|python3?\s+-m\s+unittest|npm\s+(run\s+)?test|"
    r"yarn\s+test|go\s+test|cargo\s+test|dotnet\s+test|rspec|jest|mocha)\b", re.IGNORECASE)


def _arg_summary(input_obj: Any) -> str:
    """A short, secret-free description of a tool call's arguments: a path or command, never full content."""
    if not isinstance(input_obj, dict):
        return str(input_obj)[:ARG_SUMMARY_CHARS]
    for key in ("command", "cmd"):
        if isinstance(input_obj.get(key), str):
            return input_obj[key][:ARG_SUMMARY_CHARS]
    for key in ("file_path", "path", "notebook_path", "pattern", "url"):
        if isinstance(input_obj.get(key), str):
            return input_obj[key][:ARG_SUMMARY_CHARS]
    return json.dumps(input_obj, ensure_ascii=False, separators=(",", ":"))[:ARG_SUMMARY_CHARS]


class StreamCapture:
    """Consumes one claude -p --output-format stream-json child's stdout, line by line."""

    def __init__(self, trace_path: Path, max_turns: int | None):
        self.max_turns = max_turns
        self._trace_bytes = 0
        self._truncated = False
        self._fh = trace_path.open("w", encoding="utf-8")
        self.final_text = ""
        self.result_event: dict[str, Any] | None = None
        self.raw_lines: list[str] = []
        self.num_turns_seen = 0
        self.tool_counts: Counter[str] = Counter()
        self.edits_count = 0
        self.tests_run_count = 0
        self.loop_suspect = False
        self.loop_pattern: str | None = None
        self._call_counts: Counter[str] = Counter()
        self._failing_command_counts: Counter[str] = Counter()
        self._pending_bash_commands: dict[str, str] = {}   # tool_use_id -> command, for failure matching only
        self._turns_since_write = 0

    def _write_trace(self, obj: dict[str, Any]) -> None:
        if self._truncated:
            return
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        if self._trace_bytes + len(line.encode("utf-8")) > TRACE_CAP_BYTES:
            self._fh.write(json.dumps({"truncated": True}) + "\n")
            self._fh.flush()
            self._truncated = True
            return
        self._fh.write(line)
        self._fh.flush()   # a live job's trace.jsonl must grow on disk for diagnose.live_snapshot to see progress
        self._trace_bytes += len(line.encode("utf-8"))

    def _note_loop(self, pattern: str) -> None:
        if not self.loop_suspect:
            self.loop_suspect = True
            self.loop_pattern = pattern

    def _handle_tool_use(self, name: str, input_obj: Any, tool_id: str | None) -> None:
        self.tool_counts[name] += 1
        if name in WRITE_TOOLS:
            self.edits_count += 1
            self._turns_since_write = 0
        summary = _arg_summary(input_obj)
        call_key = name + "::" + summary
        self._call_counts[call_key] += 1
        if self._call_counts[call_key] >= LOOP_SAME_CALL_THRESHOLD:
            self._note_loop(f"repeated {name} call ({self._call_counts[call_key]}x): {summary}")
        if name == "Bash":
            command = input_obj.get("command", "") if isinstance(input_obj, dict) else ""
            if tool_id:
                self._pending_bash_commands[tool_id] = command
            if command and TEST_COMMAND_RE.search(command):
                self.tests_run_count += 1
        self._write_trace({"tool": name, "arg": summary})

    def _handle_tool_result(self, tool_id: str | None, is_error: bool) -> None:
        if not is_error or not tool_id:
            return
        command = self._pending_bash_commands.get(tool_id)
        if not command:
            return
        self._failing_command_counts[command] += 1
        if self._failing_command_counts[command] >= LOOP_SAME_FAILURE_THRESHOLD:
            self._note_loop(f"command failed {self._failing_command_counts[command]}x: {command[:ARG_SUMMARY_CHARS]}")

    def _handle_event(self, event: dict[str, Any]) -> None:
        etype = event.get("type")
        if etype == "assistant":
            self.num_turns_seen += 1
            self._turns_since_write += 1
            if self._turns_since_write >= LOOP_SILENT_TURNS_THRESHOLD:
                self._note_loop(f"{self._turns_since_write} consecutive turns with no file write")
            for block in ((event.get("message") or {}).get("content")) or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    self._handle_tool_use(block.get("name") or "?", block.get("input"), block.get("id"))
        elif etype == "user":
            for block in ((event.get("message") or {}).get("content")) or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self._handle_tool_result(block.get("tool_use_id"), bool(block.get("is_error")))
        elif etype == "result":
            self.result_event = event
            self.final_text = event.get("result") or ""
            if isinstance(event.get("num_turns"), int):
                self.num_turns_seen = event["num_turns"]

    def feed_line(self, raw_line: bytes) -> None:
        text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not text:
            return
        try:
            event = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            self.raw_lines.append(text)
            self._write_trace({"raw": text[:200]})
            return
        if not isinstance(event, dict):
            self.raw_lines.append(text)
            return
        self._handle_event(event)

    def consume(self, stream: BinaryIO) -> None:
        """Runs in its own thread: a reader must drain the pipe concurrently with the launcher's
        poll/cancel/deadline loop, or a chatty child would deadlock on a full stdout buffer."""
        try:
            for raw_line in stream:
                self.feed_line(raw_line)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(Exception):
                stream.close()
            with contextlib.suppress(Exception):
                self._fh.close()

    def summary(self) -> dict[str, Any]:
        return {
            "turns_used": self.num_turns_seen or None,
            "max_turns": self.max_turns,
            "tool_counts": dict(self.tool_counts),
            "edits_count": self.edits_count,
            "tests_run_count": self.tests_run_count,
            "loop_suspect": self.loop_suspect,
            "loop_pattern": self.loop_pattern,
        }

    def resolved_stdout_text(self) -> str:
        """Reconstructs the former --output-format text contract: the final answer alone on
        success, or the literal 'Error: Reached max turns (N)' line when the turn budget was
        spent (whatever the exact stream shape said), or any pass-through legacy line the CLI
        printed outside the JSON event stream."""
        if self.final_text:
            return self.final_text
        subtype = str((self.result_event or {}).get("subtype") or "")
        hit_max_turns = ("max_turn" in subtype or
                         (self.max_turns is not None and self.num_turns_seen >= self.max_turns > 0))
        if hit_max_turns:
            n = self.max_turns if self.max_turns is not None else self.num_turns_seen
            return f"Error: Reached max turns ({n})"
        return "\n".join(self.raw_lines)


def write_summary(path: Path, summary: dict[str, Any]) -> None:
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
