"""How long the remote facade may keep ONE chat call open before it answers by itself.

2026-12-20 (owner: chats mostly stumble on the hub): a ChatGPT tool call is cut by the client after ~28 s ("MCP request timed out
-32603", "Code Mode execution timed out") and the chat then learns nothing, while the facade went on waiting up to CALL_TIMEOUT=110 s
for a slow hub call. Now the facade answers by itself at a budget: 8 s for receipt/status reads, 14 s for everything else (owner 2026-12-20 night: no facade call keeps a chat longer than ~15 s), with an
explicit answer (RUNNING / UNKNOWN, never a bare timeout) that names the receipt to read. The hub call itself is NOT killed: the
warm worker or the fresh dispatcher goes on, its receipt lives in the hub. Pure stdlib; imported lazily by warm_dispatch and mcp_remote.
"""
from __future__ import annotations

import hashlib
import os

# receipts, statuses and listings: a chat polls these, they must answer in seconds or say why not
READ_BUDGET_S = float(os.environ.get("AIYE_READ_BUDGET_S") or 8)
CALL_BUDGET_S = float(os.environ.get("AIYE_CALL_BUDGET_S") or 14)
RECEIPT_TOOLS = frozenset({
    "executor_host_exec_recent", "executor_chat_resume", "executor_order_status", "executor_status", "executor_report",
    "executor_proc_read", "executor_proc_list", "executor_bug_status", "executor_watch", "executor_host_status",
    "executor_host_list", "executor_projects", "executor_repo_status", "executor_doc_review_batch_status",
})


def budget_s(cmd: dict) -> float:
    tool = str((cmd or {}).get("tool") or "")
    return READ_BUDGET_S if tool in RECEIPT_TOOLS else CALL_BUDGET_S


def _key_call_id(host: str, key: str) -> str:
    # same formula as host_relay_hub_tools.key_call_id (host as the chat wrote it; aliases are canonicalised by the hub, so this is a hint only)
    return "hk-" + hashlib.sha1(f"{host}|{key.strip()}".encode("utf-8")).hexdigest()[:12]


def late_answer(cmd: dict, seconds: float) -> dict:
    """The facade's own answer when the hub call has not finished within its budget. ok=None: neither success nor failure."""
    cmd = cmd or {}
    tool = str(cmd.get("tool") or cmd.get("op") or "")
    args = cmd.get("arguments") if isinstance(cmd.get("arguments"), dict) else {}
    out: dict = {"ok": None, "status": "RUNNING" if tool not in RECEIPT_TOOLS else "UNKNOWN", "terminal": False,
                 "answered_by": "facade_budget", "waited_s": round(seconds, 1), "tool": tool}
    nxt = ("The hub is still working on this call; it was NOT cancelled and a repeat is not needed. ")
    key = str(args.get("idempotency_key") or "").strip()
    if tool == "executor_host_exec":
        host = str(args.get("host") or "")
        cid = _key_call_id(host, key) if key else ""
        if cid:
            out["call_id"] = cid
        nxt += (f"Read the receipt with executor_host_exec_recent(host='{host}', call_id='{key or cid}') in ~15 s (DONE / RUNNING / LOST); "
                "never re-run the command. Commands longer than 600 s: executor_proc_start (lane work, ttl) and read its output in parts with executor_proc_read.")
    elif tool in RECEIPT_TOOLS or tool in ("executor_host_read", "executor_host_find", "executor_host_fetch"):
        nxt += "This was a read: the hub was slow, not lost. Ask again in ~15 s with a narrower request (smaller path, root, limit, tail)."
    else:
        nxt += ("It may already have taken effect: check executor_chat_resume() or the object's status (executor_status / executor_report / "
                "executor_order_status) before sending it again" + (f"; same idempotency_key '{key}' is safe to resend." if key else "."))
    out["message"] = nxt
    return out
