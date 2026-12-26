"""Safe transport for a real UIA read of an adapter-owned disposable window."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

PROBE_SCRIPT = Path(__file__).with_name("uia_owned_window_probe.ps1")
ENABLE_ENV = "AIYE_OWNED_UIA_PROBE_ENABLED"


def _blocked(code: str, detail: str) -> dict[str, Any]:
    return {"status": "BLOCKED", "provenance": "real_windows_uia", "synthetic": False,
            "error": {"code": code, "detail": detail}}


def enabled() -> bool:
    return os.environ.get(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def probe(timeout_seconds: int = 15) -> dict[str, Any]:
    """Read UIA under one newly-created window handle; never inspect the desktop."""
    if not enabled():
        return _blocked("CAPABILITY_DISABLED", f"set {ENABLE_ENV}=1 only for a bounded test process")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
        return _blocked("INVALID_TIMEOUT", "timeout_seconds must be an integer between 1 and 30")
    if timeout_seconds < 1 or timeout_seconds > 30:
        return _blocked("INVALID_TIMEOUT", "timeout_seconds must be between 1 and 30")
    if not PROBE_SCRIPT.is_file():
        return _blocked("PROBE_SCRIPT_MISSING", str(PROBE_SCRIPT))

    started = time.perf_counter()
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-STA",
             "-ExecutionPolicy", "Bypass", "-File", str(PROBE_SCRIPT)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_seconds, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return _blocked("PROBE_TIMEOUT", f"probe exceeded {timeout_seconds}s and was terminated")
    except OSError as exc:
        return _blocked("PROBE_LAUNCH_FAILED", str(exc))

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    output = completed.stdout.strip()
    if not output:
        return _blocked("EMPTY_PROBE_OUTPUT", completed.stderr.strip() or f"exit={completed.returncode}")
    try:
        result = json.loads(output.splitlines()[-1])
    except json.JSONDecodeError as exc:
        return _blocked("INVALID_PROBE_JSON", f"{exc}; exit={completed.returncode}")
    if completed.returncode != 0 and result.get("status") != "BLOCKED":
        return _blocked("PROBE_EXIT_FAILED", f"exit={completed.returncode}")
    result["adapter_elapsed_ms"] = elapsed_ms
    result["process_cleanup"] = "completed_and_reaped"
    result["capability_enabled_by"] = ENABLE_ENV
    return result
