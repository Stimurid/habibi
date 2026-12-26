"""Warn (the default) or pause a whole order (author + every repair + every review) once it has spent `order_hold_tokens` ordinary tokens.

Owner 2026-12-09 (claim.6b7efc174b84): a big order is normal (300-600 K), so this is not a stop: the order's next job used to stay
QUEUED with wait_reason ORDER_TOKEN_HOLD and the panel showed a HUMAN line until the owner decided:
    python executor.py order-continue <order_id>     # another `order_hold_tokens` on top of what is spent
    python executor.py cancel <job_id>               # or stop it
Owner 2026-12-22 (audit H8/K17): that freeze killed the owner's work without his command and is GONE. The default mode is
"warn": past `order_hold_tokens` the panel shows a HUMAN line, the order's jobs keep running and nothing waits for the owner.
The owner can still select the old behaviour himself with "order_hold_mode": "hold" in job_token_cap.json - then the order's next
job stays QUEUED with wait_reason ORDER_TOKEN_HOLD exactly as before.
Calibration: 512 orders in 30 days, p99 917 K, three above 1 M.

State lives in <root>/state/order_holds/<order_id>.json (not in the order file, which the pipeline rewrites).
Config: `order_hold_tokens` and `order_hold_mode` ('warn' default, 'hold' only by the owner's choice) in job_token_cap.json
(needs "enabled": true); AIYE_JOB_TOKEN_CAP=off switches it off too.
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


MODES = ("warn", "hold")
DEFAULT_MODE = "warn"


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


def mode(root: Path) -> str:
    """'warn' (default: a panel line only, the order keeps working) or 'hold' (the owner's own choice: the order waits)."""
    raw = str(job_token_cap.config(Path(root)).get("order_hold_mode") or DEFAULT_MODE).strip().lower()
    return raw if raw in MODES else DEFAULT_MODE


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


def _changed(state: dict[str, Any], new: dict[str, Any]) -> bool:
    """True when the state file has to be rewritten (the schedule loop calls check() on every pass)."""
    if any(state.get(k) != new.get(k) for k in ("order_id", "allowed", "spent", "mode")):
        return True
    return bool(state.get("held_at")) != bool(new.get("held_at")) or bool(state.get("warned_at")) != bool(new.get("warned_at"))


def check(root: Path, spec: dict[str, Any]) -> dict[str, Any] | None:
    """None when the job may start; else the hold (also recorded in the state file).

    Default mode 'warn' (owner 2026-12-22): the order is only reported on the panel, its jobs keep running. Mode 'hold' is
    the owner's own choice and keeps the old behaviour: the order's next job waits with ORDER_TOKEN_HOLD until he decides.
    """
    order_id = str(spec.get("order_id") or "")
    if job_token_cap.exempt(job_token_cap.config(root), spec):
        return None             # owner 2026-12-26: free executors are never held on tokens
    limit = _limit(root) if order_id else None
    if not limit or not re.fullmatch(r"(od|pl)-[a-f0-9]{12}", order_id):
        return None
    path = _state_path(root, order_id)
    state = _read(path)
    allowed = int(state.get("allowed") or limit)
    used = spent(root, order_id)
    if used < allowed:
        return None
    hold_mode = mode(root) == "hold"
    new = {**state, "order_id": order_id, "allowed": allowed, "spent": used, "mode": "hold" if hold_mode else "warn"}
    if hold_mode:
        new.setdefault("held_at", datetime.now(timezone.utc).isoformat())
    else:
        new["warned_at"] = datetime.now(timezone.utc).isoformat()
    if _changed(state, new):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
    if not hold_mode:
        return None             # warn: the panel line is the whole notice, the job is not held
    return {"order_id": order_id, "spent": used, "allowed": allowed,
            "wait": (f"ORDER_TOKEN_HOLD: order {order_id} spent {used} ordinary tokens >= {allowed}; owner decides: "
                     f"python executor.py order-continue {order_id}  (or cancel the job)")}


def release(root: Path, order_id: str) -> dict[str, Any]:
    """Owner's 'continue': allow another `order_hold_tokens` on top of what the order has spent."""
    path = _state_path(root, order_id)
    state = _read(path)
    used = spent(root, order_id)
    step = _limit(root) or int(state.get("allowed") or 0) or 1_000_000
    history = list(state.get("history") or []) + [{"at": datetime.now(timezone.utc).isoformat(), "spent": used,
                                                    "allowed_before": state.get("allowed")}]
    new = {"order_id": order_id, "allowed": used + step, "spent": used, "history": history, "mode": mode(root)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
    return new


def human_lines(root: Path) -> list[str]:
    """Panel lines for the orders past `order_hold_tokens` (warn mode: a warning only; hold mode: the order waits for the owner)."""
    lines = []
    for path in sorted((Path(root) / "state" / "order_holds").glob("*.json")):
        s = _read(path)
        order = _read(Path(root) / "orders" / f"{s.get('order_id')}.json")
        if order.get("outcome") is not None:     # a finished/cancelled order needs no decision
            continue
        mode_name = str(s.get("mode") or ("hold" if s.get("held_at") else "warn"))
        if mode_name == "hold" and s.get("held_at"):
            lines.append(f"HUMAN: заказ {s.get('order_id')} на паузе: истратил {s.get('spent')} токенов (порог {s.get('allowed')}). "
                         f"Чтобы продолжить, напиши агенту: «продолжи заказ {s.get('order_id')}».")
        elif s.get("warned_at"):
            lines.append(f"HUMAN: заказ {s.get('order_id')} дорогой: истратил {s.get('spent')} токенов (порог {s.get('allowed')}). "
                         f"Он продолжает работать, делать ничего не нужно.")
    return lines
