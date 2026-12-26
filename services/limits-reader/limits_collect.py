"""Feed real plan limits into the aorus_llm budget ledger.

claude  -> the claude CLI's own get_usage (5h + weekly), see claude_usage_probe.py
cursor  -> Cursor dashboard Connect-RPC (monthly; api and auto pools), see cursor_usage_probe.py
codex   -> Codex app-server account/rateLimits/read for each CODEX_HOME; session logs are fallback

Both methods are taken from md2it/ai-limits (MIT). Each source is independent: one failing never
blocks the other, and nothing here prints or stores a credential.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "packages" / "llm_shell" / "src"))

from aorus_llm import budget  # noqa: E402

import claude_usage_probe  # noqa: E402
import cursor_usage_probe  # noqa: E402
import minimax_usage_probe  # noqa: E402
import token_totals  # noqa: E402
import gigachat_balance  # noqa: E402
import codex_usage_probe  # noqa: E402
import kimi_usage  # noqa: E402


def _record_collector_status(provider: str, *, ok: bool, code: str = "", detail: str = "") -> None:
    """Expose why a gauge is stale without storing the provider's raw response."""
    path = budget.BUDGET_DIR / "collector_status.json"
    try:
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        current = {}
    providers = current.get("providers") if isinstance(current.get("providers"), dict) else {}
    providers[provider] = {"ok": bool(ok), "code": str(code)[:80], "detail": str(detail)[:160],
                           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"providers": providers}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def collect_claude() -> list[dict]:
    resp = claude_usage_probe.claude_usage()["response"]
    rl = resp.get("rate_limits") or {}
    if not rl and resp.get("rate_limits_available") is False:
        # The CLI is logged out (`claude auth status` -> loggedIn:false): it answers "success" with no limits. Returning an
        # empty list hid this for days (2026-11-01..04: the Claude gauge froze at the last reading). Make it loud instead.
        raise RuntimeError("claude CLI is not logged in (rate_limits_available=false): run `claude auth login`")
    out = []
    for key, minutes in (("five_hour", 300), ("seven_day", 10080)):
        w = rl.get(key)
        if w and w.get("utilization") is not None:
            out.append(budget.record_observation("claude", float(w["utilization"]) / 100, minutes,
                                                 w.get("resets_at"), "claude-cli get_usage"))
    return out


def _usd(v) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _write_cursor_spend(spend, cycle_end, included_pct=None) -> None:
    """Cursor's on-demand spend cap in USD (live money, beyond the included plan) -> `<hub root>/cursor_spend.json`.

    The hub (cursor_spend.py) blocks the cursor executor when the cap is used up. Two caps exist: the user's own (individual*) and the team's
    pool (pooled*); whichever is exhausted first stops the money, so the figure the guard uses is the tighter of the two remainders."""
    if not isinstance(spend, dict):
        return
    root = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
    ind_lim, ind_rem = _usd(spend.get("individualLimit")), _usd(spend.get("individualRemaining"))
    pool_lim, pool_rem, pool_used = _usd(spend.get("pooledLimit")), _usd(spend.get("pooledRemaining")), _usd(spend.get("pooledUsed"))
    caps = [(lim, rem) for lim, rem in ((ind_lim, ind_rem), (pool_lim, pool_rem)) if lim is not None and rem is not None and lim > 0]
    if not caps:
        return
    lim, rem = min(caps, key=lambda c: c[1])          # the cap that runs out first
    used = round(lim - rem, 2)
    # Owner 2026-11-24: block as soon as the included weekly budget hits 100% and money starts to flow, not when the dollar cap is gone.
    # The "own" figure decides (individualLimit); the team pool's used amount only counts when no personal figure exists, since other
    # members' spending is not ours to stop.
    own_used = round(ind_lim - ind_rem, 2) if ind_lim is not None and ind_rem is not None else (pool_used or 0.0)
    if rem <= 0:
        reason = "cap_reached"
    elif own_used > 0:
        reason = "money_spent"
    elif included_pct is not None and included_pct >= 99.9:
        reason = "included_used_up"
    else:
        reason = ""
    rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "cycle_end": str(cycle_end or ""),
           "limit_usd": lim, "remaining_usd": rem, "used_usd": used, "exhausted": bool(reason), "reason": reason, "included_percent": included_pct,
           "individual": {"limit": ind_lim, "remaining": ind_rem}, "pooled": {"limit": pool_lim, "remaining": pool_rem, "used": pool_used},
           "limit_type": spend.get("limitType")}
    try:
        tmp = root / "cursor_spend.json.tmp"
        tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        tmp.replace(root / "cursor_spend.json")
    except OSError:
        pass                                            # a failed write must not hide the percent readings


