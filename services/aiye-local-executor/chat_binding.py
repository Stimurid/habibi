"""Which open ChatGPT chat belongs to which project - so the hub need not be told by the chat itself.

Sources (read-only): the open-chat registry (`tab_registry.list_tabs`: address, title, native_project_id = ChatGPT project `g-p-...`),
the jobs' spec (ticket prefix; `caller.chat` when a chat named itself), and the owner's file `<root>/outreach/chatgpt_projects.json`
({"g-p-...": "HELM"}) which always wins. A ChatGPT project id is mapped to a ticket prefix by VOTES of jobs whose caller chat is known
(`spec.caller.chat` -> that chat's native_project_id -> the job's ticket prefix); the prefix with most votes wins.

Used by: hub_outreach (chatgpt-web channel: who to write to) and chat_follow.auto_bind (a job that came from a chat without naming it is
followed in the chat of its project, so the answer arrives by itself).
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import project_map

OWNER_FILE = "chatgpt_projects.json"


def open_chats(root: Path, tabs: Any = None) -> list[dict[str, Any]]:
    """Open chats, freshest first (non-stale before stale). A registry failure is an empty list, never an exception."""
    try:
        if tabs is None:
            import tab_registry as tabs
        res = tabs.list_tabs(Path(root), include_stale=True, limit=500)
        return [c for c in res.get("chats") or [] if c.get("address")]
    except Exception:  # noqa: BLE001
        return []


def owner_map(root: Path) -> dict[str, str]:
    try:
        d = json.loads((Path(root) / "outreach" / OWNER_FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v).upper() for k, v in d.items()} if isinstance(d, dict) else {}


def project_votes(root: Path, chats: list[dict[str, Any]], now: float, days: int = 7) -> dict[str, dict[str, int]]:
    """native_project_id -> {prefix: jobs} from jobs whose caller named its chat."""
    native = {c["address"]: c.get("native_project_id") for c in chats if c.get("native_project_id")}
    votes: dict[str, dict[str, int]] = {}
    jobs = Path(root) / "jobs"
    try:
        entries = list(os.scandir(jobs))
    except OSError:
        return votes
    for e in entries:
        try:
            if now - e.stat().st_mtime > days * 86400:
                continue
            spec = json.loads((Path(e.path) / "spec.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        caller = spec.get("caller") if isinstance(spec.get("caller"), dict) else {}
        pre = project_map.prefix_of(spec.get("ticket"))
        nat = native.get(caller.get("chat") or "")
        if pre and nat and str(spec.get("client") or "").upper() != "SLEEPWALK":
            votes.setdefault(nat, {})[pre] = votes.setdefault(nat, {}).get(pre, 0) + 1
    return votes


def native_to_prefix(root: Path, chats: list[dict[str, Any]], now: float) -> dict[str, str]:
    out = {nat: max(v.items(), key=lambda kv: kv[1])[0] for nat, v in project_votes(root, chats, now).items() if v}
    out.update(owner_map(root))
    return out


def chats_for_prefix(prefix: str, chats: list[dict[str, Any]], n2p: dict[str, str]) -> list[dict[str, Any]]:
    """Open, not-stale chats of the ChatGPT project mapped to this ticket prefix, freshest first."""
    pre = prefix.upper()
    return [c for c in chats if not c.get("stale") and n2p.get(c.get("native_project_id") or "") == pre]


def chat_by_label(label: str, chats: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The one open chat whose title contains the label (case-insensitive); None when none or several do (ambiguity is not guessed)."""
    want = (label or "").strip().lower()
    if not want:
        return None
    hits = [c for c in chats if want in str(c.get("title") or "").lower()]
    return hits[0] if len(hits) == 1 else None


def resolve(root: Path, *, label: str = "", prefix: str = "", chats: list[dict[str, Any]], now: float) -> tuple[dict[str, Any] | None, str]:
    """(chat, how): by label if it names one chat, else the open chat of the prefix's ChatGPT project - but ONLY when the project has exactly one.
    Several open chats in one project (a project is a folder, not a conversation) used to get the freshest one: the report of a job of one chat
    landed in a neighbour's conversation (owner 2026-12-09: «чаты не туда кидают сообщения уже целый день», jx-47c511cacee0). Not guessed."""
    c = chat_by_label(label, chats)
    if c:
        return c, "label"
    if prefix:
        cands = chats_for_prefix(prefix, chats, native_to_prefix(root, chats, now))
        if len(cands) == 1:
            return cands[0], "project"
    return None, ""


def unbound_jobs(root: Path, followed: set[str], now: float, max_age_s: float = 12 * 3600) -> list[dict[str, Any]]:
    """Recent hub jobs that came through the ChatGPT facade, name no chat, and are in no follow yet."""
    out = []
    try:
        entries = list(os.scandir(Path(root) / "jobs"))
    except OSError:
        return out
    for e in entries:
        if not e.name.startswith("jx-") or e.name in followed:
            continue
        try:
            if now - e.stat().st_mtime > max_age_s:
                continue
            spec = json.loads((Path(e.path) / "spec.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        caller = spec.get("caller") if isinstance(spec.get("caller"), dict) else {}
        # an order (executor_order_submit) says client=ORDER / order_source=order, or any name the chat gave itself: the channel tells where it came from
        from_chat = (caller.get("channel") == "chatgpt" or str(spec.get("client") or "").upper().startswith("CHATGPT")
                     or spec.get("order_source") == "chatgpt_facade")
        if caller.get("chat") or not from_chat or spec.get("depth"):
            continue
        pre = project_map.prefix_of(spec.get("ticket")) or str(caller.get("project") or "").upper()
        out.append({"job": e.name, "prefix": pre, "label": caller.get("label") or "", "created_at": spec.get("created_at"),
                    "session": caller.get("session") or "", "order_id": spec.get("order_id") or ""})
    return out
