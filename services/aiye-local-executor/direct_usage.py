"""Read <root>/direct_usage.jsonl (written by direct_run.py) for receipts, ledger and the panel.

Matching is by job id only. Time overlap is never used as a guess. Ledger writes
are one usage row per job ref: a second finalize or backfill adds nothing.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def ledger_path(root: Path) -> Path:
    return Path(root) / "direct_usage.jsonl"


def read_rows(root: Path) -> list[dict[str, Any]]:
    path = ledger_path(root)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            rows.append(rec)
    return rows


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def tokens_of(row: dict[str, Any]) -> dict[str, Any]:
    job = str(row.get("job") or "")
    return {
        "input": _int(row.get("input")),
        "output": _int(row.get("output")),
        "cache": _int(row.get("cache_write")),
        "source": "measured",
        "provenance": [f"direct_usage:{job}"] if job else [],
    }


def tokens_for_job(root: Path, job_id: str) -> dict[str, Any] | None:
    if not job_id:
        return None
    for row in read_rows(root):
        if row.get("job") == job_id:
            return tokens_of(row)
    return None


def total_tokens(row: dict[str, Any]) -> int:
    return _int(row.get("input")) + _int(row.get("output")) + _int(row.get("cache_write"))


def usage_already_recorded(provider: str, ref: str) -> bool:
    if not provider or not ref:
        return False
    from aorus_llm import budget
    return any(e.get("type") == "usage" and e.get("ref") == ref for e in budget.events(provider))


def record_once(provider: str, tokens: int, ref: str, source: str = "direct_usage",
                model: str = "", seconds: float = 0.0) -> bool:
    """Write one ledger usage row for this job ref. Returns True iff a row was added."""
    if not provider or not ref or usage_already_recorded(provider, ref):
        return False
    from aorus_llm import budget
    budget.record_usage(provider, tokens=int(tokens or 0), ref=ref, source=source,
                        model=model, seconds=seconds)
    return True


def _write_json(path: Path, obj: dict[str, Any]) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def backfill(root: Path) -> dict[str, int]:
    """Fill receipt.tokens and one ledger usage row for every direct_usage job id.

    Jobs without a matching folder stay untouched. Running twice adds nothing.
    """
    receipts = ledger = 0
    from aorus_llm import budget
    recorded: dict[str, set[str]] = {}     # provider -> refs in the ledger, read once: this used to rescan the whole ledger for every row
    for row in read_rows(root):
        job_id = row.get("job")
        if not job_id:
            continue
        tokens = tokens_of(row)
        folder = Path(root) / "jobs" / str(job_id)
        receipt_path = folder / "receipt.json"
        if receipt_path.is_file():
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except ValueError:
                receipt = {}
            existing = receipt.get("tokens") if isinstance(receipt, dict) else None
            proven = (existing or {}).get("provenance") or []
            if f"direct_usage:{job_id}" not in proven:
                if not isinstance(receipt, dict):
                    receipt = {}
                receipt["tokens"] = tokens
                _write_json(receipt_path, receipt)
                receipts += 1
        agent = str(row.get("agent") or "")
        if agent not in recorded:
            recorded[agent] = {e.get("ref") for e in budget.events(agent) if e.get("type") == "usage"} if agent else set()
        if str(job_id) in recorded[agent]:
            continue
        if record_once(agent, total_tokens(row), str(job_id), source="direct_usage",
                       model=str(row.get("model") or ""), seconds=float(row.get("seconds") or 0)):
            ledger += 1
            recorded[agent].add(str(job_id))
    return {"receipts": receipts, "ledger": ledger}
