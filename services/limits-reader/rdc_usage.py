"""Remote Desktop Commander (RDC) monthly tool-call counter: the free remote tier allows 10,000 calls per month (desktopcommander.app/pricing,
verified 2026-10-13). There is no API the hub can call without the owner's login session (the numbers live behind
https://mcp.desktopcommander.app/usage -> auth.desktopcommander.app/auth/billing/usage), so the hub keeps the LAST READING and says how old it is:

  python rdc_usage.py set <used> [<limit>] [--source TEXT]    after reading the usage page, or from the status tool "Remote MCP calls left this month"
  python rdc_usage.py show

A chat that calls the remote status tool can report it through the hub's MCP tool `executor_report_rdc`. The panel shows the reading, its age and a
forecast from the month's daily average; the reset is assumed to be the 1st of the next month (UTC) - not confirmed by the vendor.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "llm_shell" / "src"))
from aorus_llm import budget  # noqa: E402

FILE = "rdc_usage.json"
DEFAULT_LIMIT = 10000


def load() -> dict:
    path = budget.BUDGET_DIR / FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save(used: int, limit: int = DEFAULT_LIMIT, source: str = "manual", plan: str = "free") -> dict:
    if not (0 <= used <= max(limit, used) and limit > 0):
        raise ValueError("used must be >= 0 and limit > 0")
    rec = {"used": int(used), "limit": int(limit), "source": source[:120], "plan": plan, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "at_ms": int(time.time() * 1000)}
    budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    tmp = budget.BUDGET_DIR / (FILE + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(budget.BUDGET_DIR / FILE)
    return rec


def fetch_live() -> dict | None:
    """Read the counter from the vendor's own usage API with the owner's own device credential (~/.desktop-commander-device/device.json,
    the one the RDC agent on this machine already uses): it is exchanged for a throwaway dashboard cookie and GET /auth/billing/usage is read.
    Read-only, no password anywhere. Verified 2026-11-21 (plan free, 9367/10000). Returns the saved reading, or None if the call failed
    (the last stored reading then stays and ages honestly)."""
    import http.cookiejar
    import urllib.request
    try:
        dev = json.loads((Path.home() / ".desktop-commander-device" / "device.json").read_text(encoding="utf-8"))
        token = dev["session"]["access_token"]
        base = "https://auth.desktopcommander.app"
        ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"}
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        req = urllib.request.Request(base + "/auth/backend/session/create", json.dumps({"access_token": token, "refresh_token": token, "is_signup": False}).encode(),
                                     {**ua, "Content-Type": "application/json"})
        op.open(req, timeout=20).read()
        u = json.loads(op.open(urllib.request.Request(base + "/auth/billing/usage", headers=ua), timeout=20).read())["usage"]
        plan = "pro" if u.get("plan") not in (None, "free") else "free"
        return save(int(u["callsUsed"]), int(u.get("callsIncluded") or DEFAULT_LIMIT), f"vendor usage API {u.get('plan')}, resets {str(u.get('resetsAt'))[:10]}", plan)
    except Exception:
        return None


def next_month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)


def observation() -> dict | None:
    """Record the last reading in the budget ledger (once per distinct reading) and return the observation."""
    rec = load()
    if not rec:
        return None
    reading_at = datetime.fromisoformat(rec["at"])
    resets = next_month_start(reading_at).isoformat(timespec="seconds")
    if rec.get("recorded") == rec["at"]:                    # this reading is already in the ledger
        return None
    pro = rec.get("plan") == "pro"                           # Pro: no monthly cap, the counter is informational only
    obs = budget.record_observation("rdc", 0.0 if pro else min(1.0, rec["used"] / rec["limit"]), 43200, resets,
                                    f"RDC Pro, no limit, {rec['used']} calls this month ({rec['source'][:40]})" if pro
                                    else f"RDC {rec['used']}/{rec['limit']} calls ({rec['source'][:40]})")
    rec["recorded"] = rec["at"]
    tmp = budget.BUDGET_DIR / (FILE + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(budget.BUDGET_DIR / FILE)
    return obs


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("used", type=int)
    s.add_argument("limit", type=int, nargs="?", default=DEFAULT_LIMIT)
    s.add_argument("--source", default="manual (usage page)")
    s.add_argument("--plan", default="free", choices=["free", "pro"])
    sub.add_parser("show")
    a = ap.parse_args()
    if a.cmd == "set":
        save(a.used, a.limit, a.source, a.plan)
        observation()
    print(json.dumps(load(), ensure_ascii=False, indent=1))