def collect_cursor() -> list[dict]:
    u = cursor_usage_probe.call("GetCurrentPeriodUsage")
    pu = u.get("planUsage") or {}
    # Plans differ: older ones report apiPercentUsed separately, the 2026-11 Premium plan only totalPercentUsed (shared by named and Auto).
    auto = float(pu.get("autoPercentUsed") or 0)
    api = float(pu.get("apiPercentUsed") if pu.get("apiPercentUsed") is not None else (pu.get("totalPercentUsed") or 0))
    end, start = u.get("billingCycleEnd"), u.get("billingCycleStart")
    resets = datetime.fromtimestamp(int(end) / 1000, timezone.utc).isoformat(timespec="seconds") if end else None
    # the window is the real period length (weekly on the 2026-11 plan, monthly before), not a hardcoded month
    minutes = round((int(end) - int(start)) / 60000) if end and start else 43200
    # TWO pools (2026-10-13: named 96-97% with "You've hit your usage limit" while Auto was at 6%): the ladder's standard/premium rungs
    # draw from the named-model API pool ("cursor"), composer and Auto from the other ("cursor_auto"); each is reported on its own
    shared = pu.get("apiPercentUsed") is None   # one total figure: named and Auto draw from the SAME pool, say so
    _write_cursor_spend(u.get("spendLimitUsage"), end, _usd(pu.get("totalPercentUsed")) if pu.get("totalPercentUsed") is not None else api)
    return [budget.record_observation("cursor", api / 100, minutes, resets,
                                      f"cursor shared included pool (API+Auto, one total) {api:.1f}%" if shared else f"cursor named-model (API) pool {api:.1f}%"),
            budget.record_observation("cursor_auto", auto / 100, minutes, resets,
                                      f"cursor shared included pool (API+Auto, one total) {auto:.1f}%" if shared else f"cursor Auto/Composer pool {auto:.1f}%")]


def collect_minimax() -> list[dict]:
    """Provider id stays `opencode` (that is the CLI through which MiniMax is used); `general` = the text models."""
    _, body = minimax_usage_probe.get(minimax_usage_probe.CANDIDATES[0])
    if not isinstance(body, dict) or (body.get("base_resp") or {}).get("status_code") not in (0, None):
        raise RuntimeError("minimax remains: unexpected response")
    row = next((m for m in body.get("model_remains", []) if m.get("model_name") == "general"), None)
    if not row:
        raise RuntimeError("minimax remains: no 'general' row")
    out = []
    # NB: current_*_total_count stay 0 even for a live Token Plan; the *_remaining_percent fields are the real reading
    # (verified 2026-10-13 against the console: Plus plan, 5h 0% / weekly 0% used, API said 99%). Do not treat 0/0 as 'no plan'.
    for key, end, minutes in (("current_interval_remaining_percent", row.get("end_time"), 300),
                              ("current_weekly_remaining_percent", row.get("weekly_end_time"), 10080)):
        if row.get(key) is None:
            continue
        resets = datetime.fromtimestamp(int(end) / 1000, timezone.utc).isoformat(timespec="seconds") if end else None
        out.append(budget.record_observation("opencode", (100 - float(row[key])) / 100, minutes, resets, "minimax token_plan/remains"))
    return out


FREE_DAILY_CAP = 50          # OpenRouter free models: 50 requests/day while fewer than 10 credits were ever bought, 1000 from 10 (limits page, 2026-10-13)
PURCHASED_DAILY_CAP = 1000


