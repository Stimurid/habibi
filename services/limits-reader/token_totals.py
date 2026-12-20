"""Real token totals (24 h and rolling 7 days) for providers whose CLI does not print usage.

The hub can only count tokens when a CLI prints them at the end (Codex does). Cursor, MiniMax and Claude do not,
so their per-job ledger entries carry 0. Real sources instead:
  cursor    Cursor dashboard GetAggregatedUsageEvents (all use of the account: hub jobs and interactive)
  opencode  OpenCode's own local database (assistant messages carry exact tokens and cost)
`tokens` = input + output (+ reasoning) + cache writes; cache READS are reported separately, because they are
huge and cheap (the same convention as the Claude transcript counter in aorus_llm.collectors).
Written to budget/token_totals.json by limits_collect; the dashboard only reads that file.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import cursor_usage_probe

OPENCODE_DB = Path(os.path.expandvars(r"%USERPROFILE%\.local\share\opencode\opencode.db"))


def _connect_ro() -> sqlite3.Connection:
    """Read OpenCode's database in place, read-only (a normal WAL reader sees the newest committed messages).

    2026-11-26: every function here used to shutil.copy the whole database (10.8 GB by then) to %TEMP% first,
    several times per limits cycle (every 2 min while a provider is hot): ~700 MB/s bursts, 11-13 TB a day
    written to the system SSD, and leaked copies piled up in %TEMP%. Never copy it again."""
    return sqlite3.connect(OPENCODE_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def _source_count(value):
    """Mirror job_attribution._source_count: keep numeric source precision through field aggregation.

    Strings with a decimal/exponent parse as float; whole-number strings parse as int; everything
    else passes through (with None/0 normalised to 0). The same rule the per-job attribution uses.
    """
    if isinstance(value, str):
        return float(value) if any(char in value for char in ".eE") else int(value or 0)
    return value or 0


def _tokens(value):
    """Mirror job_attribution._tokens: round numeric source values half to even.

    The single documented rounding for token totals: per-message fields are accumulated as-is and
    only this function turns the running sum into an int.
    """
    return int(round(value or 0))


def cursor_totals() -> dict:
    now = int(time.time() * 1000)
    out = {}
    for label, days in (("day", 1), ("week", 7)):
        r = cursor_usage_probe.call("GetAggregatedUsageEvents", {"startDate": str(now - days * 86400000), "endDate": str(now)})
        i, o, w = (int(r.get(k) or 0) for k in ("totalInputTokens", "totalOutputTokens", "totalCacheWriteTokens"))
        out[label] = {"tokens": i + o + w, "cache_read": int(r.get("totalCacheReadTokens") or 0),
                      "cost_usd": round(float(r.get("totalCostCents") or 0) / 100, 2),
                      "window_start": datetime.fromtimestamp((now - days * 86400000) / 1000, timezone.utc).isoformat(),
                      "window_end": datetime.fromtimestamp(now / 1000, timezone.utc).isoformat()}
    return out


def opencode_tokens_by_provider() -> dict[str, int]:
    """All tokens (input + output + reasoning + cache writes) per OpenCode provider id since the database began (assistant messages carry `tokens`)."""
    totals: dict[str, float] = {}
    con = _connect_ro()
    try:
        for (data,) in con.execute("select data from message"):
            try:
                j = json.loads(data)
            except ValueError:
                continue
            if j.get("role") != "assistant" or not j.get("providerID"):
                continue
            t = j.get("tokens") or {}
            n = _source_count(t.get("input")) + _source_count(t.get("output")) + _source_count(t.get("reasoning")) + _source_count((t.get("cache") or {}).get("write"))
            totals[j["providerID"]] = totals.get(j["providerID"], 0) + n
    finally:
        con.close()
    return {k: _tokens(v) for k, v in totals.items()}


def opencode_requests_since(provider_id: str, since_ms: int) -> tuple[int, float]:
    """(assistant messages = API requests, USD cost) of one OpenCode provider (e.g. "openrouter") since a moment."""
    n, cost = 0, 0.0
    con = _connect_ro()
    try:
        for (data,) in con.execute("select data from message where time_created >= ?", (since_ms,)):
            try:
                j = json.loads(data)
            except ValueError:
                continue
            if j.get("role") == "assistant" and j.get("providerID") == provider_id:
                n += 1
                cost += float(j.get("cost") or 0)
    finally:
        con.close()
    return n, cost


def direct_tokens_by_agent(ledger: Path | None = None) -> dict[str, int]:
    """All tokens (input + output + cache writes) per hub agent from direct_run.py's ledger."""
    ledger = ledger or Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor")) / "direct_usage.jsonl"
    totals: dict[str, int] = {}
    try:
        lines = ledger.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in lines:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        agent = j.get("agent")
        if not agent:
            continue
        n = int(j.get("input") or 0) + int(j.get("output") or 0) + int(j.get("cache_write") or 0)
        totals[agent] = totals.get(agent, 0) + n
    return totals


