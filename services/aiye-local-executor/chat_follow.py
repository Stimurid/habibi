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
UNPLACED_RETRY_S = 30 * 60
MIN_GAP_S = 0       # was 10 * 60; owner 2026-11-29: the pause is removed (the judge is slow enough); return it if the hub<->chat ping-pong loads the limits
RETRY_S = 10 * 60
SLOT_WAIT_RETRY_S = 2 * 60   # HYDRA pauses between sends from different tabs: nothing was typed, so it is no failed attempt
# Nothing was typed and nothing is broken: wait, never give the result up. Text in the input box is the owner's draft or an earlier
# hub result left there with «Х» red (2026-12-26).
WAIT_ERRORS = ("SEND_SLOT_WAIT", "OWNER_DRAFT_PRESENT")
MAX_ATTEMPTS = 6
DAILY_CAP = 100
MAX_WAKES = 50
IDLE_EXPIRE_S = 3 * 24 * 3600
SCAN_WINDOW_S = 4 * 24 * 3600
MAX_TEXT = 6000
CHAT_RE = re.compile(r"^chatgpt:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
JOB_RE = re.compile(r"^jx-[0-9a-f]{6,32}$")
PROC_RE = re.compile(r"^p-[0-9a-z]{6,24}$")      # a host process (executor_proc_start): followed like a job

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
            "session": caller.get("session") or "",
            "created_at": spec.get("created_at"), "ticket": spec.get("ticket"), "order_id": spec.get("order_id")}
    _spec_cache[jid] = (mtime, info)
    return info


def scan(root: Path, now: float) -> list[tuple[str, dict[str, Any]]]:
    """(job_id, caller info) of jobs created in the last SCAN_WINDOW_S days that name a chat or a label."""
    out = []
    try:
        entries = list(os.scandir(_jobs_root(root)))
    except OSError:
        return scan_procs(root, now)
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
        if info and not info["chat"] and info.get("session"):
            mapped = chat_for_session(root, info["session"])          # the chat of this OpenAI session is known: the job belongs to it
            if mapped:
                info = {**info, "chat": mapped}
        if info and (info["chat"] or info["label"]):
            out.append((e.name, info))
    out.extend(scan_procs(root, now))
    return out


def _proc_state_dir() -> Path | None:
    try:
        import host_procs
        return Path(host_procs.state_dir())
    except Exception:  # noqa: BLE001 - procs are an addition; jobs must keep working without them
        return None


def scan_procs(root: Path, now: float) -> list[tuple[str, dict[str, Any]]]:
    """Host processes a chat started (meta.caller = the chat's link, or its OpenAI session once that session is mapped to a chat).
    A chat that was cut off or lost its exec runtime reads the result of its process from the wake, not from a cell it no longer has."""
    out: list[tuple[str, dict[str, Any]]] = []
    base = _proc_state_dir()
    if base is None:
        return out
    try:
        entries = list(os.scandir(base))
    except OSError:
        return out
    for e in entries:
        if not PROC_RE.match(e.name):
            continue
        meta = _read(Path(e.path) / "meta.json") or {}
        caller = meta.get("caller") if isinstance(meta.get("caller"), dict) else {}
        started = float(meta.get("started") or 0)
        if not caller or not started or now - started > SCAN_WINDOW_S:
            continue
        chat = address(caller.get("chat")) if caller.get("chat") else None
        if not chat and caller.get("session"):
            chat = chat_for_session(root, str(caller["session"]))
        if chat:
            out.append((e.name, {"chat": chat, "label": "", "session": caller.get("session") or "", "created_at": _iso(started),
                                 "ticket": None, "order_id": None}))
    return out


def proc_state(jid: str) -> dict[str, Any]:
    """job_state-shaped row of a host process: exited 0 = SUCCEEDED, exited otherwise or lost = FAILED, still alive = RUNNING."""
    base = _proc_state_dir()
    d = (base / jid) if base is not None else None
    meta = (_read(d / "meta.json") if d is not None else None) or {}
    ex = (_read(d / "exit.json") if d is not None else None) or {}
    if not meta:
        return {"job_id": jid, "state": "MISSING", "updated_at": None, "ticket": None, "order_id": None, "branch": None, "summary": ""}
    if ex:
        state = "SUCCEEDED" if ex.get("exit") == 0 else "FAILED"
        summary = f"код выхода {ex.get('exit')}" + (f", {ex.get('reason')}" if ex.get("reason") else "")
        ended = ex.get("ended")
    else:
        try:
            import host_procs
            alive = bool(host_procs._info(d)["running"])
        except Exception:  # noqa: BLE001
            alive = True
        state, summary, ended = ("RUNNING", "", None) if alive else ("FAILED", "процесс потерян (runner не жив, exit.json нет)", time.time())
    cmd = str(meta.get("command") or "")[:100]
    return {"job_id": jid, "state": state, "updated_at": _iso(float(ended)) if ended else None, "ticket": None, "order_id": None,
            "branch": None, "summary": (f"`{cmd}` — {summary}" if state != "RUNNING" else ""), "proc": True}


