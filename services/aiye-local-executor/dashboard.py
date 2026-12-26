"""Hub dashboard: one no-scroll page (made for 2560x1440, scales to any size) over data the hub already has.

Derived view only: it reads the job folders, the budget ledger and the job statistics and invents nothing.
`data(root)` builds the JSON; `serve(root)` serves it on 127.0.0.1 (the supervisor runs it in a thread, so there is
no extra process or window); `snapshot(root, path)` writes a self-contained HTML with the data embedded.
"""

from __future__ import annotations

import contextlib
import json
import statistics
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import alarm
import alarmist
import bugreports
import provider_cooldown
import auth_registry
import owner_queue
import tasks_store
import job_card
import json_cache
import jobstats
import models_check
import rework
import reachability
import pin
import block
import plans_view
import repair_review
import nisaba_control
import thoth_freshness
import top_gate
import dupgate
import loop_results
import sleepwalk
import chrome_memory_limit_bridge
import tyumgu_queue
import web_order
# Same path executor.py adds: imported on its own (tests, the snapshot CLI) dashboard could not find aorus_llm.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "llm_shell" / "src"))
from aorus_llm import budget, gates  # noqa: E402

PORT = int(os.environ.get("AIYE_DASHBOARD_PORT", "8765"))
HORIZON_HOURS = 24
MAX_LINES = 40
AGENTS = ("claude", "codex", "codex2", "cursor", "opencode", "kimi", "gemini", "openrouter", "tyumgu", "anthropic", "mai", "local", "gemini_web", "deepseek_web", "qwen_web", "zai_web", "agy")
TOKEN_PROVIDERS = ("claude", "codex", "codex2", "cursor", "opencode", "opencode_kimi", "gemini", "gemini_2", "openrouter", "gigachat", "gigachat_ultra", "tyumgu", "anthropic_api", "mai", "gemini_web", "deepseek_web", "qwen_web", "zai_web", "gemini_tabs", "agy")
NAMES = {"claude": "Claude (Team)", "codex": "Codex", "codex2": "Кодекс 2 (Pro)", "openrouter": "OpenRouter free (тир 4)", "rdc": "RDC · Remote Desktop Commander (вызовы)", "cursor": "Cursor Pro+", "cursor_auto": "Cursor · Auto/Composer", "opencode": "OpenCode MiniMax", "opencode_kimi": "OpenCode Kimi", "kimi": "Kimi Code", "gemini": "Gemini CLI · ключ 1", "gemini_2": "Gemini CLI · ключ 2", "gemini_web": "Gemini WEB (chat_dom)", "deepseek_web": "DeepSeek WEB (chat_dom)", "qwen_web": "Qwen WEB (chat_dom)", "zai_web": "Z.ai WEB (chat_dom)", "gemini_tabs": "Gemini WEB · вкладки", "agy": "Antigravity CLI (Helium)",
         "anthropic_api": "Anthropic API", "tyumgu": "Qwen ТюмГУ", "qwen_mai": "Qwen МАИ", "ollama": "Local LLM (локальная)", "gigachat": "GigaChat Max", "gigachat_ultra": "GigaChat Ultra"}
# why a provider shows no figure: what the dashboard can honestly say
GIGACHAT_GROUPS = {"gigachat": "GigaChat-Max", "gigachat_ultra": "GigaChat-Ultra"}  # names in the balance API
NO_DATA = {
    "gemini": "Gemini CLI, бесплатный ключ AI Studio (GEMINI_API_KEY): окна квоты Google не публикует, лимит на проект; токены и запросы считает хаб по статистике CLI (`stats.models`), здоровье ключа - по последнему запросу",
    "gemini_2": "Gemini CLI, второй ключ (GEMINI_API_KEY_2, другой аккаунт = своя бесплатная квота): запасной канал, подхватывает запрос, когда ключ 1 упёрся в квоту; расход появится после первого запроса через него",
    "gemini_web": "Gemini в браузере (HYDRA chat_dom): бесплатный, только текстовые ответы (классификация, анализ, ревью), лимит Google не публикует; токены считает хаб",
    "deepseek_web": "DeepSeek в браузере (HYDRA chat_dom): бесплатный, только текстовые ответы (классификация, анализ, ревью), лимит не публикуется; вызывается только явным --agent; токены считает хаб (оценка)",
    "qwen_web": "Qwen в браузере (HYDRA chat_dom): бесплатный, только текстовые ответы (классификация, анализ, ревью), лимит не публикуется; вызывается только явным --agent; токены считает хаб (оценка)",
    "zai_web": "Z.ai (GLM) в браузере (HYDRA chat_dom): бесплатный, только текстовые ответы; сайт иногда показывает капчу (решает человек); по квоте сайта (Free) обычный чат без лимита, Agent Mode 8 в сутки (хаб его не использует), свой потолок хаба 80 в сутки; только явным --agent; токены считает хаб (оценка)",
    "tyumgu": "модель на сервере вуза (не наша): общая очередь, лимит не публикуется",
    "qwen_mai": "институтский LiteLLM (не наш): лимит не публикуется; токены из direct_usage.jsonl",
    "ollama": "локальная модель на этой машине (llama-server, Qwen4-35B-A3B): токены считает хаб по квитанциям задач; лимитов нет, ограничение - память; гейт закрыт, пока не докупим RAM",
    "gigachat": "баланс ещё не измерен: читается при открытом гейте",
    "gigachat_ultra": "баланс ещё не измерен: читается при открытом гейте",
    "anthropic_api": "расход ещё не было: ключ есть, ждём первых задач (агент anthropic)",
    "opencode_kimi": "подписка Kimi Pro (месяц, куплена 2026-11-02): точные окна лимитов не опубликованы; расход считаем с первых задач, остаток - по факту (Kimi отвечает про свои лимиты) или замером на сайте",
    "agy": "Antigravity CLI (подписка Google AI Pro, OAuth ~/.gemini/oauth_creds.json): только Gemini Helium любого уровня, остальные модели превращаются в Helium (owner 2026-12-25), окна квоты Google не публикует; токены и запросы хаб ведёт по direct_usage.jsonl, здоровье - по agy_status.json",
}
CYCLE_TOKENS = 100_000_000        # providers with no limit: a bar of this many tokens that starts over when full (owner 2026-10-13)
CYCLE_PROVIDERS = ("tyumgu", "qwen_mai", "ollama", "gemini", "gemini_2", "gemini_web", "deepseek_web", "qwen_web", "zai_web", "agy")
LIMIT_NAMES = {"cursor": "Cursor · именные модели (API)", "cursor_auto": "Cursor · Auto / Composer", "cursor_spend": "Cursor · расходы $"}   # the two pools of one plan, shown as two rows, plus the dollar cap beyond them
LIMIT_ORDER = ("claude", "codex", "codex2", "cursor", "cursor_auto", "cursor_spend", "opencode", "opencode_kimi", "gemini", "gemini_2", "gemini_web", "deepseek_web", "qwen_web", "zai_web", "agy", "openrouter", "anthropic_api", "gigachat", "gigachat_ultra", "tyumgu", "qwen_mai", "ollama", "rdc")  # rdc is last on purpose: it counts tool calls, not generated tokens (owner 2026-10-15)
WINDOW_LABEL = {300: "5 ч", 1440: "сутки", 10080: "неделя", 43200: "месяц"}
DONE = ("SUCCEEDED",)
BAD = ("FAILED", "TIMED_OUT", "INTERRUPTED")


