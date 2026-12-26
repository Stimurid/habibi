"""Long-running / interactive commands on the hub's hosts (2026-11-25): start now, poll output, send stdin, stop.

Why: executor_host_exec is synchronous and capped at 100 s. A chat (ChatGPT) needs long commands, output it can follow, and a
persistent interactive session (Desktop Commander start_process / read_process_output / interact_with_process parity).

Tools (executor_proc_* in mcp_server.py; executor_host_list / executor_host_read already mean "hosts" / "read a file"):
  start   host, command, cwd?, interactive?, ttl_s?   -> proc_id immediately
  read    proc_id, since?                             -> new output from byte offset `since`, next_offset, running, exit
  send    proc_id, text, newline?                     -> text to stdin of an interactive process
  stop    proc_id                                     -> soft stop, hard kill after 5 s
  extend  proc_id, add_s                              -> push the lifetime deadline
  list                                                -> processes with host, age, state

Design. Each process is a small detached RUNNER (this file with --run <dir>) started through WMI Win32_Process.Create, so it
belongs to neither the MCP dispatcher nor the supervisor and survives a supervisor handover (same trick as
executor._launch_via_wmi). The runner spawns the real command (local PowerShell, or `ssh <target>` for lenovo / server1 /
linux-box: the runner and all files stay on AORUS), pumps stdout+stderr (merged) into out.log, feeds stdin from stdin.in, and
enforces the deadline. State lives in <root>/state/host-procs/<proc_id>/ : meta.json, out.log, stdin.in, exit.json,
and the control files stop.req / deadline. It survives a hub restart.

Same rules as host_exec: same guard (dir_guard ONE_PROJECT_ONE_DIR, also applied to text sent over stdin), same host
availability (_full_host: kill switch host-relay-full.off, "full": false), audited (no stdin text and no output in the audit:
only lengths). Limits: ttl 6 h by default (<= 6 h, extendable up to 24 h total), 32 concurrent processes, 5 MB of output kept.
Finished processes are removed 2 h after the end by gc() (called by every tool and by the supervisor loop).

Admission is separate from execution (ГИМ-46, 2026-12-18). Four long chat runs waiting for the GPU used to hold all four places, so
a fifth start, even a 2-second diagnostic, got "too many running processes" and the chat could not look at what was stuck.
  - two lanes: "work" (default, MAX_CONCURRENT places) and "diag" (MAX_DIAG places of their own, ttl <= DIAG_MAX_TTL, not
    interactive): a short check never waits behind long work;
  - when the lane is full the start is QUEUED (queue=true, the default): proc_id at once, state "queued", running=true (not finished
    yet, so a client polling "until running=false" keeps polling), queue_position; it starts by itself, oldest first, when a place
    frees (promotion runs in every proc_* call and in the supervisor loop). queue=false keeps the old immediate refusal;
  - a queued start that did not get a place within queue_wait_s ends with reason "queue timeout"; executor_proc_stop on a queued one
    ends it with "cancelled before start" without ever launching it; read/list/stop/extend never need a place;
  - the check (count running in the lane) and the take (launch / queue entry) happen under one cross-process lock file, so two
    dispatcher processes never both take the last place.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_CONCURRENT = 32
MAX_DIAG = 8
DIAG_MAX_TTL = 900
DEFAULT_QUEUE_WAIT = 1800
MAX_QUEUE_WAIT = 21600
LOCK_STALE_S = 120
DEFAULT_TTL = 21600
MAX_TTL = 21600
MAX_TOTAL_LIFETIME = 86400
MAX_OUT_BYTES = 5_000_000
READ_CHUNK = 60000
KEEP_FINISHED_S = 7200
SOFT_STOP_S = 5


def state_dir() -> Path:
    env = os.environ.get("AIYE_HOST_PROCS_DIR")
    return Path(env) if env else Path(r"C:\AI\llm\aiye-executor\state\host-procs")


def _now() -> float:
    return time.time()


def _jread(p: Path, default: Any = None) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _jwrite(p: Path, obj: Any) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        # Do not spawn tasklist for every slot on every admission or read.
        import ctypes
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        kernel.OpenProcess.restype = w.HANDLE
        kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
        kernel.WaitForSingleObject.restype = w.DWORD
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        kernel.CloseHandle.restype = w.BOOL
        handle = kernel.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if handle:
            try:
                state = kernel.WaitForSingleObject(handle, 0)
                if state in (0, 258):  # signaled / WAIT_TIMEOUT
                    return state == 258
            finally:
                kernel.CloseHandle(handle)
        elif ctypes.get_last_error() == 87:  # PID no longer exists
            return False
    r = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                       errors="replace", creationflags=NO_WINDOW)
    return r.returncode == 0 and f'"{int(pid)}"' in (r.stdout or "")


def _pdir(proc_id: str) -> Path | None:
    if not isinstance(proc_id, str) or not proc_id.startswith("p-") or not proc_id[2:].isalnum():
        return None
    d = state_dir() / proc_id
    return d if (d / "meta.json").exists() else None


# ---------------------------------------------------------------- state of one process

def _info(d: Path) -> dict[str, Any]:
    meta = _jread(d / "meta.json", {}) or {}
    ex = _jread(d / "exit.json")
    out = d / "out.log"
    size = out.stat().st_size if out.exists() else 0
    state = "running"
    queued = ex is None and (d / "queued").exists()
    if ex is not None:
        state = "exited"
    elif queued:
        state = "queued"
    elif not _alive(meta.get("runner_pid")):
        ex = _jread(d / "exit.json")  # race: runner finished between the two reads
        state = "exited" if ex is not None else "lost"
    deadline = None
    try:
        deadline = float((d / "deadline").read_text().strip())
    except (OSError, ValueError):
        deadline = meta.get("deadline")
    info = {"proc_id": meta.get("proc_id"), "host": meta.get("host"), "interactive": bool(meta.get("interactive")),
            "command": str(meta.get("command", ""))[:200], "state": state, "lane": meta.get("lane", "work"),
            "running": state in ("running", "queued"), "exit": (ex or {}).get("exit"), "reason": (ex or {}).get("reason"),
            "age_s": int(_now() - meta.get("queued_at", meta.get("started", _now()))), "output_bytes": size,
            "expires_in_s": int(deadline - _now()) if deadline and state == "running" else None,
            "truncated": (d / "truncated").exists(), "_ended": (ex or {}).get("ended"),
            "_queued_at": meta.get("queued_at", meta.get("started", 0))}
    if queued:
        info["queued"] = True
        info["queue_expires_in_s"] = int(meta.get("queue_deadline", _now()) - _now())
    return info


def _public(i: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in i.items() if not k.startswith("_")}


def gc() -> list[str]:
    """Remove finished processes older than KEEP_FINISHED_S and orphan directories. Never touches a running one."""
    removed: list[str] = []
    root = state_dir()
    if not root.exists():
        return removed
    import shutil
    for d in root.iterdir():
        if not d.is_dir() or not d.name.startswith("p-"):
            continue
        try:
            if not (d / "meta.json").exists():
                if _now() - d.stat().st_mtime > 600:
                    shutil.rmtree(d, ignore_errors=True)
                    removed.append(d.name)
                continue
            i = _info(d)
            ended = i["_ended"]
            if i["state"] == "lost":
                ended = ended or d.stat().st_mtime
            if i["state"] != "running" and ended and _now() - float(ended) > KEEP_FINISHED_S:
                shutil.rmtree(d, ignore_errors=True)
                removed.append(d.name)
        except OSError:
            continue
    with contextlib.suppress(Exception):
        promote()                                   # a freed place goes to the oldest queued start
    return removed


def _running_count(lane: str | None = None) -> int:
    root = state_dir()
    n = 0
    if root.exists():
        for d in root.iterdir():
            if (d / "meta.json").exists():
                i = _info(d)
                if i["state"] == "running" and (lane is None or i["lane"] == lane):
                    n += 1
    return n


def _lane_limit(lane: str) -> int:
    return MAX_DIAG if lane == "diag" else MAX_CONCURRENT


@contextlib.contextmanager
def _admission_lock(timeout: float = 30.0):
    """Cross-process: the MCP dispatchers (one process per chat call) and the supervisor all admit. O_EXCL file, stale after LOCK_STALE_S."""
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".admit.lock"
    t0 = _now()
    fd = None
    while fd is None:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
        except FileExistsError:
            with contextlib.suppress(OSError):
                if _now() - lock.stat().st_mtime > LOCK_STALE_S:
                    lock.unlink()
                    continue
            if _now() - t0 > timeout:
                raise TimeoutError("host-procs admission lock is busy")
            time.sleep(0.1)
    try:
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            lock.unlink()


def _launch(d: Path) -> int:
    """Start the runner of an admitted process: the TTL clock starts now, not when it was queued."""
    m = _jread(d / "meta.json") or {}
    now = _now()
    m["started"] = now
    m["deadline"] = now + int(m.get("ttl_s", DEFAULT_TTL))
    _jwrite(d / "meta.json", m)
    (d / "deadline").write_text(str(m["deadline"]), encoding="utf-8")
    pid = _launch_runner(d)
    m["runner_pid"] = pid
    _jwrite(d / "meta.json", m)
    with contextlib.suppress(OSError):
        (d / "queued").unlink()
    return pid


def _end_queued(d: Path, reason: str) -> None:
    _jwrite(d / "exit.json", {"exit": None, "reason": reason, "ended": _now()})
    with contextlib.suppress(OSError):
        (d / "queued").unlink()


def _promote_locked() -> list[str]:
    """Under the admission lock: end expired / cancelled queue entries, then start the oldest queued ones while their lane has room."""
    root = state_dir()
    started: list[str] = []
    if not root.exists():
        return started
    rows = [(d, _info(d)) for d in root.iterdir() if d.is_dir() and (d / "meta.json").exists()]
    queued = sorted([(d, i) for d, i in rows if i["state"] == "queued"], key=lambda x: x[1]["_queued_at"])
    running = {"work": 0, "diag": 0}
    for _, i in rows:
        if i["state"] == "running":
            running[i["lane"]] = running.get(i["lane"], 0) + 1
    hr = None
    for d, i in queued:
        meta = _jread(d / "meta.json", {}) or {}
        if (d / "stop.req").exists():
            _end_queued(d, "cancelled before start")
            continue
        if _now() > float(meta.get("queue_deadline", 0)):
            _end_queued(d, "queue timeout")
            continue
        lane = i["lane"]
        if running.get(lane, 0) >= _lane_limit(lane):
            continue
        try:
            _launch(d)
        except Exception as exc:  # noqa: BLE001
            _jwrite(d / "exit.json", {"exit": None, "reason": f"launch failed: {type(exc).__name__}: {str(exc)[:160]}", "ended": _now()})
            continue
        running[lane] = running.get(lane, 0) + 1
        started.append(d.name)
        hr = hr or _hr()
        hr._audit({"host": meta.get("host"), "op": "proc_admit", "proc": d.name, "lane": lane,
                   "waited_s": int(_now() - float(meta.get("queued_at", _now())))})
    return started


def promote() -> list[str]:
    """Start queued processes whose lane has a free place. Safe to call from anywhere, any time."""
    root = state_dir()
    if not root.exists() or not any((d / "queued").exists() for d in root.iterdir() if d.is_dir()):
        return []
    try:
        with _admission_lock():
            return _promote_locked()
    except TimeoutError:
        return []


def _queue_position(proc_id: str) -> int | None:
    root = state_dir()
    rows = []
    for d in root.iterdir():
        if d.is_dir() and (d / "queued").exists() and (d / "meta.json").exists():
            m = _jread(d / "meta.json", {}) or {}
            rows.append((m.get("queued_at", 0), d.name, m.get("lane", "work")))
    rows.sort()
    me = next((r for r in rows if r[1] == proc_id), None)
    if not me:
        return None
    return 1 + sum(1 for r in rows if r[2] == me[2] and r[0] < me[0])


# ---------------------------------------------------------------- tools

def _hr():
    import host_relay_hub_tools as hr
    return hr


def _caller_block() -> dict[str, str]:
    """Which ChatGPT chat started this process (the facade puts it into the environment of the call): chat_follow wakes that chat when the
    process ends, so a chat that was cut off ("You stopped") or lost its exec runtime still gets the result in its next turn (bug-01MAAV0XNW)."""
    out = {k: str(os.environ.get(e) or "")[:200] for k, e in (("chat", "AIYE_CALLER_CHAT"), ("session", "AIYE_CALLER_SESSIONHASH"),
                                                                  ("label", "AIYE_CALLER_LABEL"))}
    return {k: v for k, v in out.items() if v}


def proc_start(host: str, command: str, cwd: str = "", interactive: bool = False, ttl_s: int = DEFAULT_TTL,
               lane: str = "work", queue: bool = True, queue_wait_s: int = DEFAULT_QUEUE_WAIT) -> dict[str, Any]:
    hr = _hr()
    host = hr._canonical_host(host)
    h, err = hr._full_host(host)
    if not h:
        hr._audit({"host": host, "op": "proc_start", "denied": err})
        return {"ok": False, "error": err}
    requested = str(lane or "work").lower()
    if requested == "observe":
        # A read-only cursor over an existing process. No runner or queue entry.
        d = _pdir(command)
        if interactive or cwd or not d:
            return {"ok": False, "error": "observe takes an existing proc_id only, without cwd or stdin"}
        info = _info(d)
        if info.get("host") != host:
            return {"ok": False, "error": "observer host mismatch"}
        hr._audit({"host": host, "op": "proc_observe", "proc": command})
        return {"ok": True, "lane": "observe", "proc_id": "watch-" + command,
                "target": command, "state": info["state"], "running": info["running"],
                "quota_cost": 0, "next": "executor_proc_read with this watch id and since; discard to detach"}
    if not isinstance(command, str) or not command.strip() or len(command) > 20000:
        return {"ok": False, "error": "command must be a non-empty string of at most 20000 characters"}
    cwd = cwd if isinstance(cwd, str) else ""
    if len(cwd) > 400 or "\x00" in cwd or "\n" in cwd:
        return {"ok": False, "error": "bad cwd"}
    refusal = hr.guard_refusal(host, (f"cd {cwd}; " if cwd else "") + command, "proc_start")
    if refusal:
        return refusal
    lane = "diag" if str(lane or "work").lower() == "diag" else "work"
    if lane == "diag" and interactive:
        return {"ok": False, "error": "lane=diag is for short non-interactive checks; use lane=work for an interactive session"}
    try:
        ttl = max(60, min(int(ttl_s), MAX_TTL))
    except (TypeError, ValueError):
        ttl = DEFAULT_TTL
    if lane == "diag":
        ttl = min(ttl, DIAG_MAX_TTL)
    try:
        qwait = max(0, min(int(queue_wait_s), MAX_QUEUE_WAIT))
    except (TypeError, ValueError):
        qwait = DEFAULT_QUEUE_WAIT
    gc()
    limit = _lane_limit(lane)
    proc_id = "p-" + uuid.uuid4().hex[:10]
    d = state_dir() / proc_id
    argv = _build_argv(h, command, cwd, bool(interactive))
    try:
        with _admission_lock():
            _promote_locked()                       # older queued starts first: no overtaking
            running = _running_count(lane)
            waiting = sum(1 for x in state_dir().iterdir() if (x / "queued").exists() and
                          (_jread(x / "meta.json", {}) or {}).get("lane", "work") == lane)
            has_room = running < limit and waiting == 0
            if not has_room and not queue:
                hr._audit({"host": host, "op": "proc_start", "denied": "lane full", "lane": lane})
                return {"ok": False, "reason": "lane_full", "lane": lane, "running": running, "queued": waiting,
                        "error": f"too many running processes (max {limit} in lane {lane}); executor_proc_list, then executor_proc_stop one, "
                                 f"or start again with queue=true" + ("" if lane == "diag" else ", or lane=diag for a short check")}
            d.mkdir(parents=True)
            now = _now()
            _jwrite(d / "meta.json", {"proc_id": proc_id, "host": host, "command": command, "cwd": cwd, "interactive": bool(interactive),
                                      "argv": argv, "started": now, "deadline": now + ttl, "ttl_s": ttl, "lane": lane,
                                      "queued_at": now, "queue_deadline": now + qwait,
                                      "client": os.environ.get("AIYE_CLIENT", "chat"), "caller": _caller_block()})
            (d / "deadline").write_text(str(now + ttl), encoding="utf-8")
            (d / "out.log").write_bytes(b"")
            if not has_room:
                (d / "queued").write_text(str(now), encoding="utf-8")
            else:
                try:
                    _launch(d)
                except Exception as exc:  # noqa: BLE001
                    _jwrite(d / "exit.json", {"exit": None, "reason": f"launch failed: {type(exc).__name__}: {str(exc)[:160]}", "ended": _now()})
                    hr._audit({"host": host, "op": "proc_start", "proc": proc_id, "error": "launch failed"})
                    return {"ok": False, "error": f"could not start the runner: {type(exc).__name__}: {str(exc)[:160]}", "proc_id": proc_id}
    except TimeoutError as exc:
        return {"ok": False, "reason": "admission_busy", "error": str(exc), "retry_after_s": 5}
    hr._audit({"host": host, "op": "proc_start", "proc": proc_id, "cmd": command[:300], "interactive": bool(interactive), "ttl_s": ttl,
               "lane": lane, "queued": not has_room})
    out = {"ok": True, "proc_id": proc_id, "host": host, "interactive": bool(interactive), "lane": lane, "expires_in_s": ttl,
           "state": "running" if has_room else "queued",
           "next": "executor_proc_read(proc_id, since=0); poll with since=next_offset until running=false"}
    if not has_room:
        out.update({"queued": True, "queue_position": _queue_position(proc_id), "queue_wait_s": qwait, "running_in_lane": running,
                    "lane_limit": limit,
                    "note": "queued: starts by itself when a place in its lane frees (TTL counts from the real start); "
                            "executor_proc_stop cancels it without running"})
    return out


def proc_read(proc_id: str, since: int = 0, max_bytes: int = READ_CHUNK) -> dict[str, Any]:
    if isinstance(proc_id, str) and proc_id.startswith("watch-"):
        target = proc_id[6:]
        if not _pdir(target):
            return {"ok": False, "error": "unknown observation target"}
        result = proc_read(target, since, max_bytes)
        return dict(result, proc_id=proc_id, target=target, lane="observe", quota_cost=0)
    d = _pdir(proc_id)
    if not d:
        return {"ok": False, "error": "unknown proc_id (finished processes are removed 2 h after the end); executor_proc_list"}
    try:
        since = max(0, int(since))
        n = max(1, min(int(max_bytes), READ_CHUNK))
    except (TypeError, ValueError):
        return {"ok": False, "error": "since and max_bytes must be integers"}
    info = _info(d)
    if info["state"] == "queued":
        with contextlib.suppress(Exception):
            promote()
        info = _info(d)
    data = b""
    try:
        with (d / "out.log").open("rb") as f:
            f.seek(since)
            data = f.read(n)
    except OSError:
        pass
    # never cut a UTF-8 character in half: give back up to 3 trailing bytes to the next read
    if data:
        for cut in range(0, min(4, len(data))):
            try:
                data[:len(data) - cut].decode("utf-8")
                data = data[:len(data) - cut]
                break
            except UnicodeDecodeError:
                continue
    nxt = since + len(data)
    out = {"ok": True, "proc_id": proc_id, "output": data.decode("utf-8", "replace"), "next_offset": nxt,
           "more": nxt < info["output_bytes"], "running": info["running"], "state": info["state"], "exit": info["exit"],
           "reason": info["reason"], "truncated": info["truncated"], "output_bytes": info["output_bytes"]}
    if info["state"] == "queued":
        out.update({"queued": True, "queue_position": _queue_position(proc_id), "queue_expires_in_s": info.get("queue_expires_in_s")})
    return out


def proc_send(proc_id: str, text: str, newline: bool = True) -> dict[str, Any]:
    hr = _hr()
    d = _pdir(proc_id)
    if not d:
        return {"ok": False, "error": "unknown proc_id; executor_proc_list"}
    meta = _jread(d / "meta.json", {}) or {}
    if not meta.get("interactive"):
        return {"ok": False, "error": "process was not started with interactive=true"}
    if not isinstance(text, str) or len(text) > 20000:
        return {"ok": False, "error": "text must be a string of at most 20000 characters"}
    if not _info(d)["running"]:
        return {"ok": False, "error": "process is not running"}
    refusal = hr.guard_refusal(meta.get("host", ""), text, "proc_send")
    if refusal:
        return refusal
    payload = text + ("\n" if newline else "")
    with (d / "stdin.in").open("ab") as f:
        f.write(payload.encode("utf-8"))
    hr._audit({"host": meta.get("host"), "op": "proc_send", "proc": proc_id, "chars": len(payload)})  # never the text itself
    return {"ok": True, "proc_id": proc_id, "sent_chars": len(payload)}


def proc_stop(proc_id: str) -> dict[str, Any]:
    hr = _hr()
    d = _pdir(proc_id)
    if not d:
        return {"ok": False, "error": "unknown proc_id; executor_proc_list"}
    meta = _jread(d / "meta.json", {}) or {}
    if _info(d)["state"] == "queued":
        (d / "stop.req").write_text("1", encoding="utf-8")
        try:
            with _admission_lock():
                if (d / "queued").exists() and not (d / "exit.json").exists():
                    _end_queued(d, "cancelled before start")
        except TimeoutError:
            pass
    if _info(d)["state"] == "running":
        (d / "stop.req").write_text("1", encoding="utf-8")
        t0 = _now()
        while _now() - t0 < SOFT_STOP_S + 6 and _info(d)["state"] == "running":
            time.sleep(0.3)
    i = _info(d)
    hr._audit({"host": meta.get("host"), "op": "proc_stop", "proc": proc_id, "state": i["state"], "exit": i["exit"]})
    return {"ok": i["state"] != "running", **_public(i)}


def proc_extend(proc_id: str, add_s: int = 3600) -> dict[str, Any]:
    d = _pdir(proc_id)
    if not d:
        return {"ok": False, "error": "unknown proc_id; executor_proc_list"}
    meta = _jread(d / "meta.json", {}) or {}
    if _info(d)["state"] != "running":
        return {"ok": False, "error": "process is not running"}
    try:
        add = max(60, min(int(add_s), MAX_TTL))
    except (TypeError, ValueError):
        return {"ok": False, "error": "add_s must be an integer"}
    cap = meta["started"] + MAX_TOTAL_LIFETIME
    try:
        cur = float((d / "deadline").read_text().strip())
    except (OSError, ValueError):
        cur = meta["deadline"]
    new = min(max(cur, _now()) + add, cap)
    (d / "deadline").write_text(str(new), encoding="utf-8")
    _hr()._audit({"host": meta.get("host"), "op": "proc_extend", "proc": proc_id, "add_s": add})
    return {"ok": True, "proc_id": proc_id, "expires_in_s": int(new - _now()), "capped": new >= cap}


def proc_list() -> dict[str, Any]:
    gc()
    root = state_dir()
    rows = []
    if root.exists():
        for d in sorted(root.iterdir()):
            if (d / "meta.json").exists():
                rows.append(_public(_info(d)))
    return {"ok": True, "processes": rows, "running": sum(1 for r in rows if r["state"] == "running"),
            "queued": sum(1 for r in rows if r["state"] == "queued"), "max_concurrent": MAX_CONCURRENT, "max_diag": MAX_DIAG, "observe_quota_cost": 0}


# ---------------------------------------------------------------- launching

def _build_argv(h: dict[str, Any], command: str, cwd: str, interactive: bool) -> list[str]:
    hr = _hr()
    windows = h["os"] == "windows"
    if windows:
        script = (f"Set-Location -LiteralPath '{cwd.replace(chr(39), chr(39) * 2)}';" if cwd else "") + command
        ps = hr._ps_encoded(script)
        if h["transport"] == "local":
            return ps
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "LogLevel=ERROR", h["target"], " ".join(ps)]
    script = (f"cd {shlex.quote(cwd)} && " if cwd else "") + command
    if h["transport"] == "local":
        raise RuntimeError("local linux host is not supported")
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "LogLevel=ERROR"] + (["-tt"] if False else []) + [
        h["target"], "bash -lc " + shlex.quote(script)]


def _launch_runner(d: Path) -> int:
    """Detached through WMI: the runner is owned by WMI, not by the MCP dispatcher or the supervisor."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = pythonw if pythonw.is_file() else Path(sys.executable)
    command = subprocess.list2cmdline([str(exe), str(HERE / "host_procs.py"), "--run", str(d)])
    q = lambda s: s.replace("'", "''")
    script = (f"$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine='{q(command)}';"
              f"CurrentDirectory='{q(str(HERE))}'}}; @{{ReturnValue=$r.ReturnValue;ProcessId=$r.ProcessId}}|ConvertTo-Json -Compress")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                        base64.b64encode(script.encode("utf-16le")).decode("ascii")],
                       capture_output=True, text=True, errors="replace", timeout=30, creationflags=NO_WINDOW)
    if r.returncode:
        raise RuntimeError(r.stderr[-180:] or f"PowerShell exited {r.returncode}")
    resp = json.loads(r.stdout)
    if resp.get("ReturnValue") != 0 or not resp.get("ProcessId"):
        raise RuntimeError(f"WMI Create returned {resp}")
    return int(resp["ProcessId"])


