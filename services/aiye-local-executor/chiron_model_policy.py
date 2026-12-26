"""Fail-closed model policy for Chiron-Didakt production jobs.

The module is pure: it does not route, invoke, or restart anything.  Callers
must apply the returned decision before inference and again after resolution.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


POLICY_KEY = "chiron-didakt"
PROJECT_TARGET = "chiron-didakt"

ALLOWLIST = frozenset(
    {
        "tyumgu/qwen3.8-27b-w4a16-awq",
        "mai/qwen3.8-27b",
        "local/qwen4-35b-a3b",
    }
)


@dataclass(frozen=True)
class Decision:
    action: Literal["allow", "block", "inactive"]
    reason: str
    requested: str | None
    effective: str | None


def _scope_value(value: Any) -> str:
    return str(value or "").strip().casefold()


def _model_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    # Model identity is byte-exact. Do not trim, case-fold, or Unicode-normalize.
    return value or None


def is_active(spec: dict[str, Any]) -> bool:
    """Return whether the Chiron-Didakt policy applies to this job."""
    return (
        _scope_value(spec.get("project_target")) == PROJECT_TARGET
        or _scope_value(spec.get("policy_key")) == POLICY_KEY
    )


def check(
    spec: dict[str, Any],
    requested_model: str | None,
    effective_model: str | None,
) -> Decision:
    """Check exact requested and effective identities.

    Matching is deliberately case-sensitive for model identifiers.  This
    prevents aliases, approximate names, and silent substitutions.
    """
    requested = _model_value(requested_model)
    effective = _model_value(effective_model)

    if not is_active(spec):
        return Decision("inactive", "POLICY_NOT_IN_SCOPE", requested, effective)
    if requested is None:
        return Decision("block", "REQUESTED_MODEL_MISSING", requested, effective)
    if effective is None:
        return Decision("block", "EFFECTIVE_MODEL_MISSING", requested, effective)
    if requested not in ALLOWLIST:
        return Decision("block", "REQUESTED_MODEL_NOT_ALLOWED", requested, effective)
    if effective != requested:
        return Decision("block", "EFFECTIVE_MODEL_MISMATCH", requested, effective)
    if effective not in ALLOWLIST:
        return Decision("block", "EFFECTIVE_MODEL_NOT_ALLOWED", requested, effective)
    return Decision("allow", "EXACT_MODEL_ALLOWED", requested, effective)
