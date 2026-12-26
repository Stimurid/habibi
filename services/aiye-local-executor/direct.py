"""Direct API runs: a small answer-only task does not need an agent CLI (owner 2026-10-15: "a small task cannot carry that many tools").

Measured 2026-10-15: the same trivial task cost ~8-11k tokens through opencode (its tool schemas, its system prompt, the hub's handoff) and needs ~0.3k when the
prompt goes to the model API alone. A job is run DIRECT when it only has to answer from the text it carries: mode audit, no repository, no project/actor context,
and either the caller asks for it (`direct=true`) or the kind is classification / extraction. `direct=false` turns it off. The run is still an ordinary hub job: the
same queue, gates, receipts, logs and spend ledger; only the agent process is a small Python runner (direct_run.py) instead of a CLI.

HUB-MAI-EXPAND-001: MAI may also take answer-only analyze/review (reasoning / code-review) on its standard/premium rungs. Code, a repo, edits, sensitive, structured,
actor/project context or an oversized prompt stay MAI_DIRECT_ONLY.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
WEB_CHAT_AGENTS = ("gemini_web", "deepseek_web", "qwen_web", "zai_web")
DIRECT_AGENTS = ("anthropic", "tyumgu", "openrouter", "mai", *WEB_CHAT_AGENTS)
GEMINI_WEB_MAX_PROMPT_CHARS = 30000   # the web chat is one slow, governed turn: keep prompts short (the endpoint itself allows 600000)
AUTO_KINDS = ("classification", "extraction")
MAI_KINDS = ("classification", "extraction", "reasoning", "code-review")
MAI_ROLES = ("classify", "analyze", "review")
MAX_PROMPT_CHARS = 60000


def prompt_cap(context_tokens: int | None = None) -> int:
    """Largest prompt (chars) a direct run may carry. MAX_PROMPT_CHARS is the ceiling; a model whose live context window (provider_catalog snapshot, in tokens)
    is SMALLER than that lowers it (2 chars per token is the safe side for Russian text, 4000 tokens kept for the answer). Never raises the ceiling."""
    if not context_tokens:
        return MAX_PROMPT_CHARS
    return max(0, min(MAX_PROMPT_CHARS, (int(context_tokens) - 4000) * 2))


def eligible(agent: str, mode: str, spec: dict[str, Any] | None, prompt_chars: int = 0, context_tokens: int | None = None) -> bool:
    spec = spec or {}
    if agent == "local" and spec.get("external_transport") == "SWARM":
        return (mode == "audit" and not any(spec.get(k) for k in
                ("repo","tools","drive_tools","goal_doc","project_target","actor_mount","allow_edits"))
                and spec.get("kind") == "reasoning" and prompt_chars <= prompt_cap(context_tokens)
                and str(spec.get("model") or "") == "local/qwen4-35b-a3b")
    if agent not in DIRECT_AGENTS or mode != "audit" or spec.get("repo") or prompt_chars > prompt_cap(context_tokens):
        return False
    project_target = str(spec.get("project_target") or "").strip().casefold()
    project_needs_cli = bool(project_target and project_target != "chiron-didakt")
    if (spec.get("direct") is False or project_needs_cli or spec.get("actor_mount") or spec.get("goal_doc")
            or spec.get("drive_tools") or spec.get("tools")):   # MCP job tools need an agent CLI (job_tools.py)
        return False
    if agent in WEB_CHAT_AGENTS and (prompt_chars > GEMINI_WEB_MAX_PROMPT_CHARS or spec.get("sensitive")):
        return False                                    # a prompt leaves the machine for Google's consumer chat: never sensitive work
    if agent == "mai" or agent in WEB_CHAT_AGENTS:
        # HUB-MAI-EXPAND-001: answer-only classify/analyze/review may go direct without direct=true;
        # code, edits, structured, sensitive work never does (small code units go through mai_agent.py).
        if spec.get("sensitive") or spec.get("structured") or spec.get("allow_edits") or spec.get("edits_source"):
            return False
        if spec.get("kind") in ("code", "structured") or spec.get("role") in ("implement", "fix"):
            return False
        return spec.get("kind") in MAI_KINDS or spec.get("role") in MAI_ROLES
    return spec.get("direct") is True or spec.get("kind") in AUTO_KINDS


def argv(agent: str, model: str) -> list[str]:
    return [sys.executable, str(HERE / "direct_run.py"), "--agent", agent, "--model", model]