def job_state(root: Path, jid: str) -> dict[str, Any]:
    if PROC_RE.match(str(jid)):
        return proc_state(jid)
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
    procs = [r["job_id"] for r in rows if r.get("proc")]
    proc_hint = (f"Процессы {', '.join(procs)}: вывод — executor_proc_read(proc_id, since=0); состояние держит хаб, а не ячейка exec.\n"
                 if procs else "")
    tail = (proc_hint + "Полные результаты: hub_call executor_report(job_id); для заказов — executor_order_status(order_id).\n"
            "Сделай следующий шаг по своему плану. Если план исчерпан или нужно решение владельца — скажи об этом и остановись.\n"
            f"Адрес этого чата: {chat}. Передавай chat=\"{chat}\" в следующих hub_call — тогда хаб снова напишет сюда, "
            "когда новые задачи закончатся.")
    body = "\n".join(lines)
    if len(body) + len(tail) + 2 > MAX_TEXT:
        body = body[: MAX_TEXT - len(tail) - 20].rsplit("\n", 1)[0] + "\n… (список сокращён)"
    return body + "\n\n" + tail


def _batch_key(jobs: list[str]) -> str:
    return hashlib.sha256(",".join(sorted(jobs)).encode()).hexdigest()[:16]


# ---- session -> chat: the OpenAI session hash every facade call carries (x-openai-session) -----------------------------
# One chat keeps one session; different chats have different ones (live samples 2026-12-20: 3 chats, 3 hashes). The hash alone says "the same
# chat as before", not which tab it is, so the map is filled only from proof: the chat passed its own link (explicit), a unique label/project
# match, or the call TIMES of the session matching the "Used Habibi Hub" windows of exactly ONE open chat (timing). Ambiguity is never guessed: no map entry, no wake.

SESSION_RE = re.compile(r"^[0-9a-f]{10}$")
TIMING_SLACK_S = 6
LOCAL_LOOK_S = 10 * 60        # the disk copy of a chat is looked at again after this time
ANY_AGE_S = 10 ** 9           # "whatever copy there is": no download
ID_AFTER_S = 15 * 60          # the chat names the id of its new job within this time; a later mention may be another chat reading a report
WINDOWS_RETRY_S = 15 * 60
MIN_CALLS = 3
MIN_COVERAGE = 0.6
MIN_MARGIN = 0.15
REFRESH_PER_PASS = 3          # conversations refreshed per pass (each 1-100 s through Nisaba); the rest on the next pass


def _sessions_file(root: Path) -> Path:
    return _dir(root) / "sessions.json"


def _sessions(root: Path) -> dict[str, Any]:
    try:
        d = json.loads(_sessions_file(root).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def chat_for_session(root: Path, session: str) -> str | None:
    e = _sessions(root).get(session or "")
    return e.get("chat") if isinstance(e, dict) and e.get("chat") else None


def learn_session(root: Path, session: str, chat: str, how: str, now: float | None = None) -> dict[str, Any]:
    """Remember session -> chat. An explicit link overrides an inferred entry; an inferred one never overrides an explicit one."""
    addr = address(chat)
    if not addr or not SESSION_RE.match(str(session or "")):
        return {"ok": False, "error": "need a 10-hex session hash and a chat link"}
    data = _sessions(root)
    old = data.get(session) or {}
    if old.get("how") == "explicit" and how != "explicit" and old.get("chat") != addr:
        return {"ok": False, "error": "explicit entry kept", "entry": old}
    if old.get("chat") == addr and old.get("how") == how:
        return {"ok": True, "entry": old, "unchanged": True}
    entry = {"chat": addr, "how": how, "at": _iso(time.time() if now is None else now)}
    data[session] = entry
    p = _sessions_file(root)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)
    return {"ok": True, "entry": entry}


