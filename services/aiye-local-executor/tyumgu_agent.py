"""Hub-native compact tool-loop runner for TyumGU (Qwen 27B) code jobs — what direct_run.py is for answer-only jobs.

Owner order 2026-10-19: TyumGU is a normal mid model, not junk; it should carry SMALL, well-specified coding units directly
instead of through the opencode CLI (whose fixed overhead, plus the full ecology/policy handoff every other agent gets,
eats most of its 32k window before the task even starts — "we fill the rest of the space with rubbish"). This module is
the slim replacement for that one case: a minimal OpenAI-tools agent loop, talking to the local adapter (tyumgu_proxy.py,
which already holds the real bearer token and the owner's gate), with its own tools instead of opencode's full schema set.

Eligibility (who gets this path) lives in routing_rules.json under "tyumgu_miniagent", not in code (owner's explicit
instruction): a prompt over max_prompt_chars or naming more than max_files stays on the opencode CLI (OPENCODE_SLIM_CODE_AGENT
in executor.py), same as before. The task text is fed RAW over stdin — no ecology cold entry, no POLICY_TEXT — because a
unit this small cannot afford that overhead either; see direct.py for the same bypass on answer-only jobs.

See tyumgu_bench.py for the measurement harness this loop was sized against (turn/token/latency budgets below).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pipeline  # noqa: E402
import tyumgu_proxy  # noqa: E402

ROUTING_RULES = HERE / "routing_rules.json"
_DEFAULT_LIMITS = {"max_prompt_chars": 6000, "max_files": 5}
FILE_TOKEN_RE = re.compile(r"\b[\w][\w\-./\\]*\.[A-Za-z0-9]{1,6}\b")

MAX_TURNS_DEFAULT = 25
MAX_TOKENS_PER_CALL = 1200
TEMPERATURE = 0
MAX_REQUEST_CHARS = 14_000 * 4          # ~14k-token request budget at the hub's own 4-chars/token heuristic (executor._tail)
KEEP_FULL_TURNS = 4                      # most recent turn-groups kept verbatim; older ones are compacted to one line each
TOOL_OUTPUT_CAP = 4000
LIST_CAP = 300
READ_CAP_LINES = 400
READ_CAP_CHARS = 6000
SEARCH_CAP_MATCHES = 60
SEARCH_CAP_CHARS = 6000
SEARCH_FILE_CAP = 5000
WRITE_CAP_CHARS = 60_000
HTTP_TIMEOUT = 180
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}
MAX_CALLS_PER_TURN = 6
SUMMARY_ARG_CHARS = 120

THINK_RE = re.compile(r"<think>.*?</think>", re.S)
TOOL_TAG_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
OVERFLOW_RE = re.compile(r"input_tokens, value=(\d+)")

TEXT_PROTOCOL_NOTE = (
    "\nThe structured tool-call field is unavailable right now: call a tool by replying with EXACTLY ONE block "
    "<tool_call>{\"name\": \"TOOL_NAME\", \"arguments\": {...}}</tool_call> and nothing else."
)

TOOLS = [
    {"type": "function", "function": {"name": "list_dir", "description": "List entries of a workspace-relative directory (default '.').",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": []}}},
    {"type": "function", "function": {"name": "read_file", "description": "Read lines [start,end] (1-based, inclusive) of a workspace file.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "search", "description": "Regex search across workspace text files; returns matching file:line: text.",
     "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}}},
    {"type": "function", "function": {"name": "edit_file", "description": "Replace one EXACT, unique occurrence of `old` with `new` in a workspace file.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}, "required": ["path", "old", "new"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Create or overwrite a workspace file with the given content.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "run_tests", "description": "Run one pre-approved test command by NAME (see the system message) and see its exit code and output tail.",
     "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {"name": "done", "description": "Call this when the task is complete. `summary` becomes your final answer.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}}},
]


# --------------------------------------------------------------------------------------------------------- eligibility

def _limits() -> dict[str, int]:
    try:
        cfg = json.loads(ROUTING_RULES.read_text(encoding="utf-8")).get("tyumgu_miniagent") or {}
        return {"max_prompt_chars": int(cfg.get("max_prompt_chars", _DEFAULT_LIMITS["max_prompt_chars"])),
                "max_files": int(cfg.get("max_files", _DEFAULT_LIMITS["max_files"]))}
    except (OSError, ValueError, TypeError):
        return dict(_DEFAULT_LIMITS)


def named_files(text: str) -> set[str]:
    """Heuristic: distinct path-like tokens (word.ext) mentioned in the prompt."""
    return {m.group(0) for m in FILE_TOKEN_RE.finditer(text or "")}


def eligible(spec: dict[str, Any] | None, prompt_text: str) -> bool:
    """Data-driven unit-size rule (routing_rules.json: tyumgu_miniagent), not a code constant. This path skips the
    ecology cold entry entirely (see module docstring), so a job that actually needs it stays on the opencode CLI —
    same exclusion direct.py uses for its own bypass."""
    spec = spec or {}
    if spec.get("project_target") or spec.get("actor_mount") or spec.get("goal_doc"):
        return False
    limits = _limits()
    if len(prompt_text) > limits["max_prompt_chars"]:
        return False
    return len(named_files(prompt_text)) <= limits["max_files"]


def argv(model: str, workspace: Path, spec: dict[str, Any] | None = None) -> list[str]:
    spec = spec or {}
    model_id = model.split("/", 1)[1] if "/" in model else model
    args = [sys.executable, str(HERE / "tyumgu_agent.py"), "--workspace", str(workspace), "--model", model_id,
            "--base-url", f"http://127.0.0.1:{tyumgu_proxy.PORT}/v1"]
    # The job's own budget (hub default 100, owner-raised) must reach the loop; without this flag the loop
    # silently used MAX_TURNS_DEFAULT=25 and every long tyumgu job died at "stop=max_turns".
    try:
        turns = int(spec.get("max_turns") or MAX_TURNS_DEFAULT)
    except (TypeError, ValueError):
        turns = MAX_TURNS_DEFAULT
    args += ["--max-turns", str(max(1, min(turns, 200)))]
    repo, base_ref = spec.get("repo"), spec.get("base_sha") or spec.get("ref")
    if repo and base_ref:
        args += ["--repo", str(repo), "--base-ref", str(base_ref)]
    return args


def resolve_allowlist(repo: str | Path | None, base_ref: str | None, workspace: Path) -> dict[str, Any]:
    """The job's own pre-resolved test commands (never chosen by the model); see pipeline.resolve_commands."""
    if not repo or not base_ref:
        return {"source": "no repository", "commands": []}
    try:
        return pipeline.resolve_commands(Path(repo), str(base_ref), workspace)
    except Exception as exc:  # noqa: BLE001 - an unreadable declaration must not crash the agent, just leave it empty
        return {"source": f"unavailable ({type(exc).__name__})", "commands": []}


