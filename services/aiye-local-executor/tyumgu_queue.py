"""Self-limiting read of the university's shared TyumGU queue (owner order 2026-10-21, HUB-TYUMGU-QUEUE-001).

The queue API now runs up to 4 requests in parallel (shared with every other client and the students' bots) and
publishes `GET /queue/stats` (header `X-Queue-Token`, the same token as the API key) so a polite client can back off
on its own: {queued, running, done, failed, cancelled, active, total, max_in_flight, server_time}. The administrator's
rule: queued > 5 means somebody else is already working the model.

`stats()` is a short-TTL in-memory cache over one GET (thresholds in routing_rules.json: `tyumgu_queue`); any failure
(timeout, bad json, unreachable) comes back as UNKNOWN rather than raising, because a flaky read of a politeness
signal must never itself stop work. Refreshes run in a background thread so a blackholed host cannot stall dispatch;
UNKNOWN fills are held for UNKNOWN_BACKOFF seconds. `may_dispatch()` is the gate built on top of it: False only when
the queue is KNOWN to be busy (queued > max_queued) - unknown or quiet never holds a job back.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
ROUTING_RULES = HERE / "routing_rules.json"
import tyumgu_endpoint  # noqa: E402
STATS_URL = tyumgu_endpoint.origin() + "/queue/stats"
KEY_URI = "secret://llm/tyumgu/queue-token"
TIMEOUT = 5
UNKNOWN_BACKOFF = 60
_DEFAULTS = {"max_queued": 5, "max_parallel": 3, "stats_ttl_seconds": 10}

STATS_FIELDS = ("queued", "running", "done", "failed", "cancelled", "active", "total", "max_in_flight", "server_time")
UNKNOWN: dict[str, Any] = {**{k: None for k in STATS_FIELDS}, "unknown": True}

# No corporate/VPN proxy for this: a plain direct connection, same as the upstream chat proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_token_cache: dict[str, Any] = {"at": 0.0, "key": ""}
_stats_lock = threading.Lock()
_stats_cache: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
_refreshing: set[tuple[str, ...]] = set()
_refresh_threads: list[threading.Thread] = []


def enabled() -> bool:
    return os.environ.get("AIYE_TYUMGU_QUEUE", "on").lower() != "off"


def config() -> dict[str, int]:
    """routing_rules.json `tyumgu_queue`; any read/parse problem falls back to the built-in defaults."""
    try:
        cfg = json.loads(ROUTING_RULES.read_text(encoding="utf-8")).get("tyumgu_queue") or {}
    except (OSError, ValueError):
        cfg = {}
    out = dict(_DEFAULTS)
    for key in _DEFAULTS:
        if key in cfg:
            with contextlib.suppress(TypeError, ValueError):
                out[key] = int(cfg[key])
    return out


def default_key() -> str:
    """The queue-stats token (same secret as the chat API key), cached 60s; never logged, never returned to a caller
    that could print it (same discipline as tyumgu_proxy.start_default's key cache)."""
    if time.time() - _token_cache["at"] > 60 or not _token_cache["key"]:
        from aorus_llm import secrets
        _token_cache.update(at=time.time(), key=secrets.resolve(KEY_URI) or "")
    return _token_cache["key"]


def _fetch(url: str, get_key: Callable[[], str], timeout: float) -> dict[str, Any]:
    """Never raises: a token that cannot be resolved is exactly as 'unknown' as a server that does not answer."""
    try:
        req = urllib.request.Request(url, headers={"X-Queue-Token": get_key()})
        with _OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - any failure here degrades to UNKNOWN, never blocks the caller
        return dict(UNKNOWN)
    if not isinstance(data, dict):
        return dict(UNKNOWN)
    return {**{k: data.get(k) for k in STATS_FIELDS}, "unknown": False}


def wait_refresh(timeout: float = 2.0) -> None:
    """Join in-flight background refreshes (tests and a caller that wants the latest fill)."""
    with _stats_lock:
        threads = list(_refresh_threads)
    for thread in threads:
        thread.join(timeout)


def _do_refresh(key: tuple[str, ...], url: str, get_key: Callable[[], str], timeout: float) -> None:
    try:
        value = _fetch(url, get_key, timeout)
        with _stats_lock:
            _stats_cache[key] = (time.monotonic(), value)
    finally:
        with _stats_lock:
            _refreshing.discard(key)


def stats(url: str = STATS_URL, get_key: Callable[[], str] = default_key, ttl: float | None = None,
          timeout: float = TIMEOUT) -> dict[str, Any]:
    """Cached read of /queue/stats; stale or missing values are returned at once and refreshed in the background.
    An UNKNOWN fill is held for UNKNOWN_BACKOFF seconds so a blackholed host cannot stall the scheduler thread."""
    ttl = config()["stats_ttl_seconds"] if ttl is None else ttl
    key = (url,)
    now = time.monotonic()
    with _stats_lock:
        cached = _stats_cache.get(key)
        if cached is not None and now - cached[0] < ttl:
            return cached[1]
        if (cached is not None and cached[1].get("unknown")
                and now - cached[0] < max(float(ttl), float(UNKNOWN_BACKOFF))):
            return cached[1]
        if key in _refreshing:
            return cached[1] if cached is not None else dict(UNKNOWN)
        _refreshing.add(key)
        thread = threading.Thread(target=_do_refresh, args=(key, url, get_key, timeout),
                                  daemon=True, name="tyumgu-queue-stats")
        _refresh_threads[:] = [t for t in _refresh_threads if t.is_alive()]
        _refresh_threads.append(thread)
        stale = cached[1] if cached is not None else dict(UNKNOWN)
    thread.start()
    return stale


def may_dispatch(url: str = STATS_URL, get_key: Callable[[], str] = default_key) -> bool:
    """False only when the queue is KNOWN to be busy (queued > max_queued, routing_rules.json tyumgu_queue). The
    kill switch and an unreadable/unreachable stats read both mean 'do not hold this back'."""
    if not enabled():
        return True
    s = stats(url, get_key)
    if s.get("unknown") or s.get("queued") is None:
        return True
    try:
        return int(s["queued"]) <= config()["max_queued"]
    except (TypeError, ValueError):
        return True