def _note_unplaced(root: Path, session: str, reason: str, now: float, retry: bool = False) -> None:
    """Why this session's work could not be given to a chat (visible in sessions.json; the wake is skipped, never guessed)."""
    try:
        data = _sessions(root)
        e = data.get(session) if isinstance(data.get(session), dict) else {}
        e["unplaced"] = {"reason": reason[:200], "at": _iso(now), "retry": retry}
        data[session] = e
        p = _sessions_file(root)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def calls_log_path(root: Path) -> Path:
    return Path(os.environ.get("AIYE_REMOTE_CALLS_LOG") or (Path(root) / "remote" / "calls.jsonl"))


def _entrance_dirs(root: Path) -> list[Path]:
    """State folders of the hub's public entrances: the main facade (Habibi Hub2, Хабиби2) and the one through our VM (Habibi RU)."""
    return [Path(root) / "remote", Path(root) / "remote-ru"]


def _calls_lines(root: Path, tail_bytes: int) -> list[str]:
    """Tail of every entrance's call journal."""
    out: list[str] = []
    for p in dict.fromkeys([calls_log_path(root), *(d / "calls.jsonl" for d in _entrance_dirs(root))]):
        try:
            with p.open("rb") as fh:
                fh.seek(max(0, p.stat().st_size - tail_bytes))
                out += fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
    return out


def _probe_calls(root: Path, session: str) -> list[float]:
    """Earlier calls of the session from remote/caller-probe.jsonl (second resolution; the facade hashed x-openai-session the same way)."""
    from datetime import datetime
    out: list[float] = []
    for d in _entrance_dirs(root):
        try:
            for line in (d / "caller-probe.jsonl").read_text(encoding="utf-8").splitlines():
                if session not in line:
                    continue
                r = json.loads(line)
                if (r.get("headers") or {}).get("x-openai-session") == session:
                    out.append(datetime.strptime(r["t"], "%Y-%m-%dT%H:%M:%S%z").timestamp())
        except (OSError, ValueError, KeyError):
            continue
    return out


def session_calls(root: Path, session: str, tail_bytes: int = 4 * 1024 * 1024) -> list[float]:
    """Start times of the facade calls this session made (remote/calls.jsonl rows carry `session` since 2026-12-20)."""
    out: list[float] = _probe_calls(root, session)
    for line in _calls_lines(root, tail_bytes):
        if session not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("session") == session and isinstance(r.get("t0"), (int, float)):
            out.append(float(r["t0"]))
    merged: list[float] = []
    for t in sorted(out):                      # the probe file and the facade log both saw many of these calls
        if not merged or t - merged[-1] >= 0.9:
            merged.append(t)
    return merged


_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя", ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f",
                                                          "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def project_slugs(root: Path, session: str, tail_bytes: int = 2 * 1024 * 1024) -> set[str]:
    """Lower-case latin fragments of the project names this session said about itself («ПроКам» -> «prokam»): ChatGPT chat URLs of a project
    carry its name (/g/g-p-<id>-prokam/c/...), so such chats are tried first."""
    out: set[str] = set()
    for line in _calls_lines(root, tail_bytes):
        if session not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        name = str(r.get("project") or "").strip().lower()
        if r.get("session") == session and len(name) >= 3:
            out.add("".join(_TRANSLIT.get(ch, ch) for ch in name).split("-")[0].replace(" ", ""))
    return {x for x in out if len(x) >= 3}


def window_coverage(calls: list[float], windows: list[list[float]], slack: float = TIMING_SLACK_S) -> float:
    """Share of these calls that fall inside a `Used <connector>` window of the chat (0..1). The archive copy lags and window edges are
    fuzzy, so this is a score, not a yes/no; chats that worked at the same time score alike on a short stretch and are told apart by
    the longer history of the session (3 chats were busy at once on 2026-12-20)."""
    if not calls or not windows:
        return 0.0
    return sum(any(w[0] - slack <= t <= w[1] + slack for w in windows) for t in calls) / len(calls)


def dominates(calls: list[float], best: list[list[float]], other: list[list[float]], slack: float = TIMING_SLACK_S) -> bool:
    """`best` explains calls that `other` does not, and `other` explains (almost) none that `best` does not: two chats busy at the same time look
    alike on a short stretch, but only the real one also covers the calls made while the neighbour was idle."""
    inside = lambda t, ws: any(w[0] - slack <= t <= w[1] + slack for w in ws)  # noqa: E731
    only_best = sum(inside(t, best) and not inside(t, other) for t in calls)
    only_other = sum(inside(t, other) and not inside(t, best) for t in calls)
    n = len(calls)
    return only_best >= max(2, 0.1 * n) and only_other <= max(1, 0.05 * n)


