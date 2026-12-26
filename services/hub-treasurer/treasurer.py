"""Harpagon - the AIYE hub's standing cost-watch (HUB-TREASURER-001, phases 0+1).

Stdlib only. Never imports a model client, never makes a network call, never spends a token:
a tick only reads the hub's own job/evolution/order folders and its own small state files
under ``<root>/treasurer/``. A broken detector is logged and skipped, never raised; a missing
or corrupt state/class_pause file is treated as empty, never as a reason to stop.

Authority ladder (owner decision 2026-10-26): L2 is authorised. Harpagon may automatically
pause a BACKGROUND job class (``background_classes`` below) with a TTL, re-pausing itself at
most ``pause.max_repauses`` times if the condition still holds, then it stops pausing and
leaves a HUMAN: escalation instead. It may never touch gates, provider blocks, interactive
owner work, an explicit HESTIA call, accounts, money or data deletion - those only ever
produce an alert (see ``safety_exempt_clients``). Notification channel for phase 0/1: the
dashboard's compact panel and a ``HUMAN:`` line in ``executor.py doctor``.

Six detectors run every tick: ``evolution_burn``, ``safety_exemption``, ``blind_accounting``,
``duplicate_orders``, ``exhausted_repairs`` and ``watcher_cost`` (the watcher's own tick-time
budget). See README.md for what each one watches and why.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "treasurer.json"
DEFAULT_ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
STATE_SCHEMA = "AIYE_HUB_TREASURER_STATE_v1"

DEFAULT_CONFIG: dict[str, Any] = {
    "schema": "AIYE_HUB_TREASURER_CONFIG_v1",
    "background_classes": ["AIYE_EVOLUTION"],
    "safety_exempt_clients": ["CLAUDE_CODE", "CHATGPT", "HESTIA"],
    "burn": {"lookback_days": 7, "multiplier": 3.0, "floor_tokens_per_hour": 300000},
    "pause": {"ttl_hours": 2, "max_repauses": 2},
    "blind_accounting": {"window_hours": 6, "known_blind_clients": ["claude", "cursor"]},
    "duplicates": {"window_minutes": 10},
    "exhausted_repairs": {"window_hours": 24},
    "watcher_cost": {"max_tick_seconds": 5.0},
    "digest": {"every_hours": 24},
}


# --------------------------------------------------------------------------- time / io helpers

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _json_read(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _json_write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _deep_merge(out[k], v) if isinstance(out.get(k), dict) and isinstance(v, dict) else v
    return out


def load_config(path: Path | None = None) -> dict[str, Any]:
    """A missing or corrupt config file never stops a tick: hard-coded defaults take over."""
    found = _json_read(path or CONFIG_PATH, None)
    return _deep_merge(DEFAULT_CONFIG, found) if isinstance(found, dict) else dict(DEFAULT_CONFIG)


# --------------------------------------------------------------------------- state / pause / alerts

def state_dir(root: Path) -> Path:
    return Path(root) / "treasurer"


def state_path(root: Path) -> Path:
    return state_dir(root) / "state.json"


def class_pause_path(root: Path) -> Path:
    return state_dir(root) / "class_pause.json"


def alerts_path(root: Path) -> Path:
    return state_dir(root) / "alerts.jsonl"


def read_state(root: Path) -> dict[str, Any]:
    s = _json_read(state_path(root), None)
    if not isinstance(s, dict) or s.get("schema") != STATE_SCHEMA:
        return {"schema": STATE_SCHEMA, "standing_fired": {}, "duplicate_seen": [], "last_tick": None, "last_digest_at": None}
    s.setdefault("standing_fired", {})
    s.setdefault("duplicate_seen", [])
    return s


def write_state(root: Path, state: dict[str, Any]) -> None:
    _json_write(state_path(root), state)


def read_class_pause(root: Path) -> dict[str, Any]:
    """Missing or corrupt file = nothing is paused. Never raises."""
    data = _json_read(class_pause_path(root), {})
    return data if isinstance(data, dict) else {}


def write_class_pause(root: Path, data: dict[str, Any]) -> None:
    _json_write(class_pause_path(root), data)


def _until(entry: dict[str, Any]) -> datetime | None:
    return _parse_iso(entry.get("until"))


def is_paused(root: Path, klass: str, now: datetime | None = None) -> dict[str, Any] | None:
    """The one question the rest of the hub needs answered. Read-only, stdlib-only, no exceptions."""
    now = now or utc_now()
    entry = read_class_pause(root).get(klass)
    until = _until(entry) if entry else None
    return entry if (entry and until and now < until) else None


def append_alert(root: Path, alert: dict[str, Any]) -> None:
    path = alerts_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(alert, ensure_ascii=False, sort_keys=True) + "\n")


def recent_alerts(root: Path, n: int = 200) -> list[dict[str, Any]]:
    path = alerts_path(root)
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# --------------------------------------------------------------------------- job/evolution/order scans

def _receipt_tokens(receipt: dict[str, Any]) -> int:
    """Same convention as line_tokens.py: measured input+output, falling back to the CLI-printed figure."""
    t = receipt.get("tokens") if isinstance(receipt.get("tokens"), dict) else {}
    n = int(t.get("input") or 0) + int(t.get("output") or 0)
    return n or int(receipt.get("usage_tokens") or 0)


def _iter_finished_jobs(root: Path, since: datetime):
    """Yields (folder, receipt, spec, ended_at) for every job that finished at/after `since`.
    A job folder with no readable receipt (still running, or evicted) is skipped, not guessed at."""
    jobs_dir = Path(root) / "jobs"
    if not jobs_dir.is_dir():
        return
    for folder in jobs_dir.glob("jx-*"):
        receipt = _json_read(folder / "receipt.json")
        if not isinstance(receipt, dict):
            continue
        ended = _parse_iso(receipt.get("ended_at"))
        if not ended or ended < since:
            continue
        spec = _json_read(folder / "spec.json", {}) or {}
        yield folder, receipt, spec, ended


def _client_tokens_by_hour(root: Path, klass: str, now: datetime, hours_back: int) -> tuple[list[int], int, list[dict[str, Any]]]:
    """History buckets (oldest first, one full clock hour each, NOT including the current partial hour),
    the current (partial) hour's total, and the jobs that fed the current hour (for naming in an alert)."""
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    since = current_hour - timedelta(hours=hours_back)
    buckets = [0] * hours_back
    current_total = 0
    current_jobs: list[dict[str, Any]] = []
    for folder, receipt, spec, ended in _iter_finished_jobs(root, since):
        if str(spec.get("client") or receipt.get("client") or "") != klass:
            continue
        tokens = _receipt_tokens(receipt)
        if not tokens:
            continue
        if ended >= current_hour:
            current_total += tokens
            current_jobs.append({"job_id": spec.get("job_id") or folder.name, "tokens": tokens,
                                  "model": spec.get("model") or receipt.get("model"), "ticket": spec.get("ticket")})
        else:
            idx = int((ended - since).total_seconds() // 3600)
            if 0 <= idx < hours_back:
                buckets[idx] += tokens
    return buckets, current_total, current_jobs


# --------------------------------------------------------------------------- detector 1+4: burn

def _burn_alert(root: Path, cfg: dict[str, Any], now: datetime, klass: str, *, pausable: bool) -> dict[str, Any] | None:
    bcfg = cfg["burn"]
    history, current, jobs = _client_tokens_by_hour(root, klass, now, int(bcfg["lookback_days"]) * 24)
    nonzero_history = [h for h in history if h]
    median = statistics.median(nonzero_history) if nonzero_history else 0.0
    threshold = max(median * float(bcfg["multiplier"]), float(bcfg["floor_tokens_per_hour"]))
    if current <= threshold or current == 0:
        return None
    jobs.sort(key=lambda j: -j["tokens"])
    top = jobs[0] if jobs else {}
    message = (f"{klass} burned {current:,} tokens this hour, {current / threshold:.1f}x its alert threshold "
               f"({median:,.0f} 7-day median x {bcfg['multiplier']}, floor {bcfg['floor_tokens_per_hour']:,}); "
               f"top case {top.get('ticket') or top.get('job_id') or '?'} on model {top.get('model') or '?'}")
    return {"detector": "evolution_burn" if pausable else "safety_exemption", "severity": "high", "class": klass,
            "current_hour_tokens": current, "threshold": threshold, "median": median, "jobs": jobs[:5],
            "message": message, "dedup_key": f"burn:{klass}:{now.strftime('%Y%m%dT%H')}",
            **({"action": "pause_class"} if pausable else {})}


def detect_evolution_burn(root: Path, cfg: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    out = []
    for klass in cfg.get("background_classes", []):
        alert = _burn_alert(root, cfg, now, klass, pausable=True)
        if alert:
            out.append(alert)
    return out


# --------------------------------------------------------------------------- detector 2: safety exemption

def detect_safety_exemption(root: Path, cfg: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """A huge spend by a protected class is reported, never paused (owner decision 2026-10-26)."""
    out = []
    for client in cfg.get("safety_exempt_clients", []):
        alert = _burn_alert(root, cfg, now, client, pausable=False)
        if alert:
            out.append(alert)
    return out


# --------------------------------------------------------------------------- detector 3: blind accounting

def detect_blind_accounting(root: Path, cfg: dict[str, Any], now: datetime, state: dict[str, Any]) -> list[dict[str, Any]]:
    bcfg = cfg["blind_accounting"]
    since = now - timedelta(hours=float(bcfg["window_hours"]))
    known_blind = {p.lower() for p in bcfg.get("known_blind_clients", [])}
    counts: dict[str, int] = {}
    tokens: dict[str, int] = {}
    for folder, receipt, spec, ended in _iter_finished_jobs(root, since):
        provider = str(spec.get("agent") or receipt.get("agent") or "").lower()
        if not provider:
            continue
        counts[provider] = counts.get(provider, 0) + 1
        tokens[provider] = tokens.get(provider, 0) + _receipt_tokens(receipt)
    out = []
    fired = state.setdefault("standing_fired", {})
    today = now.date().isoformat()
    for provider, n in counts.items():
        if provider in known_blind or tokens.get(provider, 0):
            continue
        key = f"blind_accounting:{provider}"
        if fired.get(key) == today:
            continue
        fired[key] = today
        out.append({"detector": "blind_accounting", "severity": "standing", "provider": provider, "jobs": n,
                    "message": f"{provider}: {n} job(s) finished in the last {bcfg['window_hours']}h with zero tokens recorded "
                               "(ledger blind for this provider; see line_tokens.py/job_attribution.py measurement gap)",
                    "dedup_key": key})
    return out


# --------------------------------------------------------------------------- detector 4: duplicate orders

def _orders(root: Path):
    orders_dir = Path(root) / "orders"
    if not orders_dir.is_dir():
        return
    for path in orders_dir.glob("od-*.json"):
        record = _json_read(path, None)
        if isinstance(record, dict):
            yield record


def detect_duplicate_orders(root: Path, cfg: dict[str, Any], now: datetime, state: dict[str, Any]) -> list[dict[str, Any]]:
    window = timedelta(minutes=float(cfg["duplicates"]["window_minutes"]))
    by_ticket: dict[str, list[dict[str, Any]]] = {}
    for record in _orders(root):
        ticket = record.get("ticket")
        created = _parse_iso(record.get("created_at"))
        if not ticket or not created:
            continue
        by_ticket.setdefault(ticket, []).append({"order_id": record.get("order_id"), "created_at": created})
    seen: set[str] = set(state.setdefault("duplicate_seen", []))
    out = []
    for ticket, rows in by_ticket.items():
        rows.sort(key=lambda r: r["created_at"])
        for i in range(1, len(rows)):
            a, b = rows[i - 1], rows[i]
            if b["created_at"] - a["created_at"] > window:
                continue
            pair_key = "|".join(sorted([str(a["order_id"]), str(b["order_id"])]))
            if pair_key in seen:
                continue
            seen.add(pair_key)
            out.append({"detector": "duplicate_orders", "severity": "high", "ticket": ticket,
                        "orders": [a["order_id"], b["order_id"]],
                        "message": f"two orders for ticket {ticket} within {cfg['duplicates']['window_minutes']} min: {a['order_id']} and {b['order_id']}",
                        "dedup_key": f"dup:{pair_key}"})
    state["duplicate_seen"] = sorted(seen)[-500:]
    return out


# --------------------------------------------------------------------------- detector 5: exhausted repairs

def _evolution_cases(root: Path):
    cases_dir = Path(root) / "evolution" / "cases"
    if not cases_dir.is_dir():
        return
    for path in cases_dir.glob("ev-*.json"):
        case = _json_read(path, None)
        if isinstance(case, dict):
            yield case


def detect_exhausted_repairs(root: Path, cfg: dict[str, Any], now: datetime, state: dict[str, Any]) -> list[dict[str, Any]]:
    """Cases that burned a full repair budget (hub-defined max, evolution_cycle.py's own 3-cycle limit)
    and still had to be handed to a human: a waste signal independent of any single hour's burn rate."""
    since = now - timedelta(hours=float(cfg["exhausted_repairs"]["window_hours"]))
    fired = state.setdefault("standing_fired", {})
    out = []
    for case in _evolution_cases(root):
        if case.get("phase") != "NEEDS_REVIEW":
            continue
        history = case.get("history") or []
        hit = next((e for e in reversed(history)
                    if e.get("reason_code") == "three_repair_attempts_exhausted" and _parse_iso(e.get("at")) and _parse_iso(e["at"]) >= since),
                   None)
        if not hit:
            continue
        key = f"exhausted_repair:{case['case_id']}"
        if key in fired:
            continue
        fired[key] = now.date().isoformat()
        out.append({"detector": "exhausted_repairs", "severity": "standing", "case_id": case["case_id"],
                    "ticket": case.get("ticket"), "provider": case.get("provider"),
                    "message": f"evolution case {case['case_id']} (ticket {case.get('ticket') or '-'}) exhausted its repair "
                               f"cycles with no verified fix, provider {case.get('provider') or '?'}",
                    "dedup_key": key})
    return out


# --------------------------------------------------------------------------- detector 6: watcher's own cost

def detect_watcher_cost(cfg: dict[str, Any], elapsed_seconds: float) -> dict[str, Any] | None:
    budget = float(cfg["watcher_cost"]["max_tick_seconds"])
    if elapsed_seconds <= budget:
        return None
    return {"detector": "watcher_cost", "severity": "standing", "elapsed_seconds": round(elapsed_seconds, 2), "budget_seconds": budget,
            "message": f"Harpagon's own tick took {elapsed_seconds:.1f}s, over its {budget:.1f}s budget",
            "dedup_key": "watcher_cost"}


# --------------------------------------------------------------------------- pause lifecycle (L2 authority)

def _apply_pause(pauses: dict[str, Any], klass: str, cfg: dict[str, Any], now: datetime, reason: str) -> dict[str, Any] | None:
    """Hard safety invariant: this is the ONLY place a pause is written, and it refuses anything
    not explicitly listed as a background class, regardless of what called it."""
    if klass not in cfg.get("background_classes", []):
        return None
    existing = pauses.get(klass)
    if existing and _until(existing) and now < _until(existing):
        return None  # already paused; TTL reconciliation (below) owns re-pausing
    until = now + timedelta(hours=float(cfg["pause"]["ttl_hours"]))
    pauses[klass] = {"paused_at": iso(now), "until": iso(until), "reason": reason[:300], "by": "treasurer", "repause_count": 0}
    return {"class": klass, "action": "paused", "until": iso(until), "repause_count": 0}


def _reconcile_ttl(pauses: dict[str, Any], cfg: dict[str, Any], now: datetime, alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Runs every tick, after the detectors. A pause whose TTL elapsed is re-evaluated against THIS
    tick's own burn finding: still bursting -> re-pause (bounded); escalated already -> leave it;
    otherwise it lifts silently (lapsed, not deleted, so the record stays for the digest)."""
    events = []
    bursting = {a["class"] for a in alerts if a.get("detector") == "evolution_burn"}
    max_repauses = int(cfg["pause"]["max_repauses"])
    ttl_hours = float(cfg["pause"]["ttl_hours"])
    for klass, entry in list(pauses.items()):
        if entry.get("escalated"):
            continue
        until = _until(entry)
        if not until or now < until:
            continue
        if klass in bursting:
            count = int(entry.get("repause_count", 0)) + 1
            if count > max_repauses:
                entry["escalated"] = True
                entry["escalated_at"] = iso(now)
                events.append({"class": klass, "action": "escalated", "repause_count": count - 1})
            else:
                new_until = now + timedelta(hours=ttl_hours)
                pauses[klass] = {**entry, "until": iso(new_until), "repause_count": count, "paused_at": iso(now)}
                events.append({"class": klass, "action": "repaused", "until": iso(new_until), "repause_count": count})
        else:
            pauses[klass] = {**entry, "repause_count": 0, "lifted_at": iso(now)}
            events.append({"class": klass, "action": "lifted"})
    return events


def release(root: Path, klass: str, by: str = "owner") -> dict[str, Any]:
    """`release <class>` - lifts a pause immediately and records who did it."""
    pauses = read_class_pause(root)
    now = utc_now()
    if klass in pauses:
        pauses[klass] = {**pauses[klass], "until": iso(now), "escalated": False,
                         "released_by": by, "released_at": iso(now)}
        write_class_pause(root, pauses)
    return {"class": klass, "action": "released", "by": by}


def owner_pause(root: Path, klass: str, hours: float, cfg: dict[str, Any] | None = None, by: str = "owner") -> dict[str, Any]:
    """`pause <class> --hours N` - owner-only, and only for classes listed as background."""
    cfg = cfg or load_config()
    if klass not in cfg.get("background_classes", []):
        raise ValueError(f"pause is only available for background classes: {sorted(cfg.get('background_classes', []))}")
    pauses = read_class_pause(root)
    now = utc_now()
    until = now + timedelta(hours=float(hours))
    pauses[klass] = {"paused_at": iso(now), "until": iso(until), "reason": f"owner pause ({hours}h)", "by": by, "repause_count": 0}
    write_class_pause(root, pauses)
    return {"class": klass, "action": "paused", "until": iso(until), "by": by}


# --------------------------------------------------------------------------- tick / status / digest / doctor

DETECTORS = ("evolution_burn", "safety_exemption", "blind_accounting", "duplicate_orders", "exhausted_repairs", "watcher_cost")


def tick(root: Path, *, config: dict[str, Any] | None = None, now: datetime | None = None, dry_run: bool = False) -> dict[str, Any]:
    root = Path(root)
    cfg = config or load_config()
    now = now or utc_now()
    t0 = time.monotonic()
    state = read_state(root)
    pauses = read_class_pause(root)
    alerts: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    def run(name: str, fn: Callable[[], list[dict[str, Any]]]) -> None:
        try:
            alerts.extend(fn())
        except Exception as exc:  # noqa: BLE001 - a broken detector must never stop the tick or the hub
            errors.append({"detector": name, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})

    run("evolution_burn", lambda: detect_evolution_burn(root, cfg, now))
    run("safety_exemption", lambda: detect_safety_exemption(root, cfg, now))
    run("blind_accounting", lambda: detect_blind_accounting(root, cfg, now, state))
    run("duplicate_orders", lambda: detect_duplicate_orders(root, cfg, now, state))
    run("exhausted_repairs", lambda: detect_exhausted_repairs(root, cfg, now, state))

    pause_events: list[dict[str, Any]] = []
    if not dry_run:
        try:
            for a in alerts:
                if a.get("action") == "pause_class":
                    ev = _apply_pause(pauses, a["class"], cfg, now, a["message"])
                    if ev:
                        pause_events.append(ev)
            pause_events.extend(_reconcile_ttl(pauses, cfg, now, alerts))
            write_class_pause(root, pauses)
        except Exception as exc:  # noqa: BLE001 - pause bookkeeping failing must not crash the tick
            errors.append({"detector": "pause_lifecycle", "error": f"{type(exc).__name__}: {str(exc)[:200]}"})

    elapsed = time.monotonic() - t0
    cost_alert = detect_watcher_cost(cfg, elapsed)
    if cost_alert:
        alerts.append(cost_alert)

    if not dry_run:
        for a in alerts:
            append_alert(root, {**a, "at": iso(now)})
        state["last_tick"] = {"at": iso(now), "duration_ms": round(elapsed * 1000, 1), "alerts": len(alerts), "errors": errors}
        write_state(root, state)

    return {"alerts": alerts, "pause_events": pause_events, "errors": errors, "duration_ms": round(elapsed * 1000, 1)}


def _recent(alert: dict[str, Any], now: datetime, hours: float) -> bool:
    at = _parse_iso(alert.get("at"))
    return bool(at and now - at <= timedelta(hours=hours))


def human_lines(root: Path, now: datetime | None = None) -> list[str]:
    """Doctor's `HUMAN:` lines: an escalated pause, an active pause, and unresolved standing items."""
    now = now or utc_now()
    lines = []
    for klass, entry in read_class_pause(root).items():
        if entry.get("escalated"):
            lines.append(f"HUMAN: задачи «{klass}» снова и снова тратят слишком много, автопауза больше не держит. "
                         f"Реши, оставить их или выключить. Причина: {entry.get('reason', '')}"[:320])
        else:
            until = _until(entry)
            if until and now < until:
                lines.append(f"HUMAN: задачи «{klass}» на паузе до {until.strftime('%d.%m %H:%M')} UTC из-за расхода. Делать ничего не нужно. Причина: {entry.get('reason', '')}"[:320])
    for a in recent_alerts(root, 500):
        if a.get("severity") == "standing" and _recent(a, now, 24):
            lines.append(f"HUMAN: {a.get('message', '')}"[:320])
    return lines


def status(root: Path, now: datetime | None = None) -> dict[str, Any]:
    """Read-only summary for the dashboard and for `treasurer.py status`. Never runs a tick itself."""
    state = read_state(root)
    return {
        "schema": "AIYE_HUB_TREASURER_STATUS_v1",
        "paused": read_class_pause(root),
        "recent_alerts": recent_alerts(root, 20),
        "human_lines": human_lines(root, now),
        "last_tick": state.get("last_tick"),
    }


def build_digest(root: Path, window_hours: float = 24, now: datetime | None = None) -> dict[str, Any]:
    now = now or utc_now()
    since = now - timedelta(hours=window_hours)
    alerts = [a for a in recent_alerts(root, 5000) if _recent(a, now, window_hours)]
    by_detector: dict[str, int] = {}
    for a in alerts:
        by_detector[a.get("detector", "?")] = by_detector.get(a.get("detector", "?"), 0) + 1
    return {"window_hours": window_hours, "since": iso(since), "generated_at": iso(now),
            "total_alerts": len(alerts), "by_detector": by_detector, "paused_now": read_class_pause(root)}


# --------------------------------------------------------------------------- CLI

def _print(obj: Any) -> None:
    sys.stdout.buffer.write(json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    sys.stdout.buffer.write(b"\n")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Harpagon - AIYE hub treasurer (standing cost watch).")
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("tick")
    sub.add_parser("status")
    sub.add_parser("digest")
    rel = sub.add_parser("release")
    rel.add_argument("klass")
    rel.add_argument("--by", default="owner")
    pau = sub.add_parser("pause")
    pau.add_argument("klass")
    pau.add_argument("--hours", type=float, required=True)
    pau.add_argument("--by", default="owner")
    args = p.parse_args(argv)

    if args.action == "tick":
        _print(tick(args.root))
    elif args.action == "status":
        _print(status(args.root))
    elif args.action == "digest":
        _print(build_digest(args.root))
    elif args.action == "release":
        _print(release(args.root, args.klass, by=args.by))
    elif args.action == "pause":
        _print(owner_pause(args.root, args.klass, args.hours, by=args.by))
    return 0


if __name__ == "__main__":
    sys.exit(main())
