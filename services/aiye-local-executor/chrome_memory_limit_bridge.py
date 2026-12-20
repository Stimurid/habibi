"""Small trusted bridge from the local Hub dashboard to the Chrome Job Object tool."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any


TOOL = Path(__file__).resolve().parents[2] / "tools" / "chrome-memory-limit" / "chrome_memory_limit.py"


class ChromeMemoryLimitError(RuntimeError):
    pass


def _invoke(action: str, timeout: float) -> dict[str, Any]:
    if action not in {"status", "on-api", "off-api"}:
        raise ValueError(f"unsupported Chrome memory action: {action}")
    if not TOOL.is_file():
        raise ChromeMemoryLimitError(f"Chrome memory tool not found: {TOOL}")
    try:
        result = subprocess.run(
            [sys.executable, str(TOOL), action],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ChromeMemoryLimitError(f"Chrome memory tool failed to run: {exc}") from exc
    payload: dict[str, Any] = {}
    stdout = result.stdout.strip()
    if stdout:
        try:
            value = json.loads(stdout)
            if isinstance(value, dict):
                payload = value
        except json.JSONDecodeError:
            lines = [line.strip() for line in stdout.splitlines() if line.strip()]
            if lines:
                try:
                    value = json.loads(lines[-1])
                    if isinstance(value, dict):
                        payload = value
                except json.JSONDecodeError:
                    pass
    if result.returncode or not payload:
        detail = payload.get("error") or result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise ChromeMemoryLimitError(str(detail)[:500])
    return payload


def status() -> dict[str, Any]:
    try:
        return _invoke("status", timeout=8)
    except ChromeMemoryLimitError as exc:
        return {"state": "error", "requested_enabled": False, "verified": False, "error": str(exc)}


def set_enabled(enabled: bool) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    return _invoke("on-api" if enabled else "off-api", timeout=45 if enabled else 12)