def _windows_cache(root: Path) -> dict[str, Any]:
    try:
        d = json.loads((_dir(root) / "windows.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def fetch_windows(root: Path, addr: str, max_age_s: int = 60, timeout_s: int = 300) -> dict[str, Any] | None:
    """Fresh `Used <connector>` windows of one chat through the Nisaba archive (refreshes that one conversation; 1-100 s). None = failed."""
    import subprocess
    import sys
    import tab_registry
    cid = addr.split(":", 1)[-1]
    py = str(tab_registry.NISABA_PYTHON) if Path(tab_registry.NISABA_PYTHON).is_file() else sys.executable
    try:
        p = subprocess.run([py, str(Path(__file__).resolve().parent / "chat_tool_windows.py"), cid, "--max-age", str(max_age_s)],
                           capture_output=True, timeout=timeout_s, creationflags=0x08000000 if os.name == "nt" else 0)
        res = json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])
    except (subprocess.TimeoutExpired, OSError, ValueError, IndexError):
        return None
    return res if res.get("ok") else None


def _save_windows(root: Path, cache: dict[str, Any]) -> None:
    try:
        p = _dir(root) / "windows.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def _refresh_windows(root: Path, cands: list[str], last: float, now: float, fetch: Callable[..., dict[str, Any] | None],
                     budget: int, done: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    """The cached windows/ids of these chats, at most `budget` of them re-read so that the copy covers `last`. done(cache) stops early."""
    cache = _windows_cache(root)
    spent = 0
    for a in cands:
        if done and done(cache):
            break
        ent = cache.get(a)
        if ent and ent.get("at", 0) >= last + 2 and "ids" in ent:
            continue
        if ent and ent.get("failed") and now - ent.get("tried", 0) < WINDOWS_RETRY_S:      # Nisaba could not refresh this one a moment ago (pressure gate, 429): not again at once
            continue
        if spent >= budget:
            break
        spent += 1
        t_fetch = time.monotonic()
        res = fetch(a, max_age_s=max(1, int(now - last)))
        if res is not None:      # the copy is as old as the archive says, counted from when the fetch finished, not from when this pass began
            cache[a] = {**(ent or {}), "at": now + (time.monotonic() - t_fetch) - float(res.get("age_seconds") or 0), "windows": res.get("windows") or [],
                        "ids": res.get("ids") or {}, "tried": now}
            cache[a]["failed"] = cache[a]["at"] < last + 2                       # refreshed, but the copy still ends before the last call
        else:
            cache[a] = {**(ent or {"at": 0, "windows": []}), "tried": now, "failed": True}
    _save_windows(root, cache)
    return cache


def _chats_with_ids(cache: dict[str, Any], cands: list[str], born: dict[str, float]) -> list[str]:
    """Chats that named one of these ids (in their own words or a tool result) while the job was being created."""
    return [a for a in cands if any(w[0] <= t + ID_AFTER_S and w[1] >= t - TIMING_SLACK_S
                                    for i, t in born.items() for w in ((cache.get(a) or {}).get("ids") or {}).get(i) or [])]


def locate_by_id(root: Path, group: list[dict[str, Any]], chats: list[dict[str, Any]], now: float,
                 fetch: Callable[..., dict[str, Any] | None] | None = None, budget: int = REFRESH_PER_PASS) -> str | None:
    """The one open chat that received the id of a job or order of this group right when it was created. Unlike the call times this is proof
    by itself, so the other chats need not be read. Two chats with the same id = not guessed."""
    fetch = fetch or (lambda a, **k: fetch_windows(root, a, **k))
    born = {i: t for c in group for t in [_ts(c.get("created_at"))] if t for i in (c["job"], c.get("order_id")) if i}
    cands = [c["address"] for c in chats if not c.get("stale")]
    if not born or not cands:
        return None
    # The archive copies on disk first: they cost half a second each, a refresh takes minutes behind the archive's lock, and the id is often there.
    cache = _windows_cache(root)
    for a in cands:
        if _chats_with_ids(cache, cands, born):
            break
        if now - (cache.get(a) or {}).get("looked", 0) < LOCAL_LOOK_S:
            continue
        res = fetch(a, max_age_s=ANY_AGE_S) or {}
        ent = cache.setdefault(a, {"at": 0, "windows": []})
        ent["looked"] = now
        if res.get("ids") is not None:
            ent.update(at=now - float(res.get("age_seconds") or 0), windows=res.get("windows") or [], ids=res["ids"])
    _save_windows(root, cache)
    cache = _refresh_windows(root, cands, max(born.values()), now, fetch, budget, done=lambda ch: bool(_chats_with_ids(ch, cands, born)))
    hits = _chats_with_ids(cache, cands, born)
    return hits[0] if len(hits) == 1 else None


