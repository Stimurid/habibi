"""Alarmist: deadlines, money and subscriptions of the owner (owner request 2026-12-01; Proteus entity.panel.hub_alarmist).

The panel stays silent while everything is fine. An item turns into an alert when its due date is near (warn: <= lead_days, bad: overdue or <= 2 days)
or its balance is too low (bad: balance < payment amount; warn: balance < threshold). Items with no date and no balance are not alerts: they are counted
as `needs_data` so the owner can fill them in.

The registry holds personal and financial data, so it lives ONLY in the runtime folder: <root>/alarmist.json (never in git). This module is code only.
Item: {id, name, kind, due (ISO date or ""), amount, balance, threshold, source (auto|mail|sms|manual), lead_days, action, note, updated_at, status}.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

FILE = "alarmist.json"
KINDS = ("card_grace", "domain", "hosting", "subscription", "vpn", "phone_balance", "tax", "car", "document", "backup", "anomaly", "password_rotation", "other")
SOURCES = ("auto", "mail", "sms", "manual")
DEFAULT_LEAD_DAYS = 7
BAD_DAYS = 2
SEVERITY_ORDER = {"bad": 0, "warn": 1}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(root: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads((Path(root) / FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else data
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def save(root: Path, items: list[dict[str, Any]]) -> None:
    p = Path(root) / FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"items": items, "saved_at": _iso_now()}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def upsert(root: Path, item: dict[str, Any]) -> dict[str, Any]:
    """Add or replace an item by id (stamps updated_at)."""
    if not item.get("id"):
        raise ValueError("item needs an id")
    rec = {**item, "updated_at": _iso_now()}
    items = [i for i in load(root) if i.get("id") != rec["id"]] + [rec]
    save(root, items)
    return rec


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _date(v: Any) -> date | None:
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _money(v: float) -> str:
    return f"{v:g}"


def _alert(item: dict[str, Any], severity: str, text: str, days: int | None) -> dict[str, Any]:
    return {"id": item.get("id"), "name": item.get("name") or item.get("id"), "kind": item.get("kind") or "other", "severity": severity, "text": text,
            "days_left": days, "due": item.get("due") or "", "amount": _num(item.get("amount")), "balance": _num(item.get("balance")),
            "action": item.get("action") or "", "source": item.get("source") or "manual"}


def check(item: dict[str, Any], today: date) -> dict[str, Any] | None:
    """One item -> alert or None (silent). The worst of the date check and the balance check wins."""
    found: list[dict[str, Any]] = []
    due, amount, balance, threshold = _date(item.get("due")), _num(item.get("amount")), _num(item.get("balance")), _num(item.get("threshold"))
    lead = _num(item.get("lead_days"))
    lead = DEFAULT_LEAD_DAYS if lead is None else int(lead)
    days = (due - today).days if due else None
    if days is not None:
        if days < 0:
            found.append(_alert(item, "bad", f"просрочено на {-days} дн.", days))
        elif days <= BAD_DAYS:
            found.append(_alert(item, "bad", "срок сегодня" if days == 0 else f"осталось {days} дн.", days))
        elif days <= lead:
            found.append(_alert(item, "warn", f"осталось {days} дн.", days))
    if balance is not None:
        if amount is not None and balance < amount:
            found.append(_alert(item, "bad", f"на счёте {_money(balance)}, нужно {_money(amount)}", days))
        elif threshold is not None and balance < threshold:
            found.append(_alert(item, "warn", f"остаток {_money(balance)} ниже порога {_money(threshold)}", days))
    if not found:
        return None
    found.sort(key=lambda a: SEVERITY_ORDER[a["severity"]])
    return found[0]


def needs_data(item: dict[str, Any]) -> bool:
    if item.get("status") == "needs_data":
        return True
    return not item.get("due") and _num(item.get("balance")) is None


def evaluate(items: list[dict[str, Any]], now: datetime | date | None = None) -> list[dict[str, Any]]:
    """Active alerts, worst and nearest first. Silent items (all fine, or no data yet) produce nothing."""
    today = now.date() if isinstance(now, datetime) else (now or datetime.now().date())
    out = [a for a in (check(i, today) for i in items) if a]
    out.sort(key=lambda a: (SEVERITY_ORDER[a["severity"]], a["days_left"] if a["days_left"] is not None else 10 ** 6, str(a["name"])))
    return out


def view(root: Path, now: datetime | date | None = None) -> dict[str, Any]:
    """Block for the panel snapshot: {"alerts": [...], "needs_data": N}. Never raises: the panel must not break on a bad registry."""
    try:
        items = load(root)
        return {"alerts": evaluate(items, now), "needs_data": sum(1 for i in items if needs_data(i))}
    except Exception:  # noqa: BLE001
        return {"alerts": [], "needs_data": 0}
