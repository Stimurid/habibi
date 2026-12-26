"""Swarm free lane (owner task 2026-12-26): orders of the Swarm (Рой) stop eating the paid limits.

ChatGPT's swarm units arrive with `agent=codex`, a model and (by default for a named agent) `agent_locked=true`. A locked job is never moved by
the router, the owner's pin or sampling, so every unit burned the paid Codex limit. This module rewrites such an order AT INTAKE:

    client in `clients` AND ticket starts with one of `ticket_prefixes` AND the order names a paid executor (or auto)
    -> agent=auto, agent_locked=false, model dropped, `avoid` += the paid executors, original choice kept in spec["swarm_lane"].

Exemptions (the order stays as sent): non-empty `escalation_reason`, `sensitive`, `experiment`, `owner_approved`, `paid_ok` (a non-empty
reason). If every free executor refuses, the intake REFUSES with an explanation (SWARM_FREE_LANE) - it never falls onto a paid one by itself.

Config (not constants): `<root>/swarm_lane.json`. `"enabled": false` switches the whole rule off. Missing file = DEFAULTS below.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

FILE = "swarm_lane.json"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # Paid REVIEW inside the lane (owner 2026-12-26): off = review goes to free executors only; on_demand = a swarm review that asks
    # (paid_review="<reason>") may use a paid reviewer even when its executor is stopped on the panel; always = every swarm review is paid.
    # The owner's stop is never bypassed for any other role.
    "paid_review": "off",
    "clients": ["CHATGPT"],
    # Live prefixes of the swarm tickets seen in <root>/jobs/*/spec.json on 2026-12-26 (CHATGPT client): SG26-R2/R3/R4/HEAD/08/09 and SCIGIT-2612 on codex;
    # SWARM-HUB is the hub-side swarm line. Other ChatGPT lines (WORLD-, PROJECTD-, HYDRA-, HUB-) are NOT swarm and are not touched.
    "ticket_prefixes": ["SG26-", "SCIGIT-", "SWARM-"],
    "paid": ["codex", "codex2", "claude", "cursor", "anthropic"],
    # Extra free candidates appended to the routing rule's own picks for a swarm order (the paid ones are avoided anyway).
    # tyumgu/mai/local edit repositories; the web chats take only answer-only text (direct.eligible filters them per task).
    # Rules whose free extras go BEFORE the rule's own picks: answer-only review/analysis is meant for the web chats first.
    "extras_first": ["code_review", "reasoning_default", "reasoning_long_context"],
    "free_candidates": {
        "code_default": [{"agent": "tyumgu", "model": "tyumgu/qwen3.8-27b-w4a16-awq"},
                         {"agent": "mai", "model": "mai/qwen3.8-27b"},
                         {"agent": "local", "model": "local/qwen4-35b-a3b"}],
        "code_fast": [{"agent": "tyumgu", "model": "tyumgu/qwen3.8-27b-w4a16-awq"},
                      {"agent": "mai", "model": "mai/qwen3.8-flash-next"},
                      {"agent": "local", "model": "local/qwen4-35b-a3b"}],
        "code_review": [{"agent": "deepseek_web", "model": "deepseek-web/deepseek"},
                        {"agent": "gemini_web", "model": "gemini-web/gemini"},
                        {"agent": "zai_web", "model": "zai-web/glm"},
                        {"agent": "qwen_web", "model": "qwen-web/qwen"},
                        {"agent": "mai", "model": "mai/qwen3.8-27b"},
                        {"agent": "tyumgu", "model": "tyumgu/qwen3.8-27b-w4a16-awq"},
                        {"agent": "local", "model": "local/qwen4-35b-a3b"}],
        "reasoning_default": [{"agent": "deepseek_web", "model": "deepseek-web/deepseek"},
                              {"agent": "gemini_web", "model": "gemini-web/gemini"},
                              {"agent": "zai_web", "model": "zai-web/glm"},
                              {"agent": "qwen_web", "model": "qwen-web/qwen"},
                              {"agent": "mai", "model": "mai/qwen3.8-27b"}],
        "reasoning_long_context": [{"agent": "mai", "model": "mai/qwen3.8-27b"},
                                   {"agent": "tyumgu", "model": "tyumgu/qwen3.8-27b-w4a16-awq"},
                                   {"agent": "local", "model": "local/qwen4-35b-a3b"}],
        "structured_output": [{"agent": "tyumgu", "model": "tyumgu/qwen3.8-27b-w4a16-awq"},
                              {"agent": "mai", "model": "mai/qwen3.8-27b"},
                              {"agent": "local", "model": "local/qwen4-35b-a3b"}],
        "classification_or_extraction": [],
        "default": [{"agent": "tyumgu", "model": "tyumgu/qwen3.8-27b-w4a16-awq"},
                    {"agent": "mai", "model": "mai/qwen3.8-27b"},
                    {"agent": "local", "model": "local/qwen4-35b-a3b"}],
    },
}

PAID_REVIEW_MODES = ("off", "on_demand", "always")

# Model families of the free executors (the paid ones are "openai"/"anthropic"/"cursor" by their own name). A free reviewer of ANOTHER family than the
# author is preferred (docs/tasks/SWARM-KANBAN-V1-001.md: an independent reviewer from another family; there is no universal implement/review pair).
FAMILY = {"codex": "openai", "codex2": "openai", "claude": "anthropic", "anthropic": "anthropic", "cursor": "cursor", "gemini": "google",
          "gemini_web": "google", "deepseek_web": "deepseek", "zai_web": "glm", "qwen_web": "qwen", "mai": "qwen", "tyumgu": "qwen",
          "local": "qwen", "openrouter": "nvidia", "opencode": "minimax", "agy": "google", "kimi": "moonshot"}


def family_of(agent: str) -> str:
    return FAMILY.get(str(agent or ""), str(agent or ""))


def paid_review_mode(cfg: dict[str, Any]) -> str:
    mode = str(cfg.get("paid_review") or "off").strip().lower()
    return mode if mode in PAID_REVIEW_MODES else "off"


def paid_review_reason(spec: dict[str, Any]) -> str:
    """The caller's explicit request for a paid reviewer: paid_review="<reason>" (or paid_review=true plus paid_review_reason)."""
    value = spec.get("paid_review")
    if isinstance(value, str) and value.strip() and value.strip().lower() not in ("false", "0", "no", "off"):
        return value.strip()[:300] if value.strip().lower() != "true" else str(spec.get("paid_review_reason") or "").strip()[:300]
    if value is True:
        return str(spec.get("paid_review_reason") or "").strip()[:300]
    return ""


