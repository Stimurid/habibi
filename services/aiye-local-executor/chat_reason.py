"""Why a chat sends work to the hub: the order's `reason`, its `source`, and the soft "small order" hint.

Owner decision 2026-11-25 (soft version, NO refusals): a chat (ChatGPT through the facade) sometimes hands the hub a small
task it could do itself, turning free into paid (Claude/Cursor/Codex spend subscription quota; TyumGU/MAI are free).
So the hub only asks for and records the reason:

  reason (optional): parallelize | other_model | independent_judge | long_running | needs_local_access | other (+ reason_note)
  source: who ordered it (chatgpt_facade | hestia | cli | ...), taken from the entry point, falling back to `client`.
  hint:   a ChatGPT/facade order with NO reason that looks small AND would run on a paid provider is accepted as usual, but
          carries advice `chat_reason_hint` (receipt + submit reply) and is counted in `stats`. Never FAILED, never refused.

Thresholds live in chat_reason.json next to this file (all optional; DEFAULTS below). Kill switch AIYE_CHAT_REASON_HINT=off.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "chat_reason.json"

REASONS = ("parallelize", "other_model", "independent_judge", "long_running", "needs_local_access", "other")
REASON_NOTE_MAX = 300
HINT_CODE = "chat_reason_hint"

DEFAULTS: dict[str, Any] = {
    # an order is "small" when ALL hold: prompt at most this many characters; not code work (kind / role / mode / edits);
    # no repo or new_repo; runs on the local host; no `after` chain; max_seconds at most small_max_seconds
    "small_max_prompt_chars": 1500,
    "small_max_seconds": 900,
    "not_small_kinds": ["code", "code-review", "organ", "indago-hunt"],
    "not_small_roles": ["implement", "fix", "review"],   # when named explicitly by the caller
    # providers whose quota costs real money / subscription: the hint fires only when the order would run there
    "paid_agents": ["claude", "cursor", "codex", "codex2", "anthropic"],
    # which sources are chats that could have done the work themselves
    "hint_sources": ["chatgpt_facade"],
    # owner rule 2026-12-01: these sources MUST say what they take for themselves (own_share) or why they take nothing (reason);
    # an order from them with neither is refused at the entry point (OWN_SHARE_REQUIRED) and nothing is queued
    "require_own_share_sources": ["chatgpt_facade"],
}

OWN_SHARE_CODE = "OWN_SHARE_REQUIRED"
OWN_SHARE_HELP = ("The hub asks every chat that sends it work: what do you take for yourself? Resend the same call with own_share = one sentence "
                  "on the part you do yourself (a task, a part of one, or checking what the hub returns). If you take nothing, say why: "
                  "reason = parallelize | other_model | independent_judge | long_running | needs_local_access | other (+ reason_note). "
                  "Any honest, specific answer is accepted; silence is refused. Nothing was queued.")


def config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        if CONFIG_PATH.exists():
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update({k: v for k, v in loaded.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return cfg


def normalize_reason(raw_reason: Any, raw_note: Any = None) -> tuple[str | None, str | None]:
    """Soft normalisation: an unknown value never fails the order; it becomes `other` with the original kept in the note."""
    reason = str(raw_reason or "").strip().lower().replace("-", "_").replace(" ", "_")
    note = str(raw_note or "").strip()[:REASON_NOTE_MAX] or None
    if not reason:
        return None, note
    if reason not in REASONS:
        note = (f"[given: {str(raw_reason).strip()[:60]}] " + (note or ""))[:REASON_NOTE_MAX].strip()
        reason = "other"
    return reason, note


def source_of(spec: dict[str, Any]) -> str | None:
    """The explicit entry-point source, else derived from the client name (CHATGPT -> chatgpt_facade, HESTIA -> hestia)."""
    explicit = str(spec.get("order_source") or "").strip().lower()[:40]
    if explicit:
        return explicit
    client = str(spec.get("client") or "").strip().upper()
    return {"CHATGPT": "chatgpt_facade", "HESTIA": "hestia", "AIYE": "cli"}.get(client) or (client.lower()[:40] or None)


def enabled() -> bool:
    return os.environ.get("AIYE_CHAT_REASON_HINT", "on").strip().lower() not in ("off", "0", "false", "no")


def own_share_refusal(source: Any, own_share: Any = None, reason: Any = None, reason_note: Any = None) -> dict[str, Any] | None:
    """Entry-point handshake (owner rule 2026-12-01). None = accepted; otherwise the refusal to return to the caller.
    Accepted: a non-empty own_share (3+ characters), or any reason (it is the justification for taking nothing).
    Only the sources in `require_own_share_sources` are asked (chats); local CLI/Claude Code and hub-internal jobs never reach this."""
    if os.environ.get("AIYE_OWN_SHARE", "on").strip().lower() in ("off", "0", "false", "no"):
        return None
    if str(source or "").strip().lower() not in config()["require_own_share_sources"]:
        return None
    if len(str(own_share or "").strip()) >= 3:
        return None
    if str(reason or "").strip() or str(reason_note or "").strip():
        return None
    return {"ok": False, "error": OWN_SHARE_CODE, "what_to_do": OWN_SHARE_HELP}


def looks_small(clean: dict[str, Any], prompt_chars: int, cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg or config()
    if prompt_chars > int(cfg["small_max_prompt_chars"]):
        return False
    if str(clean.get("kind") or "").lower() in cfg["not_small_kinds"]:
        return False
    # only a role the caller NAMED counts (a plain audit order gets role `review` inferred from its mode)
    if clean.get("role_source") == "explicit" and str(clean.get("role") or "").lower() in cfg["not_small_roles"]:
        return False
    if clean.get("mode") == "code" or clean.get("allow_edits") or clean.get("edits_source"):
        return False
    if clean.get("repo") or clean.get("new_repo"):
        return False
    if (clean.get("host") or "local") != "local":
        return False
    if clean.get("after") or clean.get("also_after"):
        return False
    return int(clean.get("max_seconds") or 0) <= int(cfg["small_max_seconds"])


def hint(clean: dict[str, Any], prompt_chars: int) -> dict[str, Any] | None:
    """Advice entry (never a refusal) for a reason-less small chat order that is about to spend a paid provider's quota."""
    if not enabled() or clean.get("order_reason") or clean.get("experiment"):
        return None
    cfg = config()
    if clean.get("order_source") not in cfg["hint_sources"]:
        return None
    if clean.get("agent") not in cfg["paid_agents"]:
        return None
    if not looks_small(clean, prompt_chars, cfg):
        return None
    return {"code": HINT_CODE, "level": "info",
            "message": ("This looks like a task the chat can do itself (short prompt, no repository or edits, local host) and it "
                        f"runs on a paid provider ({clean.get('agent')}). The order is accepted as usual. When sending work to the "
                        "hub, state why with reason = parallelize | other_model | independent_judge | long_running | "
                        "needs_local_access | other (+ reason_note).")}
