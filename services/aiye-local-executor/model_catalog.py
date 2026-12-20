"""What a chat may name when it orders work: providers (agent=), their model rungs, and how to ask for a specific model (owner 2026-12-02).

A ChatGPT chat reported: "MiniMax must be called through a supported model router" - it did not know that MiniMax is the `opencode` agent
with model `minimax/MiniMax-M3`. This module turns models.json (the ladder), the live provider state (not-ready / unreachable) and the
owner's provider gates into one read-only answer. Nothing here changes routing; naming a model or tier remains advice-checked by the hub.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MODELS = HERE / "models.json"
GATES = Path(os.environ.get("AIYE_PROVIDER_GATES_FILE") or r"C:\AI\llm\provider-gates.json")

# who the agent really is, in words a chat knows
FAMILY = {"claude": "Anthropic Claude (Claude Code CLI)", "codex": "OpenAI Codex CLI (ChatGPT subscription)",
          "codex2": "OpenAI Codex CLI, second account", "cursor": "Cursor agent (Composer / Claude / Auto pool)",
          "opencode": "MiniMax through the opencode CLI", "kimi": "Kimi Code (Moonshot)", "gemini": "Google Gemini CLI (free AI Studio key, flash-lite, sampled every 3rd job)",
          "tyumgu": "TyumGU Qwen (free university API)", "mai": "MAI Qwen/DeepSeek (free university API)",
          "local": "local llama.cpp on AORUS (Qwen4-35B-A3B, one GPU slot, slow)", "anthropic": "Anthropic API (Sonnet only, capped spend)",
          "openrouter": "OpenRouter free models (last resort)"}
ALIASES = {"minimax": "opencode", "m3": "opencode", "gpt": "codex", "openai": "codex", "chatgpt": "codex", "qwen": "tyumgu",
           "deepseek": "mai", "sonnet": "claude", "opus": "claude", "haiku": "claude", "composer": "cursor", "moonshot": "kimi", "google": "gemini"}


def _json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def gate_state(provider: str) -> str | None:
    """'open' / 'closed' for the gated providers, None when the provider has no gate."""
    data = _json(GATES)
    for scope in (data.get(provider), (data.get("_defaults") or {}).get(provider)):
        if isinstance(scope, dict) and "open" in scope:
            return "open" if scope["open"] else "closed"
    return None


def build(not_ready: set[str] | None = None) -> dict[str, Any]:
    cfg = _json(MODELS)
    tiers = cfg.get("tiers") or {}
    top = cfg.get("top_models") or {}
    ceiling = cfg.get("coding_ceiling") or {}
    providers = []
    for agent, rungs in tiers.items():
        gate = gate_state(agent)
        item = {"agent": agent, "what": FAMILY.get(agent, agent), "rungs": rungs,
                "top_models_need_owner_approval": (top.get(agent) or {}).get("models") or [],
                "coding_allowed_models": (ceiling.get(agent) or {}).get("models") or [],
                "available_now": agent not in (not_ready or set()) and gate != "closed"}
        if gate:
            item["owner_gate"] = gate
        if agent in (not_ready or set()):
            item["unavailable_reason"] = "provider not ready or not reachable right now"
        if gate == "closed":
            item["unavailable_reason"] = "closed by the owner (gate)"
        providers.append(item)
    return {
        "ok": True,
        "how_to": ("Say what the job is FOR with role = implement | fix | review | analyze | plan | classify and let agent=auto pick. "
                   "To name a provider pass agent=<agent>; to name a rung pass model_tier = cheap | standard | premium; to name an exact "
                   "model pass model=<id from rungs> together with its agent. Example: MiniMax M3 = agent=\"opencode\", model=\"minimax/MiniMax-M3\". "
                   "There is no separate router to call: the hub is the router. Top models and a model above a provider's coding ceiling "
                   "need the owner's approval; a model not listed here is rejected."),
        "aliases": ALIASES,
        "providers": providers,
    }
