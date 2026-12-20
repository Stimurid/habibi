"""What a work line cost, from the receipts alone (no model call).

Answers "why did HELM-PROJECTB spend two million tokens?" by summing every finished job whose ticket starts with a prefix
(or whose client / order matches): ordinary tokens (input + output, or the CLI's own 'tokens used' figure) and cached
tokens separately, because cache reads are a different economy. Jobs without a measured figure (Claude, Cursor) are
counted as UNMEASURED, never as zero.

    python cost_line.py HELM-PROJECTB                 # ticket prefix
    python cost_line.py --client chatgpt:Helm --since 2026-12-03
    python cost_line.py --order od-324c1e172d07 --json
    python cost_line.py --all --since 2026-12-13 --json

Owner target (2026-12-13): at most 7% of ordinary measured tokens in unsuccessful attempts.
This is a failed-spend indicator, not proof that successful work was accepted or failed work was wasted.
Unknown measurements and unreadable receipts cannot produce a within-target verdict. A later successful
retry never erases the cost or state of its failed parent. Cache reads are reported separately.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterator

DEFAULT_ROOT = Path(r"C:\AI\llm\aiye-executor")


def _receipts(root: Path, scan_errors: list[str] | None = None) -> Iterator[dict[str, Any]]:
    seen: set[str] = set()
    for sub in ("jobs", "jobs-archive"):
        d = root / sub
        if not d.is_dir():
            continue
        for folder in d.glob("jx-*"):
            if not folder.is_dir():
                continue
            p = folder / "receipt.json"
            # A retained archive copy must not double-count a job, nor replace a damaged current receipt.
            jid = p.parent.name
            if jid in seen:
                continue
            seen.add(jid)
            if not p.exists():
                try:
                    status = json.loads((folder / "status.json").read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    status = {}
                if not isinstance(status, dict) or status.get("state") not in ("QUEUED", "RUNNING"):
                    if scan_errors is not None:
                        scan_errors.append(jid)
                continue
            try:
                r = json.loads(p.read_text(encoding="utf-8-sig"))
                if not isinstance(r, dict):
                    raise ValueError("receipt must be an object")
            except (OSError, ValueError):
                if scan_errors is not None:
                    scan_errors.append(jid)
                continue
            r["job_id"] = jid
            yield r


def ordinary_tokens(r: dict[str, Any]) -> int | None:
    """Ordinary (input + output) tokens of one receipt, None when the CLI reported nothing. The measured `tokens` counts win
    over `usage_tokens` (opencode-family receipts carry only the former; the budget gates used to read only the latter)."""
    t = r.get("tokens") if isinstance(r.get("tokens"), dict) else {}
    if t.get("source") not in (None, "unknown") and (type(t.get("input")) is int or type(t.get("output")) is int):
        return int(t.get("input") or 0) + int(t.get("output") or 0)
    u = r.get("usage_tokens")
    return u if type(u) is int and u >= 0 else None


def job_cost(r: dict[str, Any]) -> dict[str, Any]:
    t = r.get("tokens") if isinstance(r.get("tokens"), dict) else {}
    inp, out, cache = int(t.get("input") or 0), int(t.get("output") or 0), int(t.get("cache") or 0)
    measured = ordinary_tokens(r)
    ordinary = measured if measured is not None else 0
    diagnosis = r.get("diagnosis") if isinstance(r.get("diagnosis"), dict) else {}
    return {"job_id": r.get("job_id"), "ticket": r.get("ticket"), "order_id": r.get("order_id"),
            "agent": r.get("agent"), "model": r.get("model"), "state": r.get("state") or r.get("status"),
            "ended_at": r.get("ended_at"), "ordinary": ordinary, "input": inp, "output": out, "cache": cache,
            "measured": measured is not None, "failure_class": diagnosis.get("class") or "unclassified"}


def _match(r: dict[str, Any], prefix: str | None, client: str | None, order: str | None, since: str | None) -> bool:
    if prefix and not str(r.get("ticket") or "").startswith(prefix):
        return False
    if client and r.get("client") != client:
        return False
    if order and r.get("order_id") != order:
        return False
    if since and str(r.get("ended_at") or r.get("created_at") or "") < since:
        return False
    return True


def cost_line(root: Path, prefix: str | None = None, client: str | None = None, order: str | None = None,
              since: str | None = None) -> dict[str, Any]:
    scan_errors: list[str] = []
    jobs = [job_cost(r) for r in _receipts(root, scan_errors) if _match(r, prefix, client, order, since)]
    jobs.sort(key=lambda j: j["ordinary"], reverse=True)
    by_ticket: dict[str, dict[str, int]] = {}
    for j in jobs:
        b = by_ticket.setdefault(str(j["ticket"] or "?"), {"jobs": 0, "ordinary": 0, "cache": 0, "unmeasured": 0})
        b["jobs"] += 1
        b["ordinary"] += j["ordinary"]
        b["cache"] += j["cache"]
        b["unmeasured"] += 0 if j["measured"] else 1
    failed_states = {"FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}
    failed = [j for j in jobs if j["state"] in failed_states]
    total = sum(j["ordinary"] for j in jobs)
    failed_total = sum(j["ordinary"] for j in failed)
    unmeasured = sum(not j["measured"] for j in jobs)
    unclassified = sum(j["state"] not in failed_states | {"SUCCEEDED"} for j in jobs)
    percent = 100 * failed_total / total if total else None
    verdict = ("OVER_TARGET" if total and 100 * failed_total > 7 * total else
               "INSUFFICIENT_EVIDENCE" if not total or unmeasured or unclassified or scan_errors else
               "WITHIN_MEASURED_TARGET")
    by_failure: dict[str, dict[str, int]] = {}
    for j in failed:
        b = by_failure.setdefault(j["failure_class"], {"jobs": 0, "ordinary": 0, "unmeasured": 0})
        b["jobs"] += 1
        b["ordinary"] += j["ordinary"]
        b["unmeasured"] += not j["measured"]
    return {"filter": {"prefix": prefix, "client": client, "order": order, "since": since},
            "jobs": len(jobs), "ordinary": total, "cache": sum(j["cache"] for j in jobs),
            "unmeasured_jobs": unmeasured, "unclassified_jobs": unclassified,
            "scan_errors": len(scan_errors), "scan_error_sample": scan_errors[:10],
            "failed_jobs": len(failed), "failed_ordinary": failed_total,
            "failed_spend_budget": {"target_percent": 7, "measured_percent": percent, "verdict": verdict,
                "measured_jobs_percent": 100 * (len(jobs) - unmeasured) / len(jobs) if jobs else None,
                "semantic_acceptance": "NOT_ASSESSED"},
            "by_failure": dict(sorted(by_failure.items(), key=lambda kv: -kv[1]["ordinary"])),
            "top_failed": failed[:10],
            "by_ticket": dict(sorted(by_ticket.items(), key=lambda kv: -kv[1]["ordinary"])), "top": jobs[:10]}


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("prefix", nargs="?", help="ticket prefix, e.g. HELM-PROJECTB")
    ap.add_argument("--client")
    ap.add_argument("--order")
    ap.add_argument("--since", help="ISO date/time, compared with ended_at")
    ap.add_argument("--all", action="store_true", help="report all retained jobs, including jobs-archive")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not (a.prefix or a.client or a.order or a.all):
        ap.error("give a ticket prefix, --client, --order or --all")
    res = cost_line(Path(a.root), a.prefix, a.client, a.order, a.since)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0
    print(f"jobs {res['jobs']}  ordinary {_fmt(res['ordinary'])}  cache {_fmt(res['cache'])}  "
          f"unmeasured {res['unmeasured_jobs']}  failed {res['failed_jobs']} ({_fmt(res['failed_ordinary'])})")
    loss = res["failed_spend_budget"]
    pct = f"{loss['measured_percent']:.2f}%" if loss["measured_percent"] is not None else "unknown"
    print(f"failed spend {pct}; target <=7%; {loss['verdict']}; unreadable receipts {res['scan_errors']}; "
          "semantic acceptance NOT_ASSESSED")
    for t, b in res["by_ticket"].items():
        print(f"  {t:<60} {b['jobs']:>3} jobs  {_fmt(b['ordinary']):>11}  cache {_fmt(b['cache']):>12}"
              + (f"  unmeasured {b['unmeasured']}" if b["unmeasured"] else ""))
    print("top jobs:")
    for j in res["top"]:
        print(f"  {j['job_id']}  {j['state'] or '?':<9} {j['agent'] or '?':<9} {str(j['model'] or '?')[:28]:<28} "
              f"{_fmt(j['ordinary']):>10}  cache {_fmt(j['cache']):>12}  {j['ticket']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
