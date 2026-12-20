"""GigaChat remaining tokens per model (GET /api/v1/balance, scope GIGACHAT_API_PERS).

The balance only changes when a model is run, and that is only possible while the owner's `gigachat` gate is open
(owner 2026-10-11: "check it while it is open"). So: measured every cycle while the gate is open, plus ONE final
measurement right after it closes to capture the end of the session; otherwise the last measurement is shown.
The first measurement is kept as the baseline so consumption since then is visible (the API reports remaining
tokens only, not the package size).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import gigachat_balance_probe as probe
from aorus_llm import budget, gates

FILE = "gigachat_balance.json"
# provider id in the ledger -> the usage group names the balance API returns
GROUPS = {"gigachat": "GigaChat-Max", "gigachat_ultra": "GigaChat-Ultra"}


def collect() -> dict:
    path = budget.BUDGET_DIR / FILE
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    open_now = gates.is_open("gigachat")
    if not open_now and not state.get("measured_while_open"):
        return {"skipped": "gate closed", "last": state.get("at")}
    t = probe.token()
    status, body = probe.req(probe.BASES[0] + "/balance", headers={"Authorization": "Bearer " + t, "Accept": "application/json"})
    if status != 200:
        raise RuntimeError(f"balance {status}")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = {r["usage"]: int(r["value"]) for r in json.loads(body)["balance"]}
    first = state.get("first") or {"at": now, "balances": cur}
    # while open the next cycle must measure again; after the final post-close read nothing more is needed
    state = {"at": now, "balances": cur, "first": first, "measured_while_open": open_now}
    budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "models": len(cur), "final": not open_now}
