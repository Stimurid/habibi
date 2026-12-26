"""Standalone Hub-side transport adapter for the Projectg gateway."""

from __future__ import annotations

import json
import subprocess
from typing import Any


ALLOWED_ACTIONS = frozenset({"open", "resume", "submit", "status", "registry", "context"})
SSH_COMMAND = (
    "ssh",
    "-o",
    "BatchMode=yes",
    "user@100.64.0.1",
    "cd /srv/projectg/release && "
    "PYTHONPATH=src:components/kairoskopion/src "
    ".venv/bin/python -B -m projectg.gateway",
)
DISPATCH_TIMEOUT_SECONDS = 60


class HubDispatchError(RuntimeError):
    """The gateway request could not be completed or decoded safely."""


def dispatch(action: str, payload: Any) -> Any:
    """Send one validated JSON request to the fixed Projectg gateway."""

    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        raise ValueError(f"unsupported Projectg action: {action!r}")

    try:
        request = json.dumps(
            {"action": action, "payload": payload},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("payload is not JSON serializable") from exc

    try:
        completed = subprocess.run(
            SSH_COMMAND,
            input=request,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
            timeout=DISPATCH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HubDispatchError("Projectg gateway transport failed") from exc

    if completed.returncode != 0:
        raise HubDispatchError(
            f"Projectg gateway rejected the request (ssh exit {completed.returncode})"
        )

    try:
        return json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise HubDispatchError("Projectg gateway returned invalid JSON") from exc