def review_quality(reviewer_agent: str, author_paid: bool, cfg: dict[str, Any]) -> str | None:
    """Label written to spec and receipt when a swarm review runs on a free executor."""
    if reviewer_agent in set(cfg.get("paid") or []):
        return None
    return "degraded_free_after_paid" if author_paid else "free"


def status(root: Path | None) -> dict[str, Any]:
    """What the dashboard / data.json shows: the switch and the rule's scope."""
    cfg = load(root)
    return {"enabled": bool(cfg.get("enabled")), "paid_review": paid_review_mode(cfg), "clients": cfg.get("clients"),
            "ticket_prefixes": cfg.get("ticket_prefixes"), "paid": cfg.get("paid")}


# Free executors that edit a repository (the generic route() keeps tyumgu/mai out of repo edits; a swarm order may use them).
REPO_FREE = frozenset({"tyumgu", "mai", "local"})


def load(root: Path | None) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULTS))
    if root is None:
        return cfg
    try:
        raw = json.loads((Path(root) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key in cfg and not key.startswith("_"):
                cfg[key] = value
    return cfg


def _upper_set(values: Any) -> set[str]:
    return {str(v).strip().upper() for v in (values or []) if str(v).strip()}


def exemption(spec: dict[str, Any]) -> str | None:
    """The explicit reason an order keeps its paid executor, or None."""
    if str(spec.get("escalation_reason") or "").strip():
        return "escalation_reason"
    if str(spec.get("paid_ok") or "").strip():
        return "paid_ok"
    if spec.get("sensitive"):
        return "sensitive"
    if str(spec.get("experiment") or "").strip():
        return "experiment"
    if str(spec.get("owner_approved") or "").strip():
        return "owner_approved"
    return None


def is_swarm_order(cfg: dict[str, Any], spec: dict[str, Any], ticket: str | None) -> bool:
    if not cfg.get("enabled"):
        return False
    if spec.get("swarm_pool") or spec.get("swarm_call"):
        return False                            # the hub's own volunteer-call machinery names its agents on purpose
    if str(spec.get("client") or "").strip().upper() not in _upper_set(cfg.get("clients")):
        return False
    t = str(ticket or "").strip().upper()
    return bool(t) and any(t.startswith(p) for p in _upper_set(cfg.get("ticket_prefixes")))


def apply(root: Path | None, spec: dict[str, Any], ticket: str | None, role: str = "") -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Return (spec, note). note is None when the rule does not apply; the spec is returned untouched then.
    A lane member (CHATGPT + swarm ticket) carries swarm_member=true even when nothing is rewritten."""
    cfg = load(root)
    if not is_swarm_order(cfg, spec, ticket):
        return spec, None
    spec = {**spec, "swarm_member": True}
    prior = spec.get("swarm_lane")
    if isinstance(prior, dict) and prior.get("rewritten") is False:
        return spec, prior                      # kept on a paid executor by an explicit reason; hub retries keep that too
    if isinstance(prior, dict) and prior.get("rewritten"):
        paid = [str(a) for a in cfg.get("paid") or []]
        avoid = list(dict.fromkeys([*(spec.get("avoid") or []), *paid]))
        agent = str(spec.get("agent") or "").lower()
        if agent in paid:       # a hub retry or hand-over that fell back onto a paid executor: put it back on the lane
            return {**spec, "agent": "auto", "agent_locked": False, "model": "", "avoid": avoid}, prior
        return {**spec, "avoid": avoid}, prior
    paid = [str(a) for a in cfg.get("paid") or []]
    agent = str(spec.get("agent") or "auto").lower()
    if agent != "auto" and agent not in paid:
        return spec, None                       # a free executor was named: nothing to rewrite
    mode = paid_review_mode(cfg)
    asked = paid_review_reason(spec)
    if role == "review" and (mode == "always" or (mode == "on_demand" and asked)):
        opened = {"mode": mode, "reason": asked or "paid_review=always in swarm_lane.json"}
        return ({**spec, "paid_review_open": opened},
                {"from_agent": agent, "from_model": str(spec.get("model") or ""), "rewritten": False, "paid_review": opened,
                 "reason": f"paid review opened ({mode}): the paid reviewer is allowed even when its executor is stopped on the panel; only for role review"})
    why = exemption(spec)
    if role == "review" and asked and mode == "off":
        spec = {**spec, "paid_review_ignored": "paid_review is off in swarm_lane.json"}
    if why:
        return spec, {"from_agent": agent, "from_model": str(spec.get("model") or ""), "rewritten": False,
                      "reason": f"kept on {agent}: {why} is set"}
    avoid = list(dict.fromkeys([*(spec.get("avoid") or []), *paid]))
    note = {"from_agent": agent, "from_model": str(spec.get("model") or ""), "from_locked": spec.get("agent_locked"),
            "rewritten": True,
            "reason": "swarm order of a ChatGPT client goes to the free lane (owner 2026-12-26): paid executors are avoided; "
                      "pass paid_ok='<why>' or escalation_reason='<job id: what failed>' to keep a paid one"}
    new = {**spec, "agent": "auto", "agent_locked": False, "model": "", "avoid": avoid, "swarm_lane": note}
    return new, note


def advice(note: dict[str, Any] | None) -> dict[str, Any] | None:
    if not note:
        return None
    if note.get("paid_review"):
        return {"code": "swarm_paid_review_open", "level": "warn",
                "message": (f"swarm free lane: paid_review={note['paid_review']['mode']} opened the paid reviewer for this review "
                            f"({note['paid_review']['reason']}); a stop on the panel does not hold this review (role review only).")}
    if not note.get("rewritten"):
        return {"code": "swarm_lane_kept_paid", "level": "info",
                "message": f"swarm free lane: this order keeps {note.get('from_agent')} ({note.get('reason')})."}
    return {"code": "swarm_free_lane", "level": "warn",
            "message": (f"swarm free lane: you named {note['from_agent']}"
                        f"{'/' + note['from_model'] if note.get('from_model') else ''}; the hub moved this swarm order to agent=auto on the FREE executors "
                        "(tyumgu, mai, local, web chats, openrouter) and avoids the paid ones (it will wait in a free queue, never spill onto a paid one). "
                        "Need a paid executor? Resubmit with paid_ok='<reason>' or escalation_reason='<job id: what failed>'."),
            "swarm_lane": note}


def candidates(root: Path | None, rule_name: str, picks: list[dict[str, Any]], task: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule picks without the paid executors plus the configured free extras for this rule (deduplicated, order kept)."""
    cfg = load(root)
    paid = set(cfg.get("paid") or [])
    extra = (cfg.get("free_candidates") or {}).get(rule_name)
    if extra is None:
        extra = (cfg.get("free_candidates") or {}).get("default") or []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    own = [p for p in picks if p.get("agent") not in paid]
    ordered = [*extra, *own] if rule_name in (cfg.get("extras_first") or []) else [*own, *extra]
    author = str(task.get("author_agent") or "")
    if task.get("role") == "review" and author:     # another family than the author first, the order inside a group is kept
        fam = family_of(author)
        ordered = [c for c in ordered if family_of(c.get("agent")) != fam] + [c for c in ordered if family_of(c.get("agent")) == fam]
    for c in ordered:
        key = (str(c.get("agent")), str(c.get("model") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


def refusal(exc: Exception, note: dict[str, Any] | None) -> ValueError | None:
    """A free-lane order that no free executor can take is refused with an explanation, never moved to a paid one."""
    if not note or not note.get("rewritten"):
        return None
    text = str(exc)
    if text.startswith("SWARM_FREE_LANE"):
        return None
    return ValueError(f"SWARM_FREE_LANE: {text} | This swarm order was moved off {note.get('from_agent')} to the free executors and none of them can take it now "
                      "(all busy-refused, blocked, not ready or not eligible). Nothing was queued and no paid executor was tried. "
                      "Retry later, or resubmit with paid_ok='<reason>' (or escalation_reason) to run it on a paid executor.")
