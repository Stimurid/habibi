"""Forecasts that count on rework (owner 2026-10-13: "the forecasts assume everything works the first time - distorted optimism").

A model's FIRST-PASS rate for a role is the share of its jobs that an independent reviewer (or the owner) accepted without sending them back. With a small
evidence base the observed rate is pulled toward a prior (a pseudo-sample of PRIOR_WEIGHT jobs), so two lucky jobs do not make a model look perfect and two
bad ones do not condemn it. If the first pass has probability p, the number of extra fix-and-review cycles is geometric: (1 - p) / p on average.

  expected = base + review + cycles * (FIX_RATIO * base + review)        optimistic = base + review        pessimistic = base + review + max(2, cycles + 1) cycles

Honest limits: the priors are guesses (marked as such in `basis`); a cycle is assumed to cost half the original work plus a review; tokens are not forecast.
"""
from __future__ import annotations

from typing import Any, Optional

PRIOR_PASS = {"implement": 0.70, "fix": 0.75, "classify": 0.90, "analyze": 0.85, "plan": 0.85, "doc": 0.85, "review": 0.90}
PRIOR_WEIGHT = 5
FIX_RATIO = 0.5
MAX_CYCLES = 3.0
DEFAULT_REVIEW_SECONDS = 240


CALIBRATE_MIN = 30        # reviewed jobs of a role (all models together) before the guessed prior is replaced by the measured pooled rate
CALIBRATE_CLAMP = (0.2, 0.95)


def prior_for(rows: list[dict[str, Any]], role: str) -> tuple[float, str]:
    """(prior, how) for a role. The static guess until at least CALIBRATE_MIN reviewed jobs of that role exist across all models; after that the
    pooled observed first-pass rate (clamped), so the priors stop being folklore as evidence accumulates (B17 5)."""
    static = PRIOR_PASS.get(role, 0.75)
    pooled_n = sum((r.get("rated") or 0) for r in rows if r["role"] == role and not r.get("experiment") and r.get("rework_rate") is not None)
    if pooled_n < CALIBRATE_MIN:
        return static, f"guessed prior {static:.0%}"
    ok = sum((r["rated"] or 0) * (1.0 - r["rework_rate"]) for r in rows if r["role"] == role and not r.get("experiment") and r.get("rework_rate") is not None)
    pooled = min(max(ok / pooled_n, CALIBRATE_CLAMP[0]), CALIBRATE_CLAMP[1])
    return round(pooled, 3), f"prior calibrated from {pooled_n} reviewed {role} jobs: {pooled:.0%}"


def first_pass(rows: list[dict[str, Any]], agent: str, model: str, role: str) -> dict[str, Any]:
    """{p, n, basis} for one (agent, model, role) from jobstats.summarize rows (non-experiment rows only)."""
    prior, prior_how = prior_for(rows, role)
    row = next((r for r in rows if (r["agent"], r["model"], r["role"]) == (agent, model or "(cli default)", role) and not r.get("experiment")), None)
    rated = (row or {}).get("rated") or 0
    if not row or not rated or row.get("rework_rate") is None:
        return {"p": prior, "n": 0, "basis": f"{prior_how} (no reviewed jobs for {agent}/{model or 'default'} as {role})"}
    observed = 1.0 - row["rework_rate"]
    p = (observed * rated + prior * PRIOR_WEIGHT) / (rated + PRIOR_WEIGHT)
    weak = (row or {}).get("weak_spots") or []
    return {"p": round(p, 3), "n": rated, "weak_spots": weak,
            "basis": f"{observed:.0%} first-pass in {rated} reviewed job(s), pulled toward the {prior:.0%} prior ({prior_how}) -> {p:.0%}"
                     + (f"; usually fails on: {', '.join(weak)}" if weak else "")}


def expected(base_seconds: float, p: float, review_seconds: Optional[float] = None) -> dict[str, float]:
    review = DEFAULT_REVIEW_SECONDS if review_seconds is None else review_seconds
    p = min(max(p, 0.05), 1.0)
    cycles = min((1.0 - p) / p, MAX_CYCLES)
    per_cycle = FIX_RATIO * base_seconds + review
    worst = max(2.0, cycles + 1.0)               # never below the expectation: with hopeless odds the expectation is already 3 cycles
    return {"optimistic": round(base_seconds + review), "expected": round(base_seconds + review + cycles * per_cycle),
            "pessimistic": round(base_seconds + review + worst * per_cycle), "cycles": round(cycles, 2)}