def locate_by_timing(root: Path, session: str, chats: list[dict[str, Any]], now: float,
                     fetch: Callable[..., dict[str, Any] | None] | None = None, calls: list[float] | None = None,
                     budget: int = REFRESH_PER_PASS) -> tuple[str | None, str, bool]:
    """(chat, how, retry_soon). The chat whose "Used Habibi Hub" windows (from the archive copy of its conversation, refreshed on demand) coincide
    with the calls of this session; exactly one chat, else (None, reason, ...). Needs no cooperation from the chat. retry_soon: some candidate
    was not refreshed yet (budget per pass), look again on the next pass instead of reporting a verdict."""
    fetch = fetch or (lambda a, **k: fetch_windows(root, a, **k))
    calls_given = calls
    calls = session_calls(root, session) if calls is None else calls
    if not calls:
        return None, "no logged facade calls for this session", False
    last = max(calls)
    taken = {e.get("chat") for k, e in _sessions(root).items() if k != session and isinstance(e, dict) and e.get("chat")}
    cands = [c["address"] for c in chats if not c.get("stale") and c["address"] not in taken]
    slugs = project_slugs(root, session) if calls_given is None else set()
    urls = {c["address"]: str(c.get("url") or "").lower() for c in chats}
    prio = [a for a in cands if any(sl in urls.get(a, "") for sl in slugs)]
    cands = prio + [a for a in cands if a not in prio]          # the chats of the project this session named go first
    if not cands:
        return None, "no open chats left that belong to no other session", False
    cache = _refresh_windows(root, cands, last, now, fetch, budget)
    fresh = [a for a in cands if cache.get(a) and cache[a].get("at", 0) >= last + 2]
    scores = sorted(((window_coverage(calls, cache[a]["windows"]), a) for a in fresh), reverse=True)
    if scores and len(calls) >= MIN_CALLS:
        best, runner = scores[0], (scores[1][0] if len(scores) > 1 else 0.0)
        clear = best[0] >= MIN_COVERAGE and all(
            best[0] - sc >= MIN_MARGIN or dominates(calls, cache[best[1]]["windows"], cache[a]["windows"]) for sc, a in scores[1:])
        if clear:
            all_read = len(fresh) == len(cands)
            if all_read or (prio and set(prio) <= set(fresh) and best[1] in prio and best[0] >= 0.8):
                return best[1], "timing", False
        if best[0] >= MIN_COVERAGE and not clear and len(fresh) == len(cands):
            return None, f"chats fit the call times alike ({best[0]:.2f} vs {runner:.2f}); not guessed", False
    if len(fresh) < len(cands):
        return None, f"{len(cands) - len(fresh)} of {len(cands)} open chats not read yet", True
    return None, f"no open chat's tool windows fit the {len(calls)} calls of this session", False


# ---- automatic binding: a job that came from a chat without naming it ------------------------------------------

_unbound_until: dict[str, float] = {}


