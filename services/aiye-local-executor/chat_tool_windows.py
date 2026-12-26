"""Run under the Nisaba Python (it can import the HYDRA tools): print the time windows in which a ChatGPT chat was "Using <connector>".

    python chat_tool_windows.py <conversation id> [--max-age SECONDS]

Refreshes that one conversation in the Nisaba archive when the local copy is older than --max-age (same path as chat_read_archive.py),
then prints one JSON line {ok, conversation_id, age_seconds, windows: [[start, end], ...], ids: {"od-...": [[start, end], ...]}} (epoch
seconds). windows = the messages in which the chat used the hub; chat_follow.locate_by_timing compares them with the times of a session's
facade calls. ids = hub job/order ids the chat itself wrote or got from a tool (never the owner's text); chat_follow.locate_by_id uses them.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("HYDRA_TOOLS", r"D:\projects\projecth\tools"))
import chat_read_archive as cra  # noqa: E402
import hydra_fresh as hf  # noqa: E402

MARK = "habibi hub"
# The connector's display name changes (Habibi Hub -> Хабиби2, 2026-12-25); the facade's hub_* tool names do not.
TOOL_RE = re.compile(r"[./]hub_\w+")
ID_RE = re.compile(r"\b(?:od|jx)-[0-9a-f]{12}\b")


def _span(msg: dict) -> list[float]:
    return [float(msg["create_time"]), float(msg.get("update_time") or msg["create_time"])]


def windows_of(body: dict, mark: str = MARK) -> list[list[float]]:
    out = []
    for node in (body.get("mapping") or {}).values():
        msg = node.get("message") or {}
        content = msg.get("content") or {}
        if (msg.get("author") or {}).get("role") != "assistant" or not msg.get("create_time"):
            continue
        if content.get("content_type") in ("thoughts", "code") and TOOL_RE.search(json.dumps(content, ensure_ascii=False)):
            out.append(_span(msg))
            continue
        if content.get("content_type") != "thoughts":
            continue
        text = " ".join(str(t.get("summary") or "") for t in content.get("thoughts") or []).replace("\u2068", "").replace("\u2069", "").lower()
        if mark in text:
            out.append(_span(msg))
    return sorted(out)


def ids_of(body: dict) -> dict[str, list[list[float]]]:
    """Hub ids in the chat's own messages and tool results, with the time span of each message. User messages do not count: the owner
    pastes one chat's text into another."""
    out: dict[str, list[list[float]]] = {}
    for node in (body.get("mapping") or {}).values():
        msg = node.get("message") or {}
        if (msg.get("author") or {}).get("role") not in ("assistant", "tool") or not msg.get("create_time"):
            continue
        for i in set(ID_RE.findall(json.dumps(msg.get("content") or {}, ensure_ascii=False))):
            out.setdefault(i, []).append(_span(msg))
    return {k: sorted(v) for k, v in out.items()}


def main(argv: list[str]) -> int:
    cid = argv[0].lower()
    max_age = int(argv[argv.index("--max-age") + 1]) if "--max-age" in argv else 60
    res = cra.read(cid, 1, "auto", max_age, 600)
    if not res.get("ok"):
        print(json.dumps({"ok": False, "error": res.get("error"), "conversation_id": cid}))
        return 1
    body = json.loads(cra._body_path(hf.ACCOUNTS[res["account"]], cid).read_text(encoding="utf-8"))
    print(json.dumps({"ok": True, "conversation_id": cid, "age_seconds": res.get("age_seconds"), "windows": windows_of(body),
                      "ids": ids_of(body)}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
