"""Is the provider's SERVER answering? (owner 2026-10-14)

A gate that is open and a budget that is green say nothing about whether the other end is alive: on 2026-10-13 the university server behind TyumGU
stopped answering from AORUS, its gate was open, the router kept sampling it, and five repair investigations died on `upstream unreachable` after three
minutes each. Providers that run through a network endpoint of their own are probed with a plain TCP connect (3 s, no credentials, no payload); one that
does not answer is treated as NOT READY by routing, pinning and explicit submits until it answers again, and the dashboard says so next to the gate.

Providers that run through a vendor CLI with its own login (claude, cursor, codex, opencode) are not probed here: their readiness is the auth receipt.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

FILE = "reachability.json"
# Owner 2026-12-26 (audit 2 group 1): no minute-by-minute polling of healthy servers. A server that answered is looked at every half hour; a job that
# dies on a provider already asks check_now (executor.finalize), so a fall is learned from the failure, not from the clock. A server judged down is
# looked at every 5 minutes (must stay below STALE_AFTER, or the reading is forgotten) so its return puts it back into routing.
PROBE_EVERY_OK = 1800    # cached; routing never waits for a network call
PROBE_EVERY_DOWN = 300
STALE_AFTER = 900         # a reading older than this is ignored (the supervisor that wrote it is gone): assume reachable, do not block on old news
TIMEOUT = 3.0             # 2026-12-20: via the VPN a TCP connect takes 0.3-1.4 s, 0.5 s flagged healthy servers (openrouter, tyumgu proxy) as down; probes run in background threads, routing never waits


def enabled() -> bool:
    return os.environ.get("AIYE_REACHABILITY", "on").lower() != "off"

_lock = threading.Lock()
_started = False


def endpoints() -> dict[str, str]:
    """provider -> URL of its server. Looked up lazily so a changed constant is picked up without a restart of this module."""
    import tyumgu_proxy
    local = os.environ.get("AIYE_LOCAL_LLM_URL", "http://127.0.0.1:8089/v1").rsplit("/v1", 1)[0]     # llama.cpp on this machine: down = not routable
    eps = {"tyumgu": tyumgu_proxy.UPSTREAM, "openrouter": "https://openrouter.ai", "local": local,
           "gemini_web": os.environ.get("AIYE_GEMINI_WEB_URL") or "http://127.0.0.1:47313",
           "deepseek_web": os.environ.get("AIYE_DEEPSEEK_WEB_URL") or "http://127.0.0.1:47311",      # chat_dom DeepSeek / Qwen endpoints, same rule
           "qwen_web": os.environ.get("AIYE_QWEN_WEB_URL") or "http://127.0.0.1:47312",
           "zai_web": os.environ.get("AIYE_ZAI_WEB_URL") or "http://127.0.0.1:47314"}     # chat_dom Gemini endpoint: down (not started / not logged in) = not routable
    import local_llm
    if local_llm.autostart_enabled():
        del eps["local"]            # the hub loads this server on demand: "does not answer" is its normal idle state, not an outage
    return eps


def probe(url: str, timeout: float = TIMEOUT) -> tuple[bool, str]:
    u = urlparse(url)
    host, port = u.hostname or "", u.port or (443 if u.scheme == "https" else 80)
    t0 = time.monotonic()
    # create_connection's timeout does not cover getaddrinfo. A daemon worker
    # bounds the caller even when the system resolver never returns.
    result: list[tuple[bool, str]] = []
    done = threading.Event()

    def connect() -> None:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                result.append((True, f"{host}:{port} answered in {int((time.monotonic() - t0) * 1000)} ms"))
        except OSError as exc:
            result.append((False, f"{host}:{port} did not answer ({type(exc).__name__}: {str(exc)[:80]})"))
        finally:
            done.set()

    threading.Thread(target=connect, name="reachability-connect", daemon=True).start()
    if not done.wait(max(timeout, 0)):
        return False, f"{host}:{port} did not answer (TimeoutError: probe timed out)"
    return result[0]


def _path(root: Path) -> Path:
    return Path(root) / FILE


def read(root: Path | None) -> dict[str, Any]:
    if root is None:
        return {}
    try:
        return json.loads(_path(root).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _record(root: Path, results: dict[str, tuple[bool, str, float, float]], on_change=None, plan: bool = False) -> dict[str, Any]:
    """Merge completed probes under the write lock; older starts never replace newer ones."""
    flips = []
    with _lock:
        data = read(root) or {"schema": "AIYE_REACHABILITY_v0.1", "providers": {}}
        providers = data.setdefault("providers", {})
        accepted_checks = []
        for name, (ok, detail, started, checked) in results.items():
            prev = providers.get(name) or {}
            if prev and started <= float(prev.get("started_at", prev.get("checked_at") or 0)):
                continue
            providers[name] = {"ok": ok, "detail": detail, "started_at": started,
                               "checked_at": checked,
                               "since": prev.get("since", checked) if prev.get("ok") == ok else checked,
                               **({"plan": True} if plan else {})}
            accepted_checks.append(checked)
            if prev and prev.get("ok") != ok:
                flips.append((name, ok, detail))
        if accepted_checks:
            data["at"] = max(accepted_checks)
            tmp = _path(root).with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_path(root))
    if on_change:
        for name, ok, detail in flips:
            on_change(name, ok, detail)
    return data


def refresh(root: Path, probe_fn=probe, force: bool = False, on_change=None, now: float | None = None) -> dict[str, Any]:
    """Probe endpoints due for a cached one-minute refresh and persist the readings. `since` keeps the moment the
    state last changed; `on_change(provider, ok, detail)` is called on every flip (down -> up is the recovery that puts the provider back into routing)."""
    if not enabled():
        return {"providers": {}}
    synthetic_now = now is not None
    now = now if synthetic_now else time.time()
    old = read(root).get("providers", {})
    results: dict[str, tuple[bool, str, float, float]] = {}
    for name, url in endpoints().items():
        prev = old.get(name) or {}
        every = PROBE_EVERY_OK if prev.get("ok", True) else PROBE_EVERY_DOWN
        if prev and not force and now - float(prev.get("checked_at") or 0) < every:
            continue
        started = now if synthetic_now else time.time()
        ok, detail = probe_fn(url)
        results[name] = (ok, detail, started, now if synthetic_now else time.time())
    plan_results: dict[str, tuple[bool, str, float, float]] = {}
    for name, fn in plan_probes().items():
        prev = old.get(name) or {}
        if prev and not force and now - float(prev.get("checked_at") or 0) < PLAN_EVERY:
            continue
        started = now if synthetic_now else time.time()
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001 - an unjudgeable probe never blocks routing
            ok, detail = True, f"plan probe error ({type(exc).__name__}): not judged"
        plan_results[name] = (ok, detail, started, now if synthetic_now else time.time())
    if plan_results:
        _record(root, plan_results, on_change, plan=True)
    return _record(root, results, on_change) if results else read(root)


PLAN_EVERY = 3600          # owner 2026-11-09: a provider whose subscription lapsed (Cursor went to Free) is ignored and re-checked once an hour
PLAN_STALE_AFTER = 2 * PLAN_EVERY + 300
PLAN_FAILURE = re.compile(r"Model unavailable on Free|unavailable on Free|upgrade (?:your )?plan|subscription (?:has )?(?:expired|ended|required)|"
                          r"plan limit|usage limit reached|out of credits|payment required|\b402\b", re.I)


def cursor_plan_probe() -> tuple[bool, str]:
    """`cursor-agent about` prints 'Subscription Tier  Free' once the paid plan is gone; no model call, no cost."""
    import shutil
    import subprocess
    exe = shutil.which("cursor-agent") or shutil.which("cursor-agent.cmd") or shutil.which("cursor-agent.ps1")
    if not exe:
        return True, "cursor-agent not found: not judged"
    cmd = ["powershell", "-NoProfile", "-File", exe, "about"] if exe.lower().endswith(".ps1") else [exe, "about"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=45, encoding="utf-8", errors="replace").stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return True, f"plan probe failed ({type(exc).__name__}): not judged"
    m = re.search(r"Subscription Tier\s+(\S.*)", out)
    if not m:
        return True, "tier not shown: not judged"
    tier = m.group(1).strip()
    return (tier.lower() != "free"), f"cursor subscription tier: {tier}"


def plan_probes() -> dict[str, Any]:
    if os.environ.get("AIYE_PLAN_PROBES", "on").lower() == "off":
        return {}
    return {"cursor": cursor_plan_probe}


def mark_plan_unavailable(root: Path, provider: str, detail: str, on_change=None) -> None:
    """A job failed with a plan/quota message: stop routing to the provider now; the hourly plan probe lifts it when the plan is back."""
    if not enabled():
        return
    now = time.time()
    _record(root, {provider: (False, ("plan: " + detail)[:200], now, now)}, on_change, plan=True)


def unreachable(root: Path | None, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Providers whose last fresh probe failed. Never probes (routing must not wait on the network); an old reading counts as no reading."""
    if not enabled():
        return {}
    now = now or time.time()
    return {n: p for n, p in read(root).get("providers", {}).items()
            if p.get("ok") is False and now - float(p.get("checked_at") or 0) < (PLAN_STALE_AFTER if p.get("plan") else STALE_AFTER)}