# -------------------------------------------------------------------------------------------------------------- system

def build_system_prompt(test_names: list[str], text_protocol: bool = False) -> str:
    tests_line = (("Approved test commands you may run by NAME with run_tests: " + ", ".join(test_names) + ".")
                  if test_names else "No test commands are declared for this job; run_tests will say so.")
    prompt = (
        "You are a focused coding worker; nobody is present to answer questions. Finish the ONE task below using the tools "
        "given to you, then call `done` with a short summary of what you changed. Work only inside the current workspace: "
        "list_dir/read_file/search/edit_file/write_file take workspace-relative paths and refuse anything outside it. "
        "edit_file replaces one EXACT, unique occurrence of old text; if it is not unique, include more surrounding lines. "
        + tests_line + " Make the smallest change that satisfies the task. Do not repeat a tool call with the same "
        "arguments once you have its result; if you are stuck, call `done` and say what is left undone instead of looping. "
        "You have a limited number of turns: do not explore more than the task needs."
    )
    return prompt + TEXT_PROTOCOL_NOTE if text_protocol else prompt


# --------------------------------------------------------------------------------------------------------------- tools

class PathEscape(ValueError):
    pass


def _confine(root: Path, rel: str) -> Path:
    rel = str(rel or "").strip().lstrip("/\\")
    candidate = (root / rel).resolve() if rel else root
    if candidate != root and root not in candidate.parents:
        raise PathEscape(f"path escapes the workspace: {rel!r}")
    return candidate


