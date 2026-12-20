"""The hub writes first (sleepwalk mode): while a provider's limit would expire unused, ask the projects it has worked with whether there is something to hand over.

Channels (a recipient's channel comes from callers.jsonl, step 1, or from the jobs' spec.caller):
  telegram       bots/clients the hub can message itself: services/telegram-intake/tg_intake.py `send --chat=... --text=...`; the chat address must be in callers.jsonl
                 (registered with `executor.py outreach register`), no address -> the channel is skipped.
  local-session  a Claude Code / Codex session on this machine. The hub has NO safe way to type into a running session from Python, so the message goes to
                 <root>/outreach/pending.jsonl and a session picks it up (`executor.py outreach pending`, see docs/OUTREACH.md). Honest queue, not a delivery.
  chatgpt-web    an OPEN ChatGPT tab through the hub's own tools (tab_registry.list_tabs / chat_send, the HYDRA browser extension), no browser of ours.
                 The chat is found by its chat_label or by its ChatGPT project (native_project_id -> ticket prefix, chat_binding.py). A busy chat or a draft
                 in its input box is refused by the sender: REFUSED, retried next cycle. Own flag `outreach.chatgpt_web`, OFF by default.

Rules: text only from the template (options = safe-class counts from the project map, never wording from a backlog); a project at most once per
`cooldown_hours` (6) and at most `max_projects` (2) per cycle; `offers` of the project (`never` and personal are silent); only projects active in the last
`active_hours`; Claude Team is never the capacity named (sleepwalk excludes it). Disabled by default; while `dry_run` (default true) only the journal row
"would write to <chat>: <text>" is made (offers.jsonl next to the sleepwalk journal). Called from the sleepwalk tick, not a daemon of its own.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import callerinfo
import chat_binding
import project_map

SCHEMA = "AIYE_OUTREACH_v1"
HERE = Path(__file__).resolve().parent
TG_INTAKE = HERE.parent / "telegram-intake" / "tg_intake.py"
CHANNELS = ("telegram", "local-session", "chatgpt-web")

DEFAULTS: dict[str, Any] = {
    "enabled": False, "dry_run": True, "telegram": True, "local_session": True, "chatgpt_web": False,
    "cooldown_hours": 6, "max_projects": 2, "active_hours": 24, "map_max_age_minutes": 60,
}
TG_ADDRESS = re.compile(r"^(@[A-Za-z0-9_]{3,}|-?\d{1,20}|me|title:[^\n]{1,60})$")
CLASS_NAMES = {"tests": "тесты", "docs": "документация", "small": "мелкие правки"}


def utc(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def folder(root: Path) -> Path:
    d = Path(root) / "outreach"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULTS)
    over = cfg.get("outreach")
    if isinstance(over, dict):
        out.update(over)
    return out


def _jread(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


# ---------------------------------------------------------------- message (template only)

def options_text(items: list[dict[str, Any]], classes: list[str] | None = None) -> str:
    """Safe-class counts from the project map ("тесты (2), документация (1)"): never a line of a backlog or issue."""
    counts: dict[str, int] = {}
    for it in items:
        c = it.get("safe_class")
        if c and (not classes or c in classes):
            counts[c] = counts.get(c, 0) + 1
    return ", ".join(f"{CLASS_NAMES.get(c, c)} ({n})" for c, n in sorted(counts.items(), key=lambda kv: -kv[1])) or "мелкие правки, тесты, документация"


def render(project: str, options: str, provider_hours: float | None) -> str:
    left = f" (около {provider_hours:.0f} ч)" if provider_hours is not None and provider_hours > 0 else ""
    return (f"Хаб свободен до сброса лимита{left}: есть ли в бэклоге проекта {project} что отдать на доработку? "
            f"Варианты: {options}. Ответ ордером обычным заданием; молчание ничего не меняет.")


# ---------------------------------------------------------------- recipients

def recipients(root: Path, now: float, active_hours: float, data_projects: set[str] | None = None) -> list[dict[str, Any]]:
    """[{project, channel, address, label}] from callers.jsonl (chatgpt tabs with a label; telegram with a registered address; sessions)
    and from the jobs' spec.caller (Claude Code / Codex sessions). Only entries seen within active_hours."""
    cutoff = now - active_hours * 3600
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for e in callerinfo.callers(root, since_ts=cutoff):
        pre = (e.get("project") or "").upper()
        if not pre:
            continue
        ch = e.get("channel") or ""
        if ch == "chatgpt" and e.get("chat_label"):
            out[(pre, "chatgpt-web", e["chat_label"])] = {"project": pre, "channel": "chatgpt-web", "address": "", "label": e["chat_label"]}
        elif ch == "telegram":
            out[(pre, "telegram", e.get("address", ""))] = {"project": pre, "channel": "telegram", "address": e.get("address", ""), "label": e.get("chat_label", "")}
        elif ch == "local-session" and e.get("session_id"):
            out[(pre, "local-session", e["session_id"])] = {"project": pre, "channel": "local-session", "address": e["session_id"], "label": e.get("chat_label", "")}
    for s in project_map.read_specs(root, max(1, int(active_hours // 24) or 1), now):
        c = s.get("caller") or {}
        pre = project_map.prefix_of(s.get("ticket"))
        if pre and c.get("kind") in ("claude_code", "codex") and c.get("session_id") and s["t"] >= cutoff and str(s.get("client")).upper() != "SLEEPWALK":
            out[(pre, "local-session", c["session_id"])] = {"project": pre, "channel": "local-session", "address": c["session_id"], "label": c.get("label") or c.get("kind"), "t": s["t"]}
    newest: dict[str, float] = {}                            # one session per project: the most recently seen one (the others are old tabs of the same work)
    for (pre, ch, _), rec in out.items():
        if ch == "local-session":
            newest[pre] = max(newest.get(pre, 0.0), rec.get("t", 0.0))
    return [r for r in out.values() if r["channel"] != "local-session" or r.get("t", 0.0) == newest[r["project"]]]


def register_address(root: Path, project: str, channel: str, address: str, label: str = "") -> dict[str, Any]:
    """The owner's command: tell the hub where it may write first (a Telegram chat of a project's bot). Appends a callers.jsonl row."""
    if channel not in ("telegram", "local-session"):
        raise ValueError("channel must be telegram or local-session")
    if channel == "telegram" and not TG_ADDRESS.match(address):
        raise ValueError("telegram address: number, @name, me or title:<words>")
    if channel == "local-session":
        return callerinfo.record_call(root, client="OWNER_REGISTER", project=project, chat_label=label, channel=channel, tool="register", session_id=address)
    return callerinfo.record_call(root, client="OWNER_REGISTER", project=project, chat_label=label, channel=channel, tool="register", address=address)


# ---------------------------------------------------------------- adapters: each returns {"status": ..., ...}; none raises

def send_telegram(rec: dict[str, Any], text: str, *, run: Callable[..., Any] | None = None) -> dict[str, Any]:
    addr = rec.get("address") or ""
    if not addr or not TG_ADDRESS.match(addr):
        return {"status": "SKIPPED_NO_ADDRESS"}
    argv = [sys.executable, str(TG_INTAKE), "send", f"--chat={addr}", f"--text={text}"]
    try:
        r = (run or subprocess.run)(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    return {"status": "SENT"} if r.returncode == 0 else {"status": "ERROR", "error": (r.stderr or r.stdout or "").strip()[:160]}


def queue_local_session(root: Path, rec: dict[str, Any], text: str, now: float) -> dict[str, Any]:
    row = {"at": utc(now), "project": rec["project"], "session": rec["address"], "label": rec.get("label"), "text": text, "delivered": False}
    with (folder(root) / "pending.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + chr(10))
    return {"status": "QUEUED"}


def pending(root: Path) -> list[dict[str, Any]]:
    rows = []
    try:
        for line in (folder(root) / "pending.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return [r for r in rows if not r.get("delivered")]


def send_chat(root: Path, address: str, text: str, tabs: Any = None) -> dict[str, Any]:
    """Into an OPEN ChatGPT tab through the hub's own sender (tab_registry.chat_send -> HYDRA extension). It refuses by itself when the chat is
    answering, has a draft in the input box, or the 429 guard blocks: that is REFUSED (try again next cycle), not an error. No browser of ours."""
    try:
        if tabs is None:
            import tab_registry as tabs
        r = tabs.chat_send(Path(root), address, text)
    except Exception as exc:  # noqa: BLE001
        return {"status": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    if r.get("ok"):
        # SENT only when the chat tab CONFIRMED the message as a new user turn; a waiting or unverified command is not "sent".
        status = "SENT" if r.get("sent") is True else "QUEUED_IN_HYDRA"
        return {"status": status, "delivery_id": r.get("delivery_id"), "stage": r.get("stage")}
    return {"status": "REFUSED", "error": str(r.get("error") or "")[:160], "sent": r.get("sent"), "stage": r.get("stage")}


# ---------------------------------------------------------------- the cycle

def _state(root: Path) -> dict[str, Any]:
    st = _jread(folder(root) / "state.json", {})
    return st if isinstance(st, dict) else {}


def _save(root: Path, st: dict[str, Any]) -> None:
    project_map._jwrite(folder(root) / "state.json", st)


def run(root: Path, cfg: dict[str, Any], *, provider: str | None, provider_hours: float | None, now: float | None = None,
        journal: Callable[[Path, dict[str, Any]], None] | None = None, map_data: dict[str, Any] | None = None,
        tg_run: Callable[..., Any] | None = None, tabs: Any = None, persist: bool = True) -> dict[str, Any]:
    """One outreach cycle. Needs an idle provider (the caller passes it: sleepwalk's decision). Returns a summary for the tick's journal row."""
    root = Path(root)
    now = time.time() if now is None else now
    s = settings(cfg)
    summary: dict[str, Any] = {"enabled": bool(s["enabled"]), "dry_run": bool(s["dry_run"]), "projects": []}
    if not s["enabled"]:
        return summary
    if not provider or provider == "claude":
        summary["skipped"] = "no idle non-Claude provider"
        return summary
    if journal is None:
        import sleepwalk
        journal = sleepwalk.offers_journal
    data = map_data or project_map.load(root, float(s["map_max_age_minutes"]) * 60, now)
    if data is None:
        data = project_map.build(root, now=now)
        project_map.save(root, data)
    ocfg = project_map.offers_config(root)
    st = _state(root)
    sent_at = st.setdefault("last", {})                      # "<project>" -> ts of the last real or previewed offer
    by_project: dict[str, list[dict[str, Any]]] = {}
    for rec in recipients(root, now, float(s["active_hours"])):
        by_project.setdefault(rec["project"], []).append(rec)
    entries = {p["prefix"]: p for p in data.get("projects") or []}
    # chatgpt-web: the open chats are found by label (callers.jsonl) or by their ChatGPT project, the chat does not have to name itself
    chats = [] if not s["chatgpt_web"] else chat_binding.open_chats(root, tabs)
    n2p = chat_binding.native_to_prefix(root, chats, now) if chats else {}
    for pre in list(entries):
        if pre in by_project and any(r["channel"] == "chatgpt-web" and r.get("address") for r in by_project[pre]):
            continue
        by_project.setdefault(pre, [])
        labelled = [r for r in by_project.get(pre, []) if r["channel"] == "chatgpt-web" and not r.get("address")]
        for r in labelled:
            c = chat_binding.chat_by_label(r["label"], chats)
            if c:
                r["address"], r["title"] = c["address"], c.get("title")
        if not any(r["channel"] == "chatgpt-web" for r in by_project[pre]):
            found = chat_binding.chats_for_prefix(pre, chats, n2p)
            if found:
                by_project[pre].append({"project": pre, "channel": "chatgpt-web", "address": found[0]["address"], "label": found[0].get("title") or "", "title": found[0].get("title")})
        if not by_project[pre]:
            del by_project[pre]
    done = 0
    for pre, recs in sorted(by_project.items(), key=lambda kv: -(project_map._ts((entries.get(kv[0]) or {}).get("last_job_at")) or 0)):
        if done >= int(s["max_projects"]):
            break
        p = entries.get(pre)
        if not p or now - (project_map._ts(p.get("last_job_at")) or 0) > float(s["active_hours"]) * 3600:
            continue
        if project_map.offers_for(pre, [r["canonical"] for r in p.get("repos") or []], ocfg) == "never":
            continue
        if now - float(sent_at.get(pre) or 0) < float(s["cooldown_hours"]) * 3600:
            continue
        text = render(pre, options_text(project_map.open_items(p), (cfg.get("project_map") or {}).get("classes")), provider_hours)
        results = []
        for rec in recs:
            ch = rec["channel"]
            row = {"at": utc(now), "kind": "outreach", "project": pre, "channel": ch, "to": (rec.get("title") or rec.get("label") or "") + (" " + rec["address"] if ch == "chatgpt-web" and rec.get("address") else "") or rec.get("address") or "", "text": text,
                   "provider": provider, "mode": "dry-run" if s["dry_run"] else "live"}
            if ch == "telegram" and not s["telegram"] or ch == "local-session" and not s["local_session"] or ch == "chatgpt-web" and not s["chatgpt_web"]:
                row["status"] = "CHANNEL_OFF"
            elif ch == "telegram" and not (rec.get("address") and TG_ADDRESS.match(rec["address"])):
                row["status"] = "SKIPPED_NO_ADDRESS"
            elif ch == "chatgpt-web" and not rec.get("address"):
                row["status"] = "CHAT_NOT_OPEN"
            elif s["dry_run"]:
                row["status"] = "WOULD_SEND"
            elif ch == "telegram":
                row.update(send_telegram(rec, text, run=tg_run))
            elif ch == "local-session":
                row.update(queue_local_session(root, rec, text, now))
            else:
                row.update(send_chat(root, rec["address"], text, tabs))
            journal(root, row)
            results.append({"channel": ch, "status": row["status"]})
        if any(r["status"] in ("WOULD_SEND", "SENT", "QUEUED", "QUEUED_IN_HYDRA") for r in results):
            sent_at[pre] = now                               # the cooldown starts only when something was (or would be) written
            done += 1
        summary["projects"].append({"project": pre, "results": results})
    if persist:
        _save(root, st)
    return summary
