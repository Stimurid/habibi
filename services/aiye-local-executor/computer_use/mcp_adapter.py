"""MCP contract for real UIA actions on one disposable owned window only.

There is deliberately no API accepting a PID or HWND: each invocation creates
its own one-time capability and child, and the child derives the only permitted
handle from the WPF instance it created.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

ROOT = Path(__file__).resolve().parent
PROBE_SCRIPT = ROOT / "uia_owned_window_action.ps1"
ACTION_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

mcp = MCPServer(
    "computer-use-owned-uia",
    instructions=(
        "Real UIA actions only in a newly-created, disposable, adapter-owned "
        "WPF child. No arbitrary PID/HWND action surface exists."
    ),
)


def _blocked(code: str, detail: str) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "provenance": "real_windows_uia_action",
        "synthetic": False,
        "error": {"code": code, "detail": detail},
    }


def _kill_owned_subtree(pid: int) -> None:
    """Kill only the exact process we launched and any children it owns."""
    subprocess.run(
        ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
        capture_output=True,
        timeout=5,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _run_probe(timeout_seconds: int, test_case: str = "action") -> dict[str, Any]:
    if timeout_seconds < 1 or timeout_seconds > 30:
        return _blocked("INVALID_TIMEOUT", "timeout_seconds must be between 1 and 30")
    if test_case not in {"action", "cross_pid", "invalid_hwnd"}:
        return _blocked("INVALID_TEST_CASE", "test_case is not permitted")
    if not PROBE_SCRIPT.is_file():
        return _blocked("PROBE_SCRIPT_MISSING", str(PROBE_SCRIPT))

    capability = uuid.uuid4().hex
    started = time.perf_counter()
    process: subprocess.Popen[str] | None = None
    try:
        process = subprocess.Popen(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-STA", "-ExecutionPolicy", "Bypass", "-File", str(PROBE_SCRIPT),
                "-Capability", capability, "-TestCase", test_case,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=(
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            ),
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            _kill_owned_subtree(process.pid)
            process.wait(timeout=5)
            return _blocked("PROBE_TIMEOUT", f"owned subtree exceeded {timeout_seconds}s and was killed")
    except OSError as exc:
        if process is not None and process.poll() is None:
            _kill_owned_subtree(process.pid)
        return _blocked("PROBE_LAUNCH_FAILED", str(exc))

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    output = stdout.strip()
    if not output:
        return _blocked("EMPTY_PROBE_OUTPUT", stderr.strip() or f"exit={process.returncode}")
    try:
        result = json.loads(output.splitlines()[-1])
    except json.JSONDecodeError as exc:
        return _blocked("INVALID_PROBE_JSON", f"{exc}; exit={process.returncode}")

    if result.pop("capability_receipt", None) != capability:
        return _blocked("CAPABILITY_MISMATCH", "child did not return the one-time capability")
    result["capability_receipt_verified"] = True
    result["adapter_elapsed_ms"] = elapsed_ms
    result["process_cleanup"] = "completed_and_reaped"
    if process.returncode != 0 and result.get("status") not in {"BLOCKED", "FORBIDDEN"}:
        return _blocked("PROBE_EXIT_FAILED", f"exit={process.returncode}")
    return result


@mcp.tool(annotations=ACTION_ANNOTATIONS)
def real_uia_owned_window_action(timeout_seconds: int = 15) -> dict[str, Any]:
    """Invoke and edit controls in a newly-created owned test window, then reap it."""
    return _run_probe(timeout_seconds, "action")


@mcp.tool(annotations=READ_ONLY)
def computer_use_health() -> dict[str, Any]:
    """Describe the closed safety boundary without touching the desktop."""
    return {
        "status": "healthy" if PROBE_SCRIPT.is_file() else "BLOCKED",
        "real_action_available": PROBE_SCRIPT.is_file(),
        "provenance": "real_windows_uia_action",
        "constraints": {
            "disposable_child_only": True,
            "exact_pid_and_hwnd": True,
            "one_time_capability": True,
            "arbitrary_target_parameters": False,
            "desktop_root_enumeration": False,
            "screenshots": False,
            "mouse_keyboard_focus": False,
            "production_registration": False,
        },
    }


def run() -> None:
    mcp.start(stdio=True)


if __name__ == "__main__":
    run()
