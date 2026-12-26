"""The owner's view of plans and orders for the hub dashboard.

Shows plans (<root>/plans/pl-*.json) and orders (<root>/orders/od-*.json):
short id, ticket or the start of the goal, state/verdict, moves/steps progress,
forecast estimate for PROPOSED plans, and a clear marker for plans waiting for the owner's decision.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import json_cache
import plan
import pipeline


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json_cache.read(path)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


_TERMINAL = {"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _plan_row(rec: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    forecast = rec.get("forecast")
    moves = status["moves"]
    steps = status["steps"]
    done = sum(1 for s in steps.values() if s.get("state") in _TERMINAL)
    verdict = status["verdict"]
    pid = rec.get("plan_id", "")
    return {
        "plan_id": pid,
        "short_id": pid[3:9] if pid.startswith("pl-") else pid,
        "ticket": _text(rec.get("ticket")),
        "goal": _text(rec.get("goal")),
        "label": _plan_label(verdict),
        "needs_decision": verdict in ("PROPOSED", "READY_FOR_HUMAN_ACCEPTANCE"),
        "moves_done": done,
        "moves_total": len(moves),
        "forecast_min": round(forecast["critical_path_seconds"] / 60) if isinstance(forecast, dict) and isinstance(forecast.get("critical_path_seconds"), (int, float)) else None,
        "created_at": _text(rec.get("created_at")),
    }


def _order_row(rec: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    oid = rec.get("order_id", "")
    steps = status["steps"]
    verdict = status["verdict"]
    return {
        "order_id": oid,
        "short_id": oid[3:9] if oid.startswith("od-") else oid,
        "ticket": _text(rec.get("ticket")),
        "label": _order_label(verdict),
        "needs_decision": verdict in _ORDER_ATTENTION or verdict == "READY_FOR_HUMAN_ACCEPTANCE",
        "moves_done": sum(1 for s in steps.values() if s.get("state") in _TERMINAL),
        "moves_total": len(steps),
        "created_at": _text(rec.get("created_at")),
    }


def _plan_label(s: str) -> str:
    if s == "PROPOSED":
        return "ждёт решения"
    labels = {
        "PLANNING": "планируется",
        "ACCEPTED": "в работе",
        "RUNNING": "выполняется",
        "DONE_WITH_PROBLEMS": "сделано с проблемами",
        "READY_FOR_HUMAN_ACCEPTANCE": "готово к приёмке",
        "PLAN_INVALID": "план недействителен",
        "PLAN_INCOMPLETE": "план не завершён",
        "REVIEW_FAILED": "проверка не прошла",
        "REVIEW_NOT_STRUCTURED": "нет вердикта",
    }
    return labels.get(s, s)


_ORDER_ATTENTION = {"AUTHOR_FAILED", "TESTS_FAILED", "REVIEW_NOT_DONE", "NEEDS_ATTENTION"}


def _order_label(v: str) -> str:
    if v in _ORDER_ATTENTION:
        return "нужно внимание"
    labels = {
        "RUNNING": "выполняется",
        "READY_FOR_HUMAN_ACCEPTANCE": "готово к приёмке",
    }
    return labels.get(v, v)


# Rows of old finished orders: {root: {file name: (mtime_ns, size, row, worked_out_at)}}. Every snapshot walked all ~1000 orders with all their jobs
# (2026-12-25); an order older than SETTLED_AFTER with only finished steps is worked out again when its file changes, and otherwise once a day
# (owner 2026-12-25: nothing about a finished order changes by itself, so no periodic re-check beyond a daily one).
SETTLED_AFTER = timedelta(hours=48)
RECHECK_SECONDS = 24 * 3600
_ORDER_ROWS: dict[str, dict[str, tuple[int, int, dict[str, Any], float]]] = {}


def _settled(row: dict[str, Any], status: dict[str, Any], now: datetime) -> bool:
    try:
        old = now - datetime.fromisoformat(row["created_at"]) > SETTLED_AFTER
    except (TypeError, ValueError):
        return False
    return old and all(s.get("state") in _TERMINAL for s in status["steps"].values())


def _order_rows(root: Path) -> list[dict[str, Any]]:
    key, now = str(root), datetime.now(timezone.utc)
    known, fresh = _ORDER_ROWS.get(key, {}), {}
    clock = time.time()
    rows: list[dict[str, Any]] = []
    try:
        entries = list(os.scandir(root / "orders"))
    except OSError:
        return rows
    for entry in entries:
        if not (entry.name.startswith("od-") and entry.name.endswith(".json")):
            continue
        try:
            st = entry.stat()                  # comes with the directory listing, no call per file
        except OSError:
            continue
        hit = known.get(entry.name)
        if hit and hit[:2] == (st.st_mtime_ns, st.st_size) and clock - hit[3] < RECHECK_SECONDS:
            fresh[entry.name] = hit
            rows.append(dict(hit[2]))
            continue
        oid = entry.name[:-5]
        rec = _read(Path(entry.path))
        if not rec or rec.get("order_id") != oid:
            continue
        try:
            status = pipeline.order_status(root, oid, _read)
            row = _order_row(rec, status)
        except (KeyError, TypeError, ValueError, AttributeError, OSError):
            continue
        if _settled(row, status, now):
            fresh[entry.name] = (st.st_mtime_ns, st.st_size, row, clock)
        rows.append(dict(row))
    _ORDER_ROWS[key] = fresh
    return rows


def view(root: Path) -> dict[str, Any]:
    plans: list[dict[str, Any]] = []
    for p in (root / "plans").glob("pl-*.json"):
        rec = _read(p)
        if not rec or rec.get("plan_id") != p.stem:
            continue
        try:
            plans.append(_plan_row(rec, plan.status(root, p.stem, _read)))
        except (KeyError, TypeError, ValueError, AttributeError, OSError):
            continue  # A malformed record cannot break the dashboard.

    orders = _order_rows(root)

    rows: list[dict[str, Any]] = []
    for p in plans:
        rows.append({"kind": "plan", **p})
    for o in orders:
        rows.append({"kind": "order", **o})

    rows.sort(key=lambda r: r["created_at"] or "", reverse=True)
    pending = sum(1 for r in rows if r.get("needs_decision"))
    shown = rows[:6]
    return {"rows": shown, "total": len(rows), "pending": pending}
