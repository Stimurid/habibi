"""Detached worker of one host_exec call.

The ChatGPT facade (mcp_remote.py) runs every hub call in a short-lived process (remote_dispatch.py). A host_exec that is
still running when that process answers RUNNING used to die with it (a daemon thread), so its result was never written and
the chat saw STARTED_NO_RESULT / LOST (2026-12-18). The command now runs here, in a process of its own that outlives the
caller, runs `_exec` with the hub's deadline and always writes the terminal receipt (audit record + <call_id>.done marker).

usage: python host_exec_worker.py <spec.json>   spec = {call_id, host, command, timeout_s, t0, max_out}
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def job_info() -> dict:
    """Is this process inside a Windows job object, and may it outlive it? kill_on_close: closing the job's last handle kills
    every process in it; breakaway_ok: a child may leave it. Read-only (queries the caller's own job). {} off Windows."""
    if os.name != "nt":
        return {}
    try:
        import ctypes
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentProcess.restype = w.HANDLE
        k.IsProcessInJob.argtypes = (w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL))
        k.QueryInformationJobObject.argtypes = (w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD))
        inside = w.BOOL()
        if not k.IsProcessInJob(k.GetCurrentProcess(), None, ctypes.byref(inside)):
            return {"error": ctypes.get_last_error()}
        if not inside.value:
            return {"in_job": False}

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]
        info = EXTENDED()
        if not k.QueryInformationJobObject(None, 9, ctypes.byref(info), ctypes.sizeof(info), None):
            return {"in_job": True, "error": ctypes.get_last_error()}
        f = info.Basic.LimitFlags
        return {"in_job": True, "flags": hex(f), "kill_on_close": bool(f & 0x2000),
                "breakaway_ok": bool(f & 0x800), "silent_breakaway": bool(f & 0x1000)}
    except Exception as e:  # noqa: BLE001 - diagnostics only, never in the way of the command
        return {"error": f"{type(e).__name__}: {e}"}


def run(spec_path: Path) -> int:
    import host_relay_hub_tools as H
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("audit"):
        H.AUDIT_PATH = Path(spec["audit"])   # the caller's audit, also when this process did not inherit its environment
    call_id, host, command, t = spec["call_id"], spec["host"], spec["command"], int(spec["timeout_s"])
    job = job_info()
    H._audit({"host": host, "op": "exec_worker", "call_id": call_id, "pid": os.getpid(), "job": job})
    c, o = 70, "hub error: host_exec worker died before producing a result"
    try:
        h = H._host(host)
        if not h:
            c, o = 70, f"hub error: unknown host {host!r}"
        else:
            c, o = H._exec(h, command, t, int(spec.get("max_out") or H.FULL_MAX_OUT))
    except BaseException as e:  # noqa: BLE001
        c, o = 70, f"hub error: {type(e).__name__}: {e}"
    finally:
        # keep the long tail: the caller was normally already told RUNNING
        H._audit({"host": host, "op": "exec", "call_id": call_id, "cmd": command[:300], "code": c, "bytes": len(o),
                  "s": round(time.time() - float(spec["t0"]), 1), "tail": o[-H.LATE_TAIL:], "worker": True, "job": job})
        try:
            spec_path.with_suffix(".done").write_text(json.dumps({"code": c, "output": o}), encoding="utf-8")
        except OSError:
            pass
        try:
            spec_path.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1])))
