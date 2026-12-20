"""Process identity helpers: (pid, creation time) pairs defeat PID reuse. Windows via ctypes, /proc elsewhere."""
from __future__ import annotations

import os
import sys

IS_WIN = sys.platform == "win32"

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]

    class _PE32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    for _fn in (_k32.Process32FirstW, _k32.Process32NextW):
        _fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PE32)]
        _fn.restype = wintypes.BOOL

    _QUERY_LIMITED = 0x1000
    _STILL_ACTIVE = 259
    _ACCESS_DENIED = 5


def create_time(pid: int) -> int | None:
    """Creation time of a LIVE process as an opaque int, or None if there is no such live process."""
    if pid <= 0:
        return None
    if IS_WIN:
        h = _k32.OpenProcess(_QUERY_LIMITED, False, pid)
        if not h:
            # access denied means it exists but is not ours; identity unknown -> 0
            return 0 if ctypes.get_last_error() == _ACCESS_DENIED else None
        try:
            code = wintypes.DWORD()
            if _k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != _STILL_ACTIVE:
                return None
            c, e, k, u = (wintypes.FILETIME() for _ in range(4))
            if not _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                return None
            return (c.dwHighDateTime << 32) | c.dwLowDateTime
        finally:
            _k32.CloseHandle(h)
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return int(f.read().rsplit(b") ", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def is_same_process(pid: int, ctime: int | None) -> bool:
    cur = create_time(pid)
    return cur is not None and (ctime is None or ctime == 0 or cur == ctime)


def snapshot() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, exe base name lowercase). Windows only; {} elsewhere."""
    out: dict[int, tuple[int, str]] = {}
    if not IS_WIN:
        return out
    h = _k32.CreateToolhelp32Snapshot(0x2, 0)
    if h in (None, wintypes.HANDLE(-1).value):
        return out
    try:
        pe = _PE32()
        pe.dwSize = ctypes.sizeof(_PE32)
        ok = _k32.Process32FirstW(h, ctypes.byref(pe))
        while ok:
            out[pe.th32ProcessID] = (pe.th32ParentProcessID, pe.szExeFile.lower())
            ok = _k32.Process32NextW(h, ctypes.byref(pe))
    finally:
        _k32.CloseHandle(h)
    return out


DEFAULT_OWNER_NAMES = ("claude.exe", "codex.exe", "claude", "codex", "cursor.exe", "code.exe")


def find_owner(start_pid: int | None = None, names=DEFAULT_OWNER_NAMES):
    """Walk up from start_pid to the agent process (claude/codex). Falls back to the direct parent.

    Walking matters because a venv python.exe launcher or cmd.exe may sit between the agent and us.
    Returns (pid, ctime, name) or None.
    """
    start_pid = start_pid or os.getpid()
    snap = snapshot()
    if not snap:
        ppid = os.getppid()
        ct = create_time(ppid)
        return (ppid, ct, "") if ct is not None else None
    direct = snap.get(start_pid, (0, ""))[0]
    cur, seen = direct, set()
    while cur and cur not in seen and cur in snap:
        seen.add(cur)
        ppid, exe = snap[cur]
        if exe in names:
            ct = create_time(cur)
            return (cur, ct, exe) if ct is not None else None
        cur = ppid
    ct = create_time(direct)
    return (direct, ct, snap.get(direct, (0, ""))[1]) if ct is not None else None


def kill_verified(pid: int, ctime: int | None) -> bool:
    """Kill pid only if its creation time still matches (never a reused PID). Used by `clean --apply` on our own records."""
    if not is_same_process(pid, ctime):
        return False
    import subprocess
    r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True) if IS_WIN else None
    if r is None:
        import signal
        os.kill(pid, signal.SIGKILL)
        return True
    return r.returncode == 0
