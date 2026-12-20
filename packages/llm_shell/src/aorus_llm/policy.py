"""Policy gate: provider/base_url whitelist + plaintext-token refuse.

Rules (hard, enforced before any provider call):

1. api_key must be either None or a `secret://` URI. Raw plaintext — refuse.
2. base_url must match the allowlist. Any api.openai.com / api.anthropic.com /
   api.302.ai etc → PolicyViolation.
3. Subscription-based foreign providers (MiniMax, GigaChat) are allowed by
   explicit per-name exception (see memory feedback_minimax_subscription).
4. Local addresses (127.0.0.1, localhost, [::1], LAN) are always allowed.

Any addition to the allowlist MUST have a corresponding memory note so the
rule survives into future sessions.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from . import gates


class PolicyViolation(RuntimeError):
    """Refusal from policy gate. Message explains which rule fired."""


# --- Allowlists ----------------------------------------------------------

# Hostnames that are explicitly allowed regardless of IP class.
# Each entry MUST have a reason (memory note or doc) referenced in the comment.
ALLOWED_HOSTNAMES: dict[str, str] = {
    "localhost": "local",
    # OpenClaw Gateway (also matched by 127.0.0.1 below, listed for clarity)
    # "127.0.0.1:18789" would need port-aware matching; done via LOCAL_HOSTS below.
}
# TyumGU, Qwen MAI and GigaChat hosts are NOT here: they are owner-gated
# (standing default or a timed open — see gates.py and `aorus-llm gate status`).

# Subscription-authorized foreign providers.
# Add new entries ONLY after owner's explicit authorization recorded in a
# feedback-memory file. See memory feedback_minimax_subscription.
ALLOWED_SUBSCRIPTION_HOSTS: dict[str, str] = {
    # MiniMax official endpoints (populate at Phase 2 when we confirm which Kilo uses)
    "api.minimax.chat": "subscription-minimax (feedback_minimax_subscription)",
    "api.minimaxi.chat": "subscription-minimax (feedback_minimax_subscription)",
}

# Hosts that are EXPLICITLY forbidden even if their IP would otherwise match
# allowlist — paid-API detection.
FORBIDDEN_HOSTS: set[str] = {
    "api.openai.com",
    # api.anthropic.com is owner-gated (Team plan API credits), see gates.py
    "api.302.ai",
    "openrouter.ai",
    "api.openrouter.ai",
}

# Local address classes (always allowed).
LOCAL_IPS: set[str] = {"127.0.0.1", "::1", "0.0.0.0"}
LOCAL_HOSTS: set[str] = {"localhost", "localhost.localdomain"}


# --- Secret URI detection -------------------------------------------------

_SECRET_URI_RE = re.compile(r"^secret://[A-Za-z0-9_./-]{1,256}$")


def is_secret_uri(value: Optional[str]) -> bool:
    if value is None:
        return False
    return bool(_SECRET_URI_RE.match(value))


# --- URL class decision ---------------------------------------------------


@dataclass
class HostDecision:
    allowed: bool
    reason: str
    is_local: bool
    is_subscription: bool


def _classify_host(host: str) -> HostDecision:
    h = host.lower()
    # Explicit forbid wins
    if h in FORBIDDEN_HOSTS:
        return HostDecision(False, f"forbidden paid-API host: {h}", False, False)
    gated = gates.provider_for_host(h)
    if gated:
        if gates.is_open(gated):
            return HostDecision(True, f"owner-gate open: {gated}", False, gates.GATED[gated]["subscription"])
        return HostDecision(False, gates.closed_message(gated), False, False)
    # Explicit allow
    if h in ALLOWED_HOSTNAMES:
        return HostDecision(True, f"allowlisted: {ALLOWED_HOSTNAMES[h]}", False, False)
    # Subscription-authorized foreign host
    if h in ALLOWED_SUBSCRIPTION_HOSTS:
        return HostDecision(True, f"subscription-authorized: {ALLOWED_SUBSCRIPTION_HOSTS[h]}", False, True)
    # Local host names
    if h in LOCAL_HOSTS or h.endswith(".localhost") or h.endswith(".test"):
        return HostDecision(True, "local-hostname", True, False)
    # IP addresses
    try:
        ip = ipaddress.ip_address(h)
        if h in LOCAL_IPS or ip.is_loopback:
            return HostDecision(True, "loopback", True, False)
        if ip.is_private:
            return HostDecision(True, f"private-network: {h}", True, False)
        # Any other public IP without explicit allowlist entry → forbid
        return HostDecision(False, f"public IP without allowlist entry: {h}", False, False)
    except ValueError:
        pass
    # Public hostname not in any allowlist → forbid
    return HostDecision(False, f"public hostname without allowlist entry: {h}", False, False)


def check_base_url(base_url: Optional[str]) -> HostDecision:
    """Return decision; if not allowed, caller raises PolicyViolation."""
    if base_url is None:
        # Many provider families imply base_url (e.g., litellm's ollama provider
        # defaults to 127.0.0.1:11434). Null is fine — provider's own default
        # must itself be local; the invoking adapter populates base_url
        # explicitly for anything non-trivial.
        return HostDecision(True, "no base_url (provider default)", True, False)
    try:
        parsed = urlparse(base_url)
    except Exception as e:  # noqa: BLE001
        return HostDecision(False, f"malformed base_url: {e}", False, False)
    if parsed.scheme not in ("http", "https"):
        return HostDecision(False, f"unsupported scheme: {parsed.scheme}", False, False)
    if not parsed.hostname:
        return HostDecision(False, "no hostname in base_url", False, False)
    return _classify_host(parsed.hostname)


def check_api_key(api_key_value_or_uri: Optional[str]) -> None:
    """Raises PolicyViolation if plaintext token appears to be passed.

    None is fine (some providers don't need an api_key, e.g. local Ollama
    accepts anything). `secret://...` URIs are fine. Everything else refused.
    """
    if api_key_value_or_uri is None:
        return
    if is_secret_uri(api_key_value_or_uri):
        return
    # Heuristic: look like an API key? If it's shortish and the user passed it
    # as literal — refuse. We never want plaintext in call sites. The only
    # legitimate non-URI value is the local Ollama placeholder "ollama" or
    # explicitly whitelisted sentinels.
    if api_key_value_or_uri in ("ollama", "local-noauth", "none"):
        return
    raise PolicyViolation(
        f"api_key must be either None, a 'secret://' URI, or a local sentinel "
        f"('ollama'/'local-noauth'/'none'). Got raw string of length "
        f"{len(api_key_value_or_uri)}. See memory feedback_minimax_subscription "
        f"for subscription key handling."
    )


def check(model_litellm: str, base_url: Optional[str], api_key_value_or_uri: Optional[str]) -> HostDecision:
    """Full policy gate. Returns decision; raises PolicyViolation on refuse.

    Call this BEFORE invoking the provider.
    """
    check_api_key(api_key_value_or_uri)
    # Providers like LiteLLM's gigachat/* call their own default host without a
    # base_url, so the gate is also enforced by model prefix.
    gated = gates.provider_for_model(model_litellm)
    if gated and not gates.is_open(gated):
        raise PolicyViolation(gates.closed_message(gated))
    decision = check_base_url(base_url)
    if not decision.allowed:
        raise PolicyViolation(
            f"base_url rejected for model={model_litellm!r}: {decision.reason}"
        )
    # Model name sanity: forbid obvious paid-API model strings even if host passed
    low = model_litellm.lower()
    for bad_prefix in ("openai/gpt-", "anthropic/claude-", "openai/o1", "openai/o3"):
        if low.startswith(bad_prefix) and not decision.is_local and not decision.is_subscription:
            raise PolicyViolation(
                f"model {model_litellm!r} looks like paid-API native model; "
                f"base_url {base_url!r} is not local or subscription. If this "
                f"is Ollama-hosted or OpenClaw-routed, name the model with the "
                f"actual provider prefix (ollama/*, openclaw/*)."
            )
    return decision
