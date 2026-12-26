"""Daily admission cap for Hestia jobs on paid Hub executors.

Counts a Europe/Moscow calendar day.  Cache tokens are excluded.  This is an
admission guard: a running CLI cannot be stopped at an exact token boundary, so
one admitted job may overshoot; all later paid admissions then fail closed.

Owner 2026-12-09 (claim.6b7efc174b84): "mode": "warn" turns it into a panel
warning only (HUMAN line past `limit_tokens`, nothing blocked, nothing waits),
and an empty "clients" list counts every client (the whole paid hub).
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from tzutil import zone as ZoneInfo
import json_cache

FILE = "daily_paid_token_cap.json"
DEFAULT = {
    "enabled": False,
    "timezone": "Europe/Moscow",
    "limit_tokens": 300_000,
    "clients": ["HESTIA"],
    "paid_agents": ["claude", "codex", "codex2", "cursor", "opencode", "anthropic"],
    "exempt_agents": ["tyumgu", "mai", "openrouter", "local", "gemini_web", "deepseek_web", "qwen_web", "zai_web"],
    "reservation_tokens": 150_000,
    "max_parallel_paid": 1,
}
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_LOCK = threading.Lock()
_CACHE_SECONDS = 5.0
# Job folders already read: {root: {folder: (file signatures, spec, receipt, ended_at, usage)}}. 2026-12-24: every dashboard snapshot parsed
# spec.json + receipt.json of all ~14.4k jobs (6-8 s CPU); now a pass only stats them and parses the changed ones. Values are read-only.
_FOLDERS: dict[str, dict[str, tuple]] = {}
# The same facts on disk, so a restarted supervisor or a worker does not parse the whole archive again (7-17 s CPU). Only a hint: every entry
# is checked against the files' signatures before use, a lost or damaged file just means one slow pass.
FOLDERS_FILE = "daily_token_cap_folders.json"
_SAVE_AFTER_PARSED = 500
# Owner 2026-12-26 (audit 2 group 2): an archived finished job does not change by itself, so its files are looked at once a day, not every 20th pass.
# {root: {job id: when its files were last looked at}}; a fact learned from the disk copy of a past run is given a random age inside the day, so a
# restart does not make the whole archive (14 thousand folders) due on the same pass.
ARCHIVE_RECHECK_SECONDS = 24 * 3600
_archive_looked: dict[str, dict[str, float]] = {}
_SPEC_KEYS = ("client", "agent")
_RECEIPT_KEYS = ("client", "agent", "job_id")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def load(root: Path | None) -> dict[str, Any]:
    cfg = dict(DEFAULT)
    if root is not None:
        cfg.update(_read_json(root / FILE))
    cfg["clients"] = [str(x).upper() for x in cfg.get("clients", []) if isinstance(x, str) and x.strip()]
    cfg["paid_agents"] = [str(x) for x in cfg.get("paid_agents", []) if isinstance(x, str) and x.strip()]
    cfg["exempt_agents"] = [str(x) for x in cfg.get("exempt_agents", []) if isinstance(x, str) and x.strip()]
    for key, fallback in (("limit_tokens", 300_000), ("reservation_tokens", 150_000), ("max_parallel_paid", 1)):
        value = cfg.get(key)
        cfg[key] = value if type(value) is int and value > 0 else fallback
    try:
        ZoneInfo(str(cfg.get("timezone") or "Europe/Moscow"))
    except Exception:
        cfg["timezone"] = "Europe/Moscow"
    cfg["enabled"] = cfg.get("enabled") is True
    cfg["mode"] = "warn" if cfg.get("mode") == "warn" else "block"
    return cfg


def applies(spec: dict[str, Any], cfg: dict[str, Any]) -> bool:
    return (cfg["enabled"] and (not cfg["clients"] or str(spec.get("client") or "").upper() in set(cfg["clients"]))
            and str(spec.get("agent") or "") in set(cfg["paid_agents"])
            and str(spec.get("agent") or "") not in set(cfg["exempt_agents"]))


# Scoped owner emergency hold. No positive-budget/release path in this stage.
# A later accepted project policy must replace this pin, not a caller label.
HELD_PROJECT_REPOS = {"darpush": r"C:\projects\darpush"}
HELD_PROJECT_NAMES = frozenset({"darpush", "vazuf"})
HOLD_ENFORCED = False   # owner 2026-12-14: master policy is warn-only, nothing blocks dispatch
MAX_LINEAGE = 64
MAX_HISTORY_FOLDERS = 100_000
HISTORY_SCAN_SECONDS = 30.0


def _canonical_path(value: str) -> str:
    return os.path.normcase(str(Path(value).resolve(strict=False)))


def _held_repo(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    value = value.strip()
    if value.casefold() in HELD_PROJECT_NAMES:
        return True
    try:
        import project_registry
        if not project_registry.looks_like_path(value):
            entry = project_registry.find(value)
            return bool(entry and (str(entry.get("name") or "").casefold() in HELD_PROJECT_NAMES or
                                   (entry.get("path") and any(_canonical_path(str(entry["path"])) == _canonical_path(p)
                                                              for p in HELD_PROJECT_REPOS.values()))))
        actual = _canonical_path(value)
        return any(actual == _canonical_path(p) for p in HELD_PROJECT_REPOS.values())
    except (OSError, RuntimeError, ValueError):
        return any(os.path.normcase(os.path.normpath(value)) == os.path.normcase(os.path.normpath(p))
                   for p in HELD_PROJECT_REPOS.values())


def project_hold_refusal(root: Path, spec: dict[str, Any]) -> str | None:
    """Refuse held repo and recorded descendants/retries on all agents.
    Native procedures are separate. Missing historical links are not a proof
    of attribution; this is a known-link emergency refusal, not general custody.
    """
    # Owner decision 2026-12-14: no hard project hold in the dispatcher; the budget layer only warns.
    # The lineage/hold walk below is kept for reference but is not applied (see HOLD_ENFORCED).
    if not HOLD_ENFORCED:
        return None

    pending = [spec]
    seen: set[str] = set()
    while pending:
        current = pending.pop()
        if _held_repo(current.get("repo")) or _held_repo(current.get("project_target")):
            return "PROJECT_OWNER_HOLD:DARPUSH"
        oid = current.get("order_id")
        if isinstance(oid, str) and re.fullmatch(r"(?:od|pl)-[0-9a-f]{12}", oid):
            area, identity = ("plans", "plan_id") if oid.startswith("pl-") else ("orders", "order_id")
            order = _read_json(root / area / (oid + ".json"))
            if order.get(identity) == oid and (_held_repo(order.get("repo")) or _held_repo(order.get("project_target"))):
                return "PROJECT_OWNER_HOLD:DARPUSH"
        links = [current.get(key) for key in ("parent", "retry_of", "fix_for", "loop_review_of",
                                                "after", "artifact_parent", "supersedes", "loop_source")]
        deps = current.get("also_after")
        if isinstance(deps, list):
            if len(deps) > MAX_LINEAGE:
                return "PROJECT_LINEAGE_BOUND_EXCEEDED"
            links.extend(deps)
        for jid in links:
            if not isinstance(jid, str) or not re.fullmatch(r"jx-[0-9a-f]{12}", jid) or jid in seen:
                continue
            if len(seen) >= MAX_LINEAGE:
                return "PROJECT_LINEAGE_BOUND_EXCEEDED"
            seen.add(jid)
            for area in ("jobs", "jobs-archive"):
                ancestor = _read_json(root / area / jid / "spec.json")
                if ancestor:
                    pending.append(ancestor)
    return None


def _window(cfg: dict[str, Any], now: datetime | None = None) -> tuple[datetime, datetime, str]:
    tz = ZoneInfo(cfg["timezone"])
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), start_local.date().isoformat()


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _usage(receipt: dict[str, Any]) -> int | None:
    tokens = receipt.get("tokens")
    # A convenience usage_tokens=0 is not measured usage when explicitly unknown.
    if isinstance(tokens, dict) and tokens.get("source") in (None, "unknown"):
        return None
    direct = receipt.get("usage_tokens")
    if type(direct) is int and direct >= 0:
        return direct
    if not isinstance(tokens, dict) or tokens.get("source") in (None, "unknown"):
        return None
    values = []
    for key in ("input", "output"):
        value = tokens.get(key)
        if type(value) is not int or value < 0:
            return None
        values.append(value)
    return sum(values)


def _sig(path: str) -> tuple[int, int] | None:
    """(mtime_ns, size); None when the file is absent. Any other OSError goes to the caller."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return st.st_mtime_ns, st.st_size


