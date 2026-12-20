"""Chat follow: when the jobs a ChatGPT chat put into the hub are all finished, write into that chat once
"your tasks are done (results), take the next step of your plan".

Plan/report: D:\\projects\\projecth\\docs\\HYDRA_CHAT_FOLLOW_PLAN_MODE_20261127.md.

Which chat a job belongs to:
  * the chat said so: hub_call(..., chat="https://chatgpt.com/c/<id>" | "chatgpt:<id>") -> the facade puts it into the job's
    caller block (spec.caller.chat) of every job that call creates (orders and plans included);
  * someone registered it: executor_chat_follow(chat, jobs=[...]) / `executor.py chat-follow add` (owner, Claude, the chat itself);
  * by the chat's self-name: a follow with label=<chat_label> picks up later jobs whose caller label is that name.

The wake message itself goes through the existing sender tab_registry.chat_send («Узда»'s Send in the HYDRA tab: a429 gate,
busy chat waits in the bridge queue up to 30 min, no owner confirmation). This module never types into a browser itself.

Guards: one message per finished batch (a batch = the chat's not-yet-reported jobs; the same set is never reported twice),
the batch must be quiet for SETTLE_S (an order spawns its review/fix jobs a bit later), at least MIN_GAP_S between two
messages to one chat, at most DAILY_CAP a day and MAX_WAKES per follow (then the follow stops itself), an auto follow
expires after IDLE_EXPIRE_S without new jobs, and a global stop: file <root>/chat-follow/STOP or AIYE_CHAT_FOLLOW=off.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

TERMINAL = {"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}
SETTLE_S = 180
MIN_GAP_S = 0       # was 10 * 60; owner 2026-11-29: the pause is removed (the judge is slow enough); return it if the hub<->chat ping-pong loads the limits
RETRY_S = 10 * 60
MAX_ATTEMPTS = 6
DAILY_CAP = 20
MAX_WAKES = 12
IDLE_EXPIRE_S = 3 * 24 * 3600
SCAN_WINDOW_S = 4 * 24 * 3600
MAX_TEXT = 6000
CHAT_RE = re.compile(r"^chatgpt:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
JOB_RE = re.compile(r"^jx-[0-9a-f]{6,32}$")

_spec_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def address(ref: Any) -> str | None:
    """'chatgpt:<id>' from a chat link, 'chatgpt:<id>' or the bare id; None when it is not a chat."""
    import tab_registry
    cid = tab_registry.parse_chat(str(ref or ""))
    return f"chatgpt:{cid}" if cid else None


def _dir(root: Path) -> Path:
    d = Path(root) / "chat-follow"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _file(root: Path) -> Path:
    return _dir(root) / "follows.json"


def _load(root: Path) -> dict[str, Any]:
    try:
        data = json.loads(_file(root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("follows"), dict) else {"follows": {}}
    except (OSError, ValueError):
        return {"follows": {}}


def _save(root: Path, data: dict[str, Any]) -> None:
    p = _file(root)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _ts(iso: Any) -> float | None:
    s = str(iso or "")
    if not s:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def stopped_globally(root: Path) -> str | None:
    if str(os.environ.get("AIYE_CHAT_FOLLOW", "")).strip().lower() in ("off", "0", "false", "no"):
        return "AIYE_CHAT_FOLLOW=off"
    if (_dir(root) / "STOP").exists():
        return f"stop file {_dir(root) / 'STOP'}"
    return None


def set_global(root: Path, on: bool, reason: str = "") -> dict[str, Any]:
    stop = _dir(root) / "STOP"
    if on:
        stop.unlink(missing_ok=True)
    else:
        stop.write_text(f"{_iso(time.time())} {reason}".strip() + "\n", encoding="utf-8")
    return {"ok": True, "enabled": on, "stop_file": str(stop)}


def _new(chat: str, now: float, how: str) -> dict[str, Any]:
    return {"chat": chat, "status": "ACTIVE", "how": how, "created_at": _iso(now), "since": _iso(now - 60),
            "label": "", "jobs": [], "reported": [], "batch_keys": [], "wakes": 0, "wakes_by_day": {},
            "last_wake_at": None, "last_job_at": _iso(now), "attempts": 0, "next_try_at": None,
            "last_error": None, "deliveries": []}


def follow(root: Path, chat: str, jobs: list[str] | None = None, label: str = "", now: float | None = None,
           how: str = "explicit") -> dict[str, Any]:
    """Start (or extend) following a chat. Jobs given here are added; label picks up later jobs by the chat's self-name."""
    addr = address(chat)
    if not addr:
        return {"ok": False, "error": "give the chat as its link https://chatgpt.com/c/<id> (or chatgpt:<id>)"}
    bad = [j for j in (jobs or []) if not JOB_RE.match(str(j))]
    if bad:
        return {"ok": False, "error": f"not hub job ids: {bad[:5]}"}
    now = time.time() if now is None else now
    data = _load(root)
    f = data["follows"].get(addr)
    if not f or f.get("status") != "ACTIVE":
        old = f or {}
        f = _new(addr, now, how)
        f["reported"] = list(old.get("reported") or [])       # a restarted follow never re-reports old jobs
        f["batch_keys"] = list(old.get("batch_keys") or [])
        data["follows"][addr] = f
    for j in jobs or []:
        if j not in f["jobs"]:
            f["jobs"].append(j)
            f["last_job_at"] = _iso(now)
    if label:
        f["label"] = str(label).strip()[:80]
    _save(root, data)
    return {"ok": True, "follow": f}