def _iter_search_files(target: Path, root: Path):
    """Walk files under target without materializing skipped trees (.git, node_modules, ...)."""
    if not target.is_dir():
        if target.is_file():
            yield target
        return
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
                continue
            yield p


def tool_list_dir(root: Path, args: dict[str, Any]) -> str:
    target = _confine(root, args.get("path") or ".")
    if not target.is_dir():
        return f"error: not a directory: {args.get('path')!r}"
    entries = []
    for p in sorted(target.iterdir()):
        if p.name in SKIP_DIRS:
            continue
        entries.append(p.name + ("/" if p.is_dir() else ""))
        if len(entries) >= LIST_CAP:
            entries.append("... (truncated)")
            break
    return "\n".join(entries) or "(empty)"


def _read_raw(target: Path) -> str:
    """Text with line endings kept as they are. Path.read_text(newline=) exists only since Python 3.13; the hub runs 3.12
    (TypeError broke read_file/edit_file of the TyumGU agent)."""
    with target.open("r", encoding="utf-8", errors="replace", newline="") as f:
        return f.read()


def tool_read_file(root: Path, args: dict[str, Any]) -> str:
    rel = args.get("path")
    if not rel:
        return "error: path is required"
    target = _confine(root, rel)
    if not target.is_file():
        return f"error: not a file: {rel!r}"
    lines = _read_raw(target).splitlines()
    start = max(1, int(args.get("start") or 1))
    end = int(args.get("end") or (start + READ_CAP_LINES - 1))
    end = min(end, start + READ_CAP_LINES - 1, len(lines))
    if end < start:
        return "(empty range)"
    text = "\n".join(f"{i}: {line}" for i, line in enumerate(lines[start - 1:end], start))
    return text[:READ_CAP_CHARS]


def tool_search(root: Path, args: dict[str, Any]) -> str:
    pattern = args.get("pattern")
    if not pattern:
        return "error: pattern is required"
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        return f"error: bad regex: {exc}"
    target = _confine(root, args.get("path") or ".")
    matches: list[str] = []
    visited = 0
    for p in _iter_search_files(target, root):
        if not p.is_file():
            continue
        visited += 1
        if visited > SEARCH_FILE_CAP:
            break
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                matches.append(f"{p.relative_to(root).as_posix()}:{i}: {line.strip()[:200]}")
                if len(matches) >= SEARCH_CAP_MATCHES:
                    break
        if len(matches) >= SEARCH_CAP_MATCHES:
            break
    return ("\n".join(matches) or "no matches")[:SEARCH_CAP_CHARS]


def tool_edit_file(root: Path, args: dict[str, Any]) -> str:
    rel, old, new = args.get("path"), args.get("old"), args.get("new")
    if not rel or old is None or new is None:
        return "error: path, old and new are required"
    target = _confine(root, rel)
    if not target.is_file():
        return f"error: not a file: {rel!r}"
    text = _read_raw(target)
    count = text.count(old)
    if count == 0:
        return "error: old text not found"
    if count > 1:
        return f"error: old text is not unique ({count} occurrences); include more surrounding context"
    target.write_text(text.replace(old, new, 1), encoding="utf-8", newline="")
    return "ok"


