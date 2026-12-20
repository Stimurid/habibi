"""Stable, truthful handoff contract for remote ChatGPT/RDC callers.

Stage 1 deliberately does not claim GitHub/Drive publishing or off-turn wake.
The hub, not the remote chat, owns local monitoring and CLI orchestration.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

POLICY_ID = "AIYE_HUB_REMOTE_HANDOFF_v0.1"
POLICY_TEXT = (
    "RDC is a bootstrap/emergency channel, NOT the status or log bus. "
    "After the hub accepts a job, stop RDC calls. Local supervisor owns process "
    "monitoring, retries, agent reviews, and collection of terminal receipts. "
    "Never poll RDC for status, stdout, stderr, processes, credentials or logs. "
    "Use a verified cloud receipt route when available, or wait for an explicit "
    "result/exception notification. A second RDC call is justified only by "
    "a user-authorized cancellation or a documented emergency with no working "
    "non-RDC route."
)


def handoff(job_id: str, *, job_path: str | Path | None = None,
            result_url: str | None = None, transport: str = "RDC_BOOTSTRAP") -> dict[str, Any]:
    """Build a transport-specific, non-self-certifying response.

    result_url must be a verified separately configured return endpoint.
    A local path is not an off-host return channel; it must not be disguised as one.
    """
    if transport not in ("RDC_BOOTSTRAP", "LOCAL", "GITHUB_ISSUE"):
        raise ValueError("unknown transport")
    if result_url and not result_url.startswith("https://"):
        raise ValueError("result_url must be HTTPS")
    return {
        "schema": POLICY_ID,
        "job_id": job_id,
        "execution_owner": "LOCAL_HUB_SUPERVISOR",
        "transport": transport,
        "rdc": {
            "use": "BOOTSTRAP_OR_EMERGENCY_ONLY",
            "status_polling": "FORBIDDEN",
            "log_polling": "FORBIDDEN",
            "process_polling": "FORBIDDEN",
            "repeat_call_allowed_only_for": [
                "USER_AUTHORIZED_CANCEL",
                "PROVEN_EXCEPTION_WITHOUT_NON_RDC_RETURN",
            ],
        },
        "result": {
            "local_receipt_path": str(job_path) if job_path else None,
            "cloud_receipt_url": result_url,
            "cloud_return_status": "AVAILABLE" if result_url else "NOT_CONFIGURED",
            "autonomous_chat_wake": "NOT_ESTABLISHED",
        },
        "instruction": POLICY_TEXT,
        "next_for_remote_chat": (
            "READ_CLOUD_RECEIPT_WITHOUT_RDC_OR_WAIT" if result_url
            else "STOP_RDC; NON_RDC_RETURN_NOT_CONFIGURED"
        ),
    }
