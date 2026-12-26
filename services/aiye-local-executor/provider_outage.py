"""Outage watch for owner-gated network providers (owner rule 2026-12-01).

When a provider's server stops answering and jobs start dying on it (the alarm lamp «Ц» lights with mass_fail), the hub closes that provider's gate
by itself, then keeps asking whether it is back: one probe a day (owner 2026-12-25: a failed job is simply sent elsewhere, so no frequent checks; was
first probe after 1 h, then every 3 h). The first probe that gets an HTTP answer from the provider's API opens the gate again (to the owner's default
when there is one).

Nothing here polls: the job folders are walked only after a watched provider's job has just died on 'unreachable' (note_job_end, called when a job ends),
and for the next FAIL_WINDOW_S at most; with no such death a tick reads one small state file.

Only the gate THIS module closed (or the owner's close it was told to adopt) is ever reopened here; a gate the owner opened by hand drops out of the watch.
State: <root>/provider_outage.json; journal: <root>/provider_outage.log (jsonl). One probe at a time per provider, in a daemon thread: the supervisor tick never waits.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import json_cache

FILE = "provider_outage.json"
LOG = "provider_outage.log"
WATCH = ("mai", "tyumgu")
ACTOR = "outage-watch (owner rule 2026-12-01)"
FIRST_PROBE_S = 24 * 3600.0
NEXT_PROBE_S = 24 * 3600.0
FAIL_COUNT = 3                 # same threshold as the alarm lamp's mass_fail
FAIL_WINDOW_S = 600.0
PROBE_TIMEOUT_S = 20.0

_lock = threading.Lock()
_probing: set[str] = set()
_suspect: dict[str, float] = {}      # provider -> when a job of it last died on 'unreachable' (set by note_job_end)


def note_job_end(agent: Any, diagnosis: Any, reason: Any = "", now: float | None = None) -> bool:
    """A job just ended: remember that a watched provider lost one on 'unreachable' (the only thing that makes tick() walk the job folders)."""
    if agent not in WATCH:
        return False
    try:
        text = json.dumps(diagnosis or {}, ensure_ascii=False) + str(reason or "")
    except (TypeError, ValueError):
        text = str(diagnosis) + str(reason or "")
    if not re.search(r"unreachable", text, re.I):
        return False
    _suspect[str(agent)] = time.time() if now is None else now
    return True


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _load(root: Path) -> dict[str, Any]:
    try:
        return json.loads((Path(root) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(root: Path, state: dict[str, Any]) -> None:
    p = Path(root) / FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def _log(root: Path, **rec: Any) -> None:
    try:
        with (Path(root) / LOG).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": _iso(time.time()), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def unreachable_failures(root: Path, now: float) -> dict[str, list[str]]:
    """provider -> job ids that died on 'unreachable' within the window (status.json mtime pre-filter, then the receipt's diagnosis)."""
    out: dict[str, list[str]] = {}
    edge = now - FAIL_WINDOW_S
    for folder in (Path(root) / "jobs").glob("jx-*"):
        st = folder / "status.json"
        try:
            if st.stat().st_mtime < edge:
                continue
            rec = json_cache.read(st)
        except (OSError, ValueError):
            continue
        agent = rec.get("agent")
        if agent not in WATCH or rec.get("state") not in ("FAILED", "INTERRUPTED"):
            continue
        try:
            rc = json.loads((st.parent / "receipt.json").read_text(encoding="utf-8-sig"))
            text = json.dumps(rc.get("diagnosis") or {}, ensure_ascii=False) + str(rc.get("reason") or "")
        except (OSError, ValueError):
            text = str(rec.get("reason") or "")
        if re.search(r"unreachable", text, re.I):
            out.setdefault(agent, []).append(st.parent.name)
    return out


def _endpoint(provider: str) -> tuple[str, dict[str, str]]:
    if provider == "mai":
        import mai_agent
        headers: dict[str, str] = {}
        try:
            from aorus_llm import secrets as llm_secrets
            key = llm_secrets.resolve(mai_agent.MAI_KEY_URI)
            if key:
                headers["Authorization"] = "Bearer " + key
        except Exception:  # noqa: BLE001 - no key: an unauthenticated 401 still proves the server answers
            pass
        return mai_agent.MAI_BASE_URL.rstrip("/") + "/models", headers
    if provider == "tyumgu":
        import tyumgu_proxy
        return tyumgu_proxy.UPSTREAM.rstrip("/") + "/models", {}
    raise ValueError(provider)


def probe(provider: str) -> tuple[bool, str]:
    """Does the provider's API answer over HTTP? Any status below 500 means the server is alive (401/403 included)."""
    url, headers = _endpoint(provider)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=PROBE_TIMEOUT_S) as r:
            return True, f"HTTP {r.status}"
    except urllib.error.HTTPError as exc:
        return exc.code < 500, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 - timeout, DNS, TLS, reset: all mean "not back"
        return False, f"{type(exc).__name__}: {str(exc)[:100]}"