def local_tokens(root: Path | None = None) -> int:
    """Tokens (input + output) of every finished job of the hub's local agent (llama-server), from job receipts: the Local LLM bar."""
    root = root or Path(os.environ.get("AIYE_EXECUTOR_ROOT", "C:/AI/llm/aiye-executor"))
    total = 0
    for path in (root / "jobs").glob("jx-*/receipt.json"):
        try:
            text = path.read_text(encoding="utf-8")
            if '"agent": "local"' not in text:           # cheap filter before parsing thousands of receipts
                continue
            r = json.loads(text)
        except (OSError, ValueError):
            continue
        if r.get("agent") != "local":
            continue
        t = r.get("tokens") if isinstance(r.get("tokens"), dict) else {}
        total += int(t.get("input") or 0) + int(t.get("output") or 0) or int(r.get("usage_tokens") or 0)
    return total


def direct_requests_since(provider: str, since_ms: int, ledger: Path | None = None) -> tuple[int, float]:
    """(requests, USD) of DIRECT API runs of one hub agent (direct_run.py writes <root>/direct_usage.jsonl; they never reach opencode's database)."""
    ledger = ledger or Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor")) / "direct_usage.jsonl"
    n, cost = 0, 0.0
    try:
        lines = ledger.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0, 0.0
    for line in lines:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("agent") == provider and int(j.get("at_ms") or 0) >= since_ms:
            n += 1
            cost += float(j.get("cost_usd") or 0)
    return n, cost


def opencode_cost_since(since_ms: int) -> float:
    """Exact USD the hub's OpenCode/MiniMax messages cost since a moment (assistant messages carry `cost`)."""
    total = 0.0
    con = _connect_ro()
    try:
        for (data,) in con.execute("select data from message where time_created >= ?", (since_ms,)):
            try:
                j = json.loads(data)
            except ValueError:
                continue
            if j.get("role") == "assistant":
                total += float(j.get("cost") or 0)
    finally:
        con.close()
    return total


def opencode_totals() -> dict:
    now = int(time.time() * 1000)
    acc = {"day": [0.0, 0.0, 0.0, 0], "week": [0.0, 0.0, 0.0, 0]}
    con = _connect_ro()
    try:
        for (data,) in con.execute("select data from message where time_created >= ?", (now - 7 * 86400000,)):
            try:
                j = json.loads(data)
            except ValueError:
                continue
            t = j.get("tokens")
            if j.get("role") != "assistant" or not t:
                continue
            c = t.get("cache") or {}
            fresh = _source_count(t.get("input")) + _source_count(t.get("output")) + _source_count(t.get("reasoning")) + _source_count(c.get("write"))
            cache_read = _source_count(c.get("read"))
            created = (j.get("time") or {}).get("created") or 0
            for label, span in (("week", 7), ("day", 1)):
                if created >= now - span * 86400000:
                    a = acc[label]
                    a[0] += fresh; a[1] += cache_read; a[2] += float(j.get("cost") or 0); a[3] += 1
    finally:
        con.close()
    return {k: {"tokens": _tokens(v[0]), "cache_read": _tokens(v[1]), "cost_usd": round(v[2], 2), "messages": v[3]} for k, v in acc.items()}


def collect(path: Path) -> dict:
    result = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for name, fn in (("cursor", cursor_totals), ("opencode", opencode_totals)):
        try:
            result[name] = fn()
        except Exception as exc:  # noqa: BLE001
            result[name] = {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return result


if __name__ == "__main__":
    from limits_collect import budget
    print(json.dumps(collect(budget.BUDGET_DIR / "token_totals.json"), indent=1))
