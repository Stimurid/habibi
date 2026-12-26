"""Which chat/session put a job into the hub, recorded on the job so the dashboard card can answer "who started this".

Taken only from a fixed allow-list of environment variables of the PROCESS THAT CALLS `aiye-exec` (the chat's own shell), never anything else:
the Claude Code environment also holds a messaging token and socket, those are not read. Values must look like ids; anything odd is dropped.
No match -> None, which the card shows as "не записано", not as a guess. Jobs created by the hub itself say so (HUB_INTERNAL).
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

HUB_INTERNAL: dict[str, Any] = {"kind": "hub_internal"}
_ID = re.compile(r"^[A-Za-z0-9._:@/-]{1,80}$")
# (kind, variable holding that tool's session id); the first one found wins. Only Claude Code's was verified live (2026-10-13).
SESSION_VARS = (("claude_code", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_SESSION_ID"), ("codex", "CODEX_THREAD_ID"),
                ("cursor", "CURSOR_SESSION_ID"), ("explicit", "AIYE_CALLER_SESSION"))
EXTRA_VARS = (("host_session", "CLAUDE_CODE_HOST_SESSION_ID"), ("entrypoint", "CLAUDE_CODE_ENTRYPOINT"))
KINDS = {k for k, _ in SESSION_VARS} | {"hub_internal"}
KEYS = {"kind", "session_id", "host_session", "entrypoint", "label", "cwd", "project", "channel", "chat", "session"}
SESSION_RE = re.compile(r"^[0-9a-f]{10}$")
CHAT_RE = re.compile(r"^chatgpt:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


def _id(value: Any) -> str | None:
    v = str(value or "").strip()
    return v if _ID.match(v) else None


def _text(value: Any, n: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value or "")).strip()[:n]


def capture(env: Mapping[str, str] | None = None, cwd: str | None = None, label: str = "") -> dict[str, Any] | None:
    env = os.environ if env is None else env
    out: dict[str, Any] = {}
    for kind, var in SESSION_VARS:
        v = _id(env.get(var))
        if v:
            out.update(kind=kind, session_id=v)
            break
    for key, var in EXTRA_VARS:
        v = _id(env.get(var))
        if v:
            out[key] = v
    name = _text(label or env.get("AIYE_CALLER_LABEL"), 80)
    if name:
        out["label"] = name
    project = _text(env.get("AIYE_CALLER_PROJECT"), 80)      # the facade (remote_dispatch.py) sets these from hub_call(project=, chat_label=)
    if project:
        out["project"] = project
    channel = _text(env.get("AIYE_CALLER_CHANNEL"), 80)
    if channel:
        out["channel"] = channel
    chat = _text(env.get("AIYE_CALLER_CHAT"), 80)           # chatgpt:<id> the chat gave as hub_call(chat=...); chat_follow writes back there
    if CHAT_RE.match(chat):
        out["chat"] = chat
    sess = _text(env.get("AIYE_CALLER_SESSIONHASH"), 16)    # short hash of the OpenAI chat session (x-openai-session), set by the facade
    if SESSION_RE.match(sess):
        out["session"] = sess
    if out:
        out["cwd"] = _text(cwd or os.getcwd(), 260)
    return out or None


def clean(value: Any) -> dict[str, Any] | None:
    """A caller block that arrived inside a spec (submit-json, retry, spawn): keep known keys, sane values."""
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in KEYS & set(value):
        v = _text(value[key], 260 if key == "cwd" else 80)
        if key in ("session_id", "host_session", "entrypoint"):
            v = _id(v) or ""
        if key == "kind" and v not in KINDS:
            v = ""
        if key == "chat" and not CHAT_RE.match(v):
            v = ""
        if key == "session" and not SESSION_RE.match(v):
            v = ""
        if v:
            out[key] = v
    return out or None


# ---------------------------------------------------------------- callers.jsonl: who calls the hub (one row per call, no secrets)

import calendar  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

FILE = "callers.jsonl"


def record_call(root: Any, *, client: str, project: str = "", chat_label: str = "", ticket: str = "", channel: str = "",
                tool: str = "", now: float | None = None, address: str = "", session_id: str = "") -> dict[str, Any]:
    """Append one row to <root>/callers.jsonl. The facade knows only the OAuth client, so project and chat_label are what the chat says about itself."""
    row = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now if now is not None else time.time())),
           "client": _text(client, 40), "project": _text(project, 80), "chat_label": _text(chat_label, 80),
           "ticket": _text(ticket, 80), "channel": _text(channel, 40), "tool": _text(tool, 60)}
    if address:                                              # where the hub can write first (a Telegram chat, a bot): only set by the owner's register command
        row["address"] = _text(address, 80)
    if session_id and _id(session_id):
        row["session_id"] = session_id
    path = Path(root) / FILE
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + chr(10))
    except OSError:
        pass                                                 # the journal must never break a call
    return row


def callers(root: Any, since_ts: float | None = None) -> list[dict[str, Any]]:
    """Aggregate the journal: one entry per (client, project, chat_label) with first/last time, calls, last tickets, channel."""
    path = Path(root) / FILE
    agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        if since_ts is not None:
            try:
                if calendar.timegm(time.strptime(r["at"], "%Y-%m-%dT%H:%M:%SZ")) < since_ts:
                    continue
            except (KeyError, ValueError, OverflowError):
                continue
        k = (r.get("client", ""), r.get("project", ""), r.get("chat_label", ""))
        e = agg.setdefault(k, {"client": k[0], "project": k[1], "chat_label": k[2], "first": r.get("at"), "last": r.get("at"),
                               "calls": 0, "tickets": [], "channel": ""})
        e["calls"] += 1
        e["last"] = r.get("at")
        if r.get("channel"):
            e["channel"] = r["channel"]
        for k in ("address", "session_id"):
            if r.get(k):
                e[k] = r[k]
        t = r.get("ticket")
        if t and t not in e["tickets"]:
            e["tickets"] = (e["tickets"] + [t])[-5:]
    return sorted(agg.values(), key=lambda e: e["last"] or "", reverse=True)