def stop(root: Path, chat: str, reason: str = "owner") -> dict[str, Any]:
    addr = address(chat)
    data = _load(root)
    f = data["follows"].get(addr or "")
    if not f:
        return {"ok": False, "error": f"no follow for {chat}"}
    f["status"] = "STOPPED"
    f["stop_reason"] = reason
    _save(root, data)
    return {"ok": True, "follow": f}


def list_follows(root: Path) -> dict[str, Any]:
    return {"ok": True, "globally_stopped": stopped_globally(root),
            "follows": sorted(_load(root)["follows"].values(), key=lambda f: f.get("created_at") or "", reverse=True)}


# ---- jobs -----------------------------------------------------------------------------------------------------

def _read(path: Path) -> dict[str, Any] | None:
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def _jobs_root(root: Path) -> Path:
    return Path(root) / "jobs"


def _caller(root: Path, jid: str, mtime: float) -> dict[str, Any] | None:
    hit = _spec_cache.get(jid)
    if hit and hit[0] == mtime:
        return hit[1]
    spec = _read(_jobs_root(root) / jid / "spec.json") or {}
    caller = spec.get("caller") if isinstance(spec.get("caller"), dict) else {}
    info = {"chat": address(caller.get("chat")) if caller.get("chat") else None, "label": caller.get("label") or "",
            "created_at": spec.get("created_at"), "ticket": spec.get("ticket"), "order_id": spec.get("order_id")}
    _spec_cache[jid] = (mtime, info)
    return info


def scan(root: Path, now: float) -> list[tuple[str, dict[str, Any]]]:
    """(job_id, caller info) of jobs created in the last SCAN_WINDOW_S days that name a chat or a label."""
    out = []
    try:
        entries = list(os.scandir(_jobs_root(root)))
    except OSError:
        return out
    for e in entries:
        if not e.name.startswith("jx-"):
            continue
        try:
            mt = e.stat().st_mtime
        except OSError:
            continue
        if now - mt > SCAN_WINDOW_S:
            continue
        info = _caller(root, e.name, mt)
        if info and (info["chat"] or info["label"]):
            out.append((e.name, info))
    return out