def tool_write_file(root: Path, args: dict[str, Any]) -> str:
    rel, content = args.get("path"), args.get("content")
    if not rel or content is None:
        return "error: path and content are required"
    if len(content) > WRITE_CAP_CHARS:
        return f"error: content too large ({len(content)} chars, max {WRITE_CAP_CHARS})"
    target = _confine(root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="")
    return "ok"


# ---------------------------------------------------------------------------------------------------------------- http

def strip_think(text: str) -> str:
    return THINK_RE.sub("", text or "").strip()


def post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout: int = HTTP_TIMEOUT) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return e.code, {"error": {"message": raw.decode("utf-8", "replace")[:600]}}
    except urllib.error.URLError as e:
        return 0, {"error": {"message": f"unreachable: {type(e).__name__}: {e}"}}


def _extract_tool_calls(msg: dict[str, Any]) -> list[dict[str, Any]]:
    native = msg.get("tool_calls") or []
    if native:
        out = []
        for i, tc in enumerate(native):
            fn = tc.get("function") or {}
            try:
                parsed_args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                parsed_args = {}
            if not isinstance(parsed_args, dict):
                parsed_args = {}
            out.append({"id": tc.get("id") or f"call_{i}", "name": fn.get("name", ""), "arguments": parsed_args})
        return out
    return _parse_text_tool_calls(msg.get("content") or "")


XML_CALL_RE = re.compile(r"<function=([A-Za-z_][\w.-]*)>(.*?)(?=<function=|</tool_call>|\Z)", re.S)
XML_PARAM_RE = re.compile(r"<parameter=([A-Za-z_][\w.-]*)>(.*?)</parameter>", re.S)


def _parse_xml_tool_calls(text: str) -> list[dict[str, Any]]:
    """Qwen3-coder native style: <tool_call><function=write_file><parameter=path>..</parameter><parameter=content>..</parameter></function></tool_call>.
    The model emitted it as plain text and the JSON-only parser dropped it, so the run ended `stop_no_tool_call` with NO_CHANGES
    (bug-01MAA1MNM0PZ, twice). A call whose last parameter is not closed (cut by max_tokens) is dropped, never half-written."""
    out = []
    for i, m in enumerate(XML_CALL_RE.finditer(text or "")):
        body = m.group(2)
        args: dict[str, Any] = {}
        for pm in XML_PARAM_RE.finditer(body):
            val = pm.group(2)
            if val.startswith("\n"):
                val = val[1:]
            if val.endswith("\n"):
                val = val[:-1]
            args[pm.group(1)] = val
        if body.count("<parameter=") != len(args):  # an unterminated parameter: the content was cut
            continue
        out.append({"id": f"xml_{i}", "name": m.group(1), "arguments": args})
    return out


def _parse_text_tool_calls(text: str) -> list[dict[str, Any]]:
    out = _parse_xml_tool_calls(text)
    if out:
        return out
    for i, m in enumerate(TOOL_TAG_RE.finditer(text or "")):
        try:
            obj = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("name"):
            raw_args = obj.get("arguments") or {}
            out.append({"id": f"text_{i}", "name": str(obj["name"]),
                        "arguments": raw_args if isinstance(raw_args, dict) else {}})
    return out


def _as_openai_tool_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}} for c in calls]


