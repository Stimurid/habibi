"""Per-turn traces for hub agent jobs (HUB-TURN-TRACE-001).

Claude is launched with ``--output-format stream-json --verbose``. The hub splits
the stream: sanitized events go to ``trace.jsonl``; the final result text is
reproduced into ``stdout.log`` so diagnose.py / report.py keep seeing the same
text contract (including ``Reached max turns (N)``).

Trace lines are small and safe: tool name + a truncated argument summary
(path or first 80 chars of a command). No file contents, no tool output
bodies, no environment values or tokens. ``trace.jsonl`` is capped (2 MiB)
and ends with a truncated marker when the cap is hit.

Stdlib only.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TRACE_NAME = "trace.jsonl"
STDOUT_NAME = "stdout.log"
TRACE_CAP_BYTES = 2 * 1024 * 1024
ARG_SUMMARY_CHARS = 80
WRITE_TOOLS = frozenset({
    "Write", "Edit", "StrReplace", "NotebookEdit", "ApplyPatch", "apply_patch",
    "write_file", "EditNotebook",
})
TEST_MARKERS = ("pytest", "python -m pytest", "npm test", "cargo test", "go test")
PATH_KEYS = ("file_path", "path", "filename", "target")
CMD_KEYS = ("command", "cmd")
SAFE_KEYS = ("pattern", "glob", "query", "url")
DROP_KEYS = frozenset({
    "contents", "content", "old_string", "new_string", "old_str", "new_str",
    "env", "environment", "token", "tokens", "api_key", "secret", "password",
})

_LEADING_ENV_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*)=(?:\"[^\"]*\"|'[^']*'|\S+)\s+)+"
)
_SECRET_NAME_RE = re.compile(
    r"(?i)(?:token|secret|password|passwd|api[_-]?key|authorization|auth|credential|private|_key$)"
)
_ENV_ASSIGN_RE = re.compile(
    r"(?i)(\$env:)?([A-Za-z_][A-Za-z0-9_]*)=("
    r"\"[^\"]*\"|'[^']*'|\S+)"
)
_SECRET_FLAG_RE = re.compile(
    r"(?i)(?<!\S)(--(?:api[-_]?key|token|password|key)|-p)(\s*=\s*|\s+)(?:\"[^\"]*\"|'[^']*'|\S+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+(?:\"[^\"]*\"|'[^']*'|\S+)")
_SK_TOKEN_RE = re.compile(r"(?i)(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]+")
_LONG_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_-])(?:[A-Fa-f0-9]{24,}|[A-Za-z0-9+/_-]{24,}={0,2})(?![A-Za-z0-9+/=_-])"
)


def _redact_secret_assignments(command: str) -> str:
    """Keep NAME, replace the value, for secret-looking assignments anywhere."""
    def replace(match: re.Match[str]) -> str:
        prefix, name, _value = match.group(1) or "", match.group(2), match.group(3)
        if name.lower() == "key" or _SECRET_NAME_RE.search(name):
            return f"{prefix}{name}=***"
        return match.group(0)
    return _ENV_ASSIGN_RE.sub(replace, command)


@dataclass
class ParsedStream:
    result_text: str
    turns_used: int | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    from_stream: bool = False


def _sanitize_command(command: str) -> str:
    """Remove leading env assignments and redact common command-line secrets."""
    command = _redact_secret_assignments(command)
    command = _LEADING_ENV_RE.sub("", command, count=1)
    command = _SECRET_FLAG_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}***", command)
    command = _BEARER_RE.sub("Bearer ***", command)
    command = _SK_TOKEN_RE.sub("***", command)
    return _LONG_SECRET_RE.sub("***", command)


def summarize_args(tool: str, inp: Any) -> str:
    """Path or sanitized first 80 chars of a command. Never file bodies or env."""
    if not isinstance(inp, dict):
        return str(inp)[:ARG_SUMMARY_CHARS] if inp not in (None, "") else ""
    for key in CMD_KEYS:
        if key in inp and inp[key] not in (None, ""):
            return _sanitize_command(str(inp[key]))[:ARG_SUMMARY_CHARS]
    for key in PATH_KEYS:
        if key in inp and inp[key] not in (None, ""):
            return str(inp[key])[:ARG_SUMMARY_CHARS]
    for key in SAFE_KEYS:
        if key in inp and inp[key] not in (None, ""):
            return f"{key}={str(inp[key])[:ARG_SUMMARY_CHARS]}"
    return ""


def _content_items(message: Any) -> list[dict[str, Any]]:
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, list):
        return [c for c in content if isinstance(c, dict)]
    return []


def _looks_like_stream(lines: list[str]) -> bool:
    for raw in lines:
        text = raw.strip()
        if not text:
            continue
        if not text.startswith("{"):
            return False
        try:
            obj = json.loads(text)
        except ValueError:
            return False
        return isinstance(obj, dict) and "type" in obj
    return False


def parse_stream(raw: str) -> ParsedStream:
    """Parse a Claude stream-json dump, or treat plain text as the result."""
    if not raw:
        return ParsedStream(result_text="")
    lines = raw.splitlines()
    if not _looks_like_stream(lines):
        return ParsedStream(result_text=raw)
    events: list[dict[str, Any]] = []
    pending: dict[str, dict[str, Any]] = {}
    result_text = ""
    turns_used: int | None = None
    parsed_any = False
    turn_no = 0
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            return ParsedStream(result_text=raw)
        if not isinstance(obj, dict) or "type" not in obj:
            return ParsedStream(result_text=raw)
        parsed_any = True
        kind = obj.get("type")
        if kind == "assistant":
            turn_no += 1
            for item in _content_items(obj.get("message")):
                if item.get("type") != "tool_use":
                    continue
                name = str(item.get("name") or "unknown")
                args = summarize_args(name, item.get("input"))
                ev = {"type": "tool", "tool": name, "args": args, "ok": None, "turn": turn_no}
                events.append(ev)
                tid = item.get("id")
                if tid:
                    pending[str(tid)] = ev
        elif kind == "user":
            for item in _content_items(obj.get("message")):
                if item.get("type") != "tool_result":
                    continue
                ev = pending.get(str(item.get("tool_use_id") or ""))
                if ev is None:
                    continue
                if "is_error" in item:
                    ev["ok"] = not bool(item.get("is_error"))
        elif kind == "result":
            result_text = "" if obj.get("result") is None else str(obj.get("result"))
            if obj.get("num_turns") is not None:
                try:
                    turns_used = int(obj["num_turns"])
                except (TypeError, ValueError):
                    turns_used = None
        # system / verbose deltas / unknown types: ignored (they can be huge)
    if not parsed_any:
        return ParsedStream(result_text=raw)
    return ParsedStream(result_text=result_text, turns_used=turns_used, events=events, from_stream=True)


def write_artifacts(folder: Path, parsed: ParsedStream, cap_bytes: int = TRACE_CAP_BYTES) -> None:
    """Write capped ``trace.jsonl`` and reproduce the result text into stdout.log."""
    folder = Path(folder)
    (folder / STDOUT_NAME).write_text(parsed.result_text, encoding="utf-8")
    if not parsed.from_stream:
        return
    marker = json.dumps({"type": "truncated", "reason": "size_cap"}, separators=(",", ":")) + "\n"
    marker_size = len(marker.encode("utf-8"))
    used = 0
    parts: list[bytes] = []
    truncated = False
    for ev in parsed.events:
        line = (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if used + len(line) + marker_size > cap_bytes:
            truncated = True
            break
        parts.append(line)
        used += len(line)
    if truncated:
        parts.append(marker.encode("utf-8"))
    (folder / TRACE_NAME).write_bytes(b"".join(parts))


def _is_write(event: dict[str, Any]) -> bool:
    return event.get("tool") in WRITE_TOOLS


def _is_test(event: dict[str, Any]) -> bool:
    args = str(event.get("args") or "").lower()
    return event.get("tool") in ("Bash", "bash", "Shell") and any(m in args for m in TEST_MARKERS)


def _loop_pattern(events: list[dict[str, Any]]) -> str | None:
    counts: dict[tuple[str, str], int] = {}
    fail_counts: dict[str, int] = {}
    for ev in events:
        if ev.get("type") != "tool":
            continue
        if _is_write(ev):
            counts.clear()
            fail_counts.clear()
            continue
        key = (str(ev.get("tool") or ""), str(ev.get("args") or ""))
        counts[key] = counts.get(key, 0) + 1
        if ev.get("ok") is False and key[1]:
            fail_counts[key[1]] = fail_counts.get(key[1], 0) + 1
        if counts[key] >= 5:
            return f"{key[0]} {key[1]}".strip()
        if key[1] and fail_counts.get(key[1], 0) >= 4:
            return key[1]
    by_turn: dict[int, list[dict[str, Any]]] = {}
    for ev in events:
        if ev.get("type") != "tool":
            continue
        turn = ev.get("turn")
        if turn is None:
            continue
        by_turn.setdefault(int(turn), []).append(ev)
    if not by_turn:
        return None
    streak = 0
    for turn in range(min(by_turn), max(by_turn) + 1):
        tools = by_turn.get(turn) or []
        if tools and not any(_is_write(ev) for ev in tools):
            streak += 1
            if streak >= 12:
                return "no file write"
        else:
            streak = 0
    return None


def receipt_fields(events: list[dict[str, Any]], turns_used: int | None,
                   max_turns: int | None) -> dict[str, Any]:
    """Receipt extras: turns, tool counts, edits, tests, loop_suspect."""
    tool_counts: dict[str, int] = {}
    edits = 0
    tests = 0
    for ev in events:
        if ev.get("type") != "tool":
            continue
        name = str(ev.get("tool") or "unknown")
        tool_counts[name] = tool_counts.get(name, 0) + 1
        if _is_write(ev):
            edits += 1
        if _is_test(ev):
            tests += 1
    pattern = _loop_pattern(events)
    return {
        "turns_used": turns_used,
        "max_turns": max_turns,
        "tool_counts": tool_counts,
        "edits_count": edits,
        "tests_run_count": tests,
        "loop_suspect": bool(pattern),
        "loop_pattern": pattern,
    }


def finalize_job_stream(folder: Path, agent: str = "claude",
                        max_turns: int | None = None) -> dict[str, Any]:
    """If stdout.log is stream-json, split it. Plain text is left as-is.

    ``agent`` is accepted so callers can pass the job's CLI; only Claude
    stream-json is parsed today. Other CLIs stay on text.
    """
    del agent  # reserved: Codex/OpenCode adapters only when cheap and already supported
    folder = Path(folder)
    path = folder / STDOUT_NAME
    empty = receipt_fields([], None, max_turns)
    empty["from_stream"] = False
    if not path.is_file():
        return empty
    raw = path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_stream(raw)
    if parsed.from_stream:
        write_artifacts(folder, parsed)
    rec = receipt_fields(parsed.events if parsed.from_stream else [], parsed.turns_used, max_turns)
    rec["from_stream"] = parsed.from_stream
    rec["events"] = parsed.events if parsed.from_stream else []
    return rec
