"""Warm dispatcher for the ChatGPT facade: keeps `mcp_server` imported so a hub_call does not pay ~2 s of Python start + import.

Before (2026-12-18): mcp_remote.py spawned remote_dispatch.py for EVERY call; the fresh process imported mcp_server (1.5-1.8 s)
and p99 of host_exec reached the chat's ~45 s cut. Now:

* the supervisor (executor.py) starts a small pool of long-lived worker processes (`warm_dispatch.py --slot N`), each importing
  mcp_server once and listening on 127.0.0.1 (random port, random token, both in <root>/warm/slot-N.json, owner-only file);
* remote_dispatch.py is the thin client: it asks a worker, and if nothing answers (no worker, all busy, code changed,
  auth failure) it falls back to the old behaviour (runs the tool in its own fresh process);
* a worker handles ONE call at a time (process environment carries the caller identity and the dispatch clock, so calls are
  never mixed inside one process); concurrent chats use different slots.

Safety rules kept from the old path:
* the code on disk stays authoritative: a worker whose loaded modules changed on disk declines the call (client falls back
  to a fresh process) and restarts itself; the supervisor also restarts the pool on `executor.py restart`;
* a request that a worker has ACCEPTED is never re-run elsewhere (a host_exec could run twice): lost connection after
  acceptance gives status UNCERTAIN, a call longer than CALL_TIMEOUT gives the same timeout answer as the old path and
  the worker is killed and restarted by its own watchdog (the old path killed its subprocess);
* long host_exec still goes to the detached host_exec_worker.py (AIYE_HOST_EXEC_DETACH=1), as before.

Frames: 4-byte big-endian length + JSON (ASCII). Ops: run, ping, shutdown.
"""
from __future__ import annotations

import contextlib
import json
import os
import random
import socket
import struct
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CALL_TIMEOUT = 110            # same as mcp_remote.CALL_TIMEOUT: the chat cuts a call at ~45 s anyway
WATCHDOG_EXTRA_S = 5          # a worker still busy this long after CALL_TIMEOUT is hung: it kills itself
HANDSHAKE_TIMEOUT = 3.0
CONNECT_TIMEOUT = 0.5
MAX_FRAME = 64 * 1024 * 1024
SLOTS = int(os.environ.get("AIYE_WARM_SLOTS") or 5)   # 2026-12-20: 3 was the observed peak concurrency; a 4th call fell to a fresh process
MAX_AGE_S = 24 * 3600         # idle worker older than this (+ jitter) restarts (was 30 min, owner 2026-12-26: a changed source already restarts it via CODE_CHECK_EVERY_S)
PING_EVERY_S = 20
CODE_CHECK_EVERY_S = 2.0
DEFAULT_PYTHON = Path(r"C:\AI\llm\.venv\Scripts\python.exe")   # the facade's runtime (mcp, mcp_server deps)
NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # subprocess.CREATE_NO_WINDOW; subprocess itself is imported lazily (client start-up is on every call)
CALLER_ENV = ("AIYE_CALLER_PROJECT", "AIYE_CALLER_LABEL", "AIYE_CALLER_CHAT", "AIYE_CALLER_CHANNEL", "AIYE_CALLER_SESSIONHASH")


# --------------------------------------------------------------------------- framing / files

def send_frame(sock: socket.socket, obj: object) -> None:
    data = json.dumps(obj, ensure_ascii=True, default=str).encode("ascii")
    sock.sendall(struct.pack(">I", len(data)) + data)


def _read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(1 << 20, n - len(buf)))
        if not chunk:
            raise EOFError("connection closed")
        buf += chunk
    return bytes(buf)