def review_seconds(rows: list[dict[str, Any]]) -> float:
    """Typical length of one review: the median of the hub's own review jobs (any agent), else the default."""
    meds = sorted(r["median_seconds"] for r in rows if r["role"] == "review" and r.get("median_seconds") and not r.get("experiment"))
    return float(meds[len(meds) // 2]) if meds else float(DEFAULT_REVIEW_SECONDS)


def cycles_for(p: float) -> float:
    """Expected extra fix-and-review cycles when the first pass has probability p."""
    p = min(max(p, 0.05), 1.0)
    return min((1.0 - p) / p, MAX_CYCLES)


def quality_cost(price: float, p: float) -> float:
    """Price of ONE ACCEPTED result in output-price units: the first attempt plus the expected fix cycles (each costs FIX_RATIO of the original).
    A model that is 3x cheaper but passes first time half as often is not cheaper: that is the point of B17(1)."""
    return price * (1.0 + cycles_for(p) * FIX_RATIO)


DEFAULT_PARALLEL = 2
WINDOW_DAYS = 14


def project_forecast(records: list[dict[str, Any]], rows: list[dict[str, Any]], remaining: int, prefix: str = "", parallel: int = 0,
                     role: str = "implement") -> dict[str, Any]:
    """HOW LONG UNTIL THE PROJECT IS DONE (B17 3): the backlog's remaining items x the measured cost of ONE ACCEPTED item, with ranges, never one date.

    `records` = jobstats.load_records (a project = the tickets that start with `prefix`; empty prefix = the whole hub), `rows` = jobstats.summarize.
    One item costs base (median seconds of the scope's author jobs, else of all `role` jobs, else 10 min) + a review, plus the expected fix-and-review cycles
    from the scope's pooled first-pass odds (prior-blended, see first_pass). Items run `parallel` at a time (default 2; the hub's slots allow more but
    reviews and dependencies serialise a part of it). Optimistic = everything passes first time; pessimistic = two extra cycles on every item.
    A measured cross-check (all jobs' seconds on the scope divided by accepted author results) is shown when at least 5 accepted results exist."""
    scope = [r for r in records if not r.get("experiment") and (not prefix or str(r.get("ticket") or "").startswith(prefix))]
    authors = [r for r in scope if r["role"] in ("implement", "fix")]
    secs = sorted(r["seconds"] for r in authors if r["seconds"])
    if not secs:
        secs = sorted(r["seconds"] for r in records if r["role"] == role and r["seconds"] and not r.get("experiment"))
    base = float(secs[len(secs) // 2]) if secs else 600.0
    base_basis = (f"median {base:.0f}s of {len(secs)} author job(s)" + ("" if authors else " (no jobs on this scope: hub-wide median)")) if secs else "no history: 10 min assumed"
    rated = [r for r in authors if r["rating"]]
    prior, prior_how = prior_for(rows, role)
    ok = sum(r["rating"] == "accepted" for r in rated)
    p = (ok + prior * PRIOR_WEIGHT) / (len(rated) + PRIOR_WEIGHT)
    rev = review_seconds(rows)
    par = max(1, int(parallel or DEFAULT_PARALLEL))
    one = expected(base, p, rev)
    n = max(0, int(remaining))
    total = {k: round(n * one[k] / par) for k in ("optimistic", "expected", "pessimistic")}
    accepted = [r for r in authors if r["rating"] == "accepted"]
    cross = None
    if len(accepted) >= 5:
        spent = sum(r["seconds"] or 0 for r in scope)
        cross = {"seconds_per_accepted": round(spent / len(accepted)), "accepted": len(accepted),
                 "total_seconds_at_parallel": round(n * (spent / len(accepted)) / par)}
    return {"remaining_items": n, "parallel": par, "scope": prefix or "(whole hub)",
            "per_item_seconds": one, "first_pass": {"p": round(p, 3), "reviewed": len(rated), "prior": prior_how},
            "seconds": total, "hours": {k: round(v / 3600, 1) for k, v in total.items()}, "measured_cross_check": cross,
            "basis": f"{n} item(s) x [{base_basis} + review {rev:.0f}s + expected {one['cycles']} fix cycle(s) at {p:.0%} first-pass] / {par} parallel",
            "honest_limits": "item = one backlog unit of the size of the scope's typical job; a bigger or smaller unit moves the figure proportionally; "
                             "machine time only, owner decisions and waiting for third parties are not counted"}


def count_open_items(markdown: str) -> int:
    """Rough open-item count of a backlog file: numbered items (`1.` / `12b.`) whose first 160 characters do not say DONE / ~~ / CLOSED / OBSOLETE."""
    import re
    n = 0
    for line in markdown.splitlines():
        m = re.match(r"\s*(?:\d+[a-z]?\.)\s+(.*)", line)
        if m and not re.search(r"\bDONE\b|~~|\bCLOSED\b|\bOBSOLETE\b", m.group(1)[:160], re.I):
            n += 1
    return n