def start(root: Path, on_change=None, stop: threading.Event | None = None) -> None:
    """Supervisor: probe in a background thread (a dead endpoint costs 3 s per probe, never a routing decision)."""
    global _started
    if _started:
        return
    _started = True

    def loop() -> None:
        while not (stop and stop.is_set()):
            try:
                refresh(root, on_change=on_change)
            except Exception:  # noqa: BLE001 - a probe problem must never end the loop
                pass
            (stop.wait(60) if stop else time.sleep(60))
    threading.Thread(target=loop, name="reachability", daemon=True).start()


def health(root: Path | None, provider: str, now: float | None = None) -> list[dict[str, str]]:
    """What is wrong with a provider besides its gate, for the dashboard: [{code, text, detail}]."""
    now = now or time.time()
    out = []
    p = unreachable(root, now).get(provider)
    if p:
        mins = int((now - float(p.get("since") or now)) // 60)
        out.append({"code": "unreachable", "text": f"unreachable for {mins}m", "detail": p.get("detail", "")})
    return out


def check_now(root: Path, provider: str, on_change=None, probe_fn=probe) -> None:
    """Probe ONE provider immediately in a background thread (called when a job of that provider failed in a way that may be the server)."""
    if not enabled():
        return
    url = endpoints().get(provider)
    if not url:
        return

    def run() -> None:
        try:
            started = time.time()
            ok, detail = probe_fn(url)
            now = time.time()
            _record(root, {provider: (ok, detail, started, now)}, on_change)
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=run, name="reachability-now", daemon=True).start()