def _folder_facts(folder: str, known: dict[str, tuple], fresh: dict[str, tuple], trust: bool = False) -> tuple:
    """(spec, receipt, ended_at, usage) of one job folder, only the fields the cap needs; parsed again when either file changed.
    `trust`: an archived finished job is taken as known without looking at its files (it is looked at again once a day)."""
    if trust and folder in known and known[folder][3] is not None:
        fresh[folder] = known[folder]
        return known[folder][1:]
    spec_path, receipt_path = os.path.join(folder, "spec.json"), os.path.join(folder, "receipt.json")
    try:
        sigs = (_sig(spec_path), _sig(receipt_path))   # before the read: a write in between shows up on the next pass
    except OSError:
        sigs = None
    hit = known.get(folder)
    if sigs is not None and hit is not None and hit[0] == sigs:
        fresh[folder] = hit
        return hit[1:]
    spec, receipt = {}, {}
    try:
        for path, target in ((spec_path, spec), (receipt_path, receipt)):
            try:
                with open(path, encoding="utf-8-sig") as handle:
                    value = json.loads(handle.read())
            except (FileNotFoundError, ValueError):
                continue
            if isinstance(value, dict):
                target.update(value)
    except OSError:                                    # a locked file counts as empty now, like before, but is not remembered
        sigs = None
        spec, receipt = _read_json(Path(spec_path)), _read_json(Path(receipt_path))
    facts = ({k: spec[k] for k in _SPEC_KEYS if k in spec}, {k: receipt[k] for k in _RECEIPT_KEYS if k in receipt},
             _parse_time(receipt.get("ended_at")), _usage(receipt))
    if sigs is not None:
        fresh[folder] = (sigs, *facts)
    return facts


