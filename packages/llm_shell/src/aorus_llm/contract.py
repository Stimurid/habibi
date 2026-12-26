"""Shell contract: RunRequest / RunResult / RunRecord dataclasses.

Schema version `aorus-llm-run.v0.4` naследует формат `local-llm-run.v0.3` из
C:\\projects\\aorus-ecosystem-live\\scripts\\local-llm-run.ps1 — те же поля для
provenance и ephemeral receipt, плюс provider_family и tier.

M0 freeze expected после Phase 3 (second independent cross-project consumer).
Breaking changes после freeze требуют отдельного обсуждения.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

SCHEMA = "aorus-llm-run.v0.4"

Verdict = Literal["RAW", "PASS", "FAIL", "UNKNOWN", "NO-GO"]


@dataclass
class RunRequest:
    """Input to aorus_llm.core.run().

    `profile` или (`override_model` + `tier`) — one of two addressing modes.
    Если `override_model` задан — profiles.json не читается, нужен прямой
    litellm model string (e.g. "ollama/some-local-model") + base_url + api_key_uri.
    """

    # addressing — exactly one of: profile, provider, override_model
    profile: Optional[str] = None  # key in profiles.json
    provider: Optional[str] = None  # key in profiles.json -> remote_providers (owner-gated)
    override_model: Optional[str] = None  # litellm model string
    override_base_url: Optional[str] = None
    override_api_key_secret_uri: Optional[str] = None

    # routing hint
    tier: Optional[str] = None  # "T0".."T5", см. routing_tiers.yaml

    # input
    prompt: str = ""
    system: Optional[str] = None

    # budget — mandatory, no silent defaults
    max_output_tokens: int = 0
    timeout_seconds: int = 0

    # tuning
    temperature: Optional[float] = None
    response_format: Optional[dict[str, Any]] = None  # JSON schema

    # ephemeral receipt (per Archivarius v0.8 §2)
    scene: Optional[str] = None
    organ: Optional[str] = None
    sources: list[str] = field(default_factory=list)
    note: Optional[str] = None

    def validate(self) -> None:
        if not self.prompt:
            raise ValueError("RunRequest.prompt is empty")
        if self.max_output_tokens <= 0:
            raise ValueError("RunRequest.max_output_tokens must be > 0 (budget contract)")
        if self.timeout_seconds <= 0:
            raise ValueError("RunRequest.timeout_seconds must be > 0 (budget contract)")
        chosen = [x for x in (self.profile, self.provider, self.override_model) if x]
        if not chosen:
            raise ValueError("RunRequest needs profile, provider OR override_model")
        if len(chosen) > 1:
            raise ValueError("RunRequest: profile, provider and override_model are mutually exclusive")


@dataclass
class RunResult:
    text: str
    verdict: Verdict  # RAW by default; caller устанавливает после проверки
    model_used: str  # полный litellm string
    provider_family: str
    usage: dict[str, Any]  # tokens in/out
    wall_seconds: float
    run_id: str  # <host>.<runner>.<uuid_full>
    run_record_path: str  # где записан RunRecord JSON
    error: Optional[str] = None
    tier: Optional[str] = None
    routing: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunRecord:
    """Persisted provenance record. One JSON per invocation."""

    schema: str = SCHEMA
    run_id: str = ""
    host_id: str = ""
    runner_instance: str = "aorus_llm"
    uuid_full: str = ""
    timestamp: str = ""  # ISO8601 with offset

    # addressing + rendering
    profile: Optional[str] = None
    tier: Optional[str] = None
    model: str = ""
    provider_family: str = ""
    base_url: Optional[str] = None
    api_key_secret_uri: Optional[str] = None  # URI, НЕ plaintext
    routing: dict[str, Any] = field(default_factory=dict)

    # input provenance (never store full prompt by default; store hash)
    prompt_sha256: str = ""
    prompt_bytes: int = 0
    system_sha256: Optional[str] = None
    system_bytes: Optional[int] = None

    # budget + knobs
    max_output_tokens: int = 0
    timeout_seconds: int = 0
    temperature: Optional[float] = None
    response_format: Optional[dict[str, Any]] = None

    # outcome
    ok: bool = False
    error: Optional[str] = None
    wall_seconds: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)  # tokens, cost if available
    response_text_sha256: Optional[str] = None
    response_text_bytes: Optional[int] = None
    response_text_preview: Optional[str] = None  # retained for schema compatibility; never populated

    # ephemeral receipt (v0.8 §2)
    scene: Optional[str] = None
    organ: Optional[str] = None
    sources_read: list[str] = field(default_factory=list)
    durable_actions: list[str] = field(default_factory=list)
    output_refs: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    note: Optional[str] = None

    # verdict (RAW by default; caller устанавливает после проверки)
    verdict: Verdict = "RAW"


def make_run_id(runner_instance: str = "aorus_llm") -> tuple[str, str, str]:
    """Build (run_id, host_id, uuid_full) per router-shadow.v0.2 convention.

    Returns tuple so caller may store parts separately in RunRecord.
    """
    import os
    host_id = f"{os.environ.get('COMPUTERNAME', 'unknown')}-{os.environ.get('USERNAME', 'unknown')}".lower()
    uuid_full = uuid.uuid4().hex
    run_id = f"{host_id}.{runner_instance}.{uuid_full}"
    return run_id, host_id, uuid_full


def iso_now() -> str:
    """ISO8601 timestamp with local offset."""
    tm = time.localtime()
    tz = time.strftime("%z", tm)
    base = time.strftime("%Y-%m-%dT%H:%M:%S", tm)
    return f"{base}{tz[:3]}:{tz[3:]}" if tz else base