def collect_openrouter() -> list[dict]:
    """Requests in the last 24 h (exact, from OpenCode's own database) against the daily cap; a non-zero cost is flagged loudly."""
    import json
    import time
    import urllib.request
    from aorus_llm import secrets
    key = secrets.resolve("secret://llm/openrouter/api-key")
    req = urllib.request.Request("https://openrouter.ai/api/v1/auth/key", headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=20) as r:
        info = (json.loads(r.read()) or {}).get("data", {})
    # the daily ceiling depends on ALL-TIME CREDITS PURCHASED, not on is_free_tier: 50/day below 9 credits, 1000/day from 9 (the page counts one credit early to
    # absorb rounding and top-up fees; openrouter.ai/docs/api-reference/limits, read 2026-10-15)
    bought = 0.0
    try:
        creq = urllib.request.Request("https://openrouter.ai/api/v1/credits", headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(creq, timeout=20) as r2:
            bought = float(((json.loads(r2.read()) or {}).get("data") or {}).get("total_credits") or 0)
    except Exception:  # noqa: BLE001 - without the figure the old is_free_tier answer still decides
        pass
    cap = PURCHASED_DAILY_CAP if (bought >= 9 or not info.get("is_free_tier", True)) else FREE_DAILY_CAP
    since_ms = int((time.time() - 86400) * 1000)
    n, cost = token_totals.opencode_requests_since("openrouter", since_ms)
    dn, dcost = token_totals.direct_requests_since("openrouter", since_ms)        # answer-only jobs bypass the CLI (direct.py)
    n, cost = n + dn, cost + dcost
    note = f"openrouter {n}/{cap} requests in 24 h" + (f" COST ${cost:.4f}: A PAID MODEL WAS USED" if cost > 0 else "")
    return [budget.record_observation("openrouter", min(1.0, n / cap), 1440, None, note)]


def collect_codex_accounts(key: str):
    """Poll one account through its own Codex home, with timestamp-safe log fallback."""
    def run() -> list[dict]:
        from aorus_llm import collectors
        # The ledger is durable across collector processes. A log discovered on
        # a later poll must still be newer than the most recent void.
        void_at = next((e["at"] for e in reversed(budget.events(key))
                        if e["type"] == "observation_void"), None)
        try:
            response, observed_at = codex_usage_probe.read(key)
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            code = getattr(exc, "code", "TIMEOUT" if isinstance(exc, TimeoutError) else "USAGE_READ_FAILED")
            _record_collector_status(key, ok=False, code=code, detail=str(exc))
            obs = collectors.collect_codex(key, newer_than=void_at)
            return [obs] if obs else []
        try:
            windows = codex_usage_probe.windows(response)
        except ValueError:
            # A partial newer response must not combine with an older window
            # and qualify the account for surplus. The log fallback starts a
            # new observation epoch after this void.
            void = budget.record_void(key, "incomplete Codex app-server quota snapshot")
            obs = collectors.collect_codex(key, newer_than=void["at"])
            return [obs] if obs else []
        _record_collector_status(key, ok=True)
        if {minutes for minutes, _, _ in windows} != {300, 10080}:
            # A valid weekly-only response supersedes the whole prior snapshot.
            # Otherwise an earlier 5h reading could pair with this new weekly
            # reading and incorrectly qualify the account for surplus.
            budget.record_void(key, "Codex app-server quota snapshot omitted 5h window")
        return [budget.record_observation(key, used, minutes, reset,
                                          "codex app-server rateLimits/read", observed_at=observed_at)
                for minutes, used, reset in windows]
    return run


def collect_rdc() -> list[dict]:
    import rdc_usage
    rdc_usage.fetch_live()   # the vendor's own usage API with the device credential; on failure the last reading stays
    obs = rdc_usage.observation()
    return [obs] if obs else []


def collect_cycles(ledger: Path | None = None) -> dict:
    """Providers without a limit (a remote Qwen, local models) are shown as a bar of CYCLE tokens that starts over when it is full (owner 2026-10-13):
    the cumulative token count lives in budget/cycle_tokens.json, written here, read by the dashboard."""
    import json
    import os
    totals = token_totals.opencode_tokens_by_provider()
    root = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
    path = ledger or (root / "direct_usage.jsonl")
    try:
        sys.path.insert(0, str(HERE.parent / "aiye-local-executor"))
        import direct_usage
        direct_usage.backfill(path.parent)
    except Exception:  # noqa: BLE001 — receipt backfill must not block the cycle bar
        pass
    mai = token_totals.direct_tokens_by_agent(path).get("mai", 0)
    out = {"tyumgu": int(totals.get("tyumgu", 0)), "qwen_mai": int(mai), "ollama": int(token_totals.local_tokens(root))}
    for gp in ("gemini", "gemini_2", "gemini_web", "agy"):   # Google providers without a published limit: same 100M cycle bar, counted from the hub ledger (all time)
        out[gp] = sum(int(e.get("tokens") or 0) for e in budget.events(gp, datetime(2020, 1, 1, tzinfo=timezone.utc)) if e.get("type") == "usage")
    for gp in ("deepseek_web", "qwen_web", "zai_web"):   # web chats without a published limit: same 100M cycle bar, counted from the hub ledger (all time)
        out[gp] = sum(int(e.get("tokens") or 0) for e in budget.events(gp, datetime(2020, 1, 1, tzinfo=timezone.utc)) if e.get("type") == "usage")
    path = budget.BUDGET_DIR / "cycle_tokens.json"
    prev = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for k, v in out.items():
        out[k] = max(v, int((prev.get(k) or 0)))      # a count never goes backwards when a log is trimmed
    budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**out, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}), encoding="utf-8")
    return {k: v for k, v in out.items()}


def collect_all(providers: list[str] | set[str] | None = None) -> dict:
    result: dict = {}
    wanted = None if providers is None else set(providers)
    for name, fn in (("claude", collect_claude), ("codex", collect_codex_accounts("codex")), ("codex2", collect_codex_accounts("codex2")), ("cursor", collect_cursor), ("opencode", collect_minimax), ("opencode_kimi", kimi_usage.collect), ("openrouter", collect_openrouter), ("rdc", collect_rdc), ("gigachat", gigachat_balance.collect)):
        if wanted is not None and name not in wanted:
            continue
        try:
            got = fn()
            result[name] = got if isinstance(got, dict) else [{"window": e["window"], "used": e["used_fraction"]} for e in got]
        except Exception as exc:  # noqa: BLE001 — one source failing must not block the other
            result[name] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    try:
        result["cycles"] = collect_cycles()
    except Exception as exc:  # noqa: BLE001
        result["cycles"] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    try:  # exact token totals for CLIs that do not print usage (cursor, opencode); read by the dashboard
        tt = token_totals.collect(budget.BUDGET_DIR / "token_totals.json")
        result["token_totals"] = {k: ("error" if "error" in v else "ok") for k, v in tt.items() if k != "at"}
    except Exception as exc:  # noqa: BLE001
        result["token_totals"] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return result


if __name__ == "__main__":
    import json
    print(json.dumps(collect_all(), indent=1))