def _read(path: Path) -> dict[str, Any]:
    try:
        return json_cache.read(path)   # PowerShell writers (ewb-panels.json) put a BOM in front
    except (OSError, ValueError):
        return {}


def _ts(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _jobs(root: Path, since: datetime) -> list[dict[str, Any]]:
    out = []
    for folder in sorted((root / "jobs").glob("jx-*")):
        spec, status = _read(folder / "spec.json"), _read(folder / "status.json")
        if not spec or not status:
            continue
        created = _ts(spec.get("created_at"))
        state = status.get("state", "?")
        if created and created < since and state not in ("QUEUED", "RUNNING"):
            continue
        receipt = _read(folder / "receipt.json")
        out.append({
            "id": spec["job_id"], "agent": spec["agent"], "model": spec.get("model") or "(cli default)",
            "tier": spec.get("model_tier"), "role": spec.get("role") or "?", "kind": spec.get("kind"),
            "ticket": spec.get("ticket"), "ticket_source": spec.get("ticket_source"), "client": spec.get("client") or "?", "fix_for": spec.get("fix_for"),
            "state": state, "created": spec.get("created_at"), "started": status.get("started_at"),
            "ended": receipt.get("ended_at"), "max_seconds": spec.get("max_seconds"), "after": spec.get("after"),
            "parent": spec.get("parent"), "experiment": bool(spec.get("experiment")), "advice": len(spec.get("advice") or []),
            "quality": receipt.get("quality"), "evidence": (receipt.get("outcome") or {}).get("evidence"), "purpose": (spec.get("purpose") or "")[:90],
            "turns_used": receipt.get("turns_used"),
            "max_turns": receipt.get("max_turns") if receipt.get("max_turns") is not None else spec.get("max_turns"),
            "loop_suspect": bool(receipt.get("loop_suspect")),
        })
    return out


# Load chart: one non-scrolling strip with a piecewise time scale - the last hour in detail, then 5 hours, then the week.
# (seconds per bucket, buckets, share of the width); drawn oldest on the left.
LOAD_SEGMENTS = (("неделя", 3600, 163, 0.30), ("5 часов", 300, 48, 0.30), ("час", 60, 60, 0.40))


def load_series(root: Path, now: datetime | None = None) -> dict[str, Any]:
    """Average number of jobs running per bucket and agent, from the jobs' own start/end times (exact, not sampled)."""
    now = now or datetime.now(timezone.utc)
    spans: list[tuple[float, float, str]] = []
    week_start = now - timedelta(days=7)
    for folder in (root / "jobs").glob("jx-*"):
        st = folder / "status.json"
        try:
            if st.stat().st_mtime < week_start.timestamp():
                continue
        except OSError:
            continue
        status, spec = _read(st), _read(folder / "spec.json")
        start = _ts(status.get("started_at"))
        if not start or not spec.get("agent"):
            continue
        end = _ts(_read(folder / "receipt.json").get("ended_at")) or (now if status.get("state") == "RUNNING" else _ts(status.get("updated_at")))
        if end and end > start:
            spans.append((start.timestamp(), end.timestamp(), spec["agent"]))
    t_now = now.timestamp()
    horizon = [(label, bucket, n, share) for label, bucket, n, share in LOAD_SEGMENTS]
    # segment k covers the interval that ends where the next (finer) segment begins
    edge = t_now
    segs = []
    for label, bucket, n, share in reversed(horizon):
        t1, t0 = edge, edge - bucket * n
        rows = {a: [0.0] * n for a in AGENTS}
        for s, e, a in spans:
            if a not in rows or e <= t0 or s >= t1:
                continue
            first, last = max(0, int((max(s, t0) - t0) // bucket)), min(n - 1, int((min(e, t1) - t0 - 1e-9) // bucket))
            for i in range(first, last + 1):
                b0 = t0 + i * bucket
                rows[a][i] += (min(e, b0 + bucket) - max(s, b0)) / bucket
        segs.append({"label": label, "bucket_s": bucket, "n": n, "width": share, "series": {a: [round(v, 2) for v in r] for a, r in rows.items()}})
        edge = t0
    segs.reverse()
    peak = max((sum(seg["series"][a][i] for a in AGENTS) for seg in segs for i in range(seg["n"])), default=0)
    return {"segments": segs, "peak": round(peak, 2)}


def _median_seconds(rows: list[dict[str, Any]]) -> dict[tuple, float]:
    med = {}
    for r in rows:
        if r["n"] >= 2 and r["median_seconds"]:
            med[(r["agent"], r["model"], r["role"])] = float(r["median_seconds"])
    return med


def line_eta(line_key: str, running: list[dict[str, Any]], queued: list[dict[str, Any]],
             med: dict[tuple, float], now: datetime) -> dict[str, Any] | None:
    """Expected seconds until a work line (ticket or '· client') is done (A.7, 2026-11-21): the longest remaining running job
    plus the queued jobs of the line one after another by their median. A job with no history adds nothing and is counted in
    ``unknown``. None when the line has nothing running or queued."""
    def key(j: dict[str, Any]) -> str:
        return j["ticket"] or f"· {j['client']}"
    mine_r = [j for j in running if key(j) == line_key]
    mine_q = [j for j in queued if key(j) == line_key]
    if not mine_r and not mine_q:
        return None
    remaining, unknown = 0.0, 0
    for j in mine_r:
        if j.get("eta"):
            remaining = max(remaining, (_ts(j["eta"]) - now).total_seconds())
        else:
            unknown += 1
    queue_s = 0.0
    for j in mine_q:
        guess = med.get((j["agent"], j["model"], j["role"]))
        if guess:
            queue_s += guess
        else:
            unknown += 1
    total = max(0.0, remaining) + queue_s
    return {"eta_s": int(total), "running": len(mine_r), "queued": len(mine_q), "unknown": unknown,
            "basis": "longest running job left + queued jobs one by one, by medians; no parallelism assumed"}


def _stall(root: Path, job_id: str) -> dict[str, Any]:
    silent = loop_results.silence_seconds(root / "jobs" / job_id)
    return {"silent_s": None if silent is None else int(silent), "stalled": loop_results.is_stalled(silent)}


def _note(p: str, real: dict[str, Any] | None, span: str, jobs: int) -> str:
    """Small line under a token total: what the number is made of."""
    if real and span in real:
        r = real[span]
        bits = [f"кэш {r['cache_read'] / 1e6:.1f} млн"] if r.get("cache_read") else []
        if r.get("cost_usd"):
            bits.append(f"${r['cost_usd']:.2f}")
        return " · ".join(bits) or "данные провайдера"
    if p == "claude":
        return "вся работа Claude Code, включая интерактивную"
    return f"{jobs} зап. хаба" if jobs else "нет учёта"


HUB_BACKLOG = Path(__file__).resolve().parents[2] / "backlogs" / "llm-hub.md"
_FORECAST: dict[str, Any] = {"at": 0.0, "value": None}


def hub_forecast(records: list[dict[str, Any]], stats: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The hub backlog's project forecast for the header note (cached 5 min; the file is rough-counted, see rework.count_open_items)."""
    if time.time() - _FORECAST["at"] < 300:
        return _FORECAST["value"]
    value = None
    with contextlib.suppress(Exception):
        n = rework.count_open_items(HUB_BACKLOG.read_text(encoding="utf-8", errors="replace"))
        f = rework.project_forecast(records, stats, n)
        value = {"items": n, "hours": f["hours"], "first_pass": f["first_pass"]["p"]}
    _FORECAST.update(at=time.time(), value=value)
    return value


def data(root: Path) -> dict[str, Any]:
    with json_cache.snapshot():      # the blocks below read the same job files: look at each one once
        return _data(root)


def _data(root: Path) -> dict[str, Any]:
    import executor  # lazy: executor imports this dashboard module
    shares = executor.share_state(root, executor.json_read(executor.ROUTING_RULES))
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=HORIZON_HOURS)
    jobs = _jobs(root, since)
    records = jobstats.load_records(root)
    stats = jobstats.summarize(records, include_experiments=False)
    med = _median_seconds(stats)

    # work lines: the ticket, else (no ticket given) a bucket named after the submitting client
    def line_of(j: dict[str, Any]) -> str:
        return j["ticket"] or f"· {j['client']}"
    recent: dict[str, datetime] = {}
    purpose: dict[str, str] = {}
    for j in sorted(jobs, key=lambda x: x["created"] or ""):
        k, t = line_of(j), _ts(j["created"]) or since
        recent[k] = max(recent.get(k, since), t)
        if j["purpose"]:
            purpose[k] = j["purpose"]
    ordered = sorted(recent, key=lambda k: (k.startswith("· "), -recent[k].timestamp()))[:MAX_LINES]
    lines = [{"key": k, "ticket": not k.startswith("· "), "client": k[2:] if k.startswith("· ") else None,
              "purpose": purpose.get(k, "")} for k in ordered]
    keys = [l["key"] for l in lines]
    matrix: dict[str, dict[str, dict[str, int]]] = {a: {k: {"run": 0, "queue": 0, "ok": 0, "bad": 0} for k in keys} for a in AGENTS}
    for j in jobs:
        l = line_of(j)
        if l in matrix.get(j["agent"], {}):
            bucket = ("run" if j["state"] == "RUNNING" else "queue" if j["state"] == "QUEUED"
                      else "ok" if j["state"] in DONE else "bad" if j["state"] in BAD else None)
            if bucket:  # CANCELLED is not an outcome of the line, so it is left out of the cells
                matrix[j["agent"]][l][bucket] += 1
    running, queued = [], []
    for j in jobs:
        if j["state"] == "RUNNING":
            st = _ts(j["started"]) or now
            guess = med.get((j["agent"], j["model"], j["role"]))
            deadline = st + timedelta(seconds=j["max_seconds"] or 3600)
            eta = st + timedelta(seconds=guess) if guess else None
            running.append({**j, "elapsed_s": int((now - st).total_seconds()), "eta": eta.isoformat() if eta else None,
                            "eta_basis": f"median of {guess:.0f}s for this model+role" if guess else "no history: wall-clock limit only",
                            "deadline": deadline.isoformat(), **_stall(root, j["id"])})
        elif j["state"] == "QUEUED":
            queued.append({**j, "wait_s": int((now - (_ts(j["created"]) or now)).total_seconds())})
    for l in lines:
        l["eta"] = line_eta(l["key"], running, queued, med, now)
    running.sort(key=lambda j: j["started"] or "")
    queued.sort(key=lambda j: j["created"] or "")

    # tokens per provider: 24 hourly buckets (oldest first), absolute 24 h and rolling 7 days
    tokens: dict[str, Any] = {}
    real_totals = _read(budget.BUDGET_DIR / "token_totals.json")
    week_ago = now - timedelta(days=7)
    for p in TOKEN_PROVIDERS:
        buckets = [0] * HORIZON_HOURS
        day = week = jobs_day = jobs_week = 0
        for e in budget.events(p, week_ago):
            if e["type"] != "usage":
                continue
            at, n = _ts(e["at"]), int(e.get("tokens") or 0)
            if not at:
                continue
            week += n
            jobs_week += 1
            if at >= since:
                day += n
                jobs_day += 1
                idx = HORIZON_HOURS - 1 - int((now - at).total_seconds() // 3600)
                if 0 <= idx < HORIZON_HOURS:
                    buckets[idx] += n
        if p == "claude":  # transcripts cover hub AND interactive use of the shared plan, so they replace the hub-only sum
            day, week = max(day, budget._extra_tokens(p, since, now)), max(week, budget._extra_tokens(p, week_ago, now))
        real = real_totals.get(p)
        if real and "day" in real:  # exact figures from the provider itself beat the hub ledger (which holds 0 for these CLIs)
            day, week = real["day"]["tokens"], real["week"]["tokens"]
        tokens[p] = {"day": day, "week": week, "jobs_day": jobs_day, "jobs_week": jobs_week, "hourly": buckets,
                     "note_day": _note(p, real, "day", jobs_day), "note_week": _note(p, real, "week", jobs_week),
                     "source": "provider" if real and "day" in real else "ledger"}
        if p in ("gemini_web", "deepseek_web", "qwen_web", "zai_web", "gemini_tabs"):   # the web chat reports no counts: show the input/output split and say it is an estimate (display only)
            import gemini_tabs_usage
            for span, start in (("day", since), ("week", week_ago)):
                s = gemini_tabs_usage.split(root, p, int(start.timestamp() * 1000))
                label = "отправок" if p == "gemini_tabs" else "зап."
                cnt = s["sends"] if p == "gemini_tabs" else s["rows"]
                tokens[p]["note_" + span] = f"{cnt} {label} · ввод {s['input']:,} / вывод {s['output']:,} · оценка".replace(",", " ")

    gate_state = gates.status()
    try:
        import codex_accounts
        codex_state = codex_accounts.status()
    except Exception:  # noqa: BLE001 - the panel must not break because of an account check
        codex_state = {}
    not_ready_auth = {name: str(r.get("auth") or r.get("audit")) for name, r in (_read(root / "provider-readiness.json").get("providers") or {}).items()
                      if r.get("auth") in ("NOT_AUTHENTICATED", "NO_CREDENTIALS", "FAILED_AUTH") or r.get("audit") in ("NOT_AUTHENTICATED", "NO_CREDENTIALS", "FAILED_AUTH")}
    limits = []
    import spendcap
    import cursor_spend
    import gemini_run
    try:  # the spend figure only moves when an Anthropic job runs, so the stored reading looked weeks old; re-add it from the ledger when it is older than 10 min
        _rec = spendcap.status(root).get("anthropic")
        if _rec:
            _upd = _ts(_rec.get("updated_at") or _rec.get("set_at"))
            if not _upd or (now - _upd).total_seconds() > 600:
                spendcap.refresh(root, "anthropic")
    except Exception:  # noqa: BLE001 - the panel must not break on a spend refresh
        pass
    spend = spendcap.status(root).get("anthropic")       # the hub's own estimate of the Anthropic API spend against the owner's trial cap
    collector_status = (_read(budget.BUDGET_DIR / "collector_status.json").get("providers") or {})
    for p in LIMIT_ORDER:
        wins = budget.window_assessments(p, now)
        for w in wins:
            w["window_label"] = WINDOW_LABEL.get(w["window_minutes"], f"{w['window_minutes']} мин")
        if p in CYCLE_PROVIDERS:
            cum = int(_read(budget.BUDGET_DIR / "cycle_tokens.json").get(p) or 0)
            wins = [{"window_minutes": 0, "window_label": "круг", "used_fraction": (cum % CYCLE_TOKENS) / CYCLE_TOKENS, "forecast_fraction": None, "state": "green",
                     "observed_age_minutes": 0, "resets_at": None, "cycle": cum // CYCLE_TOKENS + 1, "cum": cum}]
        name_extra = ""
        if p == "anthropic_api" and spend:
            # no API reads the credit balance with a workspace key (Billing in the Console is the truth), so: the bar is the spend against the hub's cap
            # (the thing that stops the agent), the name carries the estimated rest of the credit (credit minus the hub's own spend)
            frac = min(1.0, float(spend.get("spent_usd") or 0) / max(0.01, float(spend.get("cap_usd") or 10)))
            upd = _ts(spend.get("updated_at") or spend.get("set_at"))
            wins = [{"window_minutes": 0, "window_label": f"${float(spend['cap_usd']):g}", "used_fraction": frac, "forecast_fraction": None,
                     "state": "exhausted" if frac >= budget.exhausted_at("anthropic_api") else "red" if frac >= .85 else "yellow" if frac >= .6 else "green",
                     "reserve": budget.reserve_for("anthropic_api"), "usable": budget.exhausted_at("anthropic_api"),
                     "observed_age_minutes": int((now - upd).total_seconds() // 60) if upd else 0, "resets_at": spend.get("credit_expires_at")}]
            _exp = _ts(spend.get("credit_expires_at"))
            if spend.get("credit_usd") and _exp and _exp < now:  # the Billing credit has burned off: an "estimated rest" would be a false number
                name_extra = f" · кредит истёк {_exp.date().isoformat()}"
            elif spend.get("credit_usd"):
                name_extra = f" · ост. ≈ ${max(0.0, float(spend['credit_usd']) - float(spend.get('total_spent_usd') or spend.get('spent_usd') or 0)):.1f} из ${float(spend['credit_usd']):g}"
        spend_row = None
        if p == "cursor_spend":
            # live money beyond the included plan: the bar is the tighter of Cursor's own / team dollar caps; at 100% the hub blocks cursor (cursor_spend.py)
            spend_row = cursor_spend.status(root)
            if not spend_row:
                continue                      # the plan reports no dollar cap: no row, nothing to guard
            frac = min(1.0, max(0.0, float(spend_row.get("used_usd") or 0) / max(0.01, float(spend_row["limit_usd"]))))
            wins = [{"window_minutes": 0, "window_label": f"${spend_row['limit_usd']:g}", "used_fraction": frac, "forecast_fraction": None,
                     "state": "exhausted" if spend_row["exhausted"] else "red" if frac >= .85 else "yellow" if frac >= .6 else "green",
                     "reserve": 0, "usable": 1.0, "observed_age_minutes": int((spend_row["age_s"] or 0) // 60),
                     "resets_at": None, "money": f"${spend_row['used_usd']:g} из ${spend_row['limit_usd']:g}" + (" · план 100%" if spend_row.get("reason") == "included_used_up" else ""),
                     "source": "Cursor GetCurrentPeriodUsage.spendLimitUsage: личный и командный лимит, берётся меньший остаток"}]
        if p == "rdc":
            rdc_rec =_read(budget.BUDGET_DIR / "rdc_usage.json")
            if rdc_rec.get("plan") == "pro":  # paid plan: no monthly cap, so no percentage and no staleness - the panel says "безлимит"
                wins = [{"window_minutes": 0, "window_label": "безлимит", "used_fraction": 0.0, "forecast_fraction": None, "state": "green",
                         "observed_age_minutes": 0, "resets_at": None, "unlimited": True, "reserve": 0, "usable": 1,
                         "source": f"RDC Pro, без лимита; {rdc_rec.get('used')} вызовов к {str(rdc_rec.get('at'))[:10]}"}]
        g = gate_state.get(p)
        bal = None
        group = GIGACHAT_GROUPS.get(p)
        gb = _read(budget.BUDGET_DIR / "gigachat_balance.json") if group else {}
        if gb.get("balances", {}).get(group) is not None:
            first = gb["first"]["balances"].get(group)
            bal = {"remaining": gb["balances"][group], "first": first, "at": gb["at"], "first_at": gb["first"]["at"],
                   "consumed": None if first is None else max(0, first - gb["balances"][group])}
        health = reachability.health(root, p)
        if p in gemini_run.LEDGER_PROVIDERS:
            health += gemini_run.health(root, p)          # missing key / "location is not supported" / quota spent, from the wrapper's status file
        if p in not_ready_auth:
            health.append({"code": "no_auth", "text": "нет входа", "detail": "provider-readiness: " + not_ready_auth[p]})
        if p in ("codex", "codex2") and codex_state.get("same_account"):
            health.append({"code": "same_account", "text": "тот же аккаунт, что у " + ("Codex 2" if p == "codex" else "Codex"),
                           "detail": "Codex и Codex 2 вошли под одним ChatGPT-аккаунтом: цифры лимитов дублируются, один аккаунт расходуется дважды"})
        collector = collector_status.get(p) if isinstance(collector_status.get(p), dict) else None
        if collector and collector.get("ok") is False and collector.get("code") == "AUTH_EXPIRED":
            health.append({"code": "limit_auth_expired", "text": "вход истёк",
                           "detail": "Codex не может обновить остаток: заново войдите в этот профиль ChatGPT"})
        label = LIMIT_NAMES.get(p, NAMES.get(p, p))
        plan = (codex_state.get("codex2") or {}).get("plan") if p == "codex2" else None
        if plan:          # the plan is read from the sign-in itself: an upgrade renames the row without a code change
            label = "Кодекс 2 (%s)" % {"plus": "Plus", "prolite": "Pro", "pro": "Pro"}.get(plan, plan)
        limits.append({"health": health, "balance": bal, "provider": p, "name": label + name_extra, "windows": wins,
                       "gate": None if g is None else ("open" if g["open"] else "closed"), "separate": p == "rdc",
                       "note": None if (wins and p not in CYCLE_PROVIDERS) else NO_DATA.get(p, "нет данных"),
                       "collector": collector,
                       "queue": tyumgu_queue.stats() if p == "tyumgu" else None,
                       "spend": ({"capped": spend_row["capped"], "released": spend_row["released"], "exhausted": spend_row["exhausted"], "reason": spend_row.get("reason"),
                                  "stale": spend_row["stale"], "remaining_usd": spend_row["remaining_usd"], "individual": spend_row["individual"],
                                  "pooled": spend_row["pooled"]} if spend_row else None)})

    for row in limits:
        if row["provider"] in ("gemini_web", "deepseek_web", "qwen_web", "zai_web"):   # no bar for this provider: say plainly whether it can take work now
            _site = {"gemini_web": "Gemini", "deepseek_web": "DeepSeek", "qwen_web": "Qwen", "zai_web": "Z.ai"}[row["provider"]]
            row["note"] = ("на связи, готов принять задачу · " if not row["health"] else f"не готов (нет связи с браузером {_site}) · ") + NO_DATA[row["provider"]]

    origin: dict[str, dict[str, int]] = {}
    for j in jobs:
        o = origin.setdefault(j["client"], {"jobs": 0, "active": 0, "ticketed": 0})
        o["jobs"] += 1
        o["active"] += j["state"] in ("QUEUED", "RUNNING")
        o["ticketed"] += bool(j["ticket"])

    finished = [j for j in jobs if j["state"] in DONE + BAD + ("CANCELLED",) and j["ended"]]
    finished.sort(key=lambda j: j["ended"], reverse=True)
    recent = []
    for j in finished[:7]:
        a, b = _ts(j["started"]), _ts(j["ended"])
        recent.append({**j, "seconds": int((b - a).total_seconds()) if a and b else None})

    sup = _read(root / "supervisor.json")
    live_source = _read(root / "live_source.json")
    wrong_source = None
    if live_source.get("path") and sup.get("source_root"):
        live_path = str(Path(live_source["path"]).resolve())
        running_root = str(Path(sup["source_root"]).resolve())
        if running_root != live_path:
            wrong_source = {"running_source_root": running_root, "live_source_path": live_path, "branch": live_source.get("branch")}
    top_gate_cap = top_gate.rate_cap("", "", executor.top_gate_population(root, now))
    slots_cfg = executor.slot_config(root)
    load_now = executor.agent_load(root, slots_cfg)
    agent_slots = [executor.agent_load_caption(a, load_now[a]) for a in AGENTS
                   if a in load_now and (load_now[a]["running"] or load_now[a]["queued"] or load_now[a].get("reserved"))]
    return {
        "alarm": alarm.view(root),   # one lamp: «Ц» if any check fires, «ЗСЬ» otherwise (alarm.py, owner 2026-11-26)
        "outside_hub": _read(root / "outside_hub.json"),
        "chat_memory": _read(root / "chat-memory.json"),  # written by thoth.chat_memory (task AIYE-ChatMemory-Watch)
        "ewb_panels": _read(root / "ewb-panels.json"),  # written by scripts/ewb-panels-ensure.ps1 (task AIYE-EWB-Panels-Watchdog)
        "auth_registry": auth_registry.view(root),  # logins/tokens the hub checks by itself (owner 2026-12-14); no UI yet: mock-up awaits the owner's yes
        "provider_cooldown": provider_cooldown.view(root),  # providers resting after their own failure (provider_cooldown.py)
        "alarmist": alarmist.view(root),  # deadlines/money alerts from <root>/alarmist.json (no UI yet: mock-up awaits the owner's yes)
        "bugs": bugreports.view(root),  # bug-report inbox (bugreports.py): counters, last ten, the doctor's own spend line
        "nisaba": nisaba_control.status(),
        "thoth_catalog": thoth_freshness.status(),  # how far Thoth's catalog is behind each Nisaba archive
        "now": now.isoformat(), "horizon_hours": HORIZON_HOURS, "shares": shares,
        "supervisor": {"status": sup.get("status"), "updated": sup.get("updated_at"), "slots_total": executor.displayed_slots_total(slots_cfg), "slots_configured": slots_cfg.get("total", sup.get("slots_configured")), "memory": sup.get("memory"), "gpu": sup.get("gpu"),
                       "active": len(sup.get("active_jobs") or [])},
        "wrong_source": wrong_source,
        "lines": lines, "agents": list(AGENTS), "matrix": matrix, "agent_load": load_now, "agent_slots": agent_slots,
        "running": running, "queued": queued[:10], "queued_total": len(queued), "recent": recent,
        "line_tokens": _line_tokens(root, now),
        "gated_closed": sorted(block.closed_gates()),
        "treasurer": _treasurer(root, now),
        "tokens": tokens, "limits": limits, "names": NAMES, "pin": pin.get(root), "swarm_lane": __import__("swarm_lane").status(root), "pacing": __import__("pacing").status(root), "pinnable": list(AGENTS) + ["cursor_auto"], "ui": ui_version(), "load": load_series(root, now), "repairs": repair_review.view(root), "blocked": block.get(root), "named_blockable": ["cursor"],
        "plans": plans_view.view(root),
        "origin": sorted(({"client": k, **v} for k, v in origin.items()), key=lambda r: -r["jobs"])[:8],
        "outcomes": [{**r, **{"fp": (fp := rework.first_pass(stats, r["agent"], r["model"], r["role"]))["p"], "fp_n": fp["n"], "fp_basis": fp["basis"],
                              "cost_per_accepted": jobstats.cost_per_accepted(stats, r["agent"], r["model"], r["role"])}}
                     for r in sorted(stats, key=lambda r: -r["n"])[:9]],
        "counts": {s: sum(1 for j in jobs if j["state"] == s) for s in ("SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT")},
        "forecast": hub_forecast(records, stats),
        "top_gate": {"mode": top_gate.mode(), "cap_used": top_gate_cap["cap_used"],
                    "max_share": top_gate_cap["max_share"], "population": top_gate_cap["population"],
                    "premium_count": top_gate_cap["premium_count"]},
        "loops": loop_results.view(root),
        "sleepwalk": sleepwalk.view(root),
        "chrome_memory_limit": chrome_memory_limit_bridge.status(),
        "dup_gate": {"mode": dupgate.mode(root), "stopped_24h": dupgate.stopped_count(root)},
        "model_problems": models_check.read_problems(root).get("missing") or [],
        "web_orders": web_order.summary_rows(root),
        "web_order_counts": {s: len(web_order.list_orders(root, s)) for s in web_order.STATUSES},
        "web_order_deferred": sum(bool(o.get("original_job_id")) for o in web_order.list_orders(root)),
        "web_order_expired": sum(bool(o.get("expired_utc")) for o in web_order.list_orders(root)),
    }


def page(embedded: dict[str, Any] | None = None) -> str:
    html = (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    inject = f"window.__DATA__={json.dumps(embedded, ensure_ascii=False)};" if embedded is not None else "window.__DATA__=null;"
    return html.replace("/*__DATA__*/", inject + f"window.__UI__={json.dumps(ui_version())};")


def ui_version() -> str:
    """Hash of the page the server would send now: a kiosk that loaded an older page sees a different value and reloads itself."""
    import hashlib
    return hashlib.sha256((Path(__file__).parent / "dashboard.html").read_bytes()).hexdigest()[:12]


def _apply_gated(names: list[str], only: set[str] | None = None) -> list[str]:
    """A brick closes the owner gate. An explicit release restores its standing open or establishes one if absent.
    Only the requested providers whose state differs are touched."""
    for agent, gate in block.GATED_AGENTS.items():
        if only is not None and agent not in only:
            continue
        want, closed = agent in names, not gates.is_open(gate)
        if want and not closed:
            gates.close_gate(gate, "owner (dashboard brick)")
        elif not want and closed:
            state = gates._load()
            if (state.get(gate) or {}).get("open") is False:
                state.pop(gate)
                gates._save(state)
                gates._log({"event": "reopen", "provider": gate, "actor": "owner (dashboard brick)"})
            if not gates.is_open(gate):
                gates.set_default(gate, True, "owner lifted dashboard stop", "owner (dashboard brick)")
    return sorted(block.closed_gates())


def apply_block(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    """A control-sheet click changes one provider using current state, not a stale whole-panel list."""
    if not isinstance(request, dict):
        raise ValueError("block request must be an object")
    if "agent" in request:
        agent, stopped = request["agent"], request.get("blocked")
        if not isinstance(agent, str) or not isinstance(stopped, bool):
            raise ValueError("agent and boolean blocked are required")
        if (agent.split(":")[0] not in AGENTS + ("cursor_auto",)
                or (":" in agent and not agent.endswith(":named"))):
            raise ValueError("unknown block target")
        names = [n for n in block.get(root)["agents"] if n != agent
                 and not (not stopped and agent.startswith("cursor") and n == "cursor")]
        if stopped and agent not in block.GATED_AGENTS:
            names.append(agent)
        if agent in block.GATED_AGENTS:
            closed = _apply_gated([agent] if stopped else [], only={agent})
        else:
            closed = sorted(block.closed_gates())
        rec = block.set_blocked(root, names, AGENTS, "owner (dashboard)")
    else:
        names = [n for n in (request.get("agents") or []) if isinstance(n, str)]
        rec = block.set_blocked(root, [n for n in names if n not in block.GATED_AGENTS], AGENTS, "owner (dashboard)")
        closed = _apply_gated(names)
    return {**rec, "gated_closed": closed}


def _line_tokens(root: Path, now: datetime) -> dict[str, Any]:
    """Top lines by tokens (day / week); the panel must never break because of this block."""
    try:
        import line_tokens
        return line_tokens.top_lines(root, now)
    except Exception:  # noqa: BLE001
        return {"day": [], "week": []}


def _treasurer(root: Path, now: datetime) -> dict[str, Any]:
    """Harpagon's read-only status block (HUB-TREASURER-001): never runs a tick itself (that is the
    scheduled task's job), and the panel must never break because of this block."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hub-treasurer"))
        import treasurer
        out = treasurer.status(root, now)
    except Exception:  # noqa: BLE001
        out = {"paused": {}, "recent_alerts": [], "human_lines": [], "last_tick": None}
    return {**out, "human_lines": list(out.get("human_lines") or []) + _economy_lines(root)}


def _economy_lines(root: Path) -> list[str]:
    """Owner 2026-12-09: the hub's paid day past 10 M and orders past 1 M show in the same HUMAN pill.
    An order past 1 M is only a warning since owner 2026-12-22 (it waits for the owner only in his own 'hold' mode)."""
    lines: list[str] = []
    try:
        import daily_token_cap
        lines += daily_token_cap.human_lines(root)
    except Exception:  # noqa: BLE001
        pass
    try:
        import order_hold
        lines += order_hold.human_lines(root)
    except Exception:  # noqa: BLE001
        pass
    return lines


def snapshot(root: Path, path: Path) -> Path:
    path.write_text(page(data(root)), encoding="utf-8")
    return path


_SERVER = None
_STOPPED = threading.Event()


def stop() -> None:
    """Free the port (a successor supervisor takes the dashboard over)."""
    _STOPPED.set()
    if _SERVER is not None:
        _SERVER.shutdown()
        _SERVER.server_close()


_snap: dict[str, Any] = {"at": 0.0, "data": None, "busy": False, "busy_since": 0.0, "forced_at": 0.0}
_snap_lock = threading.Lock()
SNAP_REFRESH_DEADLINE = 120.0   # a refresh still "running" after this long is dead (hung read, thread that never started): another may start
# 2026-12-02: with 5 s the kiosk's 10 s poll recomputed data() (every job's files) nonstop, ~0.5 core of the supervisor; the owner agreed the
# panel data may be this old. Keep it so that max_age + one poll (10 s) stays under the page's "связь есть" limit of 45 s (dashboard.html paintLink).
SNAP_MAX_AGE_S = 25.0


def _snap_refresh(root: Path) -> None:
    # forced_at/started use perf_counter: time.monotonic ticks every ~15.6 ms on Windows, so a refresh that began in the same
    # tick as the owner's write compared equal and never cleared the force (one useless recompute per click)
    started = time.perf_counter()
    try:
        fresh = data(root)
        with _snap_lock:
            _snap.update(at=time.monotonic(), data=fresh)
            if _snap.get("forced_at") and _snap["forced_at"] < started:
                _snap["forced_at"] = 0.0           # this snapshot was read after the owner's write: it already shows it
    finally:
        with _snap_lock:
            _snap["busy"] = False


def data_cached(root: Path, max_age: float = SNAP_MAX_AGE_S) -> tuple[dict[str, Any], float]:
    """(data, age in seconds). data() reads every job's files and took 4-7 s per request on 2026-10-15, so requests share ONE snapshot: a stale one
    is served at once while a single background refresh recomputes it; only the very first caller waits. The age travels with the answer so the
    page can tell a live hub from a frozen snapshot."""
    with _snap_lock:
        snap, age = _snap["data"], time.monotonic() - _snap["at"]
        if snap is not None and age < max_age and not _snap.get("forced_at"):
            return snap, age
        now = time.monotonic()
        mine = not _snap["busy"] or now - _snap["busy_since"] > SNAP_REFRESH_DEADLINE
        if mine:
            _snap.update(busy=True, busy_since=now)
        if snap is not None:
            if mine:
                try:
                    threading.Thread(target=_snap_refresh, args=(root,), daemon=True, name="dashboard-snapshot").start()
                except Exception:  # noqa: BLE001  (e.g. "can't start new thread" under resource exhaustion): never leave the flag set
                    _snap["busy"] = False
            return snap, age
    if mine:
        _snap_refresh(root)            # nothing cached yet: this caller computes it
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:  # another caller is computing the first snapshot: wait for it
        with _snap_lock:
            if _snap["data"] is not None:
                return _snap["data"], time.monotonic() - _snap["at"]
        time.sleep(0.2)
    raise TimeoutError("dashboard snapshot not ready")


_OVERLAY: dict[str, tuple[Any, float]] = {}   # key -> (value, expires monotonic): the owner's own writes, laid over the snapshot until it catches up
OVERLAY_TTL_S = 30.0


def overlay_set(**values: Any) -> None:
    """The snapshot is up to one refresh (4-7 s) old, so right after the owner clicks a block/pin the next poll would bring the OLD state back for a few
    seconds (the lock "returned" and vanished again, 2026-11-30). His write is laid over every snapshot served for OVERLAY_TTL_S."""
    now = time.monotonic()
    exp = now + OVERLAY_TTL_S
    for k, v in values.items():
        _OVERLAY[k] = (v, exp)
    with _snap_lock:
        _snap["forced_at"] = time.perf_counter()     # the next poll refreshes at once, so the real state lands well before the overlay expires


def overlay_apply(snap: dict[str, Any]) -> dict[str, Any]:
    now = time.monotonic()
    live = {k: v for k, (v, exp) in list(_OVERLAY.items()) if exp > now}
    for k in [k for k, (_, exp) in list(_OVERLAY.items()) if exp <= now]:
        _OVERLAY.pop(k, None)
    return {**snap, **live} if live else snap


def serve(root: Path, port: int = PORT) -> None:
    alarm.start(root)   # the alarm sampler lives with the live server only (never in tests or snapshots)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:  # silent: the supervisor has no console
            pass

        def do_GET(self) -> None:  # noqa: N802
            try:
                if self.path.startswith("/data.json"):
                    snap, age = data_cached(root)
                    snap = overlay_apply(snap)
                    snap = {**snap, "owner_queue": owner_queue.summary(root, snap)}   # pill «ждут вас N» (the widget reads /owner_queue.json)
                    body, kind = json.dumps({**snap, "age_s": round(age, 1)}, ensure_ascii=False).encode(), "application/json"
                elif self.path.split("?")[0] == "/owner_queue.json":   # the Windows widget "Нужен человек" (owner_queue.py); cards derived from the cached snapshot
                    snap, _age = data_cached(root)
                    body, kind = json.dumps(owner_queue.view(root, snap), ensure_ascii=False).encode(), "application/json"
                elif self.path.split("?")[0] == "/tasks.json":   # owner task list for the widget (tasks_store.py)
                    body, kind = json.dumps(tasks_store.view(root), ensure_ascii=False).encode(), "application/json"
                elif self.path.split("?")[0] == "/watch.json":
                    import watch
                    body, kind = json.dumps(watch.read_latest(root), ensure_ascii=False).encode(), "application/json"
                elif self.path.split("?")[0] == "/api/nisaba/status":
                    body, kind = json.dumps(nisaba_control.status(), ensure_ascii=False).encode(), "application/json"
                elif self.path.split("?")[0] == "/nisaba":
                    body, kind = (Path(__file__).parent / "nisaba.html").read_bytes(), "text/html; charset=utf-8"
                elif self.path.startswith("/bug/") or self.path.startswith("/api/bug?"):
                    served = bugreports.serve_bug(root, self.path, self.headers.get("Accept", ""))
                    if served is None:
                        self.send_error(404)
                        return
                    body, kind = served
                elif self.path.startswith("/api/job?id="):
                    body, kind = json.dumps(job_card.card(root, self.path.split("=", 1)[1][:40]), ensure_ascii=False).encode(), "application/json"
                elif self.path.split("?")[0] in ("/", "/index.html"):   # a query string (cache-buster) must not 404 the kiosk
                    body, kind = page().encode(), "text/html; charset=utf-8"
                else:
                    self.send_error(404)
                    return
            except Exception as exc:  # noqa: BLE001
                self.send_error(500, str(exc)[:80])
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            """Only /api/pin. A custom header + JSON type forces a CORS preflight that this server never answers, and the Host must be
            localhost: another web page (or DNS rebinding) cannot flip the owner's priority."""
            if self.path == "/api/nisaba/recover":
                # The helper opens only the account's existing browser profile and
                # transports the session directly to DPAPI.  HTTP never receives it.
                length = int(self.headers.get("Content-Length") or 0)
                origin = self.headers.get("Origin") or ""
                host = (self.headers.get("Host") or "").split(":")[0]
                allowed = (self.client_address[0] in ("127.0.0.1", "::1")
                           and host in ("127.0.0.1", "localhost")
                           and origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
                           and self.headers.get("X-AIYE-Dashboard") == "1"
                           and "application/json" in (self.headers.get("Content-Type") or ""))
                if not allowed or length < 2 or length > 1024:
                    self.send_error(403)
                    return
                try:
                    request = json.loads(self.rfile.read(length))
                    answer = nisaba_control.recover_from_browser(
                        str(request.get("account") or ""))
                    code = 200 if answer.get("stored") else 409
                except (ValueError, TypeError) as exc:
                    answer, code = {"error": str(exc)[:80]}, 400
                except Exception:
                    answer, code = {"error": "BROWSER_RECOVERY_FAILED"}, 500
                body = json.dumps(answer, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/nisaba/start":
                # Task Scheduler runs the SAME audited, user-owned DPAPI runner.
                # No credentials, scripts, paths, or shell fragments come from HTTP.
                length = int(self.headers.get("Content-Length") or 0)
                origin = self.headers.get("Origin") or ""
                host = (self.headers.get("Host") or "").split(":")[0]
                allowed = (self.client_address[0] in ("127.0.0.1", "::1")
                           and host in ("127.0.0.1", "localhost")
                           and origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
                           and self.headers.get("X-AIYE-Dashboard") == "1"
                           and "application/json" in (self.headers.get("Content-Type") or ""))
                if not allowed or length < 2 or length > 1024:
                    self.send_error(403)
                    return
                try:
                    request = json.loads(self.rfile.read(length))
                    account = str(request.get("account") or "")
                    if account not in ("primary", "secondary"):
                        answer, code = {"error": "NO_RUNNER_FOR_SELECTED_ACCOUNT"}, 409
                    elif not (nisaba_control.VAULT / f"{account}.dpapi").is_file():
                        answer, code = {"error": "SAVE_A_FRESH_TOKEN_FIRST"}, 409
                    elif any(row["account"] == account and row["state"] == "RUNNING"
                             for row in nisaba_control.status()["accounts"]):
                        answer, code = {"error": "ALREADY_RUNNING"}, 409
                    else:
                        import subprocess
                        proc = subprocess.run(
                            ["schtasks.exe", "/Run", "/TN", nisaba_control.TASKS[account]],
                            capture_output=True, timeout=15, check=False,
                        )
                        code = 202 if proc.returncode == 0 else 503
                        answer = {"queued": proc.returncode == 0, "account": account}
                except (ValueError, TypeError):
                    answer, code = {"error": "BAD_REQUEST"}, 400
                except Exception:
                    answer, code = {"error": "SCHEDULER_START_FAILED"}, 500
                body = json.dumps(answer, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/nisaba/store":
                length = int(self.headers.get("Content-Length") or 0)
                origin = self.headers.get("Origin") or ""
                host = (self.headers.get("Host") or "").split(":")[0]
                permitted_origin = origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
                allowed = (self.client_address[0] in ("127.0.0.1", "::1")
                           and host in ("127.0.0.1", "localhost")
                           and permitted_origin
                           and self.headers.get("X-AIYE-Dashboard") == "1"
                           and "application/json" in (self.headers.get("Content-Type") or ""))
                if not allowed or length <= 0 or length > 85000:
                    self.send_error(403 if not allowed else 413)
                    return
                try:
                    request = json.loads(self.rfile.read(length))
                    answer = nisaba_control.save(str(request.get("account") or ""),
                           request.get("payload"), str(request.get("part1") or ""))
                    code = 200
                except (ValueError, TypeError) as exc:
                    answer, code = {"error": str(exc)[:80]}, 400
                except Exception:
                    answer, code = {"error": "LOCAL_VAULT_OPERATION_FAILED"}, 500
                body = json.dumps(answer, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            limit = 16000 if self.path == "/api/tasks" else 2000      # a few Cyrillic task titles do not fit in 2000 bytes
            raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), limit))   # always drain: an unread body resets the socket
            host = (self.headers.get("Host") or "").split(":")[0]
            if (self.path not in ("/api/pin", "/api/repair", "/api/block", "/api/sleepwalk", "/api/chrome-memory-limit", "/api/cursor-spend", "/api/owner-queue", "/api/google-consent", "/api/tasks") or host not in ("127.0.0.1", "localhost") or self.headers.get("X-AIYE-Dashboard") != "1"
                    or "application/json" not in (self.headers.get("Content-Type") or "")):
                self.send_error(403)
                return
            if self.path == "/api/google-consent":   # widget button «Войти»: starts drive-fetch consent-write (browser, the owner presses Allow); no secrets pass here
                try:
                    import google_consent
                    act = str((json.loads(raw or b"{}")).get("action") or "")
                    rec = google_consent.start(root) if act == "start" else google_consent.cancel(root) if act == "cancel" else {"error": "action"}
                    body, code = json.dumps(rec).encode(), 200
                except (ValueError, TypeError, OSError) as exc:
                    body, code = json.dumps({"error": str(exc)[:200]}).encode(), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/tasks":   # task list writes (add / update / suggest); the only writer of tasks.json
                try:
                    body, code = json.dumps(tasks_store.act(root, json.loads(raw or b"{}")), ensure_ascii=False).encode(), 200
                except (ValueError, TypeError, AttributeError, OSError) as exc:
                    body, code = json.dumps({"ok": False, "error": str(exc)[:200]}, ensure_ascii=False).encode(), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/owner-queue":   # widget reactions: snooze / done (a re-check, never a close); no secrets pass here
                try:
                    req = json.loads(raw or b"{}")
                    body, code = json.dumps(owner_queue.act(root, str(req.get("id") or ""), str(req.get("action") or ""), req.get("hours"))).encode(), 200
                except (ValueError, TypeError, OSError) as exc:
                    body, code = json.dumps({"error": str(exc)[:200]}).encode(), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/block":
                try:
                    req = json.loads(raw or b"{}")
                    rec = apply_block(root, req)
                    overlay_set(blocked={**(data_cached(root)[0].get("blocked") or {}), "agents": rec["agents"]}, gated_closed=rec["gated_closed"])
                    body, code = json.dumps(rec).encode(), 200
                except (ValueError, OSError) as exc:
                    body, code = json.dumps({"error": str(exc)[:200]}).encode(), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/cursor-spend":
                try:
                    import cursor_spend
                    req = json.loads(raw or b"{}")
                    if req.get("action") == "release":
                        cursor_spend.release(root)
                    elif req.get("action") == "rearm":
                        cursor_spend.rearm(root)
                    else:
                        raise ValueError("action must be release or rearm")
                    st = cursor_spend.status(root) or {}
                    body, code = json.dumps({"capped": st.get("capped"), "released": st.get("released")}).encode(), 200
                except (ValueError, OSError) as exc:
                    body, code = json.dumps({"error": str(exc)[:200]}).encode(), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/sleepwalk":
                try:
                    req = json.loads(raw or b"{}")
                    if not isinstance(req.get("enabled"), bool):
                        raise ValueError("enabled must be true or false")
                    sw_rec = sleepwalk.set_switch(root, enabled=req["enabled"])   # the owner's switch only; live/dry-run is not settable from HTTP
                    body, code = json.dumps(sw_rec).encode(), 200
                except (ValueError, OSError) as exc:
                    body, code = json.dumps({"error": str(exc)[:200]}).encode(), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/chrome-memory-limit":
                try:
                    req = json.loads(raw or b"{}")
                    if not isinstance(req.get("enabled"), bool):
                        raise ValueError("enabled must be true or false")
                    rec = chrome_memory_limit_bridge.set_enabled(req["enabled"])
                    body, code = json.dumps(rec, ensure_ascii=False).encode("utf-8"), 200
                except (chrome_memory_limit_bridge.ChromeMemoryLimitError, ValueError, OSError) as exc:
                    body, code = json.dumps({"error": str(exc)[:300]}, ensure_ascii=False).encode("utf-8"), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/repair":
                try:
                    req = json.loads(raw or b"{}")
                    act = {"merge": repair_review.merge, "reject": repair_review.reject, "retry": repair_review.retry}[req.get("action")]
                    case = act(root, str(req.get("case") or ""), "owner (dashboard)")
                    body, code = json.dumps({"case": case["case_id"], "phase": case["phase"]}).encode(), 200
                except (repair_review.RepairError, ValueError, KeyError, OSError) as exc:
                    body, code = json.dumps({"error": str(exc)[:300]}).encode(), 400
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            try:
                req = json.loads(raw or b"{}")
                prev = pin.get(root)
                rec = pin.set_pin(root, req.get("agents") if "agents" in req else (req.get("agent") or None),
                                  req.get("mode") or prev.get("mode") or "all", AGENTS)
                body = json.dumps(rec).encode()
                code = 200
                overlay_set(pin={**(data_cached(root)[0].get("pin") or {}), **rec})
            except (ValueError, OSError) as exc:
                body, code = json.dumps({"error": str(exc)[:120]}).encode(), 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    # The view must outlive resource exhaustion (WinError 10055 / "can't start new thread" killed it on 2026-10-12):
    # a failure only restarts the listener after a pause, it never ends the thread.
    first = True
    while True:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), H)
        except OSError:
            if first:
                raise  # port taken at start: the supervisor logs DASHBOARD_NOT_STARTED
            time.sleep(10)
            continue
        first = False
        global _SERVER
        _SERVER = server
        try:
            server.serve_forever()
        except (OSError, RuntimeError):
            pass
        finally:
            with contextlib.suppress(Exception):
                server.server_close()
        if _STOPPED.is_set():
            return
        time.sleep(5)


def start_thread(root: Path, port: int = PORT) -> threading.Thread:
    t = threading.Thread(target=serve, args=(root, port), name="dashboard", daemon=True)
    t.start()
    return t