def recv_frame(sock: socket.socket) -> dict:
    (n,) = struct.unpack(">I", _read_exact(sock, 4))
    if n > MAX_FRAME:
        raise ValueError("frame too large")
    obj = json.loads(_read_exact(sock, n).decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("frame is not an object")
    return obj


def warm_dir(root: Path) -> Path:
    return Path(root) / "warm"


def slot_path(root: Path, slot: int) -> Path:
    return warm_dir(root) / f"slot-{slot}.json"


def read_slot(root: Path, slot: int) -> dict | None:
    try:
        d = json.loads(slot_path(root, slot).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and d.get("port") and d.get("token") else None
    except (OSError, ValueError):
        return None


def _owner_only(path: Path) -> None:
    """Best effort: only the current Windows user may read the token file."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    user = os.environ.get("USERNAME")
    if user:
        import subprocess
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"], capture_output=True,
                       creationflags=NO_WINDOW, timeout=15)


def write_slot(root: Path, slot: int, info: dict) -> None:
    warm_dir(root).mkdir(parents=True, exist_ok=True)
    final = slot_path(root, slot)
    tmp = final.with_name(f"{final.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(info), encoding="utf-8")
    with contextlib.suppress(Exception):
        _owner_only(tmp)
    os.replace(tmp, final)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- client

def _talk(info: dict, req: dict, timeout: float) -> dict | None:
    """One request/one reply to a worker's accept thread (ping/shutdown). None when nothing answered."""
    try:
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=CONNECT_TIMEOUT) as s:
            s.settimeout(timeout)
            send_frame(s, {**req, "token": info["token"]})
            return recv_frame(s)
    except (OSError, EOFError, ValueError):
        return None


def ping(info: dict) -> dict | None:
    return _talk(info, {"op": "ping"}, HANDSHAKE_TIMEOUT)


def call(root: Path, cmd: dict, t0: float) -> dict | None:
    """Run `cmd` ({op: call|catalog, ...}) in a warm worker. Returns the facade answer, or None when NOTHING was started
    and the caller must run the old fresh-process path. Once a worker accepted the request it is never run twice."""
    order = list(range(SLOTS))
    random.shuffle(order)                         # spread concurrent chats over the slots
    for slot in order:
        info = read_slot(root, slot)
        if not info:
            continue
        try:
            s = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=CONNECT_TIMEOUT)
        except OSError:
            continue
        try:
            s.settimeout(HANDSHAKE_TIMEOUT)
            send_frame(s, {"op": "run", "token": info["token"], "t0": t0, "cmd": cmd})
            ack = recv_frame(s)
        except (OSError, EOFError, ValueError):
            s.close()
            continue
        if ack.get("state") != "ACCEPTED":        # BUSY / STALE / DENIED: nothing ran
            s.close()
            continue
        try:
            import answer_budget          # 2026-12-20: the facade answers by itself at the budget (8 s receipts / 14 s others); the worker goes on
            budget = answer_budget.budget_s(cmd)
            s.settimeout(max(1.0, min(CALL_TIMEOUT, budget) - (time.time() - t0)))
            return recv_frame(s)["out"]
        except socket.timeout:
            if time.time() - t0 < CALL_TIMEOUT - 1:
                return answer_budget.late_answer(cmd, time.time() - t0)
            return {"ok": False, "error": f"hub call exceeded {CALL_TIMEOUT}s; use executor_status/report to follow long jobs"}
        except (OSError, EOFError, ValueError, KeyError):
            return {"ok": False, "error": "warm hub worker was lost while running this call", "status": "UNCERTAIN",
                    "next": "the call may have run: read its receipt (executor_host_exec_recent / executor_status) before repeating it"}
        finally:
            s.close()
    return None


# --------------------------------------------------------------------------- worker

def _module_files() -> dict[str, int]:
    """mtime of every loaded module that lives next to this file (plus this file and remote_dispatch.py)."""
    out: dict[str, int] = {}
    here = str(HERE)
    paths = {str(HERE / "warm_dispatch.py"), str(HERE / "remote_dispatch.py")}
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if f and str(f).startswith(here) and str(f).endswith(".py"):
            paths.add(str(f))
    for p in paths:
        try:
            out[p] = os.stat(p).st_mtime_ns
        except OSError:
            out[p] = -1
    return out


