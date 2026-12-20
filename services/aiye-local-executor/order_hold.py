"""Pause a whole order (author + every repair + every review) once it has spent `order_hold_tokens` ordinary tokens.

Owner 2026-12-09 (claim.6b7efc174b84): a big order is normal (300-600 K), so this is not a stop: the order's next job stays
QUEUED with wait_reason ORDER_TOKEN_HOLD and the panel shows a HUMAN line until the owner decides:
    python executor.py order-continue <order_id>     # another `order_hold_tokens` on top of what is spent
    python executor.py cancel <job_id>               # or stop it
Calibration: 512 orders in 30 days, p99 917 K, three above 1 M.

State lives in <root>/state/order_holds/<order_id>.json (not in the order file, which the pipeline rewrites).
Config: `order_hold_tokens` in job_token_cap.json (needs "enabled": true); AIYE_JOB_TOKEN_CAP=off switches it off too.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cost_line
import job_token_cap


def _read(path: Path) -> dict[str, Any]:
    try:
        v = json.loads(path.read_text(encoding="utf-8-sig"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _state_path(root: Path, order_id: str) -> Path:
    if not re.fullmatch(r"(od|pl)-[a-f0-9]{12}", order_id):
        raise ValueError("invalid order id")
    return Path(root) / "state" / "order_holds" / f"{order_id}.json"


def _limit(root: Path) -> int | None:
    if os.environ.get("AIYE_JOB_TOKEN_CAP", "on").lower() == "off":
        return None
    cfg = job_token_cap.config(root)
    value = cfg.get("order_hold_tokens")
    return int(value) if cfg.get("enabled") and value else None


def spent(root: Path, order_id: str) -> int:
    """Ordinary tokens of every finished job of the order (hot jobs/ and the jobs the order file names, archived or not)."""
    root = Path(root)
    folders = {}
    for spec_path in (root / "jobs").glob("jx-*/spec.json"):
        if _read(spec_path).get("order_id") == order_id:
            folders[spec_path.parent.name] = spec_path.parent
    for jid in (_read(root / "orders" / f"{order_id}.json").get("jobs") or {}).values():
        if isinstance(jid, str) and re.fullmatch(r"jx-[a-f0-9]{12}", jid) and jid not in folders:
            for sub in ("jobs", "jobs-archive"):
                if (root / sub / jid).is_dir():
                    folders[jid] = root / sub / jid
                    break
    return sum(cost_line.ordinary_tokens(_read(f / "receipt.json")) or 0 for f in folders.values())


def check(root: Path, spec: dict[str, Any]) -> dict[str, Any] | None:
    """None when the job may start; else the hold (also recorded once in the state file)."""
    order_id = str(spec.get("order_id") or "")
    limit = _limit(root) if order_id else None
    if not limit or not re.fullmatch(r"(od|pl)-[a-f0-9]{12}", order_id):
        return None
    path = _state_path(root, order_id)
    state = _read(path)
    allowed = int(state.get("allowed") or limit)
    used = spent(root, order_id)
    if used < allowed:
        return None
    hold = {"order_id": order_id, "spent": used, "allowed": allowed,
            "wait": (f"ORDER_TOKEN_HOLD: order {order_id} spent {used} ordinary tokens >= {allowed}; owner decides: "
                     f"python executor.py order-continue {order_id}  (or cancel the job)")}
    if not state.get("held_at"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**state, "order_id": order_id, "allowed": allowed, "spent": used,
                                    "held_at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False), encoding="utf-8")
    return hold


def release(root: Path, order_id: str) -> dict[str, Any]:
    """Owner's 'continue': allow another `order_hold_tokens` on top of what the order has spent."""
    path = _state_path(root, order_id)
    state = _read(path)
    used = spent(root, order_id)
    step = _limit(root) or int(state.get("allowed") or 0) or 1_000_000
    history = list(state.get("history") or []) + [{"at": datetime.now(timezone.utc).isoformat(), "spent": used,
                                                    "allowed_before": state.get("allowed")}]
    new = {"order_id": order_id, "allowed": used + step, "spent": used, "history": history}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
    return new


def human_lines(root: Path) -> list[str]:
    """Panel lines for orders paused right now (shown in Harpagon's HUMAN pill)."""
    lines = []
    for path in sorted((Path(root) / "state" / "order_holds").glob("*.json")):
        s = _read(path)
        order = _read(Path(root) / "orders" / f"{s.get('order_id')}.json")
        if s.get("held_at") and order.get("outcome") is None:     # a finished/cancelled order needs no decision
            lines.append(f"HUMAN: заказ {s.get('order_id')} на паузе: {s.get('spent')} обычных токенов >= {s.get('allowed')}; "
                         f"продолжить: python executor.py order-continue {s.get('order_id')}")
    return lines