def job_state(root: Path, jid: str) -> dict[str, Any]:
    d = _jobs_root(root) / jid
    st = _read(d / "status.json") or {}
    spec = _read(d / "spec.json") or {}
    summary = ""
    try:
        for line in (d / "report.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("**Итог:**"):
                summary = line.removeprefix("**Итог:**").strip()
                break
    except OSError:
        pass
    if not summary and st.get("state") in TERMINAL and st.get("state") != "SUCCEEDED":
        summary = str(st.get("reason") or "")
    return {"job_id": jid, "state": st.get("state") or ("MISSING" if not spec else "QUEUED"),
            "updated_at": st.get("updated_at"), "ticket": spec.get("ticket"), "order_id": spec.get("order_id"),
            "branch": st.get("git_branch"), "summary": summary[:400]}


# ---- message ---------------------------------------------------------------------------------------------------

def compose(chat: str, rows: list[dict[str, Any]]) -> str:
    lines = [f"[Хаб AIYE → этот чат] Задачи, которые этот чат поставил в хаб, отработаны ({len(rows)}):"]
    for i, r in enumerate(rows, 1):
        bits = [r["job_id"], r["state"]]
        if r.get("ticket"):
            bits.append(str(r["ticket"]))
        if r.get("order_id"):
            bits.append(f"заказ {r['order_id']}")
        if r.get("branch") and r["state"] == "SUCCEEDED":
            bits.append(f"ветка {r['branch']}")
        line = f"{i}) " + " · ".join(bits)
        if r.get("summary"):
            line += f" — {r['summary']}"
        lines.append(line)
    tail = ("Полные результаты: hub_call executor_report(job_id); для заказов — executor_order_status(order_id).\n"
            "Сделай следующий шаг по своему плану. Если план исчерпан или нужно решение владельца — скажи об этом и остановись.\n"
            f"Адрес этого чата: {chat}. Передавай chat=\"{chat}\" в следующих hub_call — тогда хаб снова напишет сюда, "
            "когда новые задачи закончатся.")
    body = "\n".join(lines)
    if len(body) + len(tail) + 2 > MAX_TEXT:
        body = body[: MAX_TEXT - len(tail) - 20].rsplit("\n", 1)[0] + "\n… (список сокращён)"
    return body + "\n\n" + tail


def _batch_key(jobs: list[str]) -> str:
    return hashlib.sha256(",".join(sorted(jobs)).encode()).hexdigest()[:16]


# ---- automatic binding: a job that came from a chat without naming it ------------------------------------------

_unbound_until: dict[str, float] = {}


def auto_bind(root: Path, now: float, tabs: Any = None) -> list[dict[str, Any]]:
    """Jobs that arrived through the ChatGPT facade with no `chat` in the caller block and are in no follow: find the chat by the caller label
    or, failing that, the freshest open chat of the ChatGPT project that belongs to the job's ticket prefix (chat_binding), and follow it, so the
    answer arrives without the chat having to pass its link. An owner-STOPPED follow stays stopped. The tab registry is read only when there is a
    candidate, and a job that cannot be placed is retried at most every 10 minutes."""
    import chat_binding
    data = _load(root)
    followed: set[str] = set()
    stopped: set[str] = set()
    for addr, f in data["follows"].items():
        followed |= set(f.get("jobs") or []) | set(f.get("reported") or [])
        if f.get("status") == "STOPPED":
            stopped.add(addr)
    cands = [c for c in chat_binding.unbound_jobs(root, followed, now) if _unbound_until.get(c["job"], 0) <= now]
    if not cands:
        return []
    chats = chat_binding.open_chats(root, tabs)
    bound = []
    for c in cands:
        chat, how = chat_binding.resolve(root, label=c["label"], prefix=c["prefix"], chats=chats, now=now)
        if not chat or chat["address"] in stopped:
            _unbound_until[c["job"]] = now + 600
            continue
        r = follow(root, chat["address"], [c["job"]], label=c["label"], now=now, how="auto-" + how)
        if r.get("ok"):
            bound.append({"job": c["job"], "chat": chat["address"], "how": how, "created": _ts(c.get("created_at"))})
    if bound:                       # the batch is quiet since the jobs' own time, not since the binding: long-finished jobs wake the chat at once
        d2 = _load(root)
        for addr in {b["chat"] for b in bound}:
            f2 = d2["follows"].get(addr)
            times = [b["created"] for b in bound if b["chat"] == addr and b["created"]]
            if f2 and times and max(times) < now and f2.get("last_job_at") and (_ts(f2["last_job_at"]) or 0) >= now - 5:
                f2["last_job_at"] = _iso(max(times))
        _save(root, d2)
    for b in bound:
        b.pop("created", None)
    return bound


# ---- tick ------------------------------------------------------------------------------------------------------

def tick(root: Path, now: float | None = None, send: Callable[..., dict[str, Any]] | None = None,
         emit: Callable[..., None] | None = None) -> dict[str, Any]:
    """One pass: pick up new jobs of followed chats, and write to each chat whose batch has finished."""
    now = time.time() if now is None else now
    emit = emit or (lambda kind, **f: None)
    why_off = stopped_globally(root)
    if why_off:
        return {"ok": True, "skipped": why_off, "sent": []}
    if send is None:
        import tab_registry
        send = lambda chat, text: tab_registry.chat_send(Path(root), chat, text, wait_s=20)  # noqa: E731
    try:
        bound = auto_bind(root, now)
        if bound:
            emit("CHAT_FOLLOW_AUTO_BOUND", count=len(bound), chats=sorted({b["chat"] for b in bound}))
    except Exception as exc:  # noqa: BLE001 - binding is a convenience; it must never stop the wake-ups
        emit("CHAT_FOLLOW_ERROR", error=f"auto_bind {type(exc).__name__}: {str(exc)[:120]}")
    data = _load(root)
    follows = data["follows"]
    # 1. new jobs: by explicit chat in the caller block (creates an auto follow), or by label of an active follow
    for jid, info in scan(root, now):
        created = _ts(info.get("created_at")) or 0
        targets = []
        if info["chat"]:
            f = follows.get(info["chat"])
            # a new job revives an expired follow; an owner/budget STOPPED follow stays stopped
            if f is None or (f.get("status") == "EXPIRED" and jid not in f.get("reported", [])
                             and created > (_ts(f.get("created_at")) or 0)):
                old = f or {}
                f = _new(info["chat"], now, "caller")
                f["reported"], f["batch_keys"] = list(old.get("reported") or []), list(old.get("batch_keys") or [])
                f["since"] = _iso(min(now - 60, created or now))
                f["last_job_at"] = _iso(created or now)
                follows[info["chat"]] = f
            targets.append(f)
        if info["label"]:
            targets += [f for f in follows.values() if f.get("status") == "ACTIVE" and f.get("label") == info["label"]]
        for f in targets:
            if f.get("status") != "ACTIVE" or jid in f["jobs"] or jid in f["reported"]:
                continue
            if created and created < (_ts(f.get("since")) or 0):
                continue
            f["jobs"].append(jid)
            f["last_job_at"] = _iso(max(created, _ts(f.get("last_job_at")) or 0))
    # 2. finished batches
    sent = []
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    for addr, f in follows.items():
        if f.get("status") != "ACTIVE":
            continue
        pending = [j for j in f["jobs"] if j not in f["reported"]]
        if not pending:
            if now - (_ts(f.get("last_job_at")) or now) > IDLE_EXPIRE_S:
                f["status"], f["stop_reason"] = "EXPIRED", "no new jobs for 3 days"
            continue
        rows = [job_state(root, j) for j in pending]
        if any(r["state"] not in TERMINAL and r["state"] != "MISSING" for r in rows):
            f["waiting"] = {"open": [r["job_id"] for r in rows if r["state"] not in TERMINAL], "at": _iso(now)}
            continue
        last_end = max((_ts(r.get("updated_at")) or 0) for r in rows)
        if now - last_end < SETTLE_S or now - (_ts(f.get("last_job_at")) or 0) < SETTLE_S:
            continue
        key = _batch_key(pending)
        if key in f["batch_keys"]:                     # same set already reported: never twice
            f["reported"] += pending
            continue
        if (f.get("sending") or {}).get("key") == key:
            # The process stopped between send() and saving its result (2026-12-09, D29): the message may already be in the chat.
            # Waking the chat twice costs a whole model turn; a lost wake is visible here and in the event log.
            f["reported"] += pending
            f["batch_keys"].append(key)
            f["deliveries"] = (f["deliveries"] + [{"at": _iso(now), "jobs": pending, "unconfirmed": f["sending"].get("at")}])[-20:]
            f.pop("sending", None)
            emit("CHAT_FOLLOW_UNCONFIRMED", chat=addr, jobs=len(pending))
            continue
        if f.get("next_try_at") and now < (_ts(f["next_try_at"]) or 0):
            continue
        if f.get("last_wake_at") and now - (_ts(f["last_wake_at"]) or 0) < MIN_GAP_S:
            continue
        if (f["wakes_by_day"].get(today) or 0) >= DAILY_CAP:
            f["waiting"] = {"why": f"daily cap {DAILY_CAP}", "at": _iso(now)}
            continue
        if f["wakes"] >= MAX_WAKES:
            f["status"], f["stop_reason"] = "STOPPED", f"wake budget {MAX_WAKES} used; resume with chat-follow add"
            emit("CHAT_FOLLOW_BUDGET_USED", chat=addr)
            continue
        rows = [r for r in rows if r["state"] != "MISSING"] or rows
        text = compose(addr, rows)
        f["sending"] = {"key": key, "at": _iso(now)}
        _save(root, data)                              # write-ahead: a crash during send() must not resend this batch
        try:
            res = send(addr, text)
        except Exception as exc:  # noqa: BLE001 - a send failure must not stop the loop
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        f.pop("sending", None)
        if res.get("ok"):
            f["reported"] += pending
            f["batch_keys"].append(key)
            f["wakes"] += 1
            f["wakes_by_day"] = {today: (f["wakes_by_day"].get(today) or 0) + 1}
            f["last_wake_at"], f["attempts"], f["next_try_at"], f["last_error"] = _iso(now), 0, None, None
            f.pop("waiting", None)
            f["deliveries"] = (f["deliveries"] + [{"at": _iso(now), "jobs": pending, "queued": bool(res.get("queued")),
                                                  "delivery_id": res.get("delivery_id"), "run_id": res.get("run_id")}])[-20:]
            sent.append({"chat": addr, "jobs": pending, "queued": bool(res.get("queued"))})
            emit("CHAT_FOLLOW_WOKE", chat=addr, jobs=len(pending), queued=bool(res.get("queued")))
        else:
            f["attempts"] = int(f.get("attempts") or 0) + 1
            f["last_error"] = str(res.get("error") or res)[:300]
            f["next_try_at"] = _iso(now + RETRY_S)
            if f["attempts"] >= MAX_ATTEMPTS:
                f["reported"] += pending                 # give up on this batch; it is visible in the follow record
                f["batch_keys"].append(key)
                f["attempts"], f["next_try_at"] = 0, None
                f["deliveries"] = (f["deliveries"] + [{"at": _iso(now), "jobs": pending, "gave_up": f["last_error"]}])[-20:]
                emit("CHAT_FOLLOW_GAVE_UP", chat=addr, error=f["last_error"])
    _save(root, data)
    return {"ok": True, "sent": sent}


def worker(root: Path, stop_event: Any, emit: Callable[..., None], check_every: float = 60.0) -> None:
    """Supervisor thread body: one tick a minute."""
    while not stop_event.is_set():
        try:
            tick(root, emit=emit)
        except Exception as exc:  # noqa: BLE001
            emit("CHAT_FOLLOW_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        stop_event.wait(check_every)
