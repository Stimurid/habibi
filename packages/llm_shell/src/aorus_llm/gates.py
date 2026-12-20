"""Owner gates: external providers that a standing default or a timed open may allow.

TyumGU Qwen, Qwen MAI, Anthropic API, GigaChat and local Ollama sit behind a
gate so the owner can close them. The standing default is per provider and is
read from the gates file (`aorus-llm gate status`); do not assume TyumGU or
MAI are closed. A timed open, a manual close, or `default-open` /
`default-closed` are explicit owner commands; every change is appended to the
gates log.

This is a policy discipline, not an OS security boundary: any process under the
owner's account could edit the state file. Agents must never open or close a
gate without the owner's explicit instruction in the current conversation.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

GATES_FILE = Path(os.environ.get("AORUS_LLM_GATES_FILE", r"C:\AI\llm\provider-gates.json"))
DEFAULT_HOURS = 2.0
MAX_HOURS = 24.0

GATED: dict[str, dict[str, Any]] = {
    "tyumgu": {"hosts": {"195.19.195.23"}, "model_prefixes": (), "subscription": False},
    # Qwen MAI (Moscow Aviation Institute LiteLLM proxy). Live default_open is in the gates file, not here.
    "mai": {"hosts": {"api-ai.mai.ru", "api.ai.mai.ru"}, "model_prefixes": ("mai/",), "subscription": False},
    "gigachat": {"hosts": {"gigachat.devices.sberbank.ru", "ngw.devices.sberbank.ru", "api.giga.chat"},
                 "model_prefixes": ("gigachat/",), "subscription": True},
    # Local Ollama (all models at once): closed by the owner's decision 2026-10-13 - the machine has no spare RAM until the upgrade
    # (backlog B2). Matched by model prefix only: a host match on 127.0.0.1 would also catch unrelated local services.
    "ollama": {"hosts": set(), "model_prefixes": ("ollama/", "ollama_chat/"), "subscription": False},
    # Anthropic API key from the Team Console org: draws the plan's monthly API credits.
    "anthropic_api": {"hosts": {"api.anthropic.com"}, "model_prefixes": ("anthropic/",), "subscription": True},
    # Moscow Aviation Institute OpenAI-compatible LiteLLM proxy (owner 2026-10-24: default_open on AORUS).
    # Prefer api-ai.mai.ru (covered by *.mai.ru); api.ai.mai.ru is the old name, same host.
    "mai": {"hosts": {"api-ai.mai.ru", "api.ai.mai.ru"}, "model_prefixes": ("mai/",), "subscription": False},
}


class GateError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _log_path() -> Path:
    return GATES_FILE.with_suffix(".log")


def _load() -> dict[str, Any]:
    if not GATES_FILE.exists():
        return {}
    return json.loads(GATES_FILE.read_text(encoding="utf-8"))


def _save(state: dict[str, Any]) -> None:
    GATES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = GATES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, GATES_FILE)


def _log(event: dict[str, Any]) -> None:
    with _log_path().open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": _now().isoformat(timespec="seconds"), **event}, ensure_ascii=False) + "\n")


def provider_for_host(host: Optional[str]) -> Optional[str]:
    if not host:
        return None
    h = host.lower()
    return next((name for name, g in GATED.items() if h in g["hosts"]), None)


def provider_for_model(model: Optional[str]) -> Optional[str]:
    low = (model or "").lower()
    return next((name for name, g in GATED.items()
                 if any(low.startswith(p) for p in g["model_prefixes"])), None)


def gate_for(model: Optional[str], base_url: Optional[str]) -> Optional[str]:
    """Which owner gate governs a call, judged by model prefix or host (not by provider alias)."""
    from urllib.parse import urlparse
    try:
        host = urlparse(base_url).hostname if base_url else None
    except ValueError:  # unparseable URL: no host to match; policy.check refuses it
        host = None
    return provider_for_model(model) or provider_for_host(host)


def _default_open(state: dict[str, Any], provider: str) -> dict[str, Any] | None:
    d = (state.get("_defaults") or {}).get(provider)
    return d if isinstance(d, dict) and d.get("open") else None


def is_open(provider: str) -> bool:
    """An explicit open (bounded in time) wins while it lasts; an explicit close wins until the owner sets the default again or opens the gate;
    otherwise the owner's DEFAULT decides (default-open: the gate is open without an expiry)."""
    state = _load()
    entry = state.get(provider)
    if entry and entry.get("open") and datetime.fromisoformat(entry["expires_at"]) > _now():
        return True
    if entry and not entry.get("open"):
        return False                                   # closed by hand: stays closed
    return _default_open(state, provider) is not None   # no entry, or an expired time-boxed open


def status() -> dict[str, Any]:
    state = _load()
    out = {}
    for name in GATED:
        entry = state.get(name, {})
        timed = bool(entry.get("open")) and is_open(name) and (_default_open(state, name) is None or datetime.fromisoformat(entry["expires_at"]) > _now())
        default = _default_open(state, name)
        out[name] = {"open": is_open(name), "expires_at": entry.get("expires_at") if timed else None,
                     "reason": entry.get("reason") if timed else (default.get("reason") if default and is_open(name) else None),
                     "default_open": default is not None}
    return out


def set_default(provider: str, on: bool, reason: str, actor: str) -> dict[str, Any]:
    """The owner's standing decision: this gate is open by default (no expiry) or closed by default again. Setting it clears an earlier manual close,
    so the decision takes effect at once; a later `close` still overrides it until the default is set again."""
    if provider not in GATED:
        raise GateError(f"unknown gated provider {provider!r}; known: {sorted(GATED)}")
    if on and (not reason or not reason.strip()):
        raise GateError("a reason is required to open a gate by default")
    state = _load()
    defaults = dict(state.get("_defaults") or {})
    rec = {"open": bool(on), "reason": (reason or "").strip()[:300], "actor": actor[:80], "at": _now().isoformat(timespec="seconds")}
    defaults[provider] = rec
    state["_defaults"] = defaults
    if not (state.get(provider) or {}).get("open"):
        state.pop(provider, None)                      # forget a manual close or an expired open: the default speaks
    _save(state)
    _log({"event": "default_open" if on else "default_closed", "provider": provider, **rec})
    return rec


def open_gate(provider: str, hours: float, reason: str, actor: str) -> dict[str, Any]:
    if provider not in GATED:
        raise GateError(f"unknown gated provider {provider!r}; known: {sorted(GATED)}")
    if not reason or not reason.strip():
        raise GateError("a reason is required to open a gate")
    if not 0 < hours <= MAX_HOURS:
        raise GateError(f"hours must be in (0, {MAX_HOURS}]")
    now = _now()
    entry = {"open": True, "opened_at": now.isoformat(timespec="seconds"),
             "expires_at": (now + timedelta(hours=hours)).isoformat(timespec="seconds"),
             "reason": reason.strip()[:300], "actor": actor[:80]}
    state = _load()
    state[provider] = entry
    _save(state)
    _log({"event": "open", "provider": provider, **entry})
    return entry


def close_gate(provider: str, actor: str) -> None:
    if provider not in GATED:
        raise GateError(f"unknown gated provider {provider!r}")
    state = _load()
    state[provider] = {"open": False, "closed_at": _now().isoformat(timespec="seconds"), "actor": actor[:80]}
    _save(state)
    _log({"event": "close", "provider": provider, "actor": actor[:80]})


def closed_message(provider: str) -> str:
    return (f"provider {provider!r} is owner-gated and CLOSED. Only on the owner's explicit instruction: "
            f"aorus-llm gate open {provider} --hours {DEFAULT_HOURS:g} --reason \"...\"")