def _gates():
    from aorus_llm import gates
    return gates


def reopen(provider: str, reason: str) -> None:
    g = _gates()
    if g.status().get(provider, {}).get("default_open"):
        g.set_default(provider, True, reason, ACTOR)        # drops the manual close, the owner's standing default speaks
    else:
        g.open_gate(provider, g.DEFAULT_HOURS, reason, ACTOR)


def adopt(root: Path, provider: str, closed_at_ts: float, reason: str) -> dict[str, Any]:
    """Put a gate the owner (or his Claude session) already closed under the watch: first probe one hour after `closed_at_ts`."""
    with _lock:
        state = _load(root)
        state[provider] = {"closed_at": _iso(closed_at_ts), "reason": reason[:200], "stage": 0, "next_probe_ts": closed_at_ts + FIRST_PROBE_S,
                           "next_probe_at": _iso(closed_at_ts + FIRST_PROBE_S), "adopted": True}
        _save(root, state)
        ent = dict(state[provider])
    _log(root, event="adopt", provider=provider, **ent)
    return ent


def _probe_job(root: Path, provider: str, probe_fn: Callable[[str], tuple[bool, str]], reopen_fn: Callable[[str, str], None]) -> None:
    try:
        ok, detail = probe_fn(provider)
        now = time.time()
        with _lock:
            state = _load(root)
            ent = state.get(provider)
            if not ent:
                return
            ent.update(last_probe_at=_iso(now), last_probe=detail, stage=int(ent.get("stage", 0)) + 1)
            if ok:
                state.pop(provider, None)
            else:
                ent.update(next_probe_ts=now + NEXT_PROBE_S, next_probe_at=_iso(now + NEXT_PROBE_S))
            _save(root, state)
        if ok:
            reopen_fn(provider, f"outage-watch: {provider} answers again ({detail}); closed since {ent.get('closed_at')}")
            _log(root, event="reopened", provider=provider, detail=detail)
        else:
            _log(root, event="still_down", provider=provider, detail=detail, next_probe_at=ent["next_probe_at"])
    except Exception as exc:  # noqa: BLE001
        _log(root, event="probe_error", provider=provider, error=f"{type(exc).__name__}: {str(exc)[:160]}")
    finally:
        with _lock:
            _probing.discard(provider)


def tick(root: Path, now: float | None = None, *, probe_fn: Callable[[str], tuple[bool, str]] = probe,
         reopen_fn: Callable[[str, str], None] = reopen, is_open_fn: Callable[[str], bool] | None = None,
         close_fn: Callable[[str, str], None] | None = None, sync: bool = False, scan: bool | None = None) -> dict[str, Any]:
    """Called from the supervisor loop (cheap): close on a burst of 'unreachable' failures, probe when a probe is due.
    The job folders are walked only when `scan` says so; by default when a watched provider lost a job within FAIL_WINDOW_S (note_job_end)."""
    now = time.time() if now is None else now
    if is_open_fn is None or close_fn is None:
        g = _gates()
        is_open_fn = is_open_fn or g.is_open
        close_fn = close_fn or g.close_gate
    done: dict[str, Any] = {"closed": [], "probing": [], "released": []}
    with _lock:
        state = _load(root)
        for prov in list(state):
            if is_open_fn(prov):                       # the owner opened it by hand: not ours any more
                state.pop(prov)
                done["released"].append(prov)
                _log(root, event="released_owner_opened", provider=prov)
        changed = bool(done["released"])
        if scan is None:
            scan = any(now - t <= FAIL_WINDOW_S for t in _suspect.values())
        fails = unreachable_failures(root, now) if scan else {}
        for prov in WATCH:
            if prov not in state and len(fails.get(prov, [])) >= FAIL_COUNT and is_open_fn(prov):
                close_fn(prov, ACTOR)
                state[prov] = {"closed_at": _iso(now), "reason": f"{len(fails[prov])} jobs died on 'unreachable' within {int(FAIL_WINDOW_S // 60)} min",
                               "stage": 0, "next_probe_ts": now + FIRST_PROBE_S, "next_probe_at": _iso(now + FIRST_PROBE_S), "jobs": fails[prov][:5]}
                done["closed"].append(prov)
                changed = True
                _log(root, event="closed", provider=prov, **state[prov])
        if changed:
            _save(root, state)
        due = [p for p, e in state.items() if float(e.get("next_probe_ts", 0)) <= now and p not in _probing]
        for p in due:
            _probing.add(p)
    jobs = []
    for p in due:
        done["probing"].append(p)
        job = threading.Thread(target=_probe_job, args=(root, p, probe_fn, reopen_fn), daemon=True, name=f"outage-probe-{p}")
        job.start()
        jobs.append(job)
    if sync:
        for job in jobs:
            job.join()
    return done


def status(root: Path) -> dict[str, Any]:
    return _load(root)
