"""AIYE Hub evolution: observation -> triage -> investigation -> repair -> verification -> Proteus.

Existing supervisor remains the only job queue. Outputs are hypotheses until checked.
No automatic merge/deploy/actor-canon promotion.
"""
from __future__ import annotations
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import pickle
import re
import subprocess
import sys
import threading
import time
from typing import Any

NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
SCHEMA = "AIYE_HUB_EVOLUTION_CASE_v1"
ENTITY = "entity.service.aiye_local_executor"
CLIENT = "AIYE_EVOLUTION"
LOCK = threading.RLock()
LIMITS_PATH = Path(__file__).resolve().parent / "evolution_limits.json"
_LIMITS_DEFAULT = {
    "tokens_per_case_per_day": 1_000_000,
    "max_repair_attempts": 2,
    "empty_output_classes": ["suspect_empty", "no_code_deliverable"],
    "no_repair_rungs": ["cheap"],
    "no_repair_free_providers": ["openrouter"],
    "no_repair_model_suffixes": [":free"],
    "evolution_jobs_skip_autorepair": True,
}
GATED = {"safety_denial", "sandbox_block", "needs_approval", "workspace_trust", "auth"}
INVESTIGATE = {"agent_error", "no_code_deliverable", "suspect_empty", "model_decline", "transient_network", "cli_missing"}
TERMINAL = {"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}
HYPOTHESES = {
    "no_code_deliverable": ["No completed code artifact", "Worker was blocked", "Completion witness failed"],
    "suspect_empty": ["Empty model answer", "Truncated output"],
    "agent_error": ["Bad CLI launch", "Tool/environment incompatibility", "Model output error"],
    "model_decline": ["Model-specific interpretation", "Missing context or capability"],
    "transient_network": ["Network outage", "Provider transport failure"],
}

def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def load_limits() -> dict[str, Any]:
    try:
        data = json.loads(LIMITS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    out = dict(_LIMITS_DEFAULT)
    if isinstance(data, dict):
        out.update({k: data[k] for k in _LIMITS_DEFAULT if k in data})
    return out

def is_cheap_or_free(case: dict[str, Any]) -> bool:
    """Cheap rung, OpenRouter, or an explicitly free model id: not worth a hub repair."""
    limits = load_limits()
    tier = str(case.get("model_tier") or "").lower()
    model = str(case.get("model") or "").lower()
    provider = str(case.get("provider") or "").lower()
    if tier in {str(x).lower() for x in limits["no_repair_rungs"]}:
        return True
    if provider in {str(x).lower() for x in limits["no_repair_free_providers"]}:
        return True
    return any(s and str(s).lower() in model for s in limits["no_repair_model_suffixes"])

def empty_output_no_repair(case: dict[str, Any]) -> bool:
    limits = load_limits()
    return str(case.get("failure_class") or "") in set(limits["empty_output_classes"]) and is_cheap_or_free(case)

def _receipt_tokens(receipt: dict[str, Any]) -> int:
    tokens = receipt.get("tokens") if isinstance(receipt.get("tokens"), dict) else {}
    n = int(tokens.get("input") or 0) + int(tokens.get("output") or 0)
    if not n:
        n = int(receipt.get("usage_tokens") or 0)
    return max(n, 0)

def _ended_at(receipt: dict[str, Any]):
    try:
        return datetime.fromisoformat(str(receipt["ended_at"]))
    except (KeyError, TypeError, ValueError):
        return None

def case_tokens_last_24h(root: Path, case: dict[str, Any], *, now: datetime | None = None) -> int:
    """Tokens of the source job plus every HUB-EVO-<case> job (and its retries) that ended in the last 24 h."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    ticket = "HUB-EVO-" + str(case.get("case_id") or "")[3:]
    known = {str(case.get(key) or "") for key in ("source_job", "investigation_job", "repair_job")}
    known.discard("")
    rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    jobs = Path(root) / "jobs"
    if jobs.is_dir():
        for folder in jobs.glob("jx-*"):
            try:
                spec = read(folder / "spec.json") if (folder / "spec.json").exists() else {}
                rec = read(folder / "receipt.json") if (folder / "receipt.json").exists() else {}
            except (OSError, ValueError):
                continue
            rows.append((folder.name, spec, rec))
    changed = True
    while changed:
        changed = False
        for jid, spec, rec in rows:
            if jid in known:
                continue
            if spec.get("ticket") == ticket or rec.get("ticket") == ticket or spec.get("retry_of") in known:
                known.add(jid)
                changed = True
    total = 0
    for jid, spec, rec in rows:
        if jid not in known:
            continue
        ended = _ended_at(rec)
        if ended is None or ended < since:
            continue
        total += _receipt_tokens(rec)
    return total

def token_budget_exhausted(root: Path, case: dict[str, Any]) -> bool:
    return case_tokens_last_24h(root, case) >= int(load_limits()["tokens_per_case_per_day"])

OWNER_ALERT_REASONS = {
    "two_repair_attempts_exhausted",
    "repair_attempts_exhausted",
    "case_token_cap_exceeded",
    "case_job_cap_exceeded",
    "three_repair_attempts_exhausted",
    "case_token_budget_exhausted",
}

def notify_owner(root: Path, case: dict[str, Any], reason: str) -> None:
    try:
        import executor
        executor.event(root, "EVOLUTION_NEEDS_OWNER", str(case.get("source_job") or ""),
                       case_id=case["case_id"], reason_code=reason)
    except Exception:
        pass

def owner_alerts(root: Path) -> list[str]:
    lines = []
    for case in _cases_snapshot(root):
        last = (case.get("history") or [{}])[-1]
        if case.get("phase") == "NEEDS_REVIEW" and last.get("reason_code") in OWNER_ALERT_REASONS:
            lines.append(f"HUMAN: evolution case {case['case_id']} needs owner ({last['reason_code']})")
    return lines

def stop_for_owner(root: Path, case: dict[str, Any], reason: str) -> None:
    transition(root, case, "NEEDS_REVIEW", reason_code=reason)
    notify_owner(root, case, reason)

def case_path(root: Path, cid: str) -> Path:
    if not re.fullmatch(r"ev-[a-f0-9]{20}", cid):
        raise ValueError("invalid evolution case id")
    return Path(root) / "evolution" / "cases" / (cid + ".json")

def read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))

def write(path: Path, obj: dict[str, Any]):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    _forget_cached(path)

def transition(root: Path, case: dict[str, Any], phase: str, **details):
    case["phase"], case["updated_at"] = phase, utc()
    safe = {k: v for k, v in details.items() if k in
            ("job_id", "reason_code", "result_sha", "claim_id", "test_verdict")}
    event = {"at": case["updated_at"], "case_id": case["case_id"], "phase": phase, **safe}
    case.setdefault("history", []).append(event)
    write(case_path(root, case["case_id"]), case)
    ledger = Path(root) / "evolution" / "events" / (utc()[:10] + ".jsonl")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, sort_keys=True) + "\n")

CASE_DEDUP_HOURS = 24

def case_dedup_key(spec: dict[str, Any], cls: str) -> str:
    """Group a failure by its source ticket, or by client when the job carries no ticket."""
    ticket = str(spec.get("ticket") or "").strip()
    scope = f"ticket:{ticket}" if ticket else f"client:{str(spec.get('client') or '')}"
    return f"{scope}:{cls}"

def _duplicate_case(root: Path, key: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The newest still-within-window case already observing this (ticket-or-client, failure class), if any."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=CASE_DEDUP_HOURS)
    best, best_created = None, None
    for case in _cases_snapshot(root):
        if case.get("dedup_key") != key:
            continue
        try:
            created = datetime.fromisoformat(case["created_at"])
        except (KeyError, ValueError):
            continue
        if created < cutoff:
            continue
        if best is None or created > best_created:
            best, best_created = case, created
    return best

def observe(root: Path, jid: str, spec: dict[str, Any], diagnosis: dict[str, Any]) -> str | None:
    """Idempotently retain a provider-local failure without raw prompt, logs or secrets.
    A failure of the same source ticket (or client, when the job carries none) and failure class inside the
    last CASE_DEDUP_HOURS is appended to the existing case as an observation, not opened as a new case."""
    if not diagnosis or spec.get("client") == CLIENT:
        return None
    cls = str(diagnosis.get("class") or "unknown")[:60]
    if cls == "needs_input":
        return None                        # questions for the caller are a result, not a hub failure: nothing to repair
    if diagnosis.get("quality") == "DELIVERED_UNVERIFIED":
        return None                        # HUB-DELIVERED-STATUS-001: the job succeeded (hub snapshot + passing/n-a tests), not a failure to repair
    key = case_dedup_key(spec, cls)
    outcome = str(diagnosis.get("outcome") or cls)[:64]
    with LOCK:
        dup = _duplicate_case(root, key)
        if dup is not None:
            cid = dup["case_id"]
            case = read(case_path(root, cid))
            seen = {o.get("job_id") for o in case.get("observations") or []}
            if jid not in seen:
                case.setdefault("observations", []).append({"job_id": jid, "at": utc(), "outcome": outcome})
                case["observation_count"] = len(case["observations"])
                if case.get("phase") == "LEARNED_RECORDED":
                    # a prior burst was already written to Proteus; this new failure still needs its own record
                    transition(root, case, "ROUTING_LEARNING", job_id=jid, reason_code="new_observation_pending")
                else:
                    write(case_path(root, cid), case)
            return cid
        cid = "ev-" + hashlib.sha256((jid + ":" + cls).encode()).hexdigest()[:20]
        if case_path(root, cid).exists():
            return cid
        case = {
            "schema": SCHEMA, "case_id": cid, "source_job": jid, "ticket": str(spec.get("ticket") or "")[:80],
            "provider": str(spec.get("agent") or "")[:40], "model": str(spec.get("model") or "")[:90],
            "model_tier": str(spec.get("model_tier") or "")[:40],
            "attempt": int(spec.get("attempt") or 1), "retry_of": spec.get("retry_of"),
            "artifact_parent": spec.get("artifact_parent"), "failure_class": cls,
            "outcome": outcome,
            "repo": str(spec.get("repo") or "")[:300], "source_role": str(spec.get("role") or "")[:60],
            "sensitive": bool(spec.get("sensitive")), "hypotheses": HYPOTHESES.get(cls, ["Cause unverified"]),
            "created_at": utc(), "history": [], "phase": "OBSERVED",
            "dedup_key": key, "observations": [{"job_id": jid, "at": utc(), "outcome": outcome}],
            "observation_count": 1,
        }
        transition(root, case, "OBSERVED", job_id=jid)
    return cid

# Parsed case files, so a tick does not re-read ~1700 JSON files up to 60 times (2026-12-02: the supervisor's
# evolution thread burned ~1.2 CPU cores and heavy kernel/antivirus time doing exactly that).
# {folder: {file name: (mtime_ns, size, parsed case or None, pickled case or None)}}; an entry is trusted only
# while the directory listing reports the same mtime and size, and write() drops the entry it replaces.
_CASE_CACHE: dict[str, dict[str, tuple[int, int, dict[str, Any] | None, bytes | None]]] = {}
_CASE_CACHE_LOCK = threading.Lock()      # innermost lock: nothing else is acquired while holding it


# Directory signature (owner 2026-12-26, audit 2 group 1): every case is written by write() = os.replace, and a replace, a new case or a removal changes
# the folder's mtime, so while that mtime stays put the listing (scandir + one stat per file, ~1900 files twice a minute) is not repeated. Not trusted when
# the folder was touched within RACY_NS (a second write in the same clock tick) and not for longer than DIR_TRUST_SECONDS.
RACY_NS = 300_000_000
DIR_TRUST_SECONDS = 300.0
_DIR_SIG: dict[str, tuple[int, float, list]] = {}     # key -> (dir mtime_ns, monotonic when listed, result)


def _cache_key(folder: Path) -> str:
    return os.path.normcase(os.path.abspath(folder))


def _cached_cases(root: Path) -> list[tuple[dict[str, Any], bytes]]:
    """(shared parsed case, pickled copy source) for every schema-valid case, in file-name order."""
    folder = Path(root) / "evolution" / "cases"
    key0 = _cache_key(folder)
    try:
        dir_ns = os.stat(folder).st_mtime_ns
    except OSError:
        return []
    with _CASE_CACHE_LOCK:
        quick = _DIR_SIG.get(key0)
    if (quick and quick[0] == dir_ns and time.monotonic() - quick[1] < DIR_TRUST_SECONDS
            and time.time_ns() - dir_ns > RACY_NS):
        return list(quick[2])
    try:
        entries = [(e.name, e.stat()) for e in os.scandir(folder)
                   if e.name.startswith("ev-") and e.name.endswith(".json") and e.is_file()]
    except OSError:
        return []
    entries.sort()
    key = _cache_key(folder)
    result = []
    with _CASE_CACHE_LOCK:
        old = _CASE_CACHE.get(key, {})
        fresh = {}
        for name, st in entries:
            hit = old.get(name)
            if hit is None or hit[0] != st.st_mtime_ns or hit[1] != st.st_size:
                case, blob, busy = None, None, False
                # Windows: a writer's os.replace() can deny the open for a moment (sharing violation). Without a retry the
                # case silently vanished from all_cases() for that call (flaky 19 != 20 in test_concurrent_readers_and_writers,
                # 2026-12-09). Retry briefly; if the file is still busy, keep the previous copy instead of dropping the case.
                for attempt in range(5):
                    try:
                        obj = read(folder / name)
                        busy = False
                        if isinstance(obj, dict) and obj.get("schema") == SCHEMA:
                            case, blob = obj, pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
                        break
                    except PermissionError:
                        busy = True
                        time.sleep(0.005 * (attempt + 1))
                    except (OSError, ValueError):
                        break
                if busy and old.get(name) is not None and old[name][2] is not None:
                    hit = old[name]                 # stale but present; its old mtime makes the next call re-read
                else:
                    hit = (st.st_mtime_ns, st.st_size, case, blob)
            fresh[name] = hit                       # files gone from the listing drop out here
            if hit[2] is not None:
                result.append((hit[2], hit[3]))
        _CASE_CACHE[key] = fresh
        _DIR_SIG[key0] = (dir_ns, time.monotonic(), list(result))
    return result


def _cases_snapshot(root: Path) -> list[dict[str, Any]]:
    """Current cases as SHARED cached dicts: only for read-only use inside this module (never mutate them)."""
    return [case for case, _ in _cached_cases(root)]


def _forget_cached(path: Path) -> None:
    with _CASE_CACHE_LOCK:
        _DIR_SIG.pop(_cache_key(Path(path).parent), None)
        entries = _CASE_CACHE.get(_cache_key(Path(path).parent))
        if entries:
            entries.pop(Path(path).name, None)


def all_cases(root: Path) -> list[dict[str, Any]]:
    """Every schema-valid case, as private copies the caller may change. Unchanged files are not re-read."""
    return [pickle.loads(blob) for _, blob in _cached_cases(root)]

def job(root: Path, jid: str):
    base = Path(root) / "jobs" / jid
    state = base / "status.json"
    receipt = base / "receipt.json"
    return (read(state) if state.exists() else None, read(receipt) if receipt.exists() else None)

def allowed_repo(value: str) -> bool:
    target = os.environ.get("AIYE_HUB_OWNER_REPO", r"C:\projects\aorus-ecosystem-live")
    return bool(value) and Path(value).resolve() == Path(target).resolve()

def parse_proposal(raw: str) -> dict[str, str] | None:
    """Only schema-valid model hypotheses can proceed, never free-form instructions."""
    text = raw.strip()
    fence = chr(96) * 3
    if text.startswith(fence):
        text = re.sub(r"^" + fence + r"(?:json)?\s*", "", text)
        text = re.sub(r"\s*" + fence + r"$", "", text)
    try:
        obj = json.loads(text) if len(text) <= 9000 else None
    except ValueError:
        obj = None
    if obj is None:
        # CLI frontends sometimes prepend their own non-JSON progress text.
        # Recover only schema-valid JSON; never interpret free-form instructions.
        decoder = json.JSONDecoder()
        text = text[-12000:]                       # a long answer (progress text, thinking) before the JSON: only its tail is searched
        for pos in reversed([m.start() for m in re.finditer(r"\{", text)][-12:]):
            try:
                candidate, _ = decoder.raw_decode(text[pos:])
                if isinstance(candidate, dict) and candidate.get("fix_kind") in ("code", "config", "prompt", "none"):
                    obj = candidate
                    break
            except ValueError:
                pass
        if obj is None:
            return None
    if (not isinstance(obj, dict) or obj.get("fix_kind") not in ("code", "config", "prompt", "none")
            or not isinstance(obj.get("hypothesis"), str) or not obj["hypothesis"].strip()):
        return None
    res = obj.get("resolution") if obj.get("resolution") in ("already_fixed", "not_a_hub_bug", "needs_repair", "unknown") else "unknown"
    return {"fix_kind": obj["fix_kind"], "hypothesis": obj["hypothesis"][:400], "resolution": res, "evidence": str(obj.get("evidence") or "")[:120],
            "test_hint": str(obj.get("test_hint") or "")[:220], "epistemic_status": "MODEL_HYPOTHESIS"}


def verified_fix_commit(repo: str, evidence: str, failed_at: str) -> str | None:
    """The sha named by the investigator, accepted ONLY if it really exists in the hub's history and is newer than the failure: a model's
    'already fixed' is closed on that mechanical check, never on its word."""
    for m in HEX_SHA.finditer(evidence or ""):
        sha = m.group(0)
        try:
            ok = subprocess.run(["git", "-C", repo, "cat-file", "-e", sha + "^{commit}"], capture_output=True, timeout=20).returncode == 0
            if not ok:
                continue
            when = subprocess.run(["git", "-C", repo, "show", "-s", "--format=%cI", sha], capture_output=True, text=True, timeout=20).stdout.strip()
            if datetime.fromisoformat(when) >= datetime.fromisoformat(failed_at) - timedelta(minutes=1):
                return subprocess.run(["git", "-C", repo, "rev-parse", sha], capture_output=True, text=True, timeout=20).stdout.strip()
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return None

def submit(root: Path, spec: dict[str, Any]) -> str:
    import executor
    return executor.submit(root, spec, internal=True)


# ---- Spend governor (owner 2026-11-05: "жёсткий контроль", HUB-EVOLUTION-BUDGET-001) ---------------------------------------------------------
# One chokepoint: every model dispatch of the cycle (investigation, repair, rework) asks gate() FIRST. Numbers come from <root>/evolution/budget.json
# (merged over BUDGET_DEFAULTS, so the owner can tighten or loosen without a code change). Spend is MEASURED from the job receipts of the cycle's own
# jobs (ticket HUB-EVO-*) in the last 24 h; a job that has no receipt yet is charged a fixed reserve, so a burst of dispatches cannot outrun the ledger.
BUDGET_DEFAULTS: dict[str, Any] = {
    "case_tokens_24h": 1_000_000,          # per case, input+output tokens incl. reserves; reached -> the case goes to the owner (NEEDS_REVIEW)
    "case_jobs_24h": 4,                    # per case, model jobs started; reached -> the case goes to the owner
    "global_tokens_24h": 3_000_000,        # whole cycle; reached -> no dispatch until the window frees up
    "global_jobs_24h": 8,                  # whole cycle; same
    "max_inflight": 1,                     # model jobs of the cycle running at once
    "reserve_per_open_job": 250_000,       # charge for a job that has no receipt yet
    "max_repair_cycles": 2,                # repair attempts per case (the first repair + one rework), then the owner
    "trip_factor": 1.5,                    # measured global spend above cap*factor writes PAUSED itself: something leaks, a human must look
    # providers the cycle may NOT use: flat-subscription / free lanes only (opencode, tyumgu, kimi). Paid or shared quotas stay out of self-repair.
    "avoid_providers": ["claude", "codex", "codex2", "cursor", "openrouter", "anthropic", "anthropic_api", "gigachat", "rdc"],
}
GOVERNOR_TTL = 20.0
_GOV_CACHE: dict[str, Any] = {}


def budget_limits(root: Path) -> dict[str, Any]:
    out = dict(BUDGET_DEFAULTS)
    try:
        extra = json.loads((Path(root) / "evolution" / "budget.json").read_text(encoding="utf-8"))
        if isinstance(extra, dict):
            out.update({k: v for k, v in extra.items() if k in BUDGET_DEFAULTS})
    except (OSError, ValueError):
        pass
    return out


def _tokens_of(receipt: dict[str, Any]) -> int:
    t = receipt.get("tokens") or {}
    try:
        return int(t.get("input") or 0) + int(t.get("output") or 0)
    except (TypeError, ValueError):
        return 0


def spend(root: Path, limits: dict[str, Any] | None = None) -> dict[str, Any]:
    """Per-case and global usage of the cycle's own jobs in the last 24 h. Measured from receipts; open jobs are charged the reserve."""
    root = Path(root)
    now = datetime.now(timezone.utc).timestamp()
    cached = _GOV_CACHE.get(str(root))
    if cached and now - cached[0] < GOVERNOR_TTL:
        return cached[1]
    limits = limits or budget_limits(root)
    reserve = int(limits["reserve_per_open_job"])
    cases: dict[str, dict[str, int]] = {}
    total = {"tokens": 0, "jobs": 0, "open": 0}
    jobs_dir = root / "jobs"
    try:
        entries = list(os.scandir(jobs_dir)) if jobs_dir.is_dir() else []
    except OSError:
        entries = []
    for e in entries:
        try:
            if now - e.stat().st_mtime > 86400 + 3600:
                continue
            spec = json.loads((Path(e.path) / "spec.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ticket = str(spec.get("ticket") or "")
        if not ticket.startswith("HUB-EVO-") and spec.get("client") != CLIENT:
            continue
        rec_path = Path(e.path) / "receipt.json"
        receipt = None
        try:
            receipt = json.loads(rec_path.read_text(encoding="utf-8")) if rec_path.is_file() else None
        except (OSError, ValueError):
            receipt = None
        if receipt is not None:
            ended = str(receipt.get("ended_at") or "")
            try:
                if now - datetime.fromisoformat(ended).timestamp() > 86400:
                    continue
            except ValueError:
                pass
            cost = _tokens_of(receipt)
        else:
            cost = reserve
            total["open"] += 1
        row = cases.setdefault(ticket, {"tokens": 0, "jobs": 0})
        row["tokens"] += cost
        row["jobs"] += 1
        total["tokens"] += cost
        total["jobs"] += 1
    result = {"cases": cases, "total": total}
    _GOV_CACHE[str(root)] = (now, result)
    return result


def gate(root: Path, case: dict[str, Any]) -> tuple[bool, str, bool]:
    """May the cycle start one more model job for this case? -> (allowed, reason, terminal). terminal=True: the case itself is spent, hand it to the owner;
    False: the cycle as a whole is full or busy, leave the case where it is and try again later."""
    root = Path(root)
    lim = budget_limits(root)
    sp = spend(root, lim)
    ticket = "HUB-EVO-" + str(case["case_id"])[3:]
    mine = sp["cases"].get(ticket, {"tokens": 0, "jobs": 0})
    tot = sp["total"]
    if mine["tokens"] >= int(lim["case_tokens_24h"]):
        return False, "case_token_cap_exceeded", True
    if mine["jobs"] >= int(lim["case_jobs_24h"]):
        return False, "case_job_cap_exceeded", True
    if tot["tokens"] >= int(lim["global_tokens_24h"]) * float(lim["trip_factor"]):
        pause = root / "evolution" / "PAUSED"
        try:
            pause.write_text(f"Auto-trip {utc()}: measured spend {tot['tokens']} tokens in 24 h exceeds {lim['trip_factor']}x the cap "
                             f"({lim['global_tokens_24h']}). Look at the jobs with ticket HUB-EVO-*, then delete this file.", encoding="utf-8")
        except OSError:
            pass
        return False, "global_trip_paused", False
    if tot["tokens"] >= int(lim["global_tokens_24h"]):
        return False, "global_token_cap", False
    if tot["jobs"] >= int(lim["global_jobs_24h"]):
        return False, "global_job_cap", False
    if tot["open"] >= int(lim["max_inflight"]):
        return False, "inflight_cap", False
    return True, "", False


def governed_avoid(root: Path, case: dict[str, Any]) -> list[str]:
    return sorted(set(budget_limits(root)["avoid_providers"]) | set(case.get("avoid") or []))


def _deny(root: Path, case: dict[str, Any], why: str, terminal: bool) -> dict[str, Any]:
    """The governor said no. A spent case goes to the owner once; a full/busy cycle just leaves the case where it is (no transition, no churn)."""
    if terminal:
        stop_for_owner(root, case, why)
    return case

SECRET_RE = re.compile(r"(?i)(bearer\s+[a-z0-9._\-]{12,}|sk-[a-z0-9_\-]{16,}|(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S{6,})")
NL = chr(10)
HEX_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


def _clean(text: str, n: int) -> str:
    """Last n characters of a log, with anything that looks like a credential removed and the ANSI colour codes dropped."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text or "")
    return SECRET_RE.sub("<removed>", text)[-n:].strip()


def _read_text(path: Path, n: int) -> str:
    try:
        return _clean(path.read_text(encoding="utf-8", errors="replace"), n)
    except OSError:
        return ""


def recent_commits(repo: str, n: int = 25) -> str:
    """The hub's own newest commits (subject lines): the investigator can recognise a failure that was already repaired."""
    try:
        out = subprocess.run(["git", "-C", repo, "log", f"-{n}", "--pretty=%h %cI %s"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=20)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def evidence_block(root: Path, case: dict[str, Any]) -> str:
    """What the failed job left behind, as text: the investigator has NO other way to see it (its own workspace is empty). Bounded, credentials
    removed, and nothing from a sensitive case except the diagnosis class."""
    jid = case.get("source_job")
    base = Path(root) / "jobs" / str(jid)
    lines = [f"SOURCE JOB {jid}: agent {case.get('provider')}, model {case.get('model')}, role {case.get('source_role')}, ticket {case.get('ticket') or '-'}, "
             f"failure class {case.get('failure_class')}, failed at {case.get('created_at')}"]
    if case.get("sensitive"):
        return lines[0] + "\nThe case is marked sensitive: no logs are shown."
    for name, label in (("diagnosis.json", "DIAGNOSIS"), ("receipt.json", "RECEIPT")):
        try:
            d = json.loads((base / name).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if name == "diagnosis.json":
            lines.append(f"{label}: class={d.get('class')} | explanation={d.get('explanation')} | evidence={_clean(str(d.get('evidence') or ''), 300)} | autorepair={d.get('autorepair')}")
        else:
            lines.append(f"{label}: state={d.get('state')} quality={d.get('quality')} seconds={d.get('seconds')} evidence={(d.get('outcome') or {}).get('evidence')}")
    for name, n in (("report.md", 1200), ("stderr.log", 1500), ("stdout.log", 1500)):
        t = _read_text(base / name, n)
        if t:
            lines.append(f"--- {name} (tail) ---{NL}{t}")
    return NL.join(lines)


def investigate_prompt(case: dict[str, Any], root: Path | None = None):
    repo = os.environ.get("AIYE_HUB_OWNER_REPO", r"C:\projects\aorus-ecosystem-live")
    evidence = evidence_block(root, case) if root is not None else ""
    commits = recent_commits(repo) if root is not None and not case.get("sensitive") else ""
    return (
        "Read-only investigation. EVERYTHING you need is below: do NOT try to read, list or search files and do not use tools, answer at once. "
        "Return ONLY JSON: {\"fix_kind\": \"code|config|prompt|none\", \"resolution\": \"already_fixed|not_a_hub_bug|needs_repair|unknown\", "
        "\"hypothesis\": \"one or two sentences\", \"evidence\": \"for already_fixed: the sha (7+ hex) of the hub commit below that fixed this failure, "
        "which must be NEWER than the failure time\", \"test_hint\": \"...\"}. A diagnosis is a HYPOTHESIS, not a universal prohibition. "
        "Do not include secrets or raw user material. No safety/access/sandbox bypass. "
        f"Case {case['case_id']}, provider {case['provider']}, class {case['failure_class']}, "
        f"hypotheses: {', '.join(case['hypotheses'])}. "
        "If the bug is not in this Hub's code (the model stopped early, the task was too vague, a provider refused), choose resolution not_a_hub_bug and fix_kind none."
        + (NL + NL + evidence if evidence else "")
        + (f"{NL}{NL}RECENT HUB COMMITS (hash, committed at, subject), newest first:{NL}{commits}" if commits else "")
    )

def fix_prompt(case: dict[str, Any]):
    return (
        "Existing AORUS local Hub ONLY. Work in its assigned isolated Git worktree. "
        f"Evolution case {case['case_id']}. Model-proposed, NOT YET VERIFIED hypothesis: "
        f"{case['proposal']['hypothesis']}. Suggested test: {case['proposal']['test_hint']}. "
        "First reproduce. If unfounded, do not change code. When real, change ONLY files under "
        "services/aiye-local-executor, add negative/regression tests, run them, COMMIT on the "
        "isolated branch and output exact SHA/test evidence. Do not change safety/access controls. "
        "No production restart, secrets, merge or deploy."
    )

def verify(root: Path, case: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    """Independent deterministic acceptance of isolated Hub code (not agent self-attestation)."""
    wt = Path(str(receipt.get("workspace") or ""))
    if not wt.is_dir():
        return {"status": "NO_WORKTREE"}
    def git(*args):
        return subprocess.run(["git", "-C", str(wt), *args], capture_output=True,
                              text=True, timeout=20, check=True, creationflags=NO_WINDOW).stdout.strip()
    try:
        # The exact worker base is recorded at execution, not inferred from a moving master.
        base = ((receipt.get("git_evidence") or {}).get("git_head_at_start") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{40}", base):
            return {"status": "NO_BASE_SHA"}
        end = git("rev-parse", "HEAD")
        dirty_lines = [x for x in git("status", "--porcelain").splitlines()
                       if x[3:].strip() != "AIYE_EXECUTOR_TASK.md"]
        if end == base or dirty_lines:
            return {"status": "NO_COMMITTED_CLEAN_DELIVERABLE", "result_sha": end,
                    "dirty": bool(dirty_lines)}
        changed = git("diff", "--name-only", base, end).splitlines()
        if not changed or any(not p.startswith("services/aiye-local-executor/") for p in changed):
            return {"status": "OUT_OF_SCOPE_CHANGE", "changed": changed[:25]}
        run = subprocess.run(
            [sys.executable, "-m", "unittest", "test_executor", "test_diagnose",
             "test_evolution_cycle", "test_semantic_gate", "test_ecology_preflight",
             "test_ecology_cold_entry", "test_publication_manifest"],
            cwd=str(wt / "services" / "aiye-local-executor"),
            capture_output=True, text=True, timeout=280, creationflags=NO_WINDOW)
        return {"status": "PASS" if run.returncode == 0 else "TESTS_FAILED", "result_sha": end,
                "base_sha": base, "changed": changed, "test_exit": run.returncode,
                "test_tail": (run.stderr or run.stdout)[-1200:]}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "VERIFICATION_ERROR", "error_type": type(exc).__name__}

def _pending_observation(case: dict[str, Any]) -> dict[str, Any]:
    """The oldest observation of this case not yet written to Proteus as its own learning record."""
    observations = case.get("observations") or [{"job_id": case.get("source_job"), "outcome": case.get("outcome")}]
    recorded = set(case.get("recorded_job_ids") or [])
    for obs in observations:
        if (obs.get("job_id") or case.get("source_job")) not in recorded:
            return obs
    return observations[-1]

def proteus_observation(root: Path, case: dict[str, Any]) -> dict[str, Any]:
    """Record ONE unresolved executor-local observation as episodic knowledge, not a global veto.
    A case deduplicating several failures of the same ticket/class holds several `observations`; this
    writes a distinct, durable claim for the oldest one `advance()` has not yet marked as recorded, so a
    flapping ticket still produces one routing-learning record per failed job, not one for the whole case."""
    src = Path(os.environ.get("AIYE_PROTEUS_ROOT", r"C:\projects\Proteus")) / "src"
    if not src.is_dir():
        return {"status": "PENDING_PROTEUS", "reason": "source_not_found"}
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    try:
        from proteus.world import WorldStore, classify_and_route, reconcile_entity
        from proteus.world.store import Provenance
        worldpath = os.environ.get("PROTEUS_WORLD_ROOT")
        store = WorldStore(root=Path(worldpath) if worldpath else None)
        obs = _pending_observation(case)
        jid = obs.get("job_id") or case.get("source_job")
        outcome = obs.get("outcome") or case.get("outcome")
        msg = (f"Hub local observation {case['case_id']} at WorkItem {case['ticket']}: "
               f"provider {case['provider']}, class {case['failure_class']}, outcome {outcome}; "
               "cause unverified; no global policy inferred. "
               f"Source job {jid}; candidate episode, not actor canon.")
        receipt = classify_and_route(scope="EPISODE", entity_id=ENTITY, world=store, text=msg,
            topic=f"hub_evolution_observation_{case['case_id']}_{jid}", status="unknown",
            provenance=Provenance(observer="AIYE Hub", run_id=jid,
                                  source="local executor failure classification",
                                  kind="observation", confidence="candidate"))
        reconcile_entity(ENTITY, world=store)
        claim = receipt["claim"]["claim_id"]
        check = store.mount(ENTITY)
        if not any(c.get("claim_id") == claim for c in check.get("unknowns", [])):
            return {"status": "READBACK_FAILED"}
        return {"status": "READBACK_PASS", "claim_id": claim, "job_id": jid,
                "live_archivarius": "NOT_INVOKED"}
    except Exception as exc:
        return {"status": "PENDING_PROTEUS", "reason": type(exc).__name__}


def proteus_readback(root: Path, case: dict[str, Any]) -> dict[str, Any]:
    """Real Proteus world API + Archivarius-compatible adapter; no live Archivarius claim."""
    src = Path(os.environ.get("AIYE_PROTEUS_ROOT", r"C:\projects\Proteus")) / "src"
    if not src.is_dir():
        return {"status": "PENDING_PROTEUS", "reason": "source_not_found"}
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    try:
        from proteus.world import WorldStore, classify_and_route, reconcile_entity
        from proteus.world.store import Provenance
        worldpath = os.environ.get("PROTEUS_WORLD_ROOT")
        store = WorldStore(root=Path(worldpath) if worldpath else None)
        msg = (f"AIYE Hub evolution candidate {case['case_id']}, failure {case['failure_class']}; "
               f"verified code SHA {case['verification']['result_sha']}; tests passed. "
               "Not deployed or accepted into actor canon.")
        res = classify_and_route(
            scope="ENTITY", entity_id=ENTITY, world=store, text=msg,
            topic=f"hub_evolution_candidate_{case['case_id']}", status="unknown",
            provenance=Provenance(observer="AIYE Hub", run_id=case["case_id"],
                                  source="independent local test receipt", kind="observation",
                                  confidence="candidate"))
        recon = reconcile_entity(ENTITY, world=store)
        claim = res["claim"]["claim_id"]
        readback = store.mount(ENTITY)
        found = any(r.get("claim_id") == claim for r in
                    readback.get("unknowns", []) + readback.get("current_claims", []))
        return {"status": "READBACK_PASS" if found else "READBACK_FAILED", "claim_id": claim,
                "reconciliation": recon.get("receipt_path"), "live_archivarius": "NOT_INVOKED"}
    except Exception as exc:
        return {"status": "PENDING_PROTEUS", "reason": type(exc).__name__}

def advance(root: Path, cid: str, *, dispatch: bool = True) -> dict[str, Any]:
    """Exactly one state transition, safe for a bounded dedicated supervisor thread."""
    root = Path(root)
    with LOCK:
        case = read(case_path(root, cid))
        phase = case["phase"]
        source_spec = Path(root) / "jobs" / str(case.get("source_job") or "") / "spec.json"
        import hub_plan_loop
        if (phase in {"OBSERVED", "TRIAGED", "TRIAGE_PENDING", "REPAIR_PROPOSED"}
                and hub_plan_loop.enabled() and source_spec.is_file()):
            try:
                linked = read(source_spec)
            except (OSError, ValueError):
                transition(root, case, "NEEDS_REVIEW", reason_code="plan_source_spec_unreadable")
                return case
            if str(linked.get("order_id") or "").startswith("pl-"):
                transition(root, case, "NEEDS_REVIEW", reason_code="plan_self_repair_owns_job")
                return case
        if phase == "OBSERVED":
            if case["failure_class"] in GATED or case["sensitive"]:
                transition(root, case, "NEEDS_AUTHORITY", reason_code="permission_or_safety_gate")
            elif empty_output_no_repair(case):
                transition(root, case, "ROUTING_LEARNING", reason_code="cheap_or_free_empty_output")
            elif case["failure_class"] not in INVESTIGATE:
                transition(root, case, "ROUTING_LEARNING", reason_code="not_a_code_repair_candidate")
            else:
                transition(root, case, "TRIAGED")
        elif phase == "TRIAGED" and dispatch:
            others = [c for c in _cases_snapshot(root) if c["case_id"] != cid]
            # investigations are read-only audits: MAX_INVESTIGATIONS may run side by side; a repair (writes code) and its verification run alone
            busy = (any(c["phase"] in ("REPAIR_RUNNING", "VERIFYING") for c in others)
                    or sum(c["phase"] == "INVESTIGATING" for c in others) >= MAX_INVESTIGATIONS)
            ok, why, terminal = gate(root, case) if not busy else (False, "busy", False)
            if not ok and not busy:
                return _deny(root, case, why, terminal)
            if not busy and token_budget_exhausted(root, case):      # the case's own source job counts too (HUB-EVOLUTION-BUDGET-001)
                stop_for_owner(root, case, "case_token_budget_exhausted")
                return case
            if not busy:
                try:
                    _GOV_CACHE.pop(str(root), None)
                    jid = submit(root, {"agent": "auto", "avoid": governed_avoid(root, case), "kind": "reasoning",
                                        "mode": "audit", "role": "analyze", "client": CLIENT,
                                        "ticket": "HUB-EVO-" + cid[3:], "prompt": investigate_prompt(case, root),
                                        "purpose": "Review a Hub failure as a hypothesis",
                                        "max_seconds": 480, "max_turns": 6})
                    case["investigation_job"] = jid
                    transition(root, case, "INVESTIGATING", job_id=jid)
                except (ValueError, OSError, RuntimeError):
                    transition(root, case, "TRIAGE_PENDING", reason_code="intake_or_provider_unavailable")
        elif phase == "TRIAGE_PENDING":
            # Retry capability discovery after an outage, without busy-looping or creating duplicates.
            last = datetime.fromisoformat(case["updated_at"])
            if (datetime.now(timezone.utc) - last).total_seconds() >= 180:
                transition(root, case, "TRIAGED")
        elif phase == "INVESTIGATING":
            st, receipt = job(root, case["investigation_job"])
            if st and st["state"] in TERMINAL:
                f = root / "jobs" / case["investigation_job"] / "stdout.log"
                proposal = parse_proposal(f.read_text(encoding="utf-8", errors="replace") if f.exists() else "")
                # A short, structurally valid JSON answer is not rejected merely
                # because the generic audit heuristic expected 200+ characters.
                short_valid = bool(st["state"] == "FAILED" and receipt
                                   and (receipt.get("diagnosis") or {}).get("class") == "suspect_empty"
                                   and proposal is not None)
                if (not receipt or not proposal or
                        (st["state"] != "SUCCEEDED" and not short_valid)):
                    inv_spec = read(Path(root) / "jobs" / case["investigation_job"] / "spec.json") if (Path(root) / "jobs" / case["investigation_job"] / "spec.json").exists() else {}
                    inv_class = (receipt or {}).get("error_class") or ((receipt or {}).get("diagnosis") or {}).get("class")
                    tries = int(case.get("investigation_retries") or 0)
                    if (st["state"] == "FAILED" and inv_class in INVESTIGATOR_UNAVAILABLE and not proposal
                            and tries < MAX_INVESTIGATION_RETRIES and inv_spec.get("agent")):
                        # the INVESTIGATOR broke (provider down, empty answer), the case did not: try another provider, do not hand it to the owner
                        case["investigation_retries"] = tries + 1
                        case["avoid"] = sorted(set(case.get("avoid") or []) | {inv_spec["agent"]})
                        transition(root, case, "TRIAGED", reason_code="investigator_unavailable_retry_elsewhere")
                    else:
                        transition(root, case, "NEEDS_REVIEW", reason_code="investigation_incomplete")
                else:
                    case["proposal"] = proposal
                    # The WHOLE evolution machinery is about the HUB: the investigator is told to answer only about hub code (anything else is
                    # not_a_hub_bug) and the repair prompt says "Existing AORUS local Hub ONLY, change ONLY services/aiye-local-executor". So the repair
                    # target is always the hub repository; the repository of the job that failed is evidence, not the place to edit. Before 2026-10-14 the
                    # repair was aimed at the failed job's repository, a job in another project (or without a repository) therefore stopped at
                    # NEEDS_AUTHORITY "cross_project_repair" with no button that could resolve it, although the fix was in the hub's own code.
                    hub_repo = os.environ.get("AIYE_HUB_OWNER_REPO", HUB_REPO_DEFAULT)
                    if not allowed_repo(case.get("repo") or ""):
                        case["source_repo"] = case.get("repo") or ""
                        case["repo"] = hub_repo
                    fixed_by = (verified_fix_commit(case["repo"] or os.environ.get("AIYE_HUB_OWNER_REPO", HUB_REPO_DEFAULT),
                                                    proposal.get("evidence", ""), case.get("created_at") or utc())
                                if proposal.get("resolution") == "already_fixed" else None)
                    if fixed_by:
                        case["auto_close"] = {"resolution": "already_fixed", "fix_commit": fixed_by, "hypothesis": proposal["hypothesis"], "by_job": case["investigation_job"]}
                        transition(root, case, "AUTO_CLOSED", reason_code="already_fixed", result_sha=fixed_by)
                    elif proposal["fix_kind"] == "none":
                        transition(root, case, "LEARNED_NO_REPAIR")
                    elif not allowed_repo(case["repo"]):
                        transition(root, case, "NEEDS_AUTHORITY", reason_code="cross_project_repair")
                    else:
                        transition(root, case, "REPAIR_PROPOSED")
        elif phase == "REPAIR_PROPOSED" and dispatch:
            ok, why, terminal = gate(root, case)
            if not ok:
                return _deny(root, case, why, terminal)
            if token_budget_exhausted(root, case):
                stop_for_owner(root, case, "case_token_budget_exhausted")
                return case
            try:
                _GOV_CACHE.pop(str(root), None)
                jid = submit(root, {"agent": "auto", "avoid": governed_avoid(root, case), "kind": "code",
                                    "_hub_coding_child": True,
                                    "mode": "code", "allow_edits": True, "role": "fix", "client": CLIENT,
                                    "ticket": "HUB-EVO-" + cid[3:], "repo": case["repo"], "ref": "HEAD",
                                    "prompt": fix_prompt(case), "purpose": "Isolated self-repair candidate",
                                    "max_seconds": 1200, "max_turns": 16})
                case["repair_job"] = jid
                case["repair_cycles"] = 1
                transition(root, case, "REPAIR_RUNNING", job_id=jid)
            except (ValueError, OSError, RuntimeError):
                transition(root, case, "NEEDS_REVIEW", reason_code="repair_intake_failed")
        elif phase == "REPAIR_RUNNING":
            st, receipt = job(root, case["repair_job"])
            if st and st["state"] in TERMINAL:
                if st["state"] == "SUCCEEDED" and receipt:
                    transition(root, case, "VERIFYING")
                else:
                    transition(root, case, "REWORK", reason_code="repair_job_failed")
        elif phase == "REWORK" and dispatch:
            cycles = int(case.get("repair_cycles") or 1)
            if cycles >= int(budget_limits(root)["max_repair_cycles"]):
                stop_for_owner(root, case, "two_repair_attempts_exhausted")
            elif token_budget_exhausted(root, case):
                stop_for_owner(root, case, "case_token_budget_exhausted")
            else:
                last = datetime.fromisoformat(case["updated_at"])
                if (datetime.now(timezone.utc) - last).total_seconds() < 30:
                    return case
                ok, why, terminal = gate(root, case)
                if not ok:
                    return _deny(root, case, why, terminal)
                previous = case.get("repair_job")
                rec = job(root, previous)[1] if previous else None
                ref = "HEAD"
                if rec and (rec.get("git_evidence") or {}).get("committed_delta"):
                    ref = rec.get("git_branch") or "HEAD"
                try:
                    prompt = fix_prompt(case) + (
                        " Previous candidate failed independent acceptance with result "
                        + str((case.get("verification") or {}).get("status", "NO_DELIVERABLE"))
                        + ". Reassess the original hypothesis, preserve valid earlier work, add tests. "
                        "Commit the corrected candidate. Do not repeat the same patch blindly."
                    )
                    _GOV_CACHE.pop(str(root), None)
                    jid = submit(root, {"agent": "auto", "avoid": governed_avoid(root, case), "kind": "code",
                                        "_hub_coding_child": True,
                                        "mode": "code", "allow_edits": True, "role": "fix",
                                        "client": CLIENT, "ticket": "HUB-EVO-" + cid[3:],
                                        "repo": case["repo"], "ref": ref, "prompt": prompt,
                                        "purpose": "Bounded evolution rework cycle",
                                        "max_seconds": 1200, "max_turns": 16})
                    case["repair_cycles"] = cycles + 1
                    case["repair_job"] = jid
                    transition(root, case, "REPAIR_RUNNING", job_id=jid)
                except (ValueError, OSError, RuntimeError):
                    transition(root, case, "NEEDS_REVIEW", reason_code="rework_dispatch_failed")
        elif phase == "VERIFYING":
            _, rec = job(root, case["repair_job"])
            proof = verify(root, case, rec or {})
            case["verification"] = proof
            if proof["status"] == "PASS":
                transition(root, case, "VERIFIED_CANDIDATE",
                           result_sha=proof["result_sha"], test_verdict="PASS")
            else:
                transition(root, case, "REWORK", reason_code=proof["status"])
        elif phase in ("ROUTING_LEARNING", "LEARNED_NO_REPAIR", "EVENT_PENDING"):
            case["proteus"] = proteus_observation(root, case)
            if case["proteus"]["status"] == "READBACK_PASS":
                recorded = set(case.get("recorded_job_ids") or [])
                recorded.add(case["proteus"].get("job_id") or case.get("source_job"))
                case["recorded_job_ids"] = sorted(recorded)
                observations = case.get("observations") or [{"job_id": case.get("source_job")}]
                still_pending = any((o.get("job_id") or case.get("source_job")) not in recorded for o in observations)
                if still_pending:
                    # one durable learning record was just written for one observation; the dedup window may
                    # hold several more (a flapping ticket), each still needs its own record before this case is done
                    transition(root, case, "ROUTING_LEARNING", claim_id=case["proteus"]["claim_id"],
                               reason_code="additional_observation_pending")
                else:
                    transition(root, case, "LEARNED_RECORDED",
                               claim_id=case["proteus"]["claim_id"])
            else:
                transition(root, case, "EVENT_PENDING",
                           reason_code=case["proteus"]["status"])
        elif phase in ("VERIFIED_CANDIDATE", "PROTEUS_PENDING"):
            case["proteus"] = proteus_readback(root, case)
            if case["proteus"]["status"] == "READBACK_PASS":
                transition(root, case, "ADMISSION_PENDING", claim_id=case["proteus"]["claim_id"])
            else:
                transition(root, case, "PROTEUS_PENDING", reason_code=case["proteus"]["status"])
        return case

MAX_INVESTIGATIONS = 2
INVESTIGATOR_UNAVAILABLE = ("agent_error", "transient_network", "limit", "cli_missing", "timeout", "suspect_empty")
MAX_INVESTIGATION_RETRIES = 2
HUB_REPO_DEFAULT = r'C:/projects/aorus-ecosystem'
INFLIGHT = ("INVESTIGATING", "REPAIR_PROPOSED", "REPAIR_RUNNING", "REWORK", "VERIFYING")
MAX_SCAN = 60


def forgive_provider(root: Path, provider: str) -> list[str]:
    """A provider is back: cases that were told to avoid it (after it failed as an investigator) may use it again."""
    done = []
    for c in _cases_snapshot(root):
        if provider in (c.get("avoid") or []):
            with LOCK:
                case = read(case_path(root, c["case_id"]))
                case["avoid"] = [a for a in case.get("avoid") or [] if a != provider]
                write(case_path(root, c["case_id"]), case)
            done.append(c["case_id"])
    return done


def _treasurer_dispatch_allowed(root: Path) -> bool:
    """HUB-TREASURER-001: isolated one-call check of Harpagon's class_pause.json for CLIENT
    (AIYE_EVOLUTION). No import of the sibling hub-treasurer package; missing/corrupt file = allowed."""
    try:
        entry = json.loads((Path(root) / "treasurer" / "class_pause.json").read_text(encoding="utf-8-sig")).get(CLIENT)
        if not entry:
            return True
        return datetime.now(timezone.utc) >= datetime.fromisoformat(str(entry["until"]).replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return True


def tick(root: Path, *, dispatch: bool = True, max_cases: int = 3) -> list[dict[str, str]]:
    """Advance up to `max_cases` cases by one step. In-flight cases go FIRST, then the rest oldest first, and a case that cannot move (a TRIAGED case
    waiting because another is being investigated) does not use up the quota: on 2026-10-13 eleven such waiting cases were always the three oldest, so
    the one in-flight investigation that would have released them was never visited and the whole loop stood still for hours."""
    if (Path(root) / "evolution" / "PAUSED").exists():   # owner's temporary stop 2026-10-26 until HUB-EVOLUTION-BUDGET-001 lands: delete the file to resume
        return []
    dispatch = dispatch and _treasurer_dispatch_allowed(root)        # HUB-TREASURER-001: Harpagon may pause AIYE_EVOLUTION dispatch
    eligible = {"OBSERVED", "TRIAGED", "TRIAGE_PENDING", "INVESTIGATING", "REPAIR_PROPOSED", "REPAIR_RUNNING",
                "REWORK", "VERIFYING", "VERIFIED_CANDIDATE", "PROTEUS_PENDING",
                "ROUTING_LEARNING", "LEARNED_NO_REPAIR", "EVENT_PENDING"}
    deltas = []
    rows = sorted((c for c in _cases_snapshot(root) if c["phase"] in eligible),
                  key=lambda c: (0 if c["phase"] in INFLIGHT else 1, c.get("updated_at", "")))[:MAX_SCAN]
    for row in rows:
        after = advance(root, row["case_id"], dispatch=dispatch)
        if after["phase"] != row["phase"]:
            deltas.append({"case_id": row["case_id"], "from": row["phase"], "to": after["phase"]})
            if len(deltas) >= max_cases:
                break
    return deltas

def admit(root: Path, cid: str, *, verified_sha: str, owner_approved: bool = False) -> dict[str, Any]:
    """Owner gate. Candidate needs independent tests, merged exact SHA and readback."""
    if not owner_approved:
        raise PermissionError("explicit owner acceptance required")
    with LOCK:
        case = read(case_path(root, cid))
        if case["phase"] != "ADMISSION_PENDING" or case["verification"]["result_sha"] != verified_sha:
            raise ValueError("candidate not proven at the supplied exact SHA")
        merged = subprocess.run(["git", "-C", case["repo"], "merge-base", "--is-ancestor",
                                 verified_sha, "HEAD"], timeout=12, creationflags=NO_WINDOW)
        if merged.returncode:
            raise ValueError("SHA not in current source ancestry")
        # Git ancestry is not runtime adoption. The running supervisor must have
        # loaded code containing this exact independently verified candidate.
        status_path = Path(root) / "supervisor.json"
        if not status_path.is_file():
            raise RuntimeError("no live supervisor source receipt")
        live = read(status_path)
        source_sha = str(live.get("source_sha") or "")
        if live.get("status") != "RUNNING" or not re.fullmatch(r"[a-f0-9]{40}", source_sha):
            raise RuntimeError("loaded supervisor source SHA not attested")
        try:
            fresh = datetime.fromisoformat(str(live["updated_at"]))
        except (KeyError, ValueError):
            raise RuntimeError("no valid supervisor heartbeat")
        if (datetime.now(timezone.utc) - fresh).total_seconds() > 15:
            raise RuntimeError("supervisor heartbeat stale")
        deployed = subprocess.run(["git", "-C", case["repo"], "merge-base", "--is-ancestor",
                                   verified_sha, source_sha], timeout=12, creationflags=NO_WINDOW)
        if deployed.returncode:
            raise RuntimeError("live supervisor predates verified repair")
        src = Path(os.environ.get("AIYE_PROTEUS_ROOT", r"C:\projects\Proteus")) / "src"
        if str(src) not in sys.path:
            sys.path.insert(0, str(src))
        from proteus.world import WorldStore, classify_and_route, reconcile_entity
        from proteus.world.store import Provenance
        w = os.environ.get("PROTEUS_WORLD_ROOT")
        store = WorldStore(root=Path(w) if w else None)
        rec = classify_and_route(
            scope="ENTITY", entity_id=ENTITY, world=store,
            topic=f"hub_evolution_adopted_{cid}", status="current",
            text=f"Owner accepted Hub evolution {cid} at verified and merged SHA {verified_sha}.",
            provenance=Provenance(observer="AIYE Hub", source="owner gate and verified commit",
                                  run_id=cid, kind="decision", confidence="verified"))
        reconcile_entity(ENTITY, world=store)
        claim = rec["claim"]["claim_id"]
        if not any(x.get("claim_id") == claim for x in store.mount(ENTITY)["current_claims"]):
            raise RuntimeError("Proteus acceptance readback failed")
        case["admission_claim"] = claim
        transition(root, case, "ADMITTED", claim_id=claim, result_sha=verified_sha)
        return case