class Worker:
    def __init__(self, root: Path, slot: int, parent_pid: int = 0, run_id: str = "") -> None:
        import secrets
        import threading
        self.root, self.slot, self.parent_pid, self.run_id = Path(root), slot, parent_pid, run_id
        self.token = secrets.token_hex(24)
        self.lock = threading.Lock()
        self.busy = False
        self.busy_since = 0.0
        self.calls = 0
        self.started = time.time()
        self.max_age = MAX_AGE_S * random.uniform(0.9, 1.1)
        self.shutdown = threading.Event()
        self.pending: list[tuple[socket.socket, dict]] = []
        self.wake = threading.Event()
        self.baseline: dict[str, int] = {}
        self.listener: socket.socket | None = None

    # -- code freshness
    def stale(self) -> bool:
        now = _module_files()
        for p, m in self.baseline.items():
            if now.get(p, -1) != m:
                return True
        return False

    # -- network side
    def _handle_conn(self, conn: socket.socket) -> None:
        import hmac
        import threading  # noqa: F401
        keep = False
        try:
            conn.settimeout(HANDSHAKE_TIMEOUT)
            req = recv_frame(conn)
            if not hmac.compare_digest(str(req.get("token") or ""), self.token):
                send_frame(conn, {"state": "DENIED"})
                return
            op = req.get("op")
            if op == "ping":
                send_frame(conn, {"state": "PONG", "busy": self.busy, "calls": self.calls, "pid": os.getpid(),
                                  "age_s": round(time.time() - self.started, 1), "slot": self.slot})
            elif op == "shutdown":
                send_frame(conn, {"state": "BYE"})
                self.shutdown.set()
                self.wake.set()
            elif op == "run":
                with self.lock:
                    if self.shutdown.is_set() or self.busy:
                        verdict = "BUSY"
                    elif self.stale():
                        verdict = "STALE"
                        self.shutdown.set()
                    else:
                        verdict = "ACCEPTED"
                        self.busy, self.busy_since = True, time.time()
                if verdict != "ACCEPTED":
                    send_frame(conn, {"state": verdict})
                    self.wake.set()
                    return
                try:
                    send_frame(conn, {"state": "ACCEPTED"})
                except OSError:
                    with self.lock:
                        self.busy = False
                    return
                conn.settimeout(None)
                self.pending.append((conn, req))
                keep = True
                self.wake.set()
            else:
                send_frame(conn, {"state": "BAD_OP"})
        except (OSError, EOFError, ValueError):
            pass
        finally:
            if not keep:
                with contextlib.suppress(OSError):
                    conn.close()

    def _accept_loop(self) -> None:
        import threading
        assert self.listener is not None
        while not self.shutdown.is_set():
            try:
                conn, _addr = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _watchdog(self) -> None:
        while True:
            time.sleep(2)
            if self.busy and time.time() - self.busy_since > CALL_TIMEOUT + WATCHDOG_EXTRA_S:
                os._exit(75)                       # hung call: the old path killed its subprocess, we kill ourselves

    # -- execution side
    def _execute(self, req: dict) -> dict:
        import remote_dispatch as rd
        cmd = req.get("cmd") if isinstance(req.get("cmd"), dict) else {}
        t0 = float(req.get("t0") or time.time())
        for k in CALLER_ENV:
            os.environ.pop(k, None)               # a previous chat's identity must not leak into this call
        os.environ["AIYE_HOST_EXEC_DETACH"] = "1"
        os.environ["AIYE_DISPATCH_T0"] = str(t0)
        started = sys.modules.get("host_relay_hub_tools")
        if started is not None:
            started.LAST_CALL_ID = ""
        try:
            out = rd.execute(cmd, self.mod)
        except BaseException as exc:  # noqa: BLE001 - never lose the connection without an answer
            out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        rd.log_call(cmd, out, t0, warm=True)
        return out

    def serve(self) -> int:
        import threading
        import remote_dispatch as rd              # noqa: F401 - loaded before the baseline
        import mcp_server as m
        m.SOURCE = "chatgpt_facade"
        m.CLIENT = "CHATGPT"
        self.mod = m
        self.baseline = _module_files()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(8)
        self.listener = s
        write_slot(self.root, self.slot, {"port": s.getsockname()[1], "token": self.token, "pid": os.getpid(),
                                          "started": self.started, "ready": time.time(), "run_id": self.run_id})
        threading.Thread(target=self._accept_loop, daemon=True).start()
        threading.Thread(target=self._watchdog, daemon=True).start()
        last_check = 0.0
        while True:
            self.wake.wait(1.0)
            self.wake.clear()
            while self.pending:
                conn, req = self.pending.pop(0)
                out = None
                try:
                    out = self._execute(req)
                finally:
                    self.calls += 1
                    self.baseline.update({p: mt for p, mt in _module_files().items() if p not in self.baseline})
                    with self.lock:
                        self.busy = False          # free BEFORE the reply: the client's next call may follow at once
                    try:
                        if out is not None:
                            send_frame(conn, {"out": out})
                    except OSError:
                        pass                       # the client gave up (its own timeout); the receipt lives in the hub
                    finally:
                        with contextlib.suppress(OSError):
                            conn.close()
            if self.shutdown.is_set():
                break
            now = time.time()
            if now - last_check >= CODE_CHECK_EVERY_S:
                last_check = now
                if self.stale() or now - self.started > self.max_age:
                    break
                if self.parent_pid and not pid_alive(self.parent_pid):
                    break
        self.close()
        return 0

    def close(self) -> None:
        self.shutdown.set()
        try:
            cur = read_slot(self.root, self.slot)
            if cur and cur.get("pid") == os.getpid():
                slot_path(self.root, self.slot).unlink(missing_ok=True)   # a successor generation may own the file already
        except OSError:
            pass
        if self.listener is not None:
            with contextlib.suppress(OSError):
                self.listener.close()