# ---------------------------------------------------------------- the runner (own process)

def _kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)


def run_runner(d: Path) -> int:
    meta = _jread(d / "meta.json", {}) or {}
    ended = {"exit": None, "reason": "runner error"}
    try:
        child = subprocess.Popen(meta["argv"], stdin=subprocess.PIPE if meta.get("interactive") else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
                                 cwd=str(HERE))
    except Exception as exc:  # noqa: BLE001
        _jwrite(d / "exit.json", {"exit": None, "reason": f"spawn failed: {type(exc).__name__}: {str(exc)[:160]}", "ended": _now()})
        return 1
    written = [0]

    def pump() -> None:
        with (d / "out.log").open("ab") as f:
            while True:
                chunk = child.stdout.read1(8192) if hasattr(child.stdout, "read1") else child.stdout.read(8192)
                if not chunk:
                    break
                room = MAX_OUT_BYTES - written[0]
                if room <= 0:
                    (d / "truncated").write_text("1")
                    continue                              # keep draining so the child never blocks
                if len(chunk) > room:
                    chunk = chunk[:room]
                    (d / "truncated").write_text("1")
                f.write(chunk)
                f.flush()
                written[0] += len(chunk)

    threading.Thread(target=pump, daemon=True).start()
    fed = [0]

    def feed() -> None:
        while child.poll() is None:
            try:
                data = b""
                if (d / "stdin.in").exists():           # appears with the first executor_proc_send
                    with (d / "stdin.in").open("rb") as f:
                        f.seek(fed[0])
                        data = f.read()
                if data:
                    child.stdin.write(data)
                    child.stdin.flush()
                    fed[0] += len(data)
            except (OSError, ValueError):
                return                                   # child closed its stdin
            time.sleep(0.2)

    if meta.get("interactive"):
        threading.Thread(target=feed, daemon=True).start()
    reason = "finished"
    stop_at = None
    while True:
        code = child.poll()
        if code is not None:
            break
        try:
            deadline = float((d / "deadline").read_text().strip())
        except (OSError, ValueError):
            deadline = meta.get("deadline", _now())
        if stop_at is None and (d / "stop.req").exists():
            reason, stop_at = "stopped", _now()
            try:
                if child.stdin:
                    child.stdin.close()         # soft: EOF lets a REPL / reader end by itself; then the tree is killed
            except OSError:
                pass
        elif stop_at is None and _now() > deadline:
            reason, stop_at = "ttl expired", _now() - SOFT_STOP_S      # no soft phase for expiry
        if stop_at is not None and _now() - stop_at >= SOFT_STOP_S:
            _kill_tree(child.pid)
            try:
                code = child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                code = None
            break
        time.sleep(0.3)
    time.sleep(0.5)  # let the pump drain the last output
    _jwrite(d / "exit.json", {"exit": code, "reason": reason, "ended": _now()})
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run":
        sys.exit(run_runner(Path(sys.argv[2])))
    print(json.dumps(proc_list(), ensure_ascii=False, indent=1))
