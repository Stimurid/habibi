"""Weekly-pace gate for the PAID executors (owner 2026-12-26, option B: "pace by the weekly window").

What really runs out is the percent of the plan's weekly window, not raw tokens. When a paid provider burns its week faster than the week
allows, it is CLOSED to low-priority orders (swarm, background, evolution, sleepwalk, sampling, anything without an explicit urgency); urgent
orders and the owner's own keep going. This is a pacing state of its own: it is NOT the owner's block (`blocked.json` / `block.py`) and never
writes there.

Pace measure (per weekly window of the provider, read from `budget.window_assessments`):
  * `forecast_fraction` (projected use of the whole window at its reset; 1.0 = exactly the limit) - the main measure.
  * no forecast yet (too early in the window, e.g. Codex a day after its reset): the LEAD over the linear schedule,
    `used_fraction - elapsed_fraction` (elapsed from `resets_at` and `window_minutes`).
Hysteresis (so the gate does not flap): close above `close_above` (forecast) / `lead_close` (lead), reopen below `open_below` / `lead_open`;
in between the previous state is kept (persisted in `<root>/state/pacing.json`).
No data = no gate: a window without a fresh reading (`stale`, older than `max_age_minutes`, or missing) never closes a provider and
drops an existing closure (fail open).

What a closed provider does to an order (checked at intake, `executor.validate`):
  agent=auto   - the router simply avoids that provider (like `avoid`), the reply carries advice `paced_by_weekly_forecast`;
  named agent  - refused with `PACED_BY_WEEKLY_FORECAST` (provider, forecast, reset time, how to pass);
  urgent       - `urgent=true`, explicit `urgency` in `urgent_urgencies`, `escalation_reason`, `paid_ok`, `owner_approved`, a client in
                 `urgent_clients`, or a hub-internal job (repair/retry/review of an order already running): passes, with advice.

Config `<root>/pacing.json` (read at every submit; missing file = DEFAULTS; `{"enabled": false}` switches the whole gate off).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

FILE = "pacing.json"
STATE = Path("state") / "pacing.json"
CODE = "PACED_BY_WEEKLY_FORECAST"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # Budget keys (budget.WINDOWS names) that can be paced. cursor and cursor_auto are one shared pool; both are listed.
    "providers": ["claude", "codex", "codex2", "cursor", "cursor_auto"],
    "weekly_min_minutes": 7200,        # windows at least this long count as "weekly" (claude's 5 h window and the like never pace)
    "close_above": 1.05,               # forecast_fraction above this closes the provider ...
    "open_below": 0.95,                # ... and below this reopens it (between: keep the previous state)
    "lead_close": 0.25,                # fallback without a forecast: used_fraction - elapsed_fraction above this closes ...
    "lead_open": 0.15,                 # ... and below this reopens
    "max_age_minutes": 720,            # a reading older than this is "no data" (never closes)
    # Who is NOT low priority. Everything else (no explicit urgency, swarm, sleepwalk, evolution, sampling...) is.
    "urgent_urgencies": ["now", "today"],       # only when the caller GAVE an urgency; the default `now` of a silent order does not count
    "urgent_clients": ["OWNER"],
    "exempt_internal": True,
}


def load(root: Path | None) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULTS))
    if root is None:
        return cfg
    try:
        raw = json.loads((Path(root) / FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return cfg
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key in cfg and not str(key).startswith("_"):
                cfg[key] = value
    return cfg


def enabled(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("enabled")) and os.environ.get("AIYE_PACING", "on").strip().lower() not in {"off", "0", "false", "no"}


def agent_of(key: str) -> str:
    return "cursor" if key == "cursor_auto" else key


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _default_windows(key: str, now: datetime) -> list[dict[str, Any]]:
    from aorus_llm import budget as _b      # stdlib-only ledger shared with the hub
    return _b.window_assessments(key, now)


def _read_state(root: Path) -> dict[str, Any]:
    try:
        v = json.loads((Path(root) / STATE).read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(root: Path, state: dict[str, Any]) -> None:
    path = Path(root) / STATE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass                                    # the state only carries hysteresis; losing a write is harmless


def _window_pace(w: dict[str, Any], cfg: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """{pace, basis, close, open} for one weekly window, or None when the reading cannot be trusted (no data = no gate)."""
    if w.get("stale"):
        return None
    age = w.get("observed_age_minutes")
    if isinstance(age, (int, float)) and age > float(cfg.get("max_age_minutes") or 720):
        return None
    used = w.get("used_fraction")
    if not isinstance(used, (int, float)):
        return None
    resets = _parse(w.get("resets_at"))
    if resets and resets <= now:
        return None                             # the window already rolled over: the reading belongs to the old one
    fc = w.get("forecast_fraction")
    if isinstance(fc, (int, float)):
        return {"pace": float(fc), "basis": "forecast", "close": float(cfg["close_above"]), "open": float(cfg["open_below"])}
    minutes = w.get("window_minutes")
    if not resets or not minutes:
        return None
    elapsed = 1.0 - ((resets - now).total_seconds() / 60.0) / float(minutes)
    if not 0.0 <= elapsed <= 1.0:
        return None
    return {"pace": round(float(used) - elapsed, 4), "basis": "linear_lead", "close": float(cfg["lead_close"]),
            "open": float(cfg["lead_open"]), "elapsed": round(elapsed, 4)}


def evaluate(root: Path | None, now: datetime | None = None, *,
             windows_of: Callable[[str, datetime], list[dict[str, Any]]] | None = None,
             persist: bool = True) -> dict[str, dict[str, Any]]:
    """Per configured budget key: {state: closed|open|no_data, closed, pace, basis, ...}. Updates the hysteresis state file."""
    cfg = load(root)
    now = now or _now()
    if not enabled(cfg):
        return {}
    read = windows_of or _default_windows
    prior = _read_state(root) if root is not None else {}
    state: dict[str, Any] = {}
    out: dict[str, dict[str, Any]] = {}
    for key in cfg.get("providers") or []:
        try:
            wins = [w for w in read(key, now) if int(w.get("window_minutes") or 0) >= int(cfg["weekly_min_minutes"])]
        except Exception:  # noqa: BLE001 - an unreadable ledger is "no data", never a closure
            wins = []
        was_closed = bool((prior.get(key) or {}).get("closed"))
        rows, closed, trusted = [], False, False
        for w in wins:
            p = _window_pace(w, cfg, now)
            if p is None:
                rows.append({"window_minutes": w.get("window_minutes"), "trusted": False})
                continue
            trusted = True
            if p["pace"] > p["close"]:
                w_closed = True
            elif p["pace"] < p["open"]:
                w_closed = False
            else:
                w_closed = was_closed           # inside the hysteresis band: keep
            closed = closed or w_closed
            rows.append({"window_minutes": w.get("window_minutes"), "trusted": True, "pace": p["pace"], "basis": p["basis"],
                         "close_above": p["close"], "open_below": p["open"], "used": w.get("used_fraction"),
                         "forecast": w.get("forecast_fraction"), "resets_at": w.get("resets_at"), "closed": w_closed})
        if not trusted:
            closed = False                      # fail open
        worst = max((r for r in rows if r.get("trusted")), key=lambda r: (r["closed"], r["pace"]), default=None)
        out[key] = {"provider": key, "agent": agent_of(key), "state": "closed" if closed else ("open" if trusted else "no_data"),
                    "closed": closed, "windows": rows, **({k: worst[k] for k in ("pace", "basis", "used", "forecast", "resets_at",
                                                                                 "close_above", "open_below")} if worst else {})}
        if closed:
            since = (prior.get(key) or {}).get("since") if was_closed else None
            state[key] = {"closed": True, "since": since or now.isoformat(timespec="seconds")}
            out[key]["since"] = state[key]["since"]
    if persist and root is not None and ({k for k, v in state.items() if v.get("closed")} != {k for k, v in prior.items() if v.get("closed")}):
        _write_state(root, state)
    return out


def closed_agents(root: Path | None, now: datetime | None = None, **kw: Any) -> dict[str, dict[str, Any]]:
    """{agent: row} of the executors closed by pace right now."""
    return {r["agent"]: r for r in evaluate(root, now, **kw).values() if r.get("closed")}


def exemption(cfg: dict[str, Any], spec: dict[str, Any], internal: bool = False) -> str | None:
    """Why this order is not low priority (it passes a closed provider), or None."""
    if internal and cfg.get("exempt_internal"):
        return "hub_internal"
    if spec.get("urgent") and str(spec.get("urgent")).strip().lower() not in ("false", "0", "no", "off"):
        return "urgent"
    for key in ("escalation_reason", "paid_ok", "owner_approved"):
        if str(spec.get(key) or "").strip():
            return key
    if str(spec.get("urgency") or "").strip().lower() in {str(u).lower() for u in cfg.get("urgent_urgencies") or []}:
        return f"urgency={str(spec.get('urgency')).lower()}"
    if str(spec.get("client") or "").strip().upper() in {str(c).strip().upper() for c in cfg.get("urgent_clients") or []}:
        return "owner_client"
    return None


def _when(row: dict[str, Any]) -> str:
    return f"reopens when the forecast falls below {row.get('open_below'):.0%}" if row.get("basis") == "forecast" and row.get("open_below") \
        else f"reopens when it is back within {row.get('open_below'):.0%} of the weekly schedule" if row.get("open_below") else "reopens at the window reset"


def refusal_text(agent: str, row: dict[str, Any]) -> str:
    pace = row.get("pace")
    measure = (f"the forecast is {pace:.0%} of the limit by the reset" if row.get("basis") == "forecast"
               else f"it is {pace:.0%} of the window ahead of the linear schedule (no forecast yet)")
    return (f"{CODE}: {agent} is closed to non-urgent orders: its weekly window is used {float(row.get('used') or 0):.0%} and {measure} "
            f"(window resets {row.get('resets_at')}); {_when(row)} or at the reset. Choose agent=auto (other executors), or pass urgent=true / "
            f"urgency=now / escalation_reason='<job id: what failed>' if this order must run now. This is the weekly pace gate, not the owner's "
            f"block (blocked.json). Nothing was queued.")


def intake(root: Path | None, spec: dict[str, Any], internal: bool = False, now: datetime | None = None,
           **kw: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """(spec, note). Raises ValueError(PACED_BY_WEEKLY_FORECAST) for a named closed executor; agent=auto gets the closed ones in `avoid`."""
    cfg = load(root)
    if root is None or not enabled(cfg) or (isinstance(spec, dict) and spec.get("kind") == "organ"):
        return spec, None
    closed = closed_agents(root, now, **kw)
    if not closed:
        return spec, None
    why = exemption(cfg, spec, internal)
    agent = str(spec.get("agent") or "auto").strip().lower() or "auto"
    if agent == "auto":
        if why:
            return spec, {"kind": "passed", "reason": why, "providers": sorted(closed)}
        avoid = list(dict.fromkeys([*(spec.get("avoid") or []), *sorted(closed)]))
        return {**spec, "avoid": avoid}, {"kind": "avoided", "providers": sorted(closed), "rows": {a: closed[a] for a in sorted(closed)}}
    if agent in closed:
        if why:
            return spec, {"kind": "passed", "reason": why, "providers": [agent], "rows": {agent: closed[agent]}}
        raise ValueError(refusal_text(agent, closed[agent]))
    return spec, None


def advice(note: dict[str, Any] | None) -> dict[str, Any] | None:
    if not note:
        return None
    names = ", ".join(note.get("providers") or [])
    if note.get("kind") == "avoided":
        return {"code": "paced_by_weekly_forecast", "level": "info",
                "message": (f"weekly pace gate: {names} {'is' if len(note['providers']) == 1 else 'are'} closed to non-urgent orders (the week is being burned "
                            "faster than it allows); agent=auto avoids them. Pass urgent=true / urgency=now / escalation_reason to use them anyway.")}
    return {"code": "paced_provider_urgent_pass", "level": "warn",
            "message": f"weekly pace gate: {names} is closed to non-urgent orders; this order passes because of `{note.get('reason')}`. "
                       "It spends a week that is already ahead of schedule."}


def status(root: Path | None) -> dict[str, Any]:
    """What data.json shows under `pacing`: the switch, the thresholds and a row per provider (state, pace, threshold, reopens)."""
    cfg = load(root)
    if not enabled(cfg):
        return {"enabled": False, "providers": {}}
    try:
        rows = evaluate(root, persist=False)
    except Exception as exc:  # noqa: BLE001 - the panel data must not break on a ledger problem
        return {"enabled": True, "error": str(exc)[:200], "providers": {}}
    return {"enabled": True, "close_above": cfg["close_above"], "open_below": cfg["open_below"],
            "lead_close": cfg["lead_close"], "lead_open": cfg["lead_open"],
            "providers": {k: {f: v.get(f) for f in ("state", "closed", "pace", "basis", "used", "forecast", "close_above", "open_below",
                                                    "resets_at", "since")} for k, v in rows.items()}}
