"""Why did a job fail, stall or "succeed" with nothing to show — and what may be repaired automatically.

Stdlib only. Pure functions over a job's spec, exit state and log tails, plus a live process-tree
snapshot for jobs that are still running. Nothing here changes state.

Each diagnosis carries an `autorepair` verdict:
  retry_next_provider  retry the same prompt on another provider (auto-routed jobs only)
  retry_same           transient fault: retry the same provider after a back-off
  none                 retrying would burn the same cost again; the fix is for the caller
  human                needs the owner (login, approval)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

_THINK_CLOSED = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_OPEN = re.compile(r"<think>.*\Z", re.DOTALL | re.IGNORECASE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# A worker that correctly established the fix is already present at worktree HEAD
# (and said so) has delivered; classifying that as no_code_deliverable is a false
# positive that burns a retry on a provider-independent gate.
ALREADY_SATISFIED_FIX = re.compile(
    r"(?:already satisfied|fix already (?:present|satisfied)|already (?:fixed|present)|already fixed in commit)(?:[^a-fA-F0-9\s]*[a-fA-F0-9]{7,}[^a-fA-F0-9\s]*)?",
    re.IGNORECASE
)

# Limit/quota/rate: phrase markers only — never a bare HTTP status like 404/429 alone (those appear in diffs and prose).
LIMIT_RE = re.compile(
    r"rate.?limit|usage limits?|RESOURCE_EXHAUSTED|too many requests|"
    r"limit (?:reached|exceeded)|insufficient_quota|insufficient balance|hit your usage limit|"
    r"out of credits|credit balance|\bquota\b|"
    r"(?:HTTP|status|error)[^\n]{0,40}\b429\b|\b429\b[^\n]{0,40}(?:too many|rate|limit)",
    re.IGNORECASE)
CONTEXT_OVERFLOW_RE = re.compile(
    r"maximum context length|context_length_exceeded|prompt is too long|"
    r"(?:input_tokens|context).{0,120}(?:token|length)|"
    r"(?:reduce the length of the input|requested \d+ output tokens.{0,80}input tokens)",
    re.IGNORECASE)
UNKNOWN_MODEL_RE = re.compile(
    r"invalid model name|model_not_found|unknown model|no such model|"
    r"model[^\n]{0,80}(?:does not exist|not found|is not available|not supported)",
    re.IGNORECASE)
_REGAIN_ACCESS_RE = re.compile(
    r"regain access on (\d{4}-\d{2}-\d{2}) at (\d{2}:\d{2})\s*UTC", re.IGNORECASE)
_RETRY_AFTER_HEADER_RE = re.compile(r"Retry-After:\s*(\d+)", re.IGNORECASE)
_RETRY_AFTER_SECONDS_RE = re.compile(r"retry after (\d+)\s*seconds?", re.IGNORECASE)
_RESETS_AT_ISO_RE = re.compile(
    r"resets at\s+(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)",
    re.IGNORECASE)
_TRY_AGAIN_RE = re.compile(r"try again in (\d+)\s*(minutes?|hours?)", re.IGNORECASE)
MAX_TURNS_RE = re.compile(r"Reached max turns \((\d+)\)")
# Native mini-agents emit a machine trailer on stderr instead of the older
# human-readable Claude CLI error.  Keep this deliberately line-anchored: a
# model discussing ``stop=max_turns`` in its answer is not evidence that the
# runner itself stopped for that reason.
NATIVE_MAX_TURNS_RE = re.compile(
    r"^(?P<runner>[A-Za-z0-9_.-]+) mini-agent:\s*(?P<turns>\d+) turns,\s*"
    r"(?P<tool_calls>\d+) tool calls,\s*protocol=(?P<protocol>[A-Za-z0-9_.-]+),\s*"
    r"stop=max_turns\s*$", re.MULTILINE)
APPROVAL_RE = re.compile(
    r"(?i)shell approval|approval.{0,30}(required|denied|needed)|not (?:been )?approved|"
    r"sandbox shell access is blocked|requires? (?:user )?(?:confirmation|approval)|command (?:was )?(?:rejected|denied)")
# For a job that EXITED CLEANLY the bare words "not approved" are usually part of the work itself (a draft marked "DRAFT, not approved"); they only
# count as a blocked command when they sit next to a command/shell/run/tool word (2026-10-13: a design draft was filed as a failure on that).
APPROVAL_SUCCESS_RE = re.compile(
    r"(?i)shell approval|approval.{0,30}(required|denied|needed)|sandbox shell access is blocked|requires? (?:user )?(?:confirmation|approval)|"
    r"command (?:was )?(?:rejected|denied)|(?:command|shell|run|execut\w*|tool)[^.\n]{0,60}not (?:been )?approved|"
    r"not (?:been )?approved[^.\n]{0,40}(?:command|shell)")
WINDOWS_APPS_SHELL_RE = re.compile(
    r"(?i)WindowsApps[\\/].*\\pwsh\.exe|blocked by policy.*WindowsApps|exec_command failed.*WindowsApps")
# OpenCode emits these machine event lines when its non-interactive runner rejects an unresolved ``ask`` permission.
# It can still exit 0 afterwards, so this evidence must win over the generic no-deliverable/short-output
# witnesses.  _marker_line keeps prose that merely discusses the strings from being classified as a live
# permission event (branch aiye/exec-b5c11d41b77d, ticket HUB-EVO-521708f4bf930026aa86).
HEADLESS_PERMISSION_RE = re.compile(
    r"(?i)\bauto-rejecting\b|\bthe user rejected permission to use this specific tool call\b")
TRUST_RE = re.compile(r"Workspace Trust Required")
# An agent that could not go on without answers and stopped to ASK (nobody can answer during a headless run). That is a finished result
# "answered with open questions", not a failure (owner 2026-10-14): the questions are the deliverable and the caller answers them.
NEEDS_INPUT_RE = re.compile(
    r"(?i)(?:one|a few|some|two|three|four|\d) (?:clarification|clarifying question|question)s?\b[^.\n]{0,40}(?:before|first)|"
    r"before i (?:write|proceed|start|continue|begin)[^.\n]{0,80}(?:question|clarif|confirm|answer)|"
    r"(?:please|can you|could you) (?:answer|confirm|clarify)[^.\n]{0,60}(?:inline|below|these|the following|which)|"
    r"(?:approve as-is|tell me to proceed with (?:my )?defaults|answer inline)|"
    r"(?:нужно|нужны|прежде чем)[^.\n]{0,40}(?:уточнени|вопрос)")


def asks_for_input(visible: str) -> str | None:
    """The line where a finished answer turns into questions for the caller, or None. Looks at the END of the answer only and needs a question mark:
    a draft that merely contains the words 'not approved' or a rhetorical question is not a request for input."""
    tail = (visible or "")[-2500:]
    if "?" not in tail:
        return None
    m = NEEDS_INPUT_RE.search(tail)
    if not m:
        return None
    start = tail.rfind("\n", 0, m.start()) + 1
    return tail[start:tail.find("\n", m.end()) if "\n" in tail[m.end():] else len(tail)].strip()[:300]
AUTH_RE = re.compile(
    r"(?i)not logged in|authentication required|unauthorized|invalid api key|\b401\b|login required|"
    r"please run .{0,20}login|credentials (?:expired|invalid)")
MODEL_DECLINE_RE = re.compile(r"(?i)\bMODEL_DECLINED_RETRYABLE\b|\bPROVIDER_UNAVAILABLE_RETRYABLE\b")
SAFETY_RE = re.compile(r"(?i)\bSAFETY_DENIAL\b|\bCONTENT_POLICY_DENIED\b")
SANDBOX_RE = re.compile(r"(?i)sandbox.{0,35}(?:blocked|denied)|sandbox shell access is blocked")
TRANSIENT_RE = re.compile(
    r"(?i)\bECONNRESET\b|\bETIMEDOUT\b|\bENOTFOUND\b|socket hang up|temporarily unavailable|\b50[234]\b|"
    r"connection (?:reset|refused|timed out)|network error|fetch failed|APIConnectionError")

EMPTY_ANSWER_CHARS = 200
SUBSTANTIAL_TASK_CHARS = 600


def _short_complete_json_answer(spec: dict[str, Any], visible: str) -> bool:
    """Structural JSON evidence for compact answer-only jobs, NOT semantic acceptance.

    A valid 30-character JSON extraction can answer a 600-character prompt.
    Do not infer success from JSON for code/review tasks, refusals, scalars,
    empty payloads or truncated output. Exact-value acceptance is separate.
    """
    if spec.get("mode") == "code":
        return False
    role = str(spec.get("role") or "").strip().lower()
    kind = str(spec.get("kind") or "").strip().lower()
    fmt = str(spec.get("output_format") or "").strip().lower()
    if role not in {"classify", "extract"} and kind not in {"extraction", "classification"} and fmt != "json":
        return False
    candidate = (visible or "").strip()
    fence = chr(96) * 3
    if candidate.startswith(fence):
        pattern = re.escape(fence) + r"(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n" + re.escape(fence)
        match = re.fullmatch(pattern, candidate, re.IGNORECASE)
        if not match:
            return False
        candidate = match.group(1).strip()
    try:
        value = json.loads(candidate)
    except (TypeError, ValueError):
        return False
    if isinstance(value, dict):
        if not value or {str(k).lower() for k in value}.issubset(
            {"error", "errors", "reason", "message", "detail", "status"}
        ):
            return False
        # An empty list can legitimately answer "find all contradictions".
        return any(v is not None and v != "" for v in value.values())
    if isinstance(value, list):
        return bool(value)
    return False




_JSON_DEMAND_RE = re.compile(
    r"(?:\b(?:return|output|respond|reply|answer|produce|emit)\b[^.\n]{0,40}\bjson\b[^.\n]{0,24}\bonly\b"
    r"|\bjson[- ]only\b|\bonly\s+(?:a\s+)?(?:valid\s+)?json\b"
    r"|(?:верни|выведи|ответь)[^.\n]{0,30}\bjson\b[^.\n]{0,24}\bтолько\b|только\s+json\b)",
    re.IGNORECASE)


def demands_json_answer(prompt_text: str) -> bool:
    """The prompt itself says the answer is JSON only (structural contract, not a guess about meaning)."""
    return bool(prompt_text) and bool(_JSON_DEMAND_RE.search(prompt_text))


def contains_json_value(text: str) -> bool:
    """True when the output holds at least one parseable non-empty JSON object/array (bare, fenced or after prose)."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"[{\[]", text or ""):
        try:
            value, _ = dec.raw_decode(text[m.start():])
        except ValueError:
            continue
        if isinstance(value, (dict, list)) and value:
            return True
    return False



def git_worktree_evidence(head_at_start: str, head_at_end: str, status_short: str) -> dict[str, Any]:
    """Bounded git facts: commit advance and/or dirty worktree count as a code deliverable."""
    start = (head_at_start or "").strip()
    end = (head_at_end or "").strip()
    dirty = bool((status_short or "").strip())
    committed = bool(start and end and start != end)
    has = committed or dirty
    return {
        "git_head_at_start": start or None,
        "git_head_at_end": end or None,
        "committed_delta": committed,
        "working_tree_dirty": dirty,
        "has_code_deliverable": has,
    }


def audit_completion_quality(prompt_chars: int, stdout: str) -> Optional[str]:
    """Non-empty audit output is advisory only; suspect/empty paths stay in classify()."""
    if prompt_chars < SUBSTANTIAL_TASK_CHARS:
        return None
    visible = strip_reasoning(stdout)
    if len(visible) < EMPTY_ANSWER_CHARS:
        return None
    return "ADVISORY"


def strip_reasoning(text: str) -> str:
    """Remove <think> blocks, including an unterminated one that swallowed the rest of the output."""
    return _THINK_OPEN.sub("", _THINK_CLOSED.sub("", text or "")).strip()


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _is_diff_line(raw: str) -> bool:
    """Unified-diff / patch lines the agent echoed — never provider refusal evidence."""
    if raw.startswith(("diff --git", "index ", "+++ ", "--- ", "@@")):
        return True
    return bool(raw) and raw[0] in "+-" and not raw.startswith(("+++", "---"))


def provider_evidence_lines(stdout: str, stderr: str) -> list[str]:
    """Lines that may carry a real provider/CLI refusal.

    Stderr (minus diffs and fenced code) plus CLI `Error:` lines from either stream.
    Model prose on stdout, patch hunks, and ``` bodies are excluded.
    """
    lines: list[str] = []
    for source, stderr_side in ((stderr, True), (stdout, False)):
        in_fence = False
        for raw in strip_ansi(source).splitlines():
            st = raw.strip()
            if st.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence or not st or _is_diff_line(raw):
                continue
            if stderr_side or st.startswith("Error:"):
                lines.append(st)
    return lines


def _match_provider_line(pattern: re.Pattern, lines: list[str]) -> str:
    """Prefer the last CLI `Error:` match (the real refusal is usually last); else first match."""
    err_hits = [ln for ln in lines if ln.startswith("Error:") and pattern.search(ln)]
    if err_hits:
        return err_hits[-1][:300]
    for ln in lines:
        if pattern.search(ln):
            return ln[:300]
    return ""


def parse_resets_at(text: str, now: Optional[datetime] = None) -> Optional[str]:
    """ISO-8601 UTC reset moment from provider refusal text, or None if unparsable."""
    if not text:
        return None
    m = _REGAIN_ACCESS_RE.search(text)
    if m:
        return f"{m.group(1)}T{m.group(2)}:00+00:00"
    base = now or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    base = base.astimezone(timezone.utc).replace(microsecond=0)
    m = _RETRY_AFTER_HEADER_RE.search(text) or _RETRY_AFTER_SECONDS_RE.search(text)
    if m:
        return (base + timedelta(seconds=int(m.group(1)))).isoformat(timespec="seconds")
    m = _RESETS_AT_ISO_RE.search(text)
    if m:
        stamp = m.group(1)
        if "T" not in stamp:
            stamp += "T00:00:00+00:00"
        elif stamp.endswith("Z"):
            stamp = stamp[:-1] + "+00:00"
        elif not re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", stamp):
            stamp += ":00+00:00" if re.search(r"T\d{2}:\d{2}$", stamp) else "+00:00"
        return stamp
    m = _TRY_AGAIN_RE.search(text)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        delta = timedelta(hours=n) if unit.startswith("hour") else timedelta(minutes=n)
        return (base + delta).isoformat(timespec="seconds")
    return None


def _marker_line(pattern: re.Pattern, *texts: str) -> str:
    """Like _first_line, for the provider's machine markers (SAFETY_DENIAL, MODEL_DECLINED_RETRYABLE): the marker is a signal only when it stands on its
    own short line. A finished review that DISCUSSES the class in prose or in backticks ("diagnoses `safety_denial` are not classified...") is not a
    refusal: 2026-10-14 such a review (jx-e9e8be4d2c5f, a full FAIL with six findings) was filed FAILED/safety_denial, its retry was gated and the
    order read REVIEW_NOT_DONE."""
    for t in texts:
        for ln in t.splitlines():
            ln = ln.strip()
            if ln and len(ln) <= 160 and "`" not in ln and pattern.search(ln):
                return ln[:300]
    return ""


def _first_line(pattern: re.Pattern, *texts: str) -> str:
    for t in texts:
        for ln in t.splitlines():
            if pattern.search(ln):
                return ln.strip()[:300]
    return ""


def max_turns_stop(stdout: str, stderr: str) -> Optional[dict[str, Any]]:
    """Return trusted turn-budget stop evidence from provider output.

    Native trailers are accepted from stderr only.  The legacy Claude CLI
    message predates structured trailers and may occur on either stream.
    """
    native = NATIVE_MAX_TURNS_RE.search(stderr or "")
    if native:
        return {
            "evidence": native.group(0).strip()[:300],
            "max_turns": int(native.group("turns")),
            "tool_calls": int(native.group("tool_calls")),
            "protocol": native.group("protocol"),
            "runner": native.group("runner"),
        }
    both = (stdout or "") + "\n" + (stderr or "")
    legacy = MAX_TURNS_RE.search(both)
    if legacy:
        line = _first_line(MAX_TURNS_RE, stdout or "", stderr or "")
        return {"evidence": line, "max_turns": int(legacy.group(1))}
    return None


MAX_TURNS_FIX = (
    "resume from the preserved snapshot when present, or split the remaining scope into a smaller job; "
    "do not treat this bounded stop as a model fault")


def max_turns_fix(n: int, trace: Optional[dict[str, Any]]) -> str:
    """Resumable-stop advice; with a per-turn Claude trace, name the loop or say the task is too big."""
    if not trace or not (trace.get("from_stream") or trace.get("events")):
        return MAX_TURNS_FIX
    if trace.get("loop_suspect") and trace.get("loop_pattern"):
        return f"looped on {trace['loop_pattern']}"
    written = int(trace.get("edits_count") or 0)
    tests = int(trace.get("tests_run_count") or 0)
    return (f"used all {n} turns on distinct work ({written} files written, {tests} test runs): "
            "the task is too big for one job, split it")


def classify(spec: dict[str, Any], state: str, exit_code: Optional[int], stdout: str, stderr: str,
             seconds: float, prompt_chars: int,
             git_evidence: Optional[dict[str, Any]] = None,
             trace: Optional[dict[str, Any]] = None,
             prompt_text: str = "") -> Optional[dict[str, Any]]:
    """None when the job looks healthy; otherwise a diagnosis dict."""
    both = stdout + "\n" + stderr
    agent = spec.get("agent", "")

    def d(cls: str, why: str, fix: str, autorepair: str, evidence: str = "", **extra: Any) -> dict[str, Any]:
        outcome = ("safety_denial" if cls == "safety_denial" else
                   "sandbox_block" if cls == "sandbox_block" else
                   "authorization_restriction" if cls in ("auth", "needs_approval", "workspace_trust") else
                   "answered_with_questions" if cls == "needs_input" else
                   "recoverable_model_decline" if cls == "model_decline" else
                   "recoverable_availability" if cls in ("limit", "cli_missing", "model_unavailable") else
                   "resumable_stop" if cls == "max_turns" else
                   "recoverable_technical" if cls in ("transient_network", "agent_error", "no_code_deliverable",
                                                      "suspect_empty", "context_overflow") else
                   "nonrecoverable")
        return {"class": cls, "outcome": outcome, "explanation": why, "fix": fix, "autorepair": autorepair,
                "evidence": evidence[:300], "agent": agent, "model": spec.get("model", ""),
                "seconds": round(seconds), **extra}

    if state == "CANCELLED":
        return None
    if state == "FAILED" and stderr.lstrip().startswith("SOURCE_UNAVAILABLE"):
        # the job needs Google Drive and the hub's Drive tools cannot work (drive_tools.py); the agent was never started.
        # Another provider would hit the same wall: no retry.
        return d("source_unavailable", "the job needs Google Drive but the hub's Drive tools are unavailable; the agent was not started",
                 "the owner renews the drive-fetch token (services/drive-fetch: python drive_fetch.py --consent); or resubmit with allow_missing_sources=true",
                 "none", stderr.strip()[:300])
    if state == "TIMED_OUT":
        # A job on an automatic (cheap/standard) tier gets ONE bounded retry on the next tier of another provider (executor.autorepair bumps the tier):
        # 2026-10-14 a cheap model flailed in a debug loop for 900 s, the verdict was 'none', and the three jobs behind it in plan B20 were cancelled
        # for good. An explicitly chosen model/tier (owner or caller) is never overridden, and the work-product / attempts gates still apply.
        again = "retry_next_provider" if spec.get("model_tier") in ("cheap", "standard") else "none"
        # Bug-01MA84YS4VAQ67FF4G09MRTMG7 (2026-12-20): the hub's idle watchdog (nothing written to the logs for N s) also ends in
        # TIMED_OUT; calling that "hit the 10800s wall-clock limit" after 750 s sent readers after the wrong cause.
        limit = spec.get("max_seconds")
        idle = "idle limit" in both or (isinstance(limit, (int, float)) and limit > 0 and seconds < 0.9 * limit)
        if idle:
            return d("timeout", f"stopped by the idle watchdog after {round(seconds)} s: the agent wrote nothing to its logs "
                                f"(hung connection or a silent model), well before the {limit}s wall-clock limit",
                     "retried once on the next model tier of another provider; if the model keeps going silent, route the step elsewhere"
                     if again != "none" else "rerun on another provider; a silent hang is not fixed by raising --max-seconds", again)
        return d("timeout", f"hit the {limit}s wall-clock limit without finishing",
                 "split the task, raise --max-seconds, or use a faster model tier" if again == "none" else
                 "retried once on the next model tier of another provider; if that also times out, split the task or raise --max-seconds", again)
    if state == "SUCCEEDED":
        line = _marker_line(HEADLESS_PERMISSION_RE, both)
        if line:
            return d("needs_approval",
                     "the headless runner auto-rejected a tool call whose permission was left interactive",
                     "make the bounded worker permission explicit; do not bypass explicit deny rules",
                     "human", line, quality="INCOMPLETE")
        # Special case: if the worker detected that the fix was already present at worktree HEAD
        # and returned evidence, this should succeed even with no git changes
        # This prevents false positives where legitimate "no change needed" scenarios
        # are incorrectly flagged as no_code_deliverable
        visible = strip_reasoning(stdout)
        if (spec.get("mode") == "code" and spec.get("allow_edits") and spec.get("repo")
                and git_evidence is not None and exit_code == 0
                and not git_evidence.get("has_code_deliverable")):
            # Check if worker output indicates they detected fix was already present
            # Examples: "Fix already satisfied. Cited HEAD sha: abc123. no change."
            # "fix already present at sha abc123"
            # "already fixed in commit abc123"
            if ALREADY_SATISFIED_FIX.search(visible):
                # Worker detected fix was already present - this is a legitimate no-change scenario
                # Return None to indicate the job is healthy/succeeded
                return None
            return d("no_code_deliverable",
                     "process exited 0 but the worktree has no new commit and no working-tree edits",
                     "treat as no engineering deliverable; retry another provider or tighten the prompt",
                     "retry_next_provider",
                     quality="NO_CODE_DELIVERABLE",
                     git_evidence=git_evidence)
        # Only the keeper's signed, single-line participation protocol is short by design.
        control = (spec.get("external_transport")=="SWARM" and spec.get("mode")=="audit"
                   and re.fullmatch(r"swarm:[\w.-]+:[\w.-]+:proposal", spec.get("purpose") or "")
                   and re.fullmatch(r"(?i)(TAKE|PASS|HELP|ASK)\s*\|\s*\S.{4,799}",visible.strip()))
        if (prompt_chars >= SUBSTANTIAL_TASK_CHARS and len(visible) < EMPTY_ANSWER_CHARS
                and not control and not _short_complete_json_answer(spec, visible)):
            reasoning_only = bool(stdout.strip()) and not visible
            return d("suspect_empty",
                     "exit 0 but no real answer: " + ("only a reasoning block was printed" if reasoning_only
                                                      else f"{len(visible)} visible characters for a {prompt_chars}-character task"),
                     "treat the job as NOT done; retry on another provider or a higher model tier. A reasoning model that printed nothing usually spent its whole "
                     "output cap on thinking (opencode step finish=length): shrink the task or raise the model's output limit",
                     "retry_next_provider", visible[:200] or stdout[:200], quality="SUSPECT_EMPTY")
        if (spec.get("mode") != "code" and demands_json_answer(prompt_text)
                and not contains_json_value(visible)):
            # Bug-01MAC2B08JWX (2026-12-21): a MAI/opencode run read three files, printed 359 characters of planning prose and
            # stopped with exit 0; the prompt said "Return JSON only". The contract is structural: no JSON value -> no answer.
            tail = visible.rstrip()[-120:]
            return d("suspect_empty",
                     f"exit 0 but the prompt demands a JSON-only answer and the output holds no JSON value ({len(visible)} visible characters, "
                     "only planning/preamble prose); the model stopped before producing the artifact",
                     "treat the job as NOT done; retry on another provider or a higher tier. Typical causes: the model ended its turn "
                     "right after announcing a tool call (early stop), hit its output cap, or ran out of turns",
                     "retry_next_provider", tail, quality="SUSPECT_EMPTY", reason_code="answer_missing_requested_json")
        line = _marker_line(SAFETY_RE, visible)
        if line:
            return d("safety_denial", "provider reported an explicit safety denial",
                     "keep local refusal evidence for review", "human", line)
        line = _marker_line(MODEL_DECLINE_RE, visible)
        if line:
            return d("model_decline", "model reported a retryable capability/availability decline",
                     "try an independently eligible provider", "retry_next_provider", line)
        asked = asks_for_input(visible)
        if asked:
            return d("needs_input",
                     "the agent could not go on without answers and stopped to ask: its questions are the result (nobody can answer during a run)",
                     "answer the questions and resubmit with the answers in the prompt, or accept the stated defaults; this is not a hub failure",
                     "none", asked, quality="NEEDS_INPUT")
        line = _first_line(APPROVAL_SUCCESS_RE, visible)
        if line:
            return d("needs_approval",
                     "finished, but says it could not run shell commands (tests/commit) because nobody can approve them",
                     "cursor code jobs run with --auto-review; otherwise run the tests/commit yourself in the job's worktree",
                     "human", line, quality="INCOMPLETE")
        return None

    # FAILED
    line = _marker_line(HEADLESS_PERMISSION_RE, both)
    if line:
        return d("needs_approval",
                 "the headless runner auto-rejected a tool call whose permission was left interactive",
                 "make the bounded worker permission explicit; do not bypass explicit deny rules",
                 "human", line)
    line = _marker_line(SAFETY_RE, both)
    if line:
        return d("safety_denial", "provider reported explicit safety denial",
                 "record for review; do not bypass the decision", "human", line)
    line = _marker_line(MODEL_DECLINE_RE, both)
    if line:
        return d("model_decline", "model reported retryable capability/availability decline",
                 "try an independently eligible provider", "retry_next_provider", line)
    line = _first_line(SANDBOX_RE, both)
    if line:
        return d("sandbox_block", "tool sandbox rejected the action",
                 "inspect host/tool permission gate", "human", line)
    turn_stop = max_turns_stop(stdout, stderr)
    if turn_stop:
        n = turn_stop["max_turns"]
        return d("max_turns", f"the agent used its whole turn budget ({n}) and stopped before completion",
                 max_turns_fix(n, trace), "none", turn_stop["evidence"],
                 quality="INCOMPLETE", resumable=True,
                 **{k: v for k, v in turn_stop.items() if k != "evidence"})
    # Limit / context overflow: only structured provider evidence (nonzero exit + stderr / CLI Error: lines).
    # Never stdout model prose, diffs, fenced code, or bare HTTP status numbers in echoed file text.
    if exit_code not in (None, 0):
        pool = provider_evidence_lines(stdout, stderr)
        overflow = _match_provider_line(CONTEXT_OVERFLOW_RE, pool)
        if overflow:
            return d("context_overflow",
                     "the provider refused: prompt/context exceeds the model's maximum length",
                     "retry on another provider (prefer a larger-context model when the router can pick one)",
                     "retry_next_provider", overflow)
        unknown = _match_provider_line(UNKNOWN_MODEL_RE, pool)
        if unknown and agent in ("mai", "tyumgu"):
            # the provider no longer serves this model (MAI dropped Qwen3.5-122B-A10B, 2026-11-24): another model of the SAME provider comes first
            return d("model_unavailable", "the provider rejected the model as unknown (it left the provider's catalog)",
                     "retry on another live model of the same provider, then another provider; provider_catalog.py keeps the daily snapshot",
                     "retry_same", unknown)
        line = _match_provider_line(LIMIT_RE, pool)
        if line:
            reset = parse_resets_at(line)
            return d("limit", "the provider refused: quota or rate limit",
                     "wait for the window to reset or use another provider",
                     "retry_next_provider", line, **({"resets_at": reset} if reset else {}))
    line = _first_line(WINDOWS_APPS_SHELL_RE, both)
    if line:
        return d("codex_windows_shell_stub",
                 "Codex tried to run PowerShell via the WindowsApps execution alias; sandbox policy rejected it",
                 "upgrade aiye-local-executor (windows_shell + codex --shell/CODEX_SHELL) or install real pwsh and "
                 "disable App execution aliases for pwsh; see services/aiye-local-executor/docs/CODEX_WINDOWS_SHELL_DIAGNOSIS_20261013.md",
                 "none", line)
    line = _first_line(APPROVAL_RE, both)
    if line:
        return d("needs_approval", "the agent wanted to run a shell command that nobody can approve in headless mode",
                 "cursor code jobs run with --auto-review; for other agents run tests/commit yourself in the worktree "
                 "or ask the owner to allow-list the command", "human", line)
    line = _first_line(TRUST_RE, both)
    if line:
        return d("workspace_trust", "the CLI refused to open an untrusted workspace", "pass --trust (the executor does for cursor)",
                 "none", line)
    line = _first_line(AUTH_RE, both)
    if line:
        return d("auth", f"{agent} or the requested resource lacks authorization",
                 "inspect whether this is provider login or resource access; do not infer global restriction",
                 "human", line)
    if exit_code == 127 or re.search(r"(?i)FileNotFoundError|is not recognized as", both):
        return d("cli_missing", "the CLI binary could not be started", "reinstall or fix PATH", "human",
                 _first_line(re.compile(r"(?i)FileNotFound|not recognized"), both))
    line = _first_line(re.compile(r"(?i)database is locked"), both)
    if line:        # opencode keeps ONE SQLite database: two opencode processes writing at once collide (2026-10-13: a review died on it)
        return d("transient_network", "the CLI's local database was busy (another opencode process was writing)", "retry after a short back-off",
                 "retry_same", line)
    line = _first_line(TRANSIENT_RE, both)
    if line:
        return d("transient_network", "a network or provider-side hiccup", "retry after a short back-off",
                 "retry_same", line)
    tail = [ln.strip() for ln in stderr.splitlines() if ln.strip()][-1:] or [ln.strip() for ln in stdout.splitlines() if ln.strip()][-1:]
    return d("agent_error", f"the agent exited with code {exit_code}", "read the stderr tail in the receipt", "retry_next_provider",
             tail[0] if tail else "")


SALVAGE_CLASSES = frozenset({"max_turns", "timeout"})


def limit_stop_line(stdout: str, stderr: str) -> str | None:
    """The provider's own quota / rate-limit refusal line in the output tails (the same evidence classify() turns into class `limit`), else None."""
    return _match_provider_line(LIMIT_RE, provider_evidence_lines(stdout, stderr)) or None


def salvageable(diag: Optional[dict[str, Any]], spec: Optional[dict[str, Any]] = None) -> bool:
    """Order author who died on max_turns/timeout: the hub may snapshot and replan once.

    Autorepair stays ``none`` (retrying the same prompt burns the same cost). The
    salvage lives in ``pipeline.maybe_salvage_replan``, not here.
    """
    if not diag or diag.get("class") not in SALVAGE_CLASSES:
        return False
    spec = spec or {}
    oid = str(spec.get("order_id") or "")
    return oid.startswith("od-") and str(spec.get("step_id") or "") == "author"


# --- live inspection of a running (possibly hung) job ----------------------------------------

_PS_TREE = r"""
$all = Get-CimInstance Win32_Process
$kids = @{}
foreach ($p in $all) { $k = [string]$p.ParentProcessId; if (-not $kids.ContainsKey($k)) { $kids[$k] = New-Object System.Collections.ArrayList }; [void]$kids[$k].Add($p) }
$ids = New-Object System.Collections.ArrayList
$queue = New-Object System.Collections.Queue
$queue.Enqueue([string]ROOT_PID); [void]$ids.Add([string]ROOT_PID)
while ($queue.Count -gt 0) { $cur = $queue.Dequeue(); if ($kids.ContainsKey($cur)) { foreach ($c in $kids[$cur]) { $id = [string]$c.ProcessId; if (-not $ids.Contains($id)) { [void]$ids.Add($id); $queue.Enqueue($id) } } } }
$sel = @($all | Where-Object { $ids.Contains([string]$_.ProcessId) } | ForEach-Object {
  [pscustomobject]@{ ProcessId = [int]$_.ProcessId; ParentProcessId = [int]$_.ParentProcessId; Name = $_.Name;
    CommandLine = if ($_.CommandLine) { $_.CommandLine.Substring(0, [Math]::Min(200, $_.CommandLine.Length)) } else { '' };
    UserModeTime = [int64]$_.UserModeTime; KernelModeTime = [int64]$_.KernelModeTime } })
ConvertTo-Json -InputObject $sel -Compress
"""


def _processes(root_pid: int) -> list[dict[str, Any]]:
    """The process tree under root_pid (root included); PowerShell selects it so the payload stays small."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    script = _PS_TREE.replace("ROOT_PID", str(int(root_pid)))
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=60, creationflags=flags).stdout
    data = json.loads(out or "[]")
    return data if isinstance(data, list) else [data]


def _descendants(procs: list[dict[str, Any]], root_pid: int) -> list[dict[str, Any]]:
    by_parent: dict[int, list[dict[str, Any]]] = {}
    for p in procs:
        by_parent.setdefault(int(p["ParentProcessId"] or 0), []).append(p)
    out, stack = [], [root_pid]
    while stack:
        for child in by_parent.get(stack.pop(), []):
            out.append(child)
            stack.append(int(child["ProcessId"]))
    return out


def live_snapshot(folder: Path, root_pid: Optional[int], sample_seconds: float = 5.0) -> dict[str, Any]:
    """Is a running job working or waiting? CPU delta of its process tree, log growth, worktree activity."""
    def sizes() -> dict[str, int]:
        return {n: (folder / n).stat().st_size if (folder / n).exists() else 0 for n in ("stdout.log", "stderr.log")}

    before_sizes = sizes()
    snap1 = _processes(root_pid) if root_pid else []
    time.sleep(sample_seconds)
    snap2 = _processes(root_pid) if root_pid else []
    after_sizes = sizes()
    tree1 = {int(p["ProcessId"]): p for p in _descendants(snap1, root_pid)} if root_pid else {}
    tree2 = _descendants(snap2, root_pid) if root_pid else []
    root1 = {int(p["ProcessId"]): p for p in snap1}
    root2 = {int(p["ProcessId"]): p for p in snap2}
    alive = root_pid in root2 if root_pid else False
    cpu = 0.0
    for pid in [root_pid] + [int(p["ProcessId"]) for p in tree2]:
        a, b = root1.get(pid), root2.get(pid)
        if a and b:
            cpu += (int(b["UserModeTime"]) + int(b["KernelModeTime"]) - int(a["UserModeTime"]) - int(a["KernelModeTime"])) / 1e7
    leaves = []
    parents = {int(p["ParentProcessId"] or 0) for p in tree2}
    for p in tree2:
        if int(p["ProcessId"]) not in parents:
            leaves.append({"name": p["Name"], "cmd": (p["CommandLine"] or "")[:140]})
    grew = {n: after_sizes[n] - before_sizes[n] for n in after_sizes}
    verdict = "process gone" if not alive else (
        "working: CPU is moving" if cpu > 0.15 * sample_seconds / 5 else
        "idle: no CPU in the sample window — waiting on something (LLM reply, network, approval or a stuck MCP/child process)")
    hint = ""
    for lf in leaves:
        if re.search(r"(?i)npx|mcp", lf["cmd"]) and cpu < 0.2:
            hint = f"a child looks like an MCP server start-up ({lf['name']}: {lf['cmd'][:80]}) and nothing is burning CPU: probable MCP hang"
    return {"alive": alive, "cpu_seconds_in_window": round(cpu, 2), "window_seconds": sample_seconds,
            "log_growth_bytes": grew, "child_processes": len(tree2), "leaf_processes": leaves[:6],
            "verdict": verdict, "hint": hint}


# --- cheap live-work signal (K12, owner 2026-12-22) ----------------------------------------------
# The idle kill used to be a blind timer: a job that wrote NOTHING to its logs for N seconds was killed,
# even while it was busy (a long tool call, a model thinking, a network wait). The launcher must kill only
# when it can PROVE the job is idle: no log growth AND no CPU progress of the process tree.
#
# `live_snapshot` above answers that question for a human (`executor.py why`) but it samples twice with a
# sleep in between and spawns PowerShell: too heavy for the launcher's 5-second poll. The probe below is
# the cheap sibling: cumulative CPU seconds of the process tree, read from the OS counters. psutil-free,
# Windows-safe, and it never touches the processes (it only reads counters).

def _cpu_tree_windows(root_pid: int) -> Optional[tuple[bool, float]]:
    """(measurable, cpu_seconds) for the process tree under root_pid on Windows. None = not measurable."""
    import ctypes
    from ctypes import wintypes
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError):
        return None

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)      # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return None
    parents: dict[int, list[int]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                parents.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    tree: list[int] = []
    stack = [int(root_pid)]
    while stack:
        current = stack.pop()
        for child in parents.get(current, ()):
            tree.append(child)
            stack.append(child)
    total = 0.0
    for pid in [int(root_pid)] + tree:
        handle = kernel32.OpenProcess(0x1000, False, pid)           # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            creation = ctypes.c_ulonglong()
            exited = ctypes.c_ulonglong()
            kernel = ctypes.c_ulonglong()
            user = ctypes.c_ulonglong()
            if kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exited),
                                        ctypes.byref(kernel), ctypes.byref(user)):
                total += (kernel.value + user.value) / 1e7
        finally:
            kernel32.CloseHandle(handle)
    return True, total


def _cpu_tree_proc(root_pid: int) -> Optional[tuple[bool, float]]:
    """(measurable, cpu_seconds) for the process tree under root_pid on Linux (/proc). None = not measurable."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    try:
        ticks = float(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return None
    if ticks <= 0:
        return None
    parents: dict[int, list[int]] = {}
    times: dict[int, float] = {}
    try:
        entries = [entry for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:
        return None
    for entry in entries:
        try:
            stat = (entry / "stat").read_text(errors="replace")
            tail = stat[stat.rindex(")") + 1:].split()      # the comm field may contain spaces
            pid = int(entry.name)
            parents.setdefault(int(tail[1]), []).append(pid)
            times[pid] = (int(tail[11]) + int(tail[12])) / ticks
        except (OSError, ValueError, IndexError):
            continue
    tree: list[int] = []
    stack = [int(root_pid)]
    while stack:
        current = stack.pop()
        for child in parents.get(current, ()):
            tree.append(child)
            stack.append(child)
    return True, sum(times.get(pid, 0.0) for pid in [int(root_pid)] + tree)


def live_work_signal(root_pid: Optional[int]) -> tuple[bool, float]:
    """(measurable, cpu_seconds): the cumulative CPU time of the job's process tree (root included).

    measurable=False means this platform cannot answer. A signal that cannot be read is NOT proof of a
    hang, so the caller must not kill on it (owner 2026-12-22: no silent killers; the wall-clock limit
    stays as the backstop).
    """
    if not root_pid:
        return False, 0.0
    probe = _cpu_tree_windows if os.name == "nt" else _cpu_tree_proc
    try:
        result = probe(int(root_pid))
    except Exception:  # noqa: BLE001 - a broken probe must never kill a job
        return False, 0.0
    return result if result is not None else (False, 0.0)
