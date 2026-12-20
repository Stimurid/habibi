"""Short memory of a provider that just failed for a reason that is the provider's, not the task's.

Hole found 2026-12-18: MAI is not reachable from AORUS (`upstream timeout after 120.0s: URLError`), it has no TCP probe in reachability.py, and nothing
remembered the failure between jobs. Every new `auto` job that profile sampling pointed at MAI failed the same way (four HUB-EVO jobs in a row).

State: <root>/state/provider_cooldown.json  {provider: {until_ts, reason, last_job_id, marked_ts}}.  until_ts null = until the owner clears it
(401/403). Routing reads it through executor.not_ready_providers. Clear early: `aorus-llm provider clear <name>`. stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

FILE = ("state", "provider_cooldown.json")
NETWORK_SECONDS = 15 * 60
NETWORK_RE = re.compile(r"upstream timeout|URLError|did not answer|connection (?:refused|reset|aborted)|"
                        r"unreachable|name resolution|getaddrinfo|ConnectionError|Max retries exceeded", re.I)
AUTH_RE = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|invalid api key", re.I)


def path(root: Path) -> Path:
    return Path(root).joinpath(*FILE)


def _read(root: Path) -> dict[str, Any]:
    try:
        data = json.loads(path(root).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(root: Path, data: dict[str, Any]) -> None:
    p = path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + "." + uuid.uuid4().hex[:8] + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def active(root: Path | None, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Providers in cool-down right now (expired entries are ignored; they are dropped on the next write)."""
    if root is None:
        return {}
    now = time.time() if now is None else now
    return {n: r for n, r in _read(root).items()
            if isinstance(r, dict) and (r.get("until_ts") is None or float(r["until_ts"]) > now)}


def trigger(diag: dict[str, Any] | None) -> tuple[float | None, str] | None:
    """(seconds or None for 'until cleared', reason) when the failure is the provider's own; None for an ordinary task failure."""
    if not diag:
        return None
    text = str(diag.get("evidence") or "")
    cls = diag.get("class")
    if cls == "auth" or (cls in ("agent_error", "transient_network") and AUTH_RE.search(text)):
        return None, "auth: " + text[:120]
    if diag.get("class") in ("transient_network", "agent_error") and NETWORK_RE.search(text):
        return float(NETWORK_SECONDS), "network: " + text[:120]
    if diag.get("class") == "transient_network":
        return float(NETWORK_SECONDS), "network: " + text[:120]
    return None


def mark(root: Path, provider: str, reason: str, job_id: str = "", seconds: float | None = NETWORK_SECONDS,
         now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    data = {n: r for n, r in _read(root).items() if n in active(root, now)}
    data[provider] = {"until_ts": None if seconds is None else now + seconds, "reason": reason[:200],
                      "last_job_id": job_id, "marked_ts": now}
    _write(root, data)
    return data[provider]


def clear(root: Path, provider: str) -> bool:
    data = _read(root)
    if provider not in data:
        return False
    del data[provider]
    _write(root, data)
    return True


def view(root: Path | None, now: float | None = None) -> dict[str, Any]:
    return active(root, now)