def auto_bind(root: Path, now: float, tabs: Any = None, fetch: Callable[..., Any] | None = None,
              calls_for: dict[str, list[float]] | None = None) -> list[dict[str, Any]]:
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
    by_session: dict[str, list[dict[str, Any]]] = {}
    for c in cands:
        if c.get("session"):
            by_session.setdefault(c["session"], []).append(c)
    calls_for = calls_for or {}
    session_chat: dict[str, tuple[str, str]] = {}       # session -> (chat address, how), decided once per pass
    slow: list[str] = []                                # sessions whose chat is not in the disk copies: chats must be downloaded (minutes)
    for sess, group in by_session.items():
        mapped = chat_for_session(root, sess)
        if mapped:
            session_chat[sess] = (mapped, "session")
            continue
        # not known yet: label/project when unique, else the session's call times against the chats' tool windows (only once the work is done)
        hit = None
        for c in group:
            chat, how = chat_binding.resolve(root, label=c["label"], prefix=c["prefix"], chats=chats, now=now)
            if chat:
                hit = (chat["address"], how)
                break
        if hit is None:
            rows = [job_state(root, c["job"]) for c in group]
            ent = _sessions(root).get(sess) or {}
            backoff = (_ts((ent.get("unplaced") or {}).get("at")) or 0) + UNPLACED_RETRY_S > now and not (ent.get("unplaced") or {}).get("retry")
            if not backoff and all(r["state"] in TERMINAL for r in rows) and now - max((_ts(r.get("updated_at")) or 0) for r in rows) >= SETTLE_S:
                addr = locate_by_id(root, group, chats, now, fetch, budget=0)
                if addr:
                    hit = (addr, "id")
                else:
                    slow.append(sess)
        if hit:
            learn_session(root, sess, hit[0], "inferred-" + hit[1], now)
            session_chat[sess] = hit
    # Downloads only when nothing was placed at once (a found chat must not wait for them), and for one session a pass, the longest waiting first.
    if slow and not session_chat:
        seen = _sessions(root)
        sess = min(slow, key=lambda x: _ts(((seen.get(x) or {}).get("unplaced") or {}).get("at")) or 0)
        addr, how, retry = locate_by_id(root, by_session[sess], chats, now, fetch), "id", False
        if not addr:
            addr, how, retry = locate_by_timing(root, sess, chats, now, fetch, calls_for.get(sess))
        if addr:
            learn_session(root, sess, addr, "inferred-" + how, now)
            session_chat[sess] = (addr, how)
        else:
            _note_unplaced(root, sess, how, now, retry)
    for c in cands:
        sc = session_chat.get(c.get("session") or "")
        if sc:
            chat, how = ({"address": sc[0]}, sc[1])
        else:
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
         emit: Callable[..., None] | None = None, stop: Any = None) -> dict[str, Any]:
    """One pass: pick up new jobs of followed chats, and write to each chat whose batch has finished."""
    now = time.time() if now is None else now
    emit = emit or (lambda kind, **f: None)
    why_off = stopped_globally(root)
    if why_off:
        return {"ok": True, "skipped": why_off, "sent": []}
    if send is None:
        import tab_registry
        send = lambda chat, text: tab_registry.chat_send(Path(root), chat, text, wait_s=20, hub_result=True)  # noqa: E731
    try:
        bound = auto_bind(root, now)
        if bound:
            emit("CHAT_FOLLOW_AUTO_BOUND", count=len(bound), chats=sorted({b["chat"] for b in bound}))
    except Exception as exc:  # noqa: BLE001 - binding is a convenience; it must never stop the wake-ups
        emit("CHAT_FOLLOW_ERROR", error=f"auto_bind {type(exc).__name__}: {str(exc)[:120]}")
    if stop is not None and stop.is_set():       # downloads took minutes and a successor hub took over meanwhile: the chats and the file are its now
        return {"ok": True, "skipped": "handed over", "sent": []}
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
                                                  **({"left_in_composer": True} if res.get("left_in_composer") else {}),
                                                  "delivery_id": res.get("delivery_id"), "run_id": res.get("run_id")}])[-20:]
            sent.append({"chat": addr, "jobs": pending, "queued": bool(res.get("queued"))})
            emit("CHAT_FOLLOW_LEFT_IN_COMPOSER" if res.get("left_in_composer") else "CHAT_FOLLOW_WOKE", chat=addr, jobs=len(pending), queued=bool(res.get("queued")))
        elif res.get("sent") == "UNKNOWN":
            # Send was clicked, only the proof is missing (2026-12-26: OWNER_NEW_TURN for the hub's own message, twice, both had arrived).
            # A second copy wakes the chat for nothing; same rule as for an interrupted send above.
            f["reported"] += pending
            f["batch_keys"].append(key)
            f["last_wake_at"], f["attempts"], f["next_try_at"], f["last_error"] = _iso(now), 0, None, None
            f["deliveries"] = (f["deliveries"] + [{"at": _iso(now), "jobs": pending, "unconfirmed": str(res.get("error"))[:80],
                                                  "delivery_id": res.get("delivery_id"), "run_id": res.get("run_id")}])[-20:]
            emit("CHAT_FOLLOW_UNCONFIRMED", chat=addr, jobs=len(pending), error=str(res.get("error"))[:80])
        elif res.get("error") in WAIT_ERRORS and res.get("sent") is False:
            f["last_error"], f["next_try_at"] = res["error"], _iso(now + SLOT_WAIT_RETRY_S)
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
            tick(root, emit=emit, stop=stop_event)
        except Exception as exc:  # noqa: BLE001
            emit("CHAT_FOLLOW_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        stop_event.wait(check_every)