def _load_folders(root: Path) -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    try:
        raw = json.loads((root / FOLDERS_FILE).read_text(encoding="utf-8"))
        for rel, (sigs, spec, receipt, ended, usage) in raw["folders"].items():
            out[os.path.join(str(root), *rel.split("/"))] = (
                tuple(tuple(s) if s else None for s in sigs), spec, receipt, _parse_time(ended), usage)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    return out


def _save_folders(root: Path, folders: dict[str, tuple]) -> None:
    rows = {}
    for path, (sigs, spec, receipt, ended, usage) in list(folders.items()):
        area, name = os.path.split(path)
        rows[f"{os.path.basename(area)}/{name}"] = [sigs, spec, receipt, ended.isoformat() if ended else None, usage]
    tmp = root / f"{FOLDERS_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(json.dumps({"folders": rows}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, root / FOLDERS_FILE)
    except OSError:                                    # a reader holds it: the next big pass writes it
        tmp.unlink(missing_ok=True)


def _compute(root: Path, cfg: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    start, end, day = _window(cfg, now)
    spent = 0
    counted_jobs = 0
    unknown: list[str] = []
    by_agent: dict[str, int] = {}
    # Bounded interim projection across both retention tiers; not an atomic ledger.
    history_incomplete = False
    folders: dict[str, list[tuple[str, str]]] = {}
    known, fresh = _FOLDERS.get(str(root)), {}
    if known is None:
        known = _load_folders(root)
    looked = _archive_looked.setdefault(str(root), {})
    clock = time.time()
    deadline = time.monotonic() + HISTORY_SCAN_SECONDS
    scanned = 0
    for area in ("jobs", "jobs-archive"):
        try:
            try:
                entries = list(os.scandir(root / area))   # DirEntry knows is_dir/is_symlink without a system call per folder
            except OSError:
                entries = []                              # absent area: nothing to count
            for folder in entries:
                if not os.path.normcase(folder.name).startswith("jx-"):
                    continue
                scanned += 1
                if scanned > MAX_HISTORY_FOLDERS or time.monotonic() >= deadline:
                    history_incomplete = True
                    break
                if not folder.is_dir() or folder.is_symlink():
                    history_incomplete = True
                    continue
                folders.setdefault(folder.name, []).append((area, folder.path))
        except OSError:
            history_incomplete = True
        if history_incomplete and (scanned > MAX_HISTORY_FOLDERS or time.monotonic() >= deadline):
            break

    def mark_unknown(jid: str) -> None:
        if jid not in unknown and len(unknown) < 20:
            unknown.append(jid)

    for jid, copies in folders.items():
        if time.monotonic() >= deadline:
            history_incomplete = True
            break
        records = []
        for area, folder in copies:
            trust = False
            if area == "jobs-archive":
                if folder in known and folder not in looked:
                    looked[folder] = clock - random.random() * ARCHIVE_RECHECK_SECONDS
                trust = folder in looked and clock - looked[folder] < ARCHIVE_RECHECK_SECONDS
                if not trust:
                    looked[folder] = clock
            spec, receipt, ended, usage = _folder_facts(folder, known, fresh, trust=trust)
            scoped = applies(spec, cfg) or applies(receipt, cfg)
            conflict = (
                bool(spec.get("client") and receipt.get("client")
                     and str(spec["client"]).upper() != str(receipt["client"]).upper())
                or bool(spec.get("agent") and receipt.get("agent")
                        and spec["agent"] != receipt["agent"])
                or bool(receipt.get("job_id") and receipt["job_id"] != jid)
            )
            if area == "jobs-archive" and not ended:
                if scoped or (not spec.get("client") and not receipt.get("client")):
                    history_incomplete = True
                    mark_unknown(jid)
            agent = str(spec.get("agent") or receipt.get("agent") or "unknown")
            client = str(spec.get("client") or receipt.get("client") or "").upper()
            records.append((scoped, ended, usage, agent, client, conflict))
        current = [r for r in records if r[0] and r[1] is not None and start <= r[1] < end]
        if not current:
            continue
        row = current[0]
        # Identical duplicate counts once. Conflicting date/scope/usage refuses.
        if row[5] or any(r != row for r in records):
            mark_unknown(jid)
            continue
        amount, agent = row[2], row[3]
        if amount is None:
            mark_unknown(jid)
            continue
        spent += amount
        counted_jobs += 1
        by_agent[agent] = by_agent.get(agent, 0) + amount
    # Folders gone from disk drop out; a scan cut short by the deadline keeps what it did not reach.
    _FOLDERS[str(root)] = fresh if time.monotonic() < deadline else {**known, **fresh}
    if sum(1 for path, facts in fresh.items() if known.get(path) is not facts) >= _SAVE_AFTER_PARSED:
        _save_folders(root, _FOLDERS[str(root)])
    limit = cfg["limit_tokens"]
    reservation = cfg["reservation_tokens"]
    reason = None
    if history_incomplete:
        reason = "PAID_TOKEN_HISTORY_INCOMPLETE"
    elif unknown:
        reason = "PAID_TOKEN_USAGE_UNKNOWN"
    elif spent >= limit:
        reason = "DAILY_PAID_TOKEN_CAP_EXHAUSTED"
    elif spent + reservation > limit:
        reason = "DAILY_PAID_TOKEN_RESERVATION_UNAVAILABLE"
    return {
        "schema": "aiye.executor.daily-paid-token-cap.v1", "enabled": cfg["enabled"],
        "timezone": cfg["timezone"], "day": day, "window_start": start.isoformat(),
        "window_end": end.isoformat(), "reset_at": end.isoformat(),
        "limit_tokens": limit, "reservation_tokens": reservation,
        "spent_tokens": spent, "remaining_tokens": max(0, limit - spent),
        "counted_jobs": counted_jobs, "by_agent": by_agent,
        "unknown_jobs": unknown, "mode": cfg["mode"], "over_limit": spent >= limit,
        "history_incomplete": history_incomplete, "history_folders_scanned": scanned,
        "admission_closed": reason is not None and cfg["mode"] == "block",
        "reason": reason, "paid_agents": cfg["paid_agents"],
        "exempt_agents": cfg["exempt_agents"], "clients": cfg["clients"],
        "max_parallel_paid": cfg["max_parallel_paid"],
    }


def status(root: Path, now: datetime | None = None, refresh: bool = False) -> dict[str, Any]:
    cfg = load(root)
    if not cfg["enabled"]:
        return _compute(root, cfg, now)
    key = str(root.resolve())
    if now is not None:
        return _compute(root, cfg, now)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and not refresh and time.monotonic() - cached[0] < _CACHE_SECONDS:
            return dict(cached[1])
        value = _compute(root, cfg)
        _CACHE[key] = (time.monotonic(), value)
        return dict(value)


def capped_agents(root: Path | None) -> set[str]:
    if root is None:
        return set()
    st = status(root)
    return set(st["paid_agents"]) if st["enabled"] and st["admission_closed"] else set()


def admission(root: Path, spec: dict[str, Any], active_specs: list[dict[str, Any]]) -> dict[str, Any] | None:
    refusal = project_hold_refusal(root, spec)
    if refusal:
        return {"action": "block", "reason": refusal, "project_hold": True}
    cfg = load(root)
    if not applies(spec, cfg) or cfg["mode"] == "warn":
        return None
    st = status(root, refresh=True)
    if st["admission_closed"]:
        return {"action": "block", **st}
    active = sum(1 for other in active_specs if applies(other, cfg))
    if active >= cfg["max_parallel_paid"]:
        return {**st, "action": "wait", "reason": "DAILY_PAID_TOKEN_MAX_PARALLEL", "active_paid": active}
    if st["spent_tokens"] + cfg["reservation_tokens"] * (active + 1) > cfg["limit_tokens"]:
        return {**st, "action": "block", "reason": "DAILY_PAID_TOKEN_RESERVATION_UNAVAILABLE", "active_paid": active}
    return None


def human_lines(root: Path) -> list[str]:
    """Panel warning (Harpagon's HUMAN pill) when today's paid hub spend is past the line; never blocks anything."""
    st = status(root)
    if not st["enabled"] or not st["over_limit"]:
        return []
    return [f"HUMAN: большой расход за сутки: {st['spent_tokens'] / 1e6:.1f} млн платных токенов (порог "
            f"{st['limit_tokens'] / 1e6:g} млн). Ничего не остановлено, делать ничего не нужно."]


def reserve_project_dispatch(root: Path, jid: str, spec: dict[str, Any], *, actual_host: str, route_kind: str):
    # Recheck even at the last possible moment; a previously queued job is not
    # authorization. The ledger bridge cannot release the emergency HOLD.
    refusal = project_hold_refusal(root, spec)
    if refusal:
        raise RuntimeError(refusal)
    import project_budget_dispatch
    return project_budget_dispatch.reserve_for_dispatch(
        root, jid, spec, actual_host=actual_host, route_kind=route_kind)


def cancel_project_dispatch(attempt):
    if attempt is not None:
        attempt.cancel_unclaimed()


def claim_project_dispatch(attempt):
    if attempt is not None:
        attempt.claim()


def settle_project_dispatch(attempt):
    if attempt is not None:
        return attempt.settle_final()
    return None
