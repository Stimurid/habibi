"""Read-only attribution of local CLI usage to finished hub jobs.

The same token convention as token_totals/collectors is used: input, output,
reasoning and cache writes count toward totals; cache reads are separate.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

_FILE_CACHE = {}  # (path, mtime_ns, size) -> parsed Claude usage records
_OPENCODE_CACHE = {}  # (database path, mtime_ns, size) -> bounded query results
_OPENCODE_AGENTS = frozenset({"opencode", "openrouter", "tyumgu", "anthropic", "mai", "local"})


def _source_count(value):
    """Keep numeric source precision through field aggregation and token rounding."""
    if isinstance(value, str):
        return float(value) if any(char in value for char in ".eE") else int(value or 0)
    return value or 0


def _recent(path, start, end):
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        return start <= modified <= end
    except OSError:
        return False


def _cached_claude(path):
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key not in _FILE_CACHE:
        # Discard superseded versions of this file, so a growing session does
        # not retain every prior parse for the lifetime of the supervisor.
        for old in [k for k in _FILE_CACHE if k[0] == str(path)]:
            del _FILE_CACHE[old]
        parsed = []
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if '"usage"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                at = _time(row.get("timestamp"))
                usage = (row.get("message") or {}).get("usage") or {}
                if not at or row.get("type") != "assistant" or not usage:
                    continue
                parsed.append({"agent": "claude", "at": at,
                               "input": _source_count(usage.get("input_tokens")) + _source_count(usage.get("cache_creation_input_tokens")),
                               "output": _source_count(usage.get("output_tokens")),
                               "cache": _source_count(usage.get("cache_read_input_tokens")),
                               "workspace": row.get("cwd"), "job_id": row.get("job_id"),
                               "provenance": f"claude:{path}:{row.get('uuid') or at.isoformat()}"})
        _FILE_CACHE[key] = parsed
    return _FILE_CACHE[key]


def _time(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 10**11 else value, timezone.utc)
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _norm(path):
    return os.path.normcase(os.path.normpath(str(path or ""))).casefold() if path else ""


def _tokens(value):
    """Token counts are whole units; round numeric source values half to even."""
    return int(round(value or 0))


def load_jobs(root, since):
    jobs = []
    for folder in (Path(root) / "jobs").glob("jx-*"):
        job = _load_job(folder)
        if job and job["end"] >= since:
            jobs.append(job)
    return jobs


def _load_job(folder):
    receipt, spec = _json(folder / "receipt.json"), _json(folder / "spec.json")
    start, end = _time(receipt.get("started_at")), _time(receipt.get("ended_at"))
    if not start or not end or end < start:
        return None
    return {"job_id": receipt.get("job_id") or folder.name,
            "agent": receipt.get("agent") or spec.get("agent"),
            "ticket": receipt.get("ticket") or spec.get("ticket"),
            "workspace": receipt.get("workspace") or spec.get("repo"),
            "start": start, "end": end}


def claude_records(projects, since, until=None, *, recent_only=False):
    if not Path(projects).exists():
        return
    for path in Path(projects).rglob("*.jsonl"):
        if recent_only and not _recent(path, since, until):
            continue
        try:
            for row in _cached_claude(path):
                if row["at"] >= since and (until is None or row["at"] <= until):
                    yield row
        except OSError:
            continue


def opencode_records(db, since, until=None, *, recent_only=False):
    if not Path(db).exists():
        return
    if recent_only and not any(_recent(Path(str(db) + suffix), since, until) for suffix in ("", "-wal")):
        return
    try:
        base = Path(db).stat()
        wal = Path(str(db) + "-wal")
        wal_stat = wal.stat() if wal.exists() else None
        key = (str(db), base.st_mtime_ns, base.st_size,
               wal_stat.st_mtime_ns if wal_stat else 0, wal_stat.st_size if wal_stat else 0)
        window = (since, until)
        if key not in _OPENCODE_CACHE:
            for old in [k for k in _OPENCODE_CACHE if k[0] == str(db)]:
                del _OPENCODE_CACHE[old]
            _OPENCODE_CACHE[key] = {}
        if window not in _OPENCODE_CACHE[key]:
            _OPENCODE_CACHE[key][window] = list(_read_opencode_records(db, since, until))
            if len(_OPENCODE_CACHE[key]) > 64:
                _OPENCODE_CACHE[key].pop(next(iter(_OPENCODE_CACHE[key])))
        yield from _OPENCODE_CACHE[key][window]
    except OSError:
        return


def _read_opencode_records(db, since, until):
    # mode=ro reads the existing WAL but never writes to the CLI's store.
    con = sqlite3.connect(f"file:{Path(db).resolve().as_posix()}?mode=ro", uri=True)
    try:
        columns = {r[1] for r in con.execute("pragma table_info(message)")}
        sid_col = "session_id" if "session_id" in columns else "sessionID" if "sessionID" in columns else None
        sid_expr = sid_col or "NULL"
        upper = int(until.timestamp() * 1000) if until else 2**63 - 1
        messages = list(con.execute(f"select id, {sid_expr}, time_created, data from message where time_created between ? and ?", (int(since.timestamp() * 1000), upper)))
        sessions = {}
        try:
            session_columns = {r[1] for r in con.execute("pragma table_info(session)")}
            ids = {sid for _, sid, _, _ in messages if sid is not None}
            if ids:
                placeholders = ",".join("?" for _ in ids)
                if "directory" in session_columns:
                    sessions = dict(con.execute(f"select id, directory from session where id in ({placeholders})", tuple(ids)))
                elif "data" in session_columns:
                    for sid, data in con.execute(f"select id, data from session where id in ({placeholders})", tuple(ids)):
                        obj = json.loads(data)
                        sessions[sid] = obj.get("directory") or obj.get("cwd")
        except (sqlite3.Error, ValueError):
            pass
        for mid, sid, created, data in messages:
            try:
                row = json.loads(data)
                usage = row.get("tokens") or {}
                at = _time((row.get("time") or {}).get("created") or created)
                if row.get("role") != "assistant" or not at or not usage:
                    continue
                cache = usage.get("cache") or {}
                yield {"agent": "opencode", "at": at,
                       "input": _source_count(usage.get("input")) + _source_count(cache.get("write")),
                       "output": _source_count(usage.get("output")) + _source_count(usage.get("reasoning")),
                       "cache": _source_count(cache.get("read")),
                       "workspace": sessions.get(sid), "job_id": row.get("job_id"),
                       "provenance": f"opencode:{mid}"}
            except (ValueError, TypeError):
                continue
    finally:
        con.close()


def attribute(jobs, records, account_totals=None):
    """Each usage row is assigned once. Ambiguous overlaps split by job duration."""
    rows = {j["job_id"]: {"job_id": j["job_id"], "agent": j["agent"], "ticket": j.get("ticket"),
                          "tokens": {"input": 0, "output": 0, "cache": 0, "source": "unknown", "provenance": []}}
            for j in jobs}
    seen = set()
    observed = {}
    for record in records:
        key = record.get("provenance")
        if key in seen:
            continue
        seen.add(key)
        agent = record["agent"]
        observed[agent] = observed.get(agent, 0) + _tokens(record.get("input")) + _tokens(record.get("output"))
        candidates = [j for j in jobs if (j["agent"] == agent or
                      (agent == "opencode" and j["agent"] in _OPENCODE_AGENTS)) and
                      j["start"] <= record["at"] <= j["end"]]
        # An identity pointing at another job is contradictory evidence, even
        # when that job lies outside this window. Never estimate it by time.
        named = record.get("job_id")
        workspace = _norm(record.get("workspace"))
        if named and named not in {j["job_id"] for j in candidates}:
            continue
        if workspace and not any(workspace == _norm(j.get("workspace")) for j in candidates):
            continue
        explicit = [j for j in candidates if (not named or named == j["job_id"]) and
                    (not workspace or workspace == _norm(j.get("workspace")))] if (named or workspace) else []
        if (named or workspace) and not explicit:
            continue
        if len(explicit) == 1:
            candidates, source = explicit, "measured"
        elif len(explicit) > 1:
            candidates, source = explicit, "estimated"
        elif len(candidates) == 1:
            source = "estimated"
        else:
            source = "estimated"
        if not candidates:
            continue
        weights = [max((j["end"] - j["start"]) // timedelta(microseconds=1), 1_000_000)
                   for j in candidates]
        total_weight = sum(weights)
        for field in ("input", "output", "cache"):
            amount = _tokens(record.get(field))
            quotients = [divmod(amount * w, total_weight) for w in weights]
            shares = [whole for whole, _ in quotients]
            for i in sorted(range(len(shares)), key=lambda i: -quotients[i][1])[:amount - sum(shares)]:
                shares[i] += 1
            for j, share in zip(candidates, shares):
                rows[j["job_id"]]["tokens"][field] += share
        for j in candidates:
            t = rows[j["job_id"]]["tokens"]
            t["source"] = source if t["source"] in ("unknown", "measured") else "estimated"
            if source == "estimated":
                t["source"] = "estimated"
            t["provenance"].append(key)
    totals = {**observed, **{agent: _tokens(total) for agent, total in (account_totals or {}).items()}}
    assigned = {}
    for row in rows.values():
        t = row["tokens"]
        if row["agent"] == "cursor":
            t["provenance"] = ["cursor: account totals only, no per-job store"]
        account = "opencode" if row["agent"] in _OPENCODE_AGENTS else row["agent"]
        assigned[account] = assigned.get(account, 0) + t["input"] + t["output"]
    # A negative remainder exposes a stale/incompatible account snapshot instead
    # of silently claiming that the two ledgers reconcile.
    remainder = {agent: total - assigned.get(agent, 0) for agent, total in totals.items()}
    return {"jobs": sorted(rows.values(), key=lambda r: -(r["tokens"]["input"] + r["tokens"]["output"])),
            "account_totals": totals, "unattributed": remainder}


def usage_by_job(root, days=7, *, now=None, claude_dir=None, opencode_db=None, cursor_total=None, cursor_window=None):
    if os.environ.get("AIYE_JOB_ATTRIBUTION", "on").lower() == "off":
        return {"disabled": True, "jobs": [], "account_totals": {}, "unattributed": {}}
    now = now or datetime.now(timezone.utc)
    window_start = _time((cursor_window or {}).get("start"))
    window_end = _time((cursor_window or {}).get("end"))
    matching_window = bool(cursor_total is not None and window_start and window_end and
                           window_end - window_start == timedelta(days=days))
    if matching_window:
        now = window_end
    since = window_start if matching_window else now - timedelta(days=days)
    claude_dir = claude_dir or Path(os.environ.get("CLAUDE_PROJECTS_DIR", Path.home() / ".claude" / "projects"))
    opencode_db = opencode_db or Path(os.path.expandvars(r"%USERPROFILE%\.local\share\opencode\opencode.db"))
    records = list(claude_records(claude_dir, since, now)) + list(opencode_records(opencode_db, since, now))
    totals = None
    if cursor_total is not None:
        totals = {"claude": sum(_tokens(r["input"]) + _tokens(r["output"]) for r in records if r["agent"] == "claude"),
                  "opencode": sum(_tokens(r["input"]) + _tokens(r["output"]) for r in records if r["agent"] == "opencode"),
                  "cursor": cursor_total} if matching_window else None
    jobs = [job for job in load_jobs(root, since) if since <= job["start"] and job["end"] <= now]
    result = attribute(jobs, records, totals)
    result["window"] = {"start": since.isoformat(), "end": now.isoformat()}
    result["account_snapshot_window"] = cursor_window
    if cursor_total is not None and not matching_window:
        result["reconciliation"] = "window mismatch"
        result["unattributed"].pop("cursor", None)
    return result


def usage_for_job(root, job_id, *, claude_dir=None, opencode_db=None):
    """Bounded completion path: inspect only the finished job's nearby stores."""
    import direct_usage
    job = _load_job(Path(root) / "jobs" / job_id)
    if not job or job["job_id"] != job_id:
        return None
    measured = direct_usage.tokens_for_job(root, job_id)
    if measured:
        return measured
    if job["agent"] == "cursor":
        return attribute([job], [])["jobs"][0]["tokens"]
    since, until = job["start"] - timedelta(minutes=5), job["end"] + timedelta(minutes=5)
    claude_dir = claude_dir or Path(os.environ.get("CLAUDE_PROJECTS_DIR", Path.home() / ".claude" / "projects"))
    opencode_db = opencode_db or Path(os.path.expandvars(r"%USERPROFILE%\.local\share\opencode\opencode.db"))
    records = list(claude_records(claude_dir, since, until, recent_only=True)) if job["agent"] == "claude" else []
    if job["agent"] in _OPENCODE_AGENTS:
        records += list(opencode_records(opencode_db, since, until, recent_only=True))
    return attribute([job], records)["jobs"][0]["tokens"]