# --------------------------------------------------------------------------- supervisor side

def worker_python() -> str:
    env = os.environ.get("AIYE_WARM_PYTHON") or os.environ.get("AIYE_HUB_PYTHON")
    if env and Path(env).is_file():
        return env
    return str(DEFAULT_PYTHON) if DEFAULT_PYTHON.is_file() else sys.executable


class Pool:
    def __init__(self, root: Path, stop: threading.Event, event, slots: int = SLOTS, python: str | None = None) -> None:
        self.root, self.stop, self.event, self.slots = Path(root), stop, event, slots
        self.python = python or worker_python()
        self.procs: dict[int, subprocess.Popen] = {}   # the launcher process (a venv python.exe starts the real interpreter as its child)
        self.run_ids: dict[int, str] = {}
        self.started_at: dict[int, float] = {}
        self.fails: dict[int, int] = {}
        self.retry_at: dict[int, float] = {}
        self.ping_fail: dict[int, int] = {}
        self.last_ping: dict[int, float] = {}
        self.closed = False

    def _spawn(self, slot: int) -> None:
        import secrets
        import subprocess
        old = read_slot(self.root, slot)
        if old:                                    # an earlier generation (old supervisor draining): let it finish and leave
            _talk(old, {"op": "shutdown"}, HANDSHAKE_TIMEOUT)
        self.run_ids[slot] = secrets.token_hex(6)
        (self.root / "logs").mkdir(parents=True, exist_ok=True)
        log = (self.root / "logs" / f"warm-{slot}.log").open("ab")
        try:
            self.procs[slot] = subprocess.Popen(
                [self.python, str(HERE / "warm_dispatch.py"), "--root", str(self.root), "--slot", str(slot),
                 "--parent", str(os.getpid()), "--run-id", self.run_ids[slot]],
                cwd=str(HERE), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0), close_fds=True)
        finally:
            log.close()
        self.started_at[slot] = time.time()
        self.ping_fail[slot] = 0
        self.last_ping[slot] = time.time()

    def _mine(self, slot: int) -> dict | None:
        """The slot file of the worker THIS pool started (matched by run id, not pid: the launcher's pid is not the worker's)."""
        info = read_slot(self.root, slot)
        return info if info and info.get("run_id") == self.run_ids.get(slot) else None

    def _kill(self, slot: int) -> None:
        info = self._mine(slot)
        if info and info.get("pid"):
            with contextlib.suppress(OSError):
                os.kill(int(info["pid"]), __import__("signal").SIGTERM)    # Windows: TerminateProcess of the real worker
        p = self.procs.get(slot)
        if p is not None and p.poll() is None:
            p.kill()

    def tick(self) -> None:
        now = time.time()
        for slot in range(self.slots):
            p = self.procs.get(slot)
            if p is None or p.poll() is not None:
                if p is not None:
                    lived = now - self.started_at.get(slot, now)
                    self.fails[slot] = self.fails.get(slot, 0) + 1 if lived < 30 else 0
                    self.retry_at[slot] = now + min(60.0, 2.0 ** self.fails[slot]) if self.fails[slot] else now
                    if self.fails[slot] or p.returncode not in (0, None):
                        self.event("WARM_WORKER_EXITED", slot=slot, code=p.returncode, lived_s=round(lived, 1))
                    self.procs.pop(slot, None)
                if now >= self.retry_at.get(slot, 0):
                    self._spawn(slot)
                continue
            info = self._mine(slot)
            if not info:
                if now - self.started_at[slot] > 90:        # never became ready: hung import
                    self.event("WARM_WORKER_NOT_READY", slot=slot)
                    self._kill(slot)
                continue
            if now - self.last_ping.get(slot, 0) >= PING_EVERY_S:
                self.last_ping[slot] = now
                if ping(info) is None:
                    self.ping_fail[slot] = self.ping_fail.get(slot, 0) + 1
                    if self.ping_fail[slot] >= 3:
                        self.event("WARM_WORKER_UNRESPONSIVE", slot=slot, pid=p.pid)
                        self._kill(slot)
                else:
                    self.ping_fail[slot] = 0

    def shutdown(self, wait_s: float = 30.0) -> None:
        import subprocess
        if self.closed:
            return
        self.closed = True
        for slot, p in list(self.procs.items()):
            info = self._mine(slot)
            if info:
                _talk(info, {"op": "shutdown"}, HANDSHAKE_TIMEOUT)
        deadline = time.time() + wait_s
        for slot, p in list(self.procs.items()):
            try:
                p.wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                self._kill(slot)

    def run(self) -> None:
        try:
            while not self.stop.is_set():
                try:
                    self.tick()
                except Exception as exc:  # noqa: BLE001 - the pool must outlive any single failure
                    self.event("WARM_POOL_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
                self.stop.wait(3.0)
        finally:
            self.shutdown()


def start(root: Path, stop: threading.Event, event) -> Pool | None:
    """Called by the supervisor. AIYE_WARM_SLOTS=0 disables the pool (clients then use the fresh-process path)."""
    if SLOTS <= 0 or os.environ.get("AIYE_WARM_DISABLE") == "1":
        return None
    import atexit
    import threading
    pool = Pool(root, stop, event)
    atexit.register(pool.shutdown)
    threading.Thread(target=pool.run, name="warm-dispatch", daemon=True).start()
    return pool


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--slot", type=int, required=True)
    ap.add_argument("--parent", type=int, default=0)
    ap.add_argument("--run-id", default="")
    a = ap.parse_args(argv)
    sys.path.insert(0, str(HERE))
    return Worker(Path(a.root), a.slot, a.parent, a.run_id).serve()


if __name__ == "__main__":
    raise SystemExit(main())
