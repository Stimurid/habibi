"""Evidence-only assessment of whether a job deserves the top model rung (HUB-TOPGATE-001, owner 2026-10-20).

Background: job jx-5d98273b1cc6 (role analyze, kind code, mode code - a security-sensitive review+plan
author) was silently rerouted from opus to sonnet at launch (model_source=ceiling_reroute_at_start)
because mode=code made executor.is_coding_work() true for a role that never edits the repository. A
plan/analysis author is not coding work even when it writes a document into a branch - see the
edits_source parameter on executor.is_coding_work().

``assess()`` is pure: no network, no filesystem, no clock. It takes the caller's job spec and a
caller-gathered ``history`` of prior same-ticket+role outcomes, and returns only the evidence found.
AIYE_TOP_GATE controls what the hub DOES with that evidence, not what this module computes:
  advice (default) - executor.py records assess()'s result on the spec; routing is never changed.
  enforce          - same evidence, plus the rate cap below can REFUSE a job (HUB-TOPGATE-002).
  off              - executor.py skips calling assess() (and the cap) altogether.
Keyword lists and thresholds are tuned in routing_rules.json's "top_gate" section, not here, so the
owner can retune them without a code change.

``rate_cap()`` (HUB-TOPGATE-002 item 3) is the second, separate piece of evidence: premium+extra
jobs may be at most ``top_gate.max_share`` (default 10%) of the trailing 24h's auto-routed and
explicit jobs. It is pure too: executor.py gathers the 24h population from disk (see
``executor.top_gate_population``) and passes it in, the same caller-gathered-evidence shape as
``assess()``'s ``history``. A review job whose premium/extra tier comes from the ALREADY-MANDATORY
reviewer-strength rule (models.json's ``roles.review.tier`` plus the reviewer-must-not-be-weaker
check in ``executor.validate``) is not an elective top_gate escalation, so it is exempt from the
cap count entirely - it neither inflates the denominator nor counts as a premium hit. A review that
lands below premium (the reviewer rule did NOT demand top, e.g. a weaker-reviewer fallback) is an
ordinary population member like any other role. This module never decides what the cap refusal
looks like (that is executor.validate's job, in both modes); it only answers "would this job's tier
push the trailing share over the limit".
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

RULES_FILE = Path(__file__).resolve().parent / "routing_rules.json"
MODES = ("advice", "enforce", "off")
# executor.is_coding_work's two mutating roles: a bare why_top never suffices for these alone (owner: a
# plan/analysis author saying "trust me" is not the same signal as one that actually edits source).
CODING_ROLES = ("implement", "fix")
DEFAULT_ROLE_KIND_SIGNALS = ("plan", "analyze", "review", "architecture")
# Ratings/verdicts that count as a QUALITY failure licensing one step up (never more - see assess()).
QUALITY_FAILURE_RATINGS = ("rework", "rejected")


def mode() -> str:
    """AIYE_TOP_GATE kill switch: advice (default) | enforce | off."""
    value = os.environ.get("AIYE_TOP_GATE", "advice").strip().lower()
    return value if value in MODES else "advice"


def _rules() -> dict[str, Any]:
    try:
        data = RULES_FILE.read_bytes()
    except OSError:
        return {}
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        return json.loads(data.decode(encoding)).get("top_gate") or {}
    except ValueError:
        return {}


def _risk_hits(spec: dict[str, Any], keywords: list[str]) -> list[str]:
    text = " ".join(str(spec.get(k) or "") for k in ("prompt", "purpose")).lower()
    text += " " + " ".join(str(p) for p in (spec.get("paths") or spec.get("files") or [])).lower()
    text += " " + str(spec.get("repo") or "").lower()
    hits = []
    for kw in keywords:
        if kw and re.search(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", text):
            hits.append(kw)
    return sorted(set(hits))


def _failure_reason(rec: dict[str, Any]) -> str | None:
    """Why a prior same-ticket+role job counts as a QUALITY failure (not merely a budget/provider retry)."""
    rating = str(rec.get("rating") or "").lower()
    if rating in QUALITY_FAILURE_RATINGS:
        return f"rating={rating}"
    if str(rec.get("review_verdict") or "").lower() == "rework":
        return "review_verdict=rework"
    if rec.get("max_turns_exhausted"):
        return "max_turns_exhausted"
    if str(rec.get("quality") or "").upper() == "SUSPECT_EMPTY":
        return "quality=SUSPECT_EMPTY"
    return None


def assess(spec: dict[str, Any], history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """{"needs_top": bool, "reasons": [str, ...]}.

    ``spec`` is the job spec (role/kind/mode already resolved by the caller). ``history`` is the
    caller-gathered list of prior job records for the SAME ticket, each optionally carrying
    ``role``, ``job_id``, ``rating``, ``review_verdict``, ``max_turns_exhausted``, ``quality`` -
    whatever the caller could read from disk; an empty list means "no history gathered yet",
    not "no prior jobs".
    """
    rules = _rules()
    role = str(spec.get("role") or "").lower()
    kind = str(spec.get("kind") or "").lower()
    reasons: list[str] = []

    role_kind_signals = {str(s).lower() for s in (rules.get("role_kind_signals") or DEFAULT_ROLE_KIND_SIGNALS)}
    if role in role_kind_signals or kind in role_kind_signals or "architecture" in kind:
        reasons.append(f"role_or_kind:{role or kind}")

    hits = _risk_hits(spec, [str(k).lower() for k in (rules.get("risk_keywords") or [])])
    if hits:
        reasons.append("risk_keywords:" + ",".join(hits[:5]))

    threshold = int(rules.get("prompt_chars_threshold", 12000))
    prompt_chars = len(str(spec.get("prompt") or ""))
    if prompt_chars > threshold:
        reasons.append(f"size_prompt_chars:{prompt_chars}>{threshold}")
    if spec.get("long_context"):
        reasons.append("size_long_context")
    max_files = int(rules.get("max_named_files", 8))
    named_files = spec.get("paths") or spec.get("files") or []
    if len(named_files) > max_files:
        reasons.append(f"size_named_files:{len(named_files)}>{max_files}")

    # One qualifying prior failure is enough evidence; stop at the first match so this never
    # licenses more than ONE step up no matter how many prior failures exist (owner 2026-10-20).
    for rec in history or []:
        if (rec.get("ticket") and rec.get("ticket") == spec.get("ticket")
                and str(rec.get("role") or "").lower() == role):
            why = _failure_reason(rec)
            if why:
                reasons.append(f"escalation_by_failure:{rec.get('job_id', '?')}:{why}")
                break

    why_top = str(spec.get("why_top") or "").strip()
    min_chars = int(rules.get("why_top_min_chars", 20))
    has_why_top = len(why_top) >= min_chars
    if has_why_top:
        reasons.append(f"why_top:{why_top[:80]}")

    substantive = [r for r in reasons if not r.startswith("why_top:")]
    needs_top = bool(substantive) or (has_why_top and role not in CODING_ROLES)
    return {"needs_top": needs_top, "reasons": reasons}


DEFAULT_MAX_SHARE = 0.10
TOP_TIERS = ("premium", "extra")


def review_exempt_from_cap(role: str, tier: str) -> bool:
    """True when a review's premium/extra tier is already mandatory (models.json's
    roles.review.tier, enforced by executor.validate's reviewer-must-not-be-weaker check), so it
    is not an elective top_gate escalation and must not consume or inflate the rate cap's quota.
    A review that is NOT at a top tier (the mandatory rule did not apply, e.g. a weaker-reviewer
    fallback while top capacity is exhausted) is an ordinary population member, not exempt."""
    return role == "review" and tier in TOP_TIERS


def rate_cap(role: str, tier: str, jobs_24h: list[dict[str, Any]] | None = None,
            rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """{"cap_used", "cap_reached", "exempt", "population", "premium_count", "max_share"}.

    ``jobs_24h`` is the caller-gathered trailing-24h population (each item at least {"role",
    "model_tier"} - see executor.top_gate_population), already filtered to auto-routed and
    explicit jobs (an owner PINNED decision is not elective, so it must not be in this list) and
    to non-experiment jobs (the experiment channel owns its own choice, per resolve_model). This
    function only reads that list and the rules dict; no filesystem, no clock.

    ``cap_used`` is the trailing share BEFORE this job (premium+extra count / population size among
    jobs not exempt per review_exempt_from_cap); ``cap_reached`` is True when this job's own tier is
    premium/extra, it is not itself exempt, and the trailing share has already reached max_share -
    the simple, cheap-to-reason-about reading of "may be at most max_share of the last 24h", not a
    predictive what-if for the one job being added.
    """
    rules = rules if rules is not None else _rules()
    max_share = float(rules.get("max_share", DEFAULT_MAX_SHARE))
    population = [j for j in (jobs_24h or [])
                 if not review_exempt_from_cap(str(j.get("role") or "").lower(), str(j.get("model_tier") or "").lower())]
    total = len(population)
    premium_count = sum(1 for j in population if str(j.get("model_tier") or "").lower() in TOP_TIERS)
    cap_used = round(premium_count / total, 3) if total else 0.0
    exempt = review_exempt_from_cap(role, tier)
    cap_reached = bool(not exempt and tier in TOP_TIERS and total > 0 and cap_used >= max_share)
    return {"cap_used": cap_used, "cap_reached": cap_reached, "exempt": exempt,
            "population": total, "premium_count": premium_count, "max_share": max_share}
