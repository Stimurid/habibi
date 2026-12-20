"""MiniMax pay-as-you-go balance: the console is the only source of truth, so we keep the owner's last console reading and
subtract what the hub itself spent since (OpenCode's local database records exact cost per message).

MiniMax offers no balance API (official docs: Billing > Balance in the console). The `token_plan/remains` endpoint only
describes a subscription Token Plan; for a topped-up prepaid account its counters are 0/0 and its percentages are defaults, so
they must not be shown as the balance (2026-10-13: the dashboard said 1% while the owner expected about half of $20-30 gone).

  python minimax_balance.py set <balance_usd_now> --purchase <usd_bought>     # after reading the console
  python minimax_balance.py show
Anything spent OUTSIDE the hub (production fallback key, Kilo, other tools) is invisible here: re-read the console to resync.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone

from aorus_llm import budget

import token_totals

FILE = "minimax_balance.json"


def load() -> dict:
    path = budget.BUDGET_DIR / FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save(balance_usd: float, purchase_usd: float | None) -> dict:
    prev = load()
    rec = {"balance_usd": round(float(balance_usd), 4),
           "purchase_usd": round(float(purchase_usd if purchase_usd is not None else prev.get("purchase_usd") or balance_usd), 4),
           "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "at_ms": int(time.time() * 1000)}
    budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    (budget.BUDGET_DIR / FILE).write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    return rec


def estimate() -> dict | None:
    """Remaining balance = last console reading minus the hub's own spend since that reading."""
    rec = load()
    if not rec:
        return None
    spent = token_totals.opencode_cost_since(int(rec["at_ms"]))
    remaining = max(0.0, rec["balance_usd"] - spent)
    return {**rec, "spent_since_usd": round(spent, 4), "remaining_usd": round(remaining, 4),
            "used_fraction": round(1 - remaining / rec["purchase_usd"], 4) if rec["purchase_usd"] else None}


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("balance_usd", type=float)
    s.add_argument("--purchase", type=float, default=None)
    sub.add_parser("show")
    a = ap.parse_args()
    if a.cmd == "set":
        save(a.balance_usd, a.purchase)
    print(json.dumps(estimate(), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "llm_shell" / "src"))
    main()
