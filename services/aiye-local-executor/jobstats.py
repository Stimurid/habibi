"""What actually happened, per (agent, model, role): the evidence behind model advice.

Stdlib only. Reads job spec/receipt/rating files; changes nothing. The point (owner, 2026-10-11): a
caller that knows nothing about models should still learn that a larger, pricier model holds the whole
better (review, architecture, long handoffs) and a smaller one codes cheaper — from outcomes, not
from folklore. Experiments (jobs deliberately sent to an unusual model) are kept, flagged, and never
counted as misuse.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any, Optional

import json_cache

SIZE_BUCKETS = ((2_000, "S"), (8_000, "M"), (30_000, "L"))
MIN_EVIDENCE = 5
BAD_QUALITY = {"SUSPECT_EMPTY", "INCOMPLETE", "TESTS_FAILED"}
# HUB-DELIVERED-STATUS-001: real work the hub could not get reviewed/tested by a human. Neither a clean first-pass
# accept nor a failure: its own bucket, kept out of ok_rate so it cannot inflate first-pass acceptance.
UNVERIFIED_QUALITY = {"DELIVERED_UNVERIFIED"}


def size_bucket(prompt_chars: int) -> str:
    for limit, name in SIZE_BUCKETS:
        if prompt_chars < limit:
            return name
    return "XL"


def _read(path: Path) -> Optional[dict[str, Any]]:
    try:
        return json_cache.read(path)
    except (OSError, ValueError):
        return None


def _text_chars(data: bytes) -> int:
    return len(data.decode("utf-8").replace("\r\n", "\n"))


_RECORDS_CACHE: dict[str, Any] = {"key": None, "rows": []}
RECORDS_CACHE_SECONDS = 20.0


def _records_key(root: Path) -> tuple[Any, ...]:
    """Cheap fingerprint of what load_records reads: a receipt or rating appears as a NEW file, which changes its job folder's mtime."""
    try:
        folders = list((root / "jobs").glob("jx-*"))
        newest = max((f.stat().st_mtime_ns for f in folders), default=0)
    except OSError:
        return (None,)
    return (str(root), len(folders), newest)


def load_records(root: Path) -> list[dict[str, Any]]:
    """Every submit/advise/route/estimate call reads ALL job reports: 470 folders x 4 files + the review log, thousands of reads per call, and
    the supervisor's own dispatch loop made such calls continuously (profile 2026-11-24: 1.5 cores, queued jobs starved). A short-lived cache,
    refreshed when a job folder changes or after RECORDS_CACHE_SECONDS, keeps callers consistent enough: the data is statistics."""
    import time as _time
    key = _records_key(root)
    hit = _RECORDS_CACHE
    if hit["key"] == key and _time.monotonic() - hit.get("at", 0.0) < RECORDS_CACHE_SECONDS:
        return [dict(r) for r in hit["rows"]]
    rows = _load_records_uncached(root)
    _RECORDS_CACHE.update(key=key, rows=rows, at=_time.monotonic())
    return [dict(r) for r in rows]


