"""Reserve line that counts the jobs ALREADY RUNNING, not only the last observation (owner 2026-12-02).

Why: the 5% reserve ("never spend the last 5% of a window") was checked once, when a job was about to start, against an observation that is
up to ~3 minutes old. A Codex job takes 10-25% of the 5-hour window in 8 minutes, and the hub runs 2 of them at once. On 2026-12-01 the
hub started two `fix` jobs at 71-79% used; together they took the window to 100% in six minutes and both failed (codex2, 22:25-22:31 UTC).

Rule: a queued job of a watched provider may start only if

    observed_used(5h) + running_jobs_still_to_draw + expected_draw_of_this_job  <=  1 - reserve(5h)

`expected_draw` is the fraction of the 5h window one job of that provider typically takes (measured: codex2 about 0.13). A running job still
"owes" draw x (1 - elapsed / draw_over_seconds): what it already spent is in the observation, what it will still spend is not. A job that
does not fit stays QUEUED (wait_reason BUDGET_INFLIGHT_WAIT) and is tried again on the next tick, so how many jobs run at once follows the
headroom, not a fixed slot count.

Config: inflight_reserve.json next to this file (all keys optional, see DEFAULTS). Kill switch AIYE_INFLIGHT_RESERVE=off.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "inflight_reserve.json"

DEFAULTS: dict[str, Any] = {
    # provider -> expected fraction of its 5-hour window that ONE job takes. Measured 2026-12-01 on codex2 (gpt-5.6-sol): two implements
    # 0.20 -> 0.45 (0.125 each), two fixes 0.71 -> 1.00 (0.145 each).
    "providers": {"codex": {"window": 300, "draw": 0.13}, "codex2": {"window": 300, "draw": 0.13},
                  # MiniMax Token Plan (agent opencode, 5 h window). Measured 2026-12-03 (jx-4bf2e2ba9d70 died on 'usage limit reached (2056)'): the window went
                  # 41% -> 100% between 01:30 and 03:08 UTC with about six implement/review jobs, roughly 10% of the window per job, a job lasts ~30 min.
                  "opencode": {"window": 300, "draw": 0.10, "over": 1800, "model_prefix": "minimax"}},
    "draw_over_seconds": 600,     # a job's draw is spread over about this long (codex median 10 min)
}


def enabled() -> bool:
    return os.environ.get("AIYE_INFLIGHT_RESERVE", "on").strip().lower() not in ("off", "0", "false", "no")


def config() -> dict[str, Any]:
    cfg = {"providers": {k: dict(v) for k, v in DEFAULTS["providers"].items()}, "draw_over_seconds": DEFAULTS["draw_over_seconds"]}
    try:
        if CONFIG_PATH.exists():
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                for name, row in (loaded.get("providers") or {}).items():
                    if isinstance(row, dict):
                        cfg["providers"][name] = {**cfg["providers"].get(name, {"window": 300}), **row}
                if loaded.get("draw_over_seconds"):
                    cfg["draw_over_seconds"] = float(loaded["draw_over_seconds"])
    except (OSError, ValueError, TypeError):
        pass
    return cfg


def _model_matches(spec: dict[str, Any], prefix: str) -> bool:
    """A provider key can host several plans (opencode = MiniMax AND the local Qwen): only jobs on the watched plan count."""
    return not prefix or str(spec.get("model") or "").lower().startswith(prefix.lower())


def _elapsed(started_at: Any, now: float) -> float:
    try:
        dt = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, now - dt.timestamp())
    except (TypeError, ValueError):
        return 0.0          # unknown start: the job counts as just started (conservative)


def still_to_draw(running: list[tuple[str, Any]], provider: str, draw: float, over: float, now: float, model_prefix: str = "") -> float:
    """Draw that jobs of `provider` already running will still take. `running` = [(job started_at, spec), ...]."""
    total = 0.0
    for started_at, spec in running:
        if spec.get("agent") != provider or not _model_matches(spec, model_prefix):
            continue
        total += draw * max(0.0, 1.0 - _elapsed(started_at, now) / over)
    return total


def verdict(spec: dict[str, Any], running: list[tuple[str, Any]], windows: Callable[[str], list[dict[str, Any]]],
            reserve_for: Callable[[str, int], float], now: float | None = None) -> dict[str, Any] | None:
    """None = may start. Otherwise {"wait": reason, ...}. `windows(provider)` is budget.window_assessments, `reserve_for` budget.reserve_for."""
    if not enabled():
        return None
    provider = spec.get("agent")
    cfg = config()
    row = cfg["providers"].get(provider)
    if not row or spec.get("host", "local") != "local" or not _model_matches(spec, str(row.get("model_prefix") or "")):
        return None
    window = int(row.get("window", 300))
    observed = None
    try:
        for w in windows(provider):
            if int(w.get("window_minutes") or 0) == window and w.get("used_fraction") is not None:
                observed = float(w["used_fraction"])
    except Exception:  # noqa: BLE001 - no reading, no gate: the old start-time check still applies
        return None
    if observed is None:
        return None
    now = time.time() if now is None else now
    draw = float(row.get("draw", 0.13))
    owed = still_to_draw(running, provider, draw, float(row.get("over") or cfg["draw_over_seconds"]), now, str(row.get("model_prefix") or ""))
    line = 1.0 - float(reserve_for(provider, window))
    projected = observed + owed + draw
    if projected <= line:
        return None
    return {"wait": (f"BUDGET_INFLIGHT_WAIT: {provider} {window // 60}h window is {observed:.0%} used, running jobs still owe about "
                     f"{owed:.0%}, this job needs about {draw:.0%}: {projected:.0%} would cross the {line:.0%} line. "
                     "It starts when a running job finishes or the window resets."),
            "observed": observed, "owed": owed, "draw": draw, "projected": projected, "line": line}