def _tool_message(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": str(content)[:TOOL_OUTPUT_CAP]}


def _overflow_shrink(data: Any, current_max_tokens: int) -> int | None:
    msg = ""
    if isinstance(data, dict):
        err = data.get("error")
        msg = err.get("message", "") if isinstance(err, dict) else json.dumps(data)
    m = OVERFLOW_RE.search(msg)
    if not m or current_max_tokens <= 128:
        return None
    return max(128, current_max_tokens // 2)


# --------------------------------------------------------------------------------------------------- history compaction

def _group_turns(tail: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for m in tail:
        if m["role"] == "assistant" and cur:
            groups.append(cur)
            cur = [m]
        else:
            cur.append(m)
    if cur:
        groups.append(cur)
    return groups


def _summarize_group(group: list[dict[str, Any]]) -> dict[str, Any]:
    parts = []
    for m in group:
        if m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                args = str(fn.get("arguments") or "")
                if len(args) > SUMMARY_ARG_CHARS:
                    args = args[:SUMMARY_ARG_CHARS] + "..."
                parts.append(f"{fn.get('name')}({args})")
        elif m["role"] == "tool":
            one_line = str(m.get("content") or "").strip().splitlines()[:1]
            parts.append("-> " + (one_line[0][:120] if one_line else ""))
    return {"role": "user", "content": "[earlier step] " + " ".join(parts) if parts else "[earlier step]"}


def _chars(messages: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)


def compact_history(history: list[dict[str, Any]], keep_full_turns: int, max_chars: int) -> list[dict[str, Any]]:
    """Keep the system+task head verbatim; the most recent `keep_full_turns` turn-groups verbatim; strip older ones to
    one-line summaries. Shrinks `keep_full_turns` further (down to 0) if the result still exceeds `max_chars`."""
    head = history[:2]
    groups = _group_turns(history[2:])
    n = max(0, keep_full_turns)
    while True:
        kept = groups[-n:] if n else []
        older = groups[:-n] if n else groups
        messages = head + [_summarize_group(g) for g in older] + [m for g in kept for m in g]
        if n == 0 or _chars(messages) <= max_chars:
            return messages
        n -= 1


# ---------------------------------------------------------------------------------------------------------------- loop

class TyumguAgent:
    def __init__(self, workspace: Path, model: str, base_url: str, allowlist: dict[str, Any] | None = None,
                 max_turns: int = MAX_TURNS_DEFAULT, post: Callable[..., tuple[int, dict[str, Any]]] = post_json):
        self.root = Path(workspace).resolve()
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.allowlist = allowlist or {"source": "no repository", "commands": []}
        self.max_turns = max_turns
        self.post = post
        self.protocol = "native"
        self.parse_failures = 0
        self.keep_full_turns = KEEP_FULL_TURNS
        self.tool_calls_made = 0

    def _headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer local"}      # the proxy holds the real token; this process never sees it

    def _dispatch(self, name: str, args: dict[str, Any]) -> str:
        if not isinstance(args, dict):
            args = {}
        try:
            if name == "list_dir":
                return tool_list_dir(self.root, args)
            if name == "read_file":
                return tool_read_file(self.root, args)
            if name == "search":
                return tool_search(self.root, args)
            if name == "edit_file":
                return tool_edit_file(self.root, args)
            if name == "write_file":
                return tool_write_file(self.root, args)
            if name == "run_tests":
                return self._tool_run_tests(str(args.get("name") or ""))
            if name == "done":
                return "ok"
            return f"error: unknown tool {name!r}"
        except (PathEscape, ValueError, TypeError, AttributeError, OSError, UnicodeError) as exc:
            return f"error: {exc}"

    def _tool_run_tests(self, name: str) -> str:
        cmd = next((c for c in self.allowlist.get("commands", []) if c.get("name") == name), None)
        if not cmd:
            names = ", ".join(c.get("name", "") for c in self.allowlist.get("commands", [])) or "(none declared for this job)"
            return f"error: unknown test {name!r}; available: {names}"
        result = pipeline.run_tests({"commands": [cmd]}, self.root, dict(os.environ))
        rec = (result.get("commands") or [None])[0]
        if rec is None:
            refused = (result.get("refused") or [{"refused": "could not run"}])[0]
            return f"refused: {refused.get('refused')}"
        return f"exit={rec.get('exit')} seconds={rec.get('seconds')}\n{str(rec.get('output_tail') or '')[-TOOL_OUTPUT_CAP:]}"

    def run(self, task: str) -> dict[str, Any]:
        test_names = [c.get("name", "") for c in self.allowlist.get("commands", [])]
        history: list[dict[str, Any]] = [{"role": "system", "content": build_system_prompt(test_names)},
                                          {"role": "user", "content": task.strip()}]
        answer, stop_reason, max_tokens, last_calls, turns_done = "", "max_turns", MAX_TOKENS_PER_CALL, None, 0
        for turn in range(1, self.max_turns + 1):
            turns_done = turn
            messages = compact_history(history, self.keep_full_turns, MAX_REQUEST_CHARS)
            body: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": TEMPERATURE, "max_tokens": max_tokens}
            if self.protocol == "native":
                body["tools"], body["tool_choice"] = TOOLS, "auto"
            status, data = self.post(self.base_url + "/chat/completions", self._headers(), body)
            if status == 0:
                answer = (data.get("error") or {}).get("message", "unreachable") if isinstance(data, dict) else "unreachable"
                stop_reason = "unreachable"
                break
            if status >= 400:
                new_tokens = _overflow_shrink(data, max_tokens)
                if new_tokens is not None and self.keep_full_turns > 0:
                    max_tokens, self.keep_full_turns = new_tokens, self.keep_full_turns - 1
                    continue
                answer = f"HTTP {status}: {json.dumps(data, ensure_ascii=False)[:300]}"
                stop_reason = "http_error"
                break
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            content = strip_think(msg.get("content") or "")
            tool_calls = _extract_tool_calls(msg)
            if tool_calls and self.protocol == "native" and not msg.get("tool_calls"):
                self.protocol = "text"
                history[0] = {"role": "system", "content": build_system_prompt(test_names, text_protocol=True)}
            if not tool_calls:
                if content:
                    answer, stop_reason = content, "stop_no_tool_call"
                    break
                self.parse_failures += 1
                if self.parse_failures >= 2:
                    answer, stop_reason = "model produced no usable tool call or answer twice in a row", "unparseable"
                    break
                history += [{"role": "assistant", "content": "(empty)"},
                            {"role": "user", "content": "Call one of the tools (see the system message), or call `done`."}]
                continue
            history.append({"role": "assistant", "content": content or None, "tool_calls": _as_openai_tool_calls(tool_calls)})
            current_calls = [(c["name"], json.dumps(c["arguments"], sort_keys=True)) for c in tool_calls]
            for i, call in enumerate(tool_calls):
                if i >= MAX_CALLS_PER_TURN:
                    result = f"error: too many tool calls in one turn (max {MAX_CALLS_PER_TURN})"
                else:
                    result = self._dispatch(call["name"], call["arguments"])
                self.tool_calls_made += 1
                history.append(_tool_message(call["id"], result))
                if i < MAX_CALLS_PER_TURN and call["name"] == "done":
                    args = call["arguments"] if isinstance(call["arguments"], dict) else {}
                    answer, stop_reason = str(args.get("summary") or "done"), "done"
            if stop_reason == "done":
                break
            if current_calls == last_calls:
                stop_reason = "no_progress"
                break
            last_calls = current_calls
        return {"answer": answer, "stop_reason": stop_reason, "turns": turns_done,
                "tool_calls": self.tool_calls_made, "protocol": self.protocol}


# ----------------------------------------------------------------------------------------------------------------- cli

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--base-url", default=f"http://127.0.0.1:{tyumgu_proxy.PORT}/v1")
    ap.add_argument("--repo")
    ap.add_argument("--base-ref")
    ap.add_argument("--max-turns", type=int, default=MAX_TURNS_DEFAULT)
    a = ap.parse_args()
    task = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    workspace = Path(a.workspace)
    allowlist = resolve_allowlist(a.repo, a.base_ref, workspace)
    agent = TyumguAgent(workspace, a.model, a.base_url, allowlist, max_turns=a.max_turns)
    result = agent.run(task)
    print(result["answer"])
    print(f"tyumgu mini-agent: {result['turns']} turns, {result['tool_calls']} tool calls, protocol={result['protocol']}, "
          f"stop={result['stop_reason']}", file=sys.stderr)
    return 0 if result["stop_reason"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