def _load_records_uncached(root: Path) -> list[dict[str, Any]]:
    out = []
    try:                       # what independent reviewers said about each author job (accepted / rework): evidence about the AUTHOR's model
        import verdicts
        reviewed = verdicts.review_verdicts(root)
    except Exception:  # noqa: BLE001 - the stats must never break because a review log is odd
        reviewed = {}
    for folder in sorted((root / "jobs").glob("jx-*")):
        spec, receipt = _read(folder / "spec.json"), _read(folder / "receipt.json")
        if not spec or not receipt:
            continue                                   # still queued/running: no outcome yet
        rating = _read(folder / "rating.json") or {}
        rated_by = "owner" if rating.get("verdict") else None
        fail_cats = list((reviewed.get(spec["job_id"]) or {}).get("categories") or [])
        if not rating.get("verdict") and spec["job_id"] in reviewed:        # the owner's rating wins; otherwise the reviewer's verdict counts
            rating = {"verdict": reviewed[spec["job_id"]]["verdict"]}
            rated_by = "review: " + reviewed[spec["job_id"]]["reviewer"]
        started, ended = receipt.get("started_at"), receipt.get("ended_at")
        seconds = None
        if started and ended:
            from datetime import datetime
            seconds = (datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds()
        try:
            prompt_chars = json_cache.derived(folder / "prompt.txt", "chars", _text_chars)
        except FileNotFoundError:
            prompt_chars = 0
        diag = receipt.get("diagnosis") or {}
        out.append({
            "job_id": spec["job_id"], "agent": spec["agent"], "model": spec.get("model") or "(cli default)",
            "tier": spec.get("model_tier"), "role": spec.get("role") or "unknown", "kind": spec.get("kind"),
            "mode": spec.get("mode"), "size": size_bucket(prompt_chars),
            "state": receipt.get("state"), "quality": receipt.get("quality"), "diag": diag.get("class"),
            "seconds": seconds, "attempt": spec.get("attempt", 1), "retry_of": spec.get("retry_of"),
            "experiment": bool(spec.get("experiment")), "ticket": spec.get("ticket"),
            "rating": rating.get("verdict"), "rated_by": rated_by, "client": spec.get("client"),
            "fail_cats": fail_cats if rating.get("verdict") in ("rework", "rejected") else [],
            "ticket_ts": spec.get("created_at"),
            "reason": spec.get("order_reason"), "source": spec.get("order_source"),
            "hinted": any((a or {}).get("code") == "chat_reason_hint" for a in (spec.get("advice") or [])),
        })
    return out


def _ok(r: dict[str, Any]) -> bool:
    return r["state"] == "SUCCEEDED" and r["quality"] not in BAD_QUALITY and r["quality"] not in UNVERIFIED_QUALITY


def summarize(records: list[dict[str, Any]], include_experiments: bool = True) -> list[dict[str, Any]]:
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for r in records:
        groups.setdefault((r["agent"], r["model"], r["role"], r["experiment"]), []).append(r)
    rows = []
    for (agent, model, role, experiment), rs in sorted(groups.items()):
        if experiment and not include_experiments:
            continue
        n = len(rs)
        secs = [r["seconds"] for r in rs if r["seconds"] is not None]
        rated = [r for r in rs if r["rating"]]
        cats: dict[str, int] = {}
        for r in rs:
            for c in r.get("fail_cats") or []:
                cats[c] = cats.get(c, 0) + 1
        rows.append({
            "agent": agent, "model": model, "role": role, "experiment": experiment, "n": n,
            "ok_rate": round(sum(_ok(r) for r in rs) / n, 2),
            "empty_rate": round(sum(r["quality"] in BAD_QUALITY for r in rs) / n, 2),
            "delivered_unverified_rate": round(sum(r["quality"] in UNVERIFIED_QUALITY for r in rs) / n, 2),
            "max_turns_rate": round(sum(r["diag"] == "max_turns" for r in rs) / n, 2),
            "limit_rate": round(sum(r["diag"] == "limit" for r in rs) / n, 2),
            "median_seconds": round(statistics.median(secs)) if secs else None,
            "rated": len(rated),
            "rework_rate": round(sum(r["rating"] in ("rework", "rejected") for r in rated) / len(rated), 2) if rated else None,
            "confidence": "ok" if n >= MIN_EVIDENCE else f"low (n<{MIN_EVIDENCE})",
            "weak_spots": sorted(cats, key=lambda c: (-cats[c], c))[:3], "fail_categories": cats,
        })
    return rows


def summarize_by_tier(records: list[dict[str, Any]], include_experiments: bool = True) -> list[dict[str, Any]]:
    """Outcomes pooled per (tier, role) instead of per (agent, model, role): the evidence behind
    HUB-TOPGATE-002 item 4 - whether the middle rung (standard) already holds up for a role, without
    having to compare one model at a time. ``first_pass_rate`` is accepted / rated, the same
    first-pass definition rework.py already uses (a reviewed job that was not sent back)."""
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for r in records:
        if r.get("experiment") and not include_experiments:
            continue
        groups.setdefault((r.get("tier") or "(none)", r["role"]), []).append(r)
    rows = []
    for (tier, role), rs in sorted(groups.items()):
        rated = [r for r in rs if r["rating"]]
        accepted = sum(r["rating"] == "accepted" for r in rated)
        rows.append({
            "tier": tier, "role": role, "n": len(rs), "rated": len(rated),
            "first_pass_rate": round(accepted / len(rated), 2) if rated else None,
            "confidence": "ok" if len(rated) >= MIN_EVIDENCE else f"low (n<{MIN_EVIDENCE})",
        })
    return rows


def format_tier_table(rows: list[dict[str, Any]]) -> str:
    head = f"{'tier':9s} {'role':10s} {'n':>4s} {'rated':>6s} {'first_pass':>11s}  confidence"
    lines = [head]
    for r in rows:
        fp = "-" if r["first_pass_rate"] is None else f"{r['first_pass_rate']:.0%}"
        lines.append(f"{r['tier']:9s} {r['role']:10s} {r['n']:4d} {r['rated']:6d} {fp:>11s}  {r['confidence']}")
    return "\n".join(lines)


def _record_source(r: dict[str, Any]) -> str:
    if r.get("source"):
        return str(r["source"])
    return {"CHATGPT": "chatgpt_facade", "HESTIA": "hestia", "AIYE": "cli"}.get(str(r.get("client") or "").upper()) or str(r.get("client") or "unknown").lower()


def summarize_by_reason(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Orders per (source, reason): how many, how many ran on a paid provider, how many got the `chat_reason_hint`
    ("looks like a task the chat can do itself; say why you use the hub"). Counting only, no verdict (owner 2026-11-25)."""
    import chat_reason
    paid = set(chat_reason.config()["paid_agents"])
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for r in records:
        groups.setdefault((_record_source(r), r.get("reason") or "(none)"), []).append(r)
    return [{"source": src, "reason": reason, "n": len(rs), "paid": sum(x["agent"] in paid for x in rs),
             "hinted": sum(bool(x.get("hinted")) for x in rs)} for (src, reason), rs in sorted(groups.items())]


def format_reason_table(rows: list[dict[str, Any]]) -> str:
    lines = [f"{'source':16s} {'reason':20s} {'n':>5s} {'paid':>5s} {'hinted':>7s}"]
    lines += [f"{r['source'][:16]:16s} {r['reason'][:20]:20s} {r['n']:5d} {r['paid']:5d} {r['hinted']:7d}" for r in rows]
    lines.append("hinted = accepted without a reason, looked small, ran on a paid provider (advice chat_reason_hint, never a refusal)")
    return "\n".join(lines)


def evidence_for(rows: list[dict[str, Any]], agent: str, model: str, role: str) -> Optional[dict[str, Any]]:
    for r in rows:
        if (r["agent"], r["model"], r["role"], r["experiment"]) == (agent, model or "(cli default)", role, False):
            return r
    return None


def cost_per_accepted(rows: list[dict[str, Any]], agent: str, model: str, role: str) -> Optional[dict[str, Any]]:
    """USD per ACCEPTED result for one (agent, model, role): the model's own output-token price
    (models.json prices_usd_per_mtok, via executor.price_out) times rework.quality_cost's first-pass-adjusted
    multiplier - a cheap model that fails first time half as often is not cheaper (HUB-FORECAST-GATE-001).
    None when the price table has no confirmed number for this model: absence stays honest, never a silent 0."""
    import executor as ex
    import rework
    price = ex.price_out(agent, model)
    if price is None:
        return None
    fp = rework.first_pass(rows, agent, model, role)
    return {"usd_per_mtok_accepted": round(rework.quality_cost(price, fp["p"]), 4),
            "price_out_usd_per_mtok": price, "p_first_pass": fp["p"], "p_first_pass_basis": fp["basis"]}


def format_table(rows: list[dict[str, Any]]) -> str:
    head = (f"{'agent':9s} {'model':32s} {'role':10s} {'n':>3s} {'ok':>5s} {'empty':>6s} {'turns':>6s} {'limit':>6s} "
            f"{'unver':>6s} {'med_s':>6s} {'rework':>7s}  confidence")
    lines = [head]
    for r in rows:
        rw = "-" if r["rework_rate"] is None else f"{r['rework_rate']:.0%}"
        flag = "*" if r["experiment"] else " "
        lines.append(f"{r['agent']:9s} {r['model'][:32]:32s} {r['role']:10s} {r['n']:3d} {r['ok_rate']:5.0%} "
                     f"{r['empty_rate']:6.0%} {r['max_turns_rate']:6.0%} {r['limit_rate']:6.0%} "
                     f"{r['delivered_unverified_rate']:6.0%} "
                     f"{(r['median_seconds'] if r['median_seconds'] is not None else '-')!s:>6s} {rw:>7s}  {r['confidence']}{flag}")
    lines.append("* = deliberate experiment (counted separately, never treated as misuse)")
    lines.append("unver = DELIVERED_UNVERIFIED: hub snapshot-committed real work the author could not get tested/reviewed itself (not counted in ok)")
    return "\n".join(lines)
