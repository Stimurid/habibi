"""Read Codex quota through its app-server without a model turn."""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import ctypes
from datetime import datetime, timezone
from pathlib import Path

from aorus_llm import collectors

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_SUSPENDED = getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)


class CodexUsageError(RuntimeError):
    """Safe, classified app-server failure; never carries credentials or response bodies."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _usage_error(error: object) -> CodexUsageError:
    text = str((error or {}).get("message") if isinstance(error, dict) else error or "")
    lowered = text.lower()
    if "token_expired" in lowered or "token is expired" in lowered or "401 unauthorized" in lowered:
        return CodexUsageError("AUTH_EXPIRED", "Codex ChatGPT sign-in expired")
    if "not logged in" in lowered or "authentication" in lowered or "unauthorized" in lowered:
        return CodexUsageError("NOT_AUTHENTICATED", "Codex ChatGPT sign-in unavailable")
    return CodexUsageError("USAGE_READ_FAILED", "Codex app-server rejected usage read")


def _resume_primary_thread(pid: int) -> None:
    """Resume a newly created Windows process after it enters its Job Object."""
    from ctypes import wintypes

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32OwnerProcessID == pid:
                thread = kernel.OpenThread(0x0002, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                if not thread:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if kernel.ResumeThread(thread) == 0xFFFFFFFF:
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    kernel.CloseHandle(thread)
                return
            found = kernel.Thread32Next(snapshot, ctypes.byref(entry))
        raise OSError(f"suspended Codex launcher thread not found for PID {pid}")
    finally:
        kernel.CloseHandle(snapshot)


class _WindowsJob:
    """Own the launcher and descendants until close, even if taskkill stalls."""

    def __init__(self, proc):
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel = kernel
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = EXTENDED_LIMIT()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel.AssignProcessToJobObject(self._handle, int(proc._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.close()
            raise

    def close(self):
        if self._handle:
            if not self._kernel.CloseHandle(self._handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self._handle = None


def home_for(key: str) -> Path:
    if key == "codex":
        return collectors.CODEX_SESSIONS.parent
    if key == "codex2":
        return collectors.CODEX2_SESSIONS.parent
    raise ValueError("unknown Codex account")


def read(key: str, timeout: float = 20) -> tuple[dict, str]:
    """Quota snapshot; an expired access token is refreshed by the CLI once and the read repeated.

    `account/rateLimits/read` answers 401 token_expired without refreshing by itself (2026-12-23, Codex 2: the panel
    said "sign-in expired" while an ordinary `codex exec` in the same home refreshed and worked).
    """
    try:
        return _read_once(key, timeout, refresh=False)
    except CodexUsageError as exc:
        if exc.code != "AUTH_EXPIRED":
            raise
        expired = exc
    try:
        return _read_once(key, timeout, refresh=True)
    except (CodexUsageError, TimeoutError):
        raise expired from None  # the refresh did not help: the owner has to sign in again


def _read_once(key: str, timeout: float, refresh: bool) -> tuple[dict, str]:
    """Return a quota snapshot and the UTC receipt time of the CLI response.

    The protocol has no provider timestamp. Receipt time is the measurement
    time, never the timestamp of an older session log. Credentials stay in CLI.
    """
    home = home_for(key)
    if not home.is_dir():
        raise FileNotFoundError("Codex home unavailable")
    exe = shutil.which("codex.cmd" if os.name == "nt" else "codex")
    if not exe:
        raise FileNotFoundError("Codex CLI unavailable")
    proc = subprocess.Popen([exe, "app-server", "--stdio"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, encoding="utf-8", bufsize=1,
                            env={**os.environ, "CODEX_HOME": str(home)},
                            creationflags=NO_WINDOW | (CREATE_SUSPENDED if os.name == "nt" else 0))
    job = None
    refreshed = threading.Event()
    replies: queue.Queue[tuple[dict, str]] = queue.Queue()

    def receive() -> None:
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == 3:
                refreshed.set()
                continue
            if isinstance(msg, dict) and msg.get("id") == 2:
                replies.put((msg, datetime.now(timezone.utc).isoformat(timespec="seconds")))
                return
        refreshed.set()  # EOF: never leave the sender waiting
        replies.put(({"error": "no usage response"}, datetime.now(timezone.utc).isoformat(timespec="seconds")))

    try:
        if os.name == "nt":
            # The .cmd launcher cannot start a descendant while suspended.
            job = _WindowsJob(proc)
            _resume_primary_thread(proc.pid)
        threading.Thread(target=receive, daemon=True).start()
        for message in (
            {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "aiye-limits-reader", "version": "1"}}},
            {"method": "initialized", "params": {}},
            *([{"id": 3, "method": "account/read", "params": {"refreshToken": True}}] if refresh else []),
            {"id": 2, "method": "account/rateLimits/read", "params": {"excludeResetCreditDetails": True}},
        ):
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
            if message.get("id") == 3 and not refreshed.wait(timeout):
                raise TimeoutError("Codex app-server token refresh timed out")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                msg, arrived = replies.get(timeout=min(.2, max(.01, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if "error" in msg:
                raise _usage_error(msg.get("error"))
            result = msg.get("result")
            if not isinstance(result, dict):
                raise ValueError("Codex app-server returned no usage snapshot")
            return result, arrived
        raise TimeoutError("Codex app-server usage read timed out")
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        if job is not None:
            try:
                job.close()  # KILL_ON_JOB_CLOSE terminates the child tree.
            except OSError:
                pass  # Continue with tree kill and wait even if CloseHandle fails.
        if proc.poll() is None:
            if os.name == "nt":
                # A .cmd launcher may have a child app-server. Retry the tree
                # kill once if taskkill itself stalls; cleanup must never hide
                # a received quota response or the original probe error.
                for _ in range(2):
                    try:
                        killed = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                timeout=5, creationflags=NO_WINDOW)
                        if killed.returncode == 0:
                            break
                    except (subprocess.TimeoutExpired, OSError):
                        pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def windows(response: dict) -> list[tuple[int, float, str]]:
    """Extract the ordinary Codex quota, never credits or another bucket."""
    buckets = response.get("rateLimitsByLimitId") or {}
    snapshot = buckets.get("codex") if isinstance(buckets, dict) else None
    if snapshot is None:
        snapshot = response.get("rateLimits")
        if isinstance(buckets, dict) and buckets:
            raise ValueError("Codex bucket absent from multi-bucket response")
    if not isinstance(snapshot, dict):
        raise ValueError("Codex quota missing")
    out = []
    for name in ("primary", "secondary"):
        item = snapshot.get(name)
        if item is None:
            continue
        if not isinstance(item, dict):
            raise ValueError("Codex quota window malformed")
        minutes, used, reset = item.get("windowDurationMins"), item.get("usedPercent"), item.get("resetsAt")
        if (type(minutes) is not int or minutes <= 0 or type(used) is not int
                or not 0 <= used <= 150 or type(reset) is not int or reset <= 0):
            raise ValueError("Codex quota window incomplete")
        out.append((minutes, used / 100, datetime.fromtimestamp(reset, timezone.utc).isoformat(timespec="seconds")))
    if {minutes for minutes, _, _ in out} not in ({10080}, {300, 10080}):
        raise ValueError("Codex quota requires a weekly window and at most one 5h window")
    return out
