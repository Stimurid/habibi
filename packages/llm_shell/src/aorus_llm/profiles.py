"""Profile + tier resolution.

Reads two files:
- `C:\\projects\\aorus-ecosystem-live\\profiles.json` — role profiles with .local block
- bundled `routing_tiers.yaml` — T0..T5 tier → primary/fallback chains

A profile resolves to a `ResolvedCall` describing what to hand LiteLLM.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

from . import budget, gates, policy

_INSTALLED_PROFILES_JSON = Path(r"C:\projects\aorus-ecosystem-live\profiles.json")


def _profiles_path(module_file: Path) -> Path:
    """Use the profiles belonging to this source tree, never a different checkout.

    The package may also be installed outside its repository. Preserve the
    canonical deployment path for that layout only. A missing profiles.json
    in a source checkout is an error, not a reason to read another revision.
    """
    package_dir = module_file.resolve().parent
    if package_dir.parts[-4:] == ("packages", "llm_shell", "src", "aorus_llm"):
        return package_dir.parents[3] / "profiles.json"
    return _INSTALLED_PROFILES_JSON


PROFILES_JSON = _profiles_path(Path(__file__))
ROUTING_TIERS_YAML = Path(__file__).parent / "routing_tiers.yaml"
# certifi + Russian Trusted Root and Sub CA. GigaChat and Qwen MAI share this bundle.
RUSSIAN_TRUSTED_CA_BUNDLE = r"C:\AI\llm\certs\aorus-llm-gigachat-ca-bundle.pem"


class ProfileResolutionError(RuntimeError):
    pass


def budget_skip_reason(assessment: budget.Assessment) -> str:
    """A bounded, data-only explanation; never include ledger detail text."""
    window = (f"{assessment.window_minutes}m" if assessment.window_minutes is not None
              else "unknown")
    used = (f"{assessment.used_fraction * 100:.0f}%"
            if assessment.used_fraction is not None else "unknown")
    return f"budget exhausted: provider {assessment.provider} window {window} at {used}"


@dataclass
class ResolvedCall:
    """Everything LiteLLM needs for one `completion()` call."""
    provider_family: str  # "ollama" | "openai_compatible" | "openclaw_gateway" | "tyumgu" | "minimax" | "codex_cli" | ...
    litellm_model: str   # e.g. "ollama/some-local-model" or "openai/qwen3.8-27b-w4a16-awq"
    base_url: Optional[str]
    api_key_secret_uri: Optional[str]  # URI, never plaintext
    context_tokens: Optional[int] = None
    temperature: Optional[float] = None
    think: Optional[bool] = None  # Ollama-specific
    notes: Optional[str] = None
    profile_name: Optional[str] = None
    ca_bundle: Optional[str] = None  # TLS trust for this provider only (e.g. Russian Trusted Root for GigaChat)
    budget_key: Optional[str] = None  # ledger key when it differs from provider_family


def load_profiles() -> dict[str, Any]:
    if not PROFILES_JSON.is_file():
        raise ProfileResolutionError(f"profiles.json not found at {PROFILES_JSON}")
    return json.loads(PROFILES_JSON.read_text(encoding="utf-8"))


def load_tiers() -> dict[str, Any]:
    return yaml.safe_load(ROUTING_TIERS_YAML.read_text(encoding="utf-8"))


# --- Profile → ResolvedCall mapping ---------------------------------------

OLLAMA_BASE_URL = "http://127.0.0.1:11434"  # OpenAI-compat is /v1 suffix
# llama.cpp llama-server on AORUS (the hub's "local" agent uses the same server; AIYE_LOCAL_LLM_URL overrides).
LLAMACPP_BASE_URL = os.environ.get("AIYE_LOCAL_LLM_URL", "http://127.0.0.1:8089/v1")


def resolve_profile(profile_name: str, profiles_data: Optional[dict] = None) -> ResolvedCall:
    """Translate a profile key from profiles.json into a ResolvedCall.

    Right now only `local` ollama variant is wired. `remote` variants will be
    added in Phase 4 (TyumGU) and in a future revision for subscription
    alternatives.
    """
    data = profiles_data if profiles_data is not None else load_profiles()
    profiles = data.get("profiles", {})
    if profile_name not in profiles:
        raise ProfileResolutionError(
            f"profile '{profile_name}' not in profiles.json. "
            f"Known: {sorted(profiles.keys())}"
        )
    p = profiles[profile_name]
    local = p.get("local")
    if not local:
        raise ProfileResolutionError(
            f"profile '{profile_name}' has no .local variant; "
            f"remote resolution not wired yet (Phase 4)."
        )
    status = local.get("status")
    if status and status != "active" and not status.startswith("downloading"):
        raise ProfileResolutionError(
            f"profile '{profile_name}' .local is unavailable: status='{status}'"
        )
    provider = local.get("provider")
    model = local.get("model")
    if provider == "ollama":
        # LiteLLM uses "ollama/<model>" or "ollama_chat/<model>" for chat API.
        # We use "ollama_chat/<model>" so system/user messages work cleanly.
        return ResolvedCall(
            provider_family="ollama",
            litellm_model=f"ollama_chat/{model}",
            base_url=OLLAMA_BASE_URL,
            api_key_secret_uri=None,  # Ollama needs no api_key for local
            context_tokens=local.get("context_tokens"),
            temperature=local.get("temperature"),
            think=local.get("think"),
            notes=local.get("notes"),
            profile_name=profile_name,
        )
    if provider == "llamacpp":
        # llama-server on this machine (OpenAI-compatible); the model name is its --alias.
        return ResolvedCall(
            provider_family="llamacpp",
            litellm_model=f"openai/{model}",
            base_url=local.get("endpoint") or LLAMACPP_BASE_URL,
            api_key_secret_uri="local-noauth",  # llama-server checks no key
            context_tokens=local.get("context_tokens"),
            temperature=local.get("temperature"),
            think=local.get("think"),
            notes=local.get("notes"),
            profile_name=profile_name,
        )
    raise ProfileResolutionError(
        f"profile '{profile_name}' uses provider '{provider}' — "
        f"not supported (only ollama and llamacpp)."
    )


def resolve_provider(name: str, profiles_data: Optional[dict] = None) -> ResolvedCall:
    """Translate a remote provider key (profiles.json -> remote_providers) into a ResolvedCall.

    Does not check the owner gate; policy.check() enforces it at call time.
    """
    data = profiles_data if profiles_data is not None else load_profiles()
    providers = data.get("remote_providers", {})
    if name not in providers:
        raise ProfileResolutionError(
            f"remote provider '{name}' not in profiles.json. Known: {sorted(providers)}")
    p = providers[name]
    return ResolvedCall(
        provider_family=name,
        litellm_model=p["litellm_model"],
        base_url=p.get("base_url"),
        api_key_secret_uri=p.get("api_key"),
        temperature=p.get("temperature"),
        notes=p.get("notes"),
        profile_name=None,
        ca_bundle=p.get("ca_bundle"),
        budget_key=p.get("budget_key", name),
    )


def resolve_profile_route(profile_name: str, profiles_data: Optional[dict] = None,
                          budget_routing: bool = True) -> tuple[list[ResolvedCall], dict[str, Any]]:
    """Resolve an optional profile chain without changing the legacy single-local format.

    `primary` and `fallback` entries use `{profile: name}` or `{provider: name}`.
    `interchangeable: true` permits pressure ordering of the whole chain; absent
    or false retains the author's order. Gates and policy are checked before a
    candidate can enter the chain. This function never changes a gate.
    """
    data = profiles_data if profiles_data is not None else load_profiles()
    p = data.get("profiles", {}).get(profile_name)
    if p is None:
        raise ProfileResolutionError(f"profile '{profile_name}' not in profiles.json")
    if "primary" not in p:
        calls = [resolve_profile(profile_name, profiles_data=data)]
        entries = None
    else:
        entries = [p["primary"], *p.get("fallback", p.get("fallbacks", []))]
        calls = []
    skipped: list[dict[str, str]] = []
    if entries is not None:
        for entry in entries:
            name = entry.get("provider") or entry.get("profile")
            if not name:
                raise ProfileResolutionError(f"profile '{profile_name}' has an unnamed route entry")
            try:
                call = (resolve_provider(name, data) if "provider" in entry
                        else resolve_profile(name, data))
            except ProfileResolutionError:
                skipped.append({"provider": name, "reason": "unresolvable"})
                continue
            calls.append(call)

    allowed: list[ResolvedCall] = []
    assessed: dict[str, Any] = {}
    for call in calls:
        provider = call.provider_family
        try:
            policy.check(call.litellm_model, call.base_url, call.api_key_secret_uri)
        except policy.PolicyViolation:
            skipped.append({"provider": provider, "reason": "policy: rejected"})
            continue
        if budget_routing:
            key = call.budget_key or provider
            if key not in assessed:
                assessed[key] = budget.assess(key)
            if assessed[key].state == budget.EXHAUSTED:
                skipped.append({"provider": provider,
                                "reason": budget_skip_reason(assessed[key])})
                continue
        allowed.append(call)

    interchangeable = bool(p.get("interchangeable", False))
    mode = "disabled" if not budget_routing else "ordered"
    if budget_routing and interchangeable and len(allowed) > 1:
        states = [assessed[c.budget_key or c.provider_family] for c in allowed]
        if all(a.state != budget.UNKNOWN for a in states):
            pressure = {budget.UNDER: 0, budget.GREEN: 0, budget.YELLOW: 1, budget.RED: 2}
            allowed.sort(key=lambda c: (
                pressure.get(assessed[c.budget_key or c.provider_family].state, 3),
                assessed[c.budget_key or c.provider_family].used_fraction or 0.0,
            ))
            mode = "pressure"
        else:
            mode = "unknown_budget_ordered"
    return allowed, {"chosen": allowed[0].provider_family if allowed else None,
                     "skipped": skipped, "mode": mode}


# --- Tier resolution (Phase 1 skeleton; full chain-execution in Phase 2) --


@dataclass
class ResolvedTier:
    tier_id: str
    name: str
    primary_call: ResolvedCall
    fallback_calls: list[ResolvedCall]
    operator_only: bool = False
    force_local: bool = False
    budget_hint: dict[str, Any] | None = None


def resolve_tier(tier_id: str, tiers_data: Optional[dict] = None,
                 profiles_data: Optional[dict] = None) -> ResolvedTier:
    """Translate a tier (T0..T5) into primary + fallback ResolvedCalls.

    Entries that reference providers not yet wired (openclaw_gateway,
    minimax, codex_cli, cursor_agent, tyumgu) are skipped from the chain
    with a note in `.notes`. Phase 2+ will progressively enable them.
    """
    data = tiers_data if tiers_data is not None else load_tiers()
    tiers = data.get("tiers", {})
    if tier_id not in tiers:
        raise ProfileResolutionError(
            f"tier '{tier_id}' not in routing_tiers.yaml. "
            f"Known: {sorted(tiers.keys())}"
        )
    t = tiers[tier_id]

    def _resolve_entry(entry: dict) -> Optional[ResolvedCall]:
        if "profile" in entry:
            try:
                return resolve_profile(entry["profile"], profiles_data=profiles_data)
            except ProfileResolutionError:
                return None
        # Remote providers join a chain only while their owner gate is open.
        provider = entry.get("provider")
        if provider:
            try:
                call = resolve_provider(provider, profiles_data=profiles_data)
            except ProfileResolutionError:
                return None
            gate = gates.gate_for(call.litellm_model, call.base_url)
            if gate and not gates.is_open(gate):
                return None
            return call
        # Other provider entries (minimax, codex_cli, cursor_agent, ...) are not wired here.
        return None

    primary = _resolve_entry(t["primary"])
    if primary is None:
        # Fall through to first available fallback as primary (Phase 1 lenience)
        for fb in t.get("fallback", []):
            cand = _resolve_entry(fb)
            if cand is not None:
                primary = cand
                break
    if primary is None:
        raise ProfileResolutionError(
            f"tier '{tier_id}' has no resolvable entry in Phase 1 wiring. "
            f"(providers like openclaw/minimax/codex_cli land in Phase 2+)"
        )
    fallbacks = []
    for fb in t.get("fallback", []):
        cand = _resolve_entry(fb)
        if cand is not None and cand.litellm_model != primary.litellm_model:
            fallbacks.append(cand)
    return ResolvedTier(
        tier_id=tier_id,
        name=t.get("name", tier_id),
        primary_call=primary,
        fallback_calls=fallbacks,
        operator_only=bool(t.get("operator_only", False)),
        force_local=bool(t.get("force_local", False)),
        budget_hint=t.get("budget_hint"),
    )
