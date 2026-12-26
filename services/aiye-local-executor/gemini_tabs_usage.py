"""Count tokens of Gemini browser tabs (address gemini:<id>) for the panel. Display only: nothing here limits or blocks.

executor_chat_send writes the sent text as INPUT, executor_chat_read of a finished tab turn writes the answer as OUTPUT.
The web chat reports no token counts, so both are estimated from text length: tokens = ceil(chars / 4). Every row is
marked "estimated": true. One row per (chat, text) pair: a repeated read or a replayed send adds nothing.
Rows go to <root>/direct_usage.jsonl (agent "gemini_tabs", input/output split) and, once per ref, to the budget ledger.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any

AGENT = "gemini_tabs"
MODEL = "gemini-tab/gemini"
CHARS_PER_TOKEN = 4


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text or "") / CHARS_PER_TOKEN) if text else 0


def _ref(kind: str, chat: str, text: str) -> str:
    return f"tab:{kind}:" + hashlib.sha256(f"{chat}\x00{text}".encode("utf-8")).hexdigest()[:16]


def _record(root: Path, kind: str, chat: str, text: str) -> bool:
    """Write one estimated row. True iff a row was added. Never raises: accounting must not break a chat call."""
    try:
        n = estimate_tokens(text)
        if n <= 0:
            return False
        ref = _ref(kind, chat, text)
        import direct_usage
        if any(r.get("job") == ref for r in direct_usage.read_rows(Path(root))):
            return False
        row = {"at_ms": int(time.time() * 1000), "agent": AGENT, "model": MODEL, "job": ref, "seconds": 0.0,
               "cost_usd": 0.0, "input": n if kind == "send" else 0, "output": n if kind == "reply" else 0,
               "cache_read": 0, "cache_write": 0, "requests": 1 if kind == "send" else 0,
               "estimated": True, "chat": chat}
        with (Path(root) / "direct_usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        direct_usage.record_once(AGENT, n, ref, source="gemini_tabs", model=MODEL)
        return True
    except Exception:  # noqa: BLE001 - display-only accounting
        return False


def record_send(root: Path, chat: str, text: str) -> bool:
    return _record(root, "send", chat, text)


def record_reply(root: Path, chat: str, turns: list[dict[str, Any]], busy: Any = False) -> bool:
    """Count the last assistant turn of a finished tab read. A turn still being written (busy) is skipped."""
    if busy or not turns:
        return False
    last = turns[-1]
    if not isinstance(last, dict) or last.get("role") != "assistant":
        return False
    return _record(root, "reply", chat, str(last.get("text") or ""))


def split(root: Path, agent: str, since_ms: int) -> dict[str, int]:
    """Input / output / count of direct_usage rows of one agent since `since_ms` (for the panel's tooltip)."""
    import direct_usage
    i = o = n = s = 0
    for r in direct_usage.read_rows(Path(root)):
        if r.get("agent") == agent and int(r.get("at_ms") or 0) >= since_ms:
            i += int(r.get("input") or 0)
            o += int(r.get("output") or 0)
            n += 1
            s += 1 if r.get("requests") else 0
    return {"input": i, "output": o, "rows": n, "sends": s}
