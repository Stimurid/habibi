"""Budget ledger: how much each provider has spent, how close it is to its limit, and how
hard routing should lean away from it.

Stdlib only, so the AIYE executor can import it without LiteLLM.

Evidence, strongest first:
  observation — an exact used fraction of a window with its reset time (Codex session logs,
                a provider dashboard read through the owner's browser, or the owner typing it in)
  estimate    — our own recorded consumption in the window divided by a ceiling learned from
                the consumption at which the provider last refused us (limit_hit)
  unknown     — consumption is recorded but no ceiling is known yet

Every limit_hit makes the provider "exhausted" until its reset. If the refusal did not say
when it resets, a short default (DEFAULT_LIMIT_RESET_MINUTES) is used so a wrong or
unparsable marker heals itself instead of locking the provider for its longest plan window.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

BUDGET_DIR = Path(os.environ.get("AORUS_BUDGET_DIR", r"C:\AI\llm\budget"))

# Windows per budget key, in minutes. Codex is confirmed weekly by its own logs; the others are
# the owner-known plan windows where known and conservative guesses otherwise (marked).
WINDOWS: dict[str, dict[str, Any]] = {
    "codex": {"windows": [10080], "note": "weekly, confirmed by codex rate_limits"},
    "codex2": {"windows": [300, 10080], "note": "second ChatGPT account (Plus), own CODEX_HOME; weekly per its own codex rate_limits"},
    "rdc": {"windows": [43200], "note": "Remote Desktop Commander (the GPT connector): 10,000 tool calls per month on the free remote tier; last reading kept by limits-reader/rdc_usage.py"},
    "openrouter": {"windows": [1440], "note": "OpenRouter free models: requests per day (50 while fewer than 10 credits were bought, 1000 from 10); counted from opencode.db"},
    "cursor_auto": {"windows": [43200], "note": "Cursor Auto/Composer pool (its own percentage, separate from the named-model API pool)"},
    "claude": {"windows": [300, 10080], "note": "Team plan 5h + weekly; shared with interactive Claude Code"},
    "cursor": {"windows": [43200], "note": "monthly plan usage (Pro+); observed from Cursor dashboard api2 every 10 min"},
    "opencode": {"windows": [300, 10080, 43200], "note": "MiniMax: Token Plan windows if a plan exists, else the prepaid balance estimate (month window)"},
    "opencode_kimi": {"windows": [43200], "note": "Kimi Pro: месячная подписка (куплена владельцем 2026-11-02); точные окна плана не опубликованы - считаем месячный расход, остаток по факту замеров (модель отвечает про лимиты) или с сайта"},
    "tyumgu": {"windows": [1440], "note": "shared university queue; no published quota"},
    "gemini": {"windows": [1440], "note": "Gemini CLI on the free AI Studio key 1 (GEMINI_API_KEY): per-project daily/minute quota, not published as a window; tokens and requests counted from the CLI stats"},
    "gemini_2": {"windows": [1440], "note": "Gemini CLI on the free AI Studio key 2 (GEMINI_API_KEY_2, second Google account = its own quota); fallback for key 1"},
    "mai": {"windows": [1440], "note": "MAI institute LiteLLM proxy; no published quota"},
    "gemini_web": {"windows": [1440], "note": "Gemini WEB chat via HYDRA chat_dom (owner Google account, no paid fallback); the chat_dom governor is the real cap (12/h, 80/day by default); token counts are character estimates"},
    "deepseek_web": {"windows": [1440], "note": "DeepSeek WEB chat via HYDRA chat_dom (owner account, no paid fallback); the chat_dom governor is the real cap; token counts are character estimates"},
    "zai_web": {"windows": [1440], "note": "Z.ai WEB chat via HYDRA chat_dom (owner Free account, no paid fallback); site quota: plain chat unlimited, Agent Mode 8/day (unused); chat_dom governor caps 80 sends a day; token counts are character estimates"},
    "qwen_web": {"windows": [1440], "note": "Qwen WEB chat via HYDRA chat_dom (owner account, no paid fallback); the chat_dom governor is the real cap; token counts are character estimates"},
    "gigachat": {"windows": [43200], "note": "GigaChat-2-Max package; unverified"},
    "gigachat_ultra": {"windows": [43200], "note": "GigaChat-3-Ultra package, separate from Max; unverified"},
    "anthropic_api": {"windows": [43200], "note": "Team plan monthly API credits"},
}
UNBUDGETED = {"ollama", "local", "override"}

# When a limit_hit has no parsable resets_at, exhaust only briefly. Using the provider's
# shortest/longest plan window here turned false positives (prose/diff markers) into
# multi-week blackouts (2026-10-18/19 anthropic + tyumgu cases).
DEFAULT_LIMIT_RESET_MINUTES = 60

GREEN, UNKNOWN, YELLOW, RED, EXHAUSTED = "green", "unknown", "yellow", "red", "exhausted"
UNDER = "under"            # "недожог": at this pace a tail of the weekly/monthly budget will be left unused (owner 2026-11-26)
YELLOW_AT, RED_AT = 0.60, 0.85   # the old used-based bands: still the rule for 5 h windows and for any window without a forecast
UNDER_BELOW = 0.80         # forecast under 80% of what may be spent -> UNDER; forecast over 100% of it -> RED (runs out before the reset)
RED_FORECAST_MIN_WINDOW = 1440   # the corridor rule applies to windows of a day or more WITH a forecast; everything else keeps the old used-based bands (a 5 h window at 65% still vetoes surplus)
UNDER_MIN_WINDOW = 10080         # an unused 5 h or daily window says nothing; only weekly and longer can leave a worthwhile tail
MIN_RESERVE = 0.05   # owner 2026-11-28: hard floor, the last 5% of ANY model's daily/weekly/monthly limit is never spent, no override goes below it
RESERVE_TOP = 0.05
RESERVE_MODES = ("per_window", "global")
DEFAULT_RESERVE_MODE = "per_window"
DEFAULT_RESERVE = 0.05
# Claude 5h keeps 30% for the owner and the orchestrator; weekly is 10%; everyone else 5% (the floor).
DEFAULT_RESERVES: dict[str, dict[int, float]] = {
    "claude": {300: 0.30, 10080: 0.10},
}
COLLECT_SLOW_SECONDS = 600
COLLECT_FAST_SECONDS = 120
COLLECT_FAST_AT = 0.50
RESERVE_WAIT_HOURS = 8.0
CLAUDE_BACKOFF_UNDER_40 = 3
CLAUDE_BACKOFF_UNDER_55 = 2
CLAUDE_BACKOFF_UNDER_70 = 1

_reserve_table_override: dict[str, dict[int, float]] | None = None
_reserve_default_override: float | None = None


def _env_reserve_override() -> float | None:
    raw = os.environ.get("AIYE_RESERVE_TOP")
    if raw is None or raw == "":
        return None
    try:
        reserve = float(raw)
        if 0 <= reserve < 1 and math.isfinite(reserve):
            return reserve
    except ValueError:
        pass
    return None


def reserve_top() -> float:
    """Global reserve: AIYE_RESERVE_TOP when set, otherwise the 7% default."""
    override = _env_reserve_override()
    return max(MIN_RESERVE, override) if override is not None else RESERVE_TOP


def reserve_mode() -> str:
    raw = (os.environ.get("AIYE_RESERVE_MODE") or DEFAULT_RESERVE_MODE).strip().lower()
    return raw if raw in RESERVE_MODES else DEFAULT_RESERVE_MODE


def set_reserve_table(table: dict[str, dict[int, float]] | None,
                      default: float | None = None) -> None:
    """Optional overlay from routing_rules.json `reserves` (tests and the hub)."""
    global _reserve_table_override, _reserve_default_override
    _reserve_table_override = table
    _reserve_default_override = default


def apply_reserve_file(data: dict[str, Any]) -> None:
    raw = data.get("reserves") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return
    table: dict[str, dict[int, float]] = {}
    default = DEFAULT_RESERVE
    if isinstance(raw.get("default"), (int, float)) and not isinstance(raw.get("default"), bool):
        value = float(raw["default"])
        if 0 <= value < 1 and math.isfinite(value):
            default = value
    for provider, windows in raw.items():
        if provider in ("_why", "mode_default", "default") or not isinstance(windows, dict):
            continue
        parsed: dict[int, float] = {}
        star = None
        for key, value in windows.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            frac = float(value)
            if not (0 <= frac < 1 and math.isfinite(frac)):
                continue
            if str(key) == "*":
                star = frac
                continue
            try:
                parsed[int(key)] = frac
            except (TypeError, ValueError):
                continue
        if star is not None:
            for window in WINDOWS.get(provider, {}).get("windows", []):
                parsed.setdefault(int(window), star)
        if parsed:
            table[provider] = parsed
    set_reserve_table(table, default)


def reserve_for(provider: str, window_minutes: Optional[int] = None) -> float:
    """Active reserve for this provider+window. AIYE_RESERVE_TOP always wins."""
    override = _env_reserve_override()
    if override is not None:
        return max(MIN_RESERVE, override)
    if reserve_mode() == "global":
        return RESERVE_TOP
    table = _reserve_table_override if _reserve_table_override is not None else DEFAULT_RESERVES
    by_window = table.get(provider) or {}
    if window_minutes is not None and int(window_minutes) in by_window:
        return max(MIN_RESERVE, by_window[int(window_minutes)])
    default = _reserve_default_override if _reserve_default_override is not None else DEFAULT_RESERVE
    return max(MIN_RESERVE, default)


def provider_reserves(provider: str) -> dict[int, float]:
    windows = list(WINDOWS.get(provider, {}).get("windows") or [])
    table = (_reserve_table_override if _reserve_table_override is not None else DEFAULT_RESERVES).get(provider) or {}
    for window in table:
        if window not in windows:
            windows.append(window)
    return {int(window): reserve_for(provider, int(window)) for window in windows}


def exhausted_at(provider: Optional[str] = None, window_minutes: Optional[int] = None) -> float:
    """Usable fraction. No provider → today's global cutoff (tests and emergency override)."""
    if provider is None:
        return 1.0 - reserve_top()
    return 1.0 - reserve_for(provider, window_minutes)


def reserve_wait_hours() -> float:
    try:
        value = float(os.environ.get("AIYE_RESERVE_WAIT_HOURS", str(RESERVE_WAIT_HOURS)))
        if math.isfinite(value) and value >= 0:
            return value
    except ValueError:
        pass
    return RESERVE_WAIT_HOURS


def collect_interval_seconds(*, newest_used: Optional[float], running: bool) -> int:
    """10 minutes normally; 2 minutes when a window is at least half used or a job is running."""
    if running or (newest_used is not None and newest_used >= COLLECT_FAST_AT):
        return COLLECT_FAST_SECONDS
    return COLLECT_SLOW_SECONDS


def providers_due_for_collect(*, last_collected: dict[str, float], now: float,
                              newest_used: dict[str, Optional[float]],
                              running: set[str] | frozenset[str]) -> list[str]:
    due = []
    for provider in WINDOWS:
        interval = collect_interval_seconds(newest_used=newest_used.get(provider),
                                            running=provider in running)
        last = last_collected.get(provider)
        if last is None or now - last >= interval:
            due.append(provider)
    return due


def running_job_used_estimate(n_running: Any, avg_tokens_per_job: Any,
                              window_tokens: Any) -> float:
    """Extra used-fraction from RUNNING jobs, using the tokens-per-job table."""
    try:
        count = int(n_running)
        avg = float(avg_tokens_per_job)
        tokens = float(window_tokens)
    except (TypeError, ValueError):
        return 0.0
    if count <= 0 or avg <= 0 or tokens <= 0 or not math.isfinite(avg) or not math.isfinite(tokens):
        return 0.0
    return min(1.5, count * avg / tokens)


def adjust_used(observed: Any, extra: Any) -> float:
    try:
        used = float(observed or 0) + float(extra or 0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(used):
        return 0.0
    return min(1.5, max(0.0, used))


def claude_parallel_cap(used_5h: float, reserve_5h: Optional[float] = None) -> int:
    """3 under 40% of the 5h window, 2 under 55, 1 under 70, 0 at the reserve line."""
    reserve = reserve_for("claude", 300) if reserve_5h is None else float(reserve_5h)
    try:
        used = float(used_5h or 0.0)
    except (TypeError, ValueError):
        used = 0.0
    if not math.isfinite(used):
        used = 0.0
    if used >= 1.0 - reserve:
        return 0
    if used < 0.40:
        return CLAUDE_BACKOFF_UNDER_40
    if used < 0.55:
        return CLAUDE_BACKOFF_UNDER_55
    if used < 0.70:
        return CLAUDE_BACKOFF_UNDER_70
    return 0


EXHAUSTED_AT = 1.0 - RESERVE_TOP  # compatibility constant; decisions use exhausted_at().
PENALTY = {GREEN: 0, UNDER: 0, UNKNOWN: 0, YELLOW: 2, RED: 50}
CLAUDE_SCAN_TTL_SECONDS = 120
FORECAST_MIN_ELAPSED = 0.20   # forecast only once a fifth of the window has passed
FORECAST_CAP = 3.0
RECENT_PACE_HOURS = 24.0      # owner 2026-11-26: judge the pace by the last day, not by the whole window (4 idle days then 50% in one day is not "70%")
RECENT_PACE_MIN_SPAN_HOURS = 3.0   # the ledger must cover at least this much of those hours, else the average stands

SURPLUS_MAX_BONUS = 3.0
SURPLUS_HORIZON_HOURS = 48.0
SURPLUS_HORIZON_FRACTION = 0.4
SURPLUS_MIN_HEADROOM = 0.30
SURPLUS_PROMOTION_THRESHOLD = 1.0
SURPLUS_MAX_OBSERVATION_AGE_MINUTES = 30  # three 10-minute collector periods
SURPLUS_PROVIDERS = frozenset({"claude", "codex", "codex2", "cursor", "cursor_auto", "opencode"})
# OpenCode plans differ: require every window actually reported by its collector.
SURPLUS_REQUIRED_WINDOWS = {"codex": (10080,), "codex2": (300, 10080),
                            "claude": (300, 10080), "cursor": (43200,),
                            "cursor_auto": (43200,)}
# Keep windows within datetime/timedelta and float arithmetic ranges. Real provider
# windows are at most monthly; this generous ceiling also leaves room for new plans.
MAX_WINDOW_MINUTES = 10_000_000


def surplus_enabled() -> bool:
    return os.environ.get("AIYE_SURPLUS", "").strip().lower() not in {"off", "0", "false", "no"}


def surplus_provider_allowlist() -> set[str]:
    return set(os.environ.get("AIYE_SURPLUS_PROVIDERS", ",".join(SURPLUS_PROVIDERS)).replace(" ", "").split(","))


def surplus_setting(name: str) -> float:
    """Runtime overrides; malformed/non-finite values fall back to the default."""
    default = globals()[name]
    try:
        value = float(os.environ.get("AIYE_" + name, default))
        cap = 3.0 if name == "SURPLUS_MAX_BONUS" else (1.0 if name in ("SURPLUS_HORIZON_FRACTION", "SURPLUS_MIN_HEADROOM") else float("inf"))
        return max(0.0, min(value, cap)) if math.isfinite(value) else default
    except ValueError:
        return default

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if ts is None:
        return None
    if not isinstance(ts, str):
        raise TypeError("timestamp must be a string")
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _measurement_at(event: dict[str, Any]) -> Optional[datetime]:
    """The provider measurement time; older ledger entries use their record time."""
    if "observed_at" not in event:
        return _parse(event.get("at"))
    try:
        return _parse(event.get("observed_at"))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _window(event: dict[str, Any]) -> Optional[int]:
    value = event.get("window")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 < value <= MAX_WINDOW_MINUTES else None


def _optional_timestamp_is_valid(event: dict[str, Any], key: str) -> bool:
    """Absent or null optional timestamps are valid; supplied values must parse."""
    if key not in event or event[key] is None:
        return True
    try:
        return _parse(event[key]) is not None
    except (TypeError, ValueError, OverflowError):
        return False


def _valid_observation(event: dict[str, Any]) -> bool:
    try:
        raw_value = event["used_fraction"]
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            return False
        value = float(raw_value)
        if _window(event) is None or not math.isfinite(value) or not 0 <= value <= 1.5:
            return False
        if not _optional_timestamp_is_valid(event, "resets_at"):
            return False
        if "observed_at" in event and not _optional_timestamp_is_valid(event, "observed_at"):
            return False
        return _measurement_at(event) is not None
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _events_path() -> Path:
    return BUDGET_DIR / "events.jsonl"


def _valid_record(event: dict[str, Any]) -> bool:
    """Validate ledger data once, before any budget reader can use a record."""
    try:
        if not isinstance(event.get("provider"), str) or not _parse(event.get("at")):
            return False
        kind = event.get("type")
        if kind == "observation":
            return _valid_observation(event)
        if kind == "limit_hit":
            if not _optional_timestamp_is_valid(event, "resets_at"):
                return False  # None is the normal unknown reset.
            ceilings = event.get("consumed_at_hit", {})
            if not isinstance(ceilings, dict):
                return False
            for amounts in ceilings.values():
                if not isinstance(amounts, dict):
                    return False
                for value in amounts.values():
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        return False
                    number = float(value)
                    if not math.isfinite(number) or number < 0:
                        return False
            return True
        if kind == "limit_hit_void":
            return isinstance(event.get("ref", ""), str) and isinstance(event.get("reason", ""), str)
        if kind == "usage":
            for key in ("tokens", "requests", "seconds"):
                value = event.get(key, 0)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return False
                number = float(value)
                if not math.isfinite(number) or number < 0:
                    return False
            return True
        return kind == "observation_void"
    except (TypeError, ValueError, OverflowError):
        return False


_events_lock = threading.Lock()
_EV_CACHE: dict[str, Any] = {"key": None, "rows": []}   # validated records as (record, parsed `at`), keyed by _ledger_key()


def _ledger_key(path: Path) -> tuple[str, int, int, int] | None:
    """(path, size, mtime, hash of the last 256 bytes): also notices a same-size in-place rewrite (HUB-REVIEW-FIX-B)."""
    try:
        st = path.stat()
        size = st.st_size
        with path.open("rb") as f:
            if size > 256:
                f.seek(-256, os.SEEK_END)
            tail = f.read()
    except OSError:
        return None
    return (str(path), size, getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), hash(tail))


def _load_valid_events(p: Path) -> list[tuple[dict[str, Any], Any]]:
    """Parse + validate the whole ledger ONCE per change of the file. Why (2026-11-07): the dashboard snapshot called events() 26 times per refresh and
    each call re-parsed the 9 MB ledger (1.1 M record validations, ~25 s of pure Python holding the GIL), which starved the supervisor loop."""
    key = _ledger_key(p)
    if key is None:
        return []
    with _events_lock:
        if _EV_CACHE["key"] == key:
            return _EV_CACHE["rows"]
        old = dict(_EV_CACHE)
    # Append-only growth (every record_usage appends one line): parse only the NEW lines instead of the whole 13 MB / 65k-record ledger.
    # Without this each append invalidated the cache and the next events() re-parsed everything, holding the GIL (supervisor profile 2026-11-24:
    # ~75 % of its samples inside events()). Safe only when the bytes just before the old end are unchanged; anything else falls back to a full parse.
    grown = _parse_tail(p, key, old)
    if grown is not None:
        rows, parsed_to, tail_hash = grown
    else:
        text = p.read_text(encoding="utf-8", errors="replace")
        rows = _parse_events(text)
        parsed_to, tail_hash = None, None
    by = _index_by_provider(rows)
    if _ledger_key(p) == key:            # a sibling rewrote the ledger while we parsed: do not pin a stale cache
        with _events_lock:
            _EV_CACHE.update(key=key, path=key[0], rows=rows, by=by, size=parsed_to if parsed_to is not None else key[1], tail=tail_hash)
            if parsed_to is None:
                _EV_CACHE["tail"] = _tail_hash_at(p, key[1])
    return rows


def _tail_hash_at(p: Path, end: int) -> int | None:
    try:
        with p.open("rb") as f:
            f.seek(max(0, end - 256))
            return hash(f.read(min(256, end)))
    except OSError:
        return None


def _index_by_provider(rows: list[tuple[dict[str, Any], Any]]) -> dict[Any, list[tuple[dict[str, Any], Any]]]:
    by: dict[Any, list[tuple[dict[str, Any], Any]]] = {}
    for row in rows:
        by.setdefault(row[0].get("provider"), []).append(row)
    return by


def _parse_tail(p: Path, key: tuple[str, int, int, int], old: dict[str, Any]):
    """(rows, parsed_to, tail_hash) when the ledger only grew since `old`, else None. Rows are a NEW list (the cached one is never mutated:
    readers may be iterating it)."""
    osz, otail = old.get("size"), old.get("tail")
    if old.get("path") != key[0] or not osz or otail is None or key[1] <= osz or not old.get("rows"):
        return None
    try:
        with p.open("rb") as f:
            f.seek(max(0, osz - 256))
            if hash(f.read(min(256, osz))) != otail:
                return None
            f.seek(osz)
            raw = f.read(key[1] - osz)
    except OSError:
        return None
    cut = raw.rfind(b"\n") + 1                          # an append in progress ends without a newline: leave that partial line for next time
    parsed_to = osz + cut
    new_rows = _parse_events(raw[:cut].decode("utf-8", errors="replace"))
    return old["rows"] + new_rows, parsed_to, _tail_hash_at(p, parsed_to)


def _parse_events(text: str) -> list[tuple[dict[str, Any], Any]]:
    rows: list[tuple[dict[str, Any], Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
            if not isinstance(e, dict):
                continue
        except (ValueError, RecursionError, OverflowError, TypeError):
            continue  # interrupted JSONL append; other records remain usable
        if not _valid_record(e):
            continue
        try:
            at = _parse(e.get("at"))
        except (TypeError, ValueError):
            at = None
        rows.append((e, at))
    return rows


def _append(event: dict[str, Any]) -> dict[str, Any]:
    BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    event = {"at": _iso(_now()), **event}
    with _events_path().open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    with _events_lock:
        _EV_CACHE["key"] = None          # rows/size/tail stay: the next read parses only the appended line (see _load_valid_events)
    return event


def events(provider: Optional[str] = None, since: Optional[datetime] = None) -> list[dict[str, Any]]:
    p = _events_path()
    if not p.exists():
        return []
    out = []
    rows = _load_valid_events(p)
    if provider:
        with _events_lock:
            by = _EV_CACHE.get("by")
            fresh = by is not None and _EV_CACHE.get("rows") is rows
            rows = by.get(provider, []) if fresh else [r for r in rows if r[0].get("provider") == provider]
    for e, at in rows:
        if provider and e.get("provider") != provider:
            continue
        if since and (at is None or at < since):
            continue
        out.append(dict(e))          # a copy: callers may annotate their records, the cache must stay pristine
    return out


# --- recording ---------------------------------------------------------------------------

def record_usage(provider: str, tokens: int = 0, requests: int = 1, ref: str = "", source: str = "",
                 model: str = "", seconds: float = 0.0) -> None:
    if provider in UNBUDGETED:
        return
    _append({"type": "usage", "provider": provider, "tokens": int(tokens or 0), "requests": int(requests),
             "ref": ref[:120], "source": source[:60], "model": (model or "")[:80],
             "seconds": round(float(seconds or 0), 1)})


def model_stats() -> list[dict[str, Any]]:
    """Measured burn per (provider, model): the data the model ladder should be calibrated from."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for e in events():
        if e["type"] != "usage":
            continue
        g = groups.setdefault((e["provider"], e.get("model") or "(cli default)"),
                              {"jobs": 0, "tokens": 0, "seconds": 0.0, "with_tokens": 0})
        g["jobs"] += e.get("requests", 1)
        g["tokens"] += e.get("tokens", 0)
        g["seconds"] += e.get("seconds", 0.0)
        g["with_tokens"] += 1 if e.get("tokens") else 0
    return [{"provider": p, "model": m, "jobs": g["jobs"], "tokens": g["tokens"],
             "avg_tokens_per_job": round(g["tokens"] / g["with_tokens"]) if g["with_tokens"] else None,
             "avg_seconds_per_job": round(g["seconds"] / g["jobs"], 1) if g["jobs"] else None}
            for (p, m), g in sorted(groups.items())]


def record_observation(provider: str, used_fraction: float, window_minutes: int,
                       resets_at: Optional[str], source: str,
                       observed_at: Optional[str] = None) -> dict[str, Any]:
    if not 0 <= used_fraction <= 1.5:
        raise ValueError("used_fraction must be within 0..1.5")
    return _append({"type": "observation", "provider": provider, "used_fraction": round(float(used_fraction), 4),
                    "window": int(window_minutes), "resets_at": resets_at, "source": source[:60],
                    **({"observed_at": observed_at} if observed_at else {})})


def record_void(provider: str, reason: str) -> dict[str, Any]:
    """Declare every earlier observation of this provider untrustworthy (e.g. it came from a source that turned out not to
    measure what we thought). Assessments ignore observations recorded before the latest void."""
    return _append({"type": "observation_void", "provider": provider, "reason": reason[:200]})


def _live_observations(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cut = -1
    for i, e in enumerate(history):
        if e["type"] == "observation_void":
            cut = i
    return [e for e in history[cut + 1:] if e["type"] == "observation"]


def record_limit_hit(provider: str, detail: str, resets_at: Optional[str] = None, ref: str = "") -> dict[str, Any]:
    consumed = {str(w): consumption(provider, w) for w in WINDOWS.get(provider, {}).get("windows", [])}
    return _append({"type": "limit_hit", "provider": provider, "detail": detail[:300], "resets_at": resets_at,
                    "consumed_at_hit": consumed, "ref": ref[:120]})


def void_limit_hit(provider: str, ref: str, reason: str) -> dict[str, Any]:
    """Declare a prior limit_hit untrustworthy. assess() ignores hits with the same provider+ref,
    or the same `at` timestamp (for ledger rows planted with a shared stamp)."""
    return _append({"type": "limit_hit_void", "provider": provider,
                    "ref": (ref or "")[:120], "reason": (reason or "")[:200]})


def _limit_hit_is_voided(hit: dict[str, Any], voids: list[dict[str, Any]]) -> bool:
    hit_ref, hit_at = hit.get("ref") or "", hit.get("at")
    for void in voids:
        if (hit_ref and hit_ref == (void.get("ref") or "")) or (hit_at and hit_at == void.get("at")):
            return True
    return False


# --- assessment --------------------------------------------------------------------------

def consumption(provider: str, window_minutes: int, now: Optional[datetime] = None) -> dict[str, int]:
    now = now or _now()
    since = now - timedelta(minutes=window_minutes)
    tokens = requests = 0
    for e in events(provider, since):
        if e["type"] == "usage":
            tokens += e.get("tokens", 0)
            requests += e.get("requests", 0)
    tokens += _extra_tokens(provider, since, now)
    return {"tokens": tokens, "requests": requests}


_scan_lock = threading.Lock()
_scan_busy: set[str] = set()   # window keys being scanned right now: one scan per window, never one per request


def _read_cache(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _scan_and_store(key: str, since: datetime, now: datetime, cache_path: Path) -> int:
    from . import collectors  # local import: filesystem scan only when needed
    try:
        tokens = collectors.claude_transcript_tokens(since, now)
        with _scan_lock:
            cache = _read_cache(cache_path)   # merge under the lock so two windows cannot drop each other
            cache[key] = {"at": _iso(now), "tokens": tokens}
            BUDGET_DIR.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(cache), encoding="utf-8")
            os.replace(tmp, cache_path)
        return tokens
    finally:
        with _scan_lock:
            _scan_busy.discard(key)


def _extra_tokens(provider: str, since: datetime, now: datetime) -> int:
    """Consumption that happens outside our own calls (interactive use of the same plan).

    Reading every local Claude transcript takes tens of seconds (hundreds of MB), so exactly one scan per window runs at a time: an expired
    figure is served as it is while one background scan refreshes it, and only a window never seen before makes its first caller wait.
    Before this, every dashboard request started its own scan the moment the cache expired, and the hub's panel stopped answering (2026-10-13)."""
    if provider != "claude":
        return 0
    key = str(int((now - since).total_seconds() // 60))
    cache_path = BUDGET_DIR / "claude_tokens_cache.json"
    hit = _read_cache(cache_path).get(key)
    if hit and abs((now - _parse(hit["at"])).total_seconds()) < CLAUDE_SCAN_TTL_SECONDS:
        return int(hit["tokens"])
    with _scan_lock:
        mine = key not in _scan_busy
        if mine:
            _scan_busy.add(key)
    if hit:
        if mine:
            threading.Thread(target=_scan_and_store, args=(key, since, now, cache_path), daemon=True, name="claude-token-scan").start()
        return int(hit["tokens"])
    if mine:
        return _scan_and_store(key, since, now, cache_path)
    deadline = time.monotonic() + 180   # a first scan of this window is running in another thread: wait for its figure, bounded
    while time.monotonic() < deadline:
        time.sleep(0.5)
        hit = _read_cache(cache_path).get(key)
        if hit:
            return int(hit["tokens"])
    return 0


@dataclass
class Assessment:
    provider: str
    state: str
    basis: str  # observed | estimated | unknown | limit_hit | unbudgeted
    used_fraction: Optional[float] = None
    forecast_fraction: Optional[float] = None
    window_minutes: Optional[int] = None
    resets_at: Optional[str] = None
    observed_age_minutes: Optional[int] = None
    consumption: dict[str, Any] = field(default_factory=dict)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _state_for(used: float, forecast: Optional[float],
               provider: Optional[str] = None, window_minutes: Optional[int] = None) -> str:
    """Two opposite alarms on one scale (owner 2026-11-26): RED = overburn (at this pace the budget ends before the reset),
    UNDER = underburn (a tail will be left), GREEN = the corridor between them. Both are judged against what may be spent
    (1 - reserve), not against 100%. Windows under a day and windows without a forecast (first fifth of a window, estimates)
    keep the old used-based GREEN/YELLOW/RED bands."""
    usable = exhausted_at(provider, window_minutes)
    if used >= usable:
        return EXHAUSTED
    if forecast is not None and window_minutes and window_minutes >= RED_FORECAST_MIN_WINDOW:
        if forecast > usable:
            return RED
        if window_minutes >= UNDER_MIN_WINDOW and forecast < UNDER_BELOW * usable:
            return UNDER
        return GREEN
    worst = max(used, forecast if forecast is not None else 0.0)
    if worst >= RED_AT:
        return RED
    if worst >= YELLOW_AT:
        return YELLOW
    return GREEN


def _forecast(used: float, window: int, resets: Optional[datetime], now: datetime) -> Optional[float]:
    """Average pace over the elapsed part of the window, projected to the reset. Too early in the window a burst
    says nothing, so no forecast then."""
    if not resets or not window:
        return None
    elapsed = window - (resets - now).total_seconds() / 60
    if elapsed < FORECAST_MIN_ELAPSED * window:
        return None
    return round(min(used * window / elapsed, FORECAST_CAP), 4)


def _recent_forecast(observations: list[dict[str, Any]], window: int, resets: datetime, used: float,
                     now: datetime) -> Optional[float]:
    """Used now + the pace of the last RECENT_PACE_HOURS projected to the reset. Only observations of the SAME cycle count (a reset moves
    resets_at by a whole window; poll jitter is minutes). None when the ledger spans too little time to say anything.
    Scans from the newest observation backwards and stops at the horizon, so a ledger of weeks costs the same as one of a day."""
    horizon = now - timedelta(hours=RECENT_PACE_HOURS)
    first: Optional[tuple[datetime, float]] = None
    for e in reversed(observations):
        try:
            if _window(e) != window:
                continue
            t = _measurement_at(e)
            if t is None:
                continue
            if t < horizon:
                break
            r = _parse(e.get("resets_at"))
            if r is None or abs((r - resets).total_seconds()) > 600:
                continue
            first = (t, float(e["used_fraction"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if first is None:
        return None
    span_h = (now - first[0]).total_seconds() / 3600
    if span_h < RECENT_PACE_MIN_SPAN_HOURS:
        return None
    rate = max(0.0, (used - first[1]) / span_h)            # fraction per hour; a dip in a noisy reading is not negative consumption
    left_h = max(0.0, (resets - now).total_seconds() / 3600)
    return round(min(used + rate * left_h, FORECAST_CAP), 4)


def window_assessments(provider: str, now: Optional[datetime] = None,
                       history: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
    """The latest observation of every recorded window, including unexpected collector windows."""
    now = now or _now()
    if history is None:
        history = events(provider)
    else:
        history = [e for e in history if isinstance(e, dict) and _valid_record(e)
                   and e.get("provider") == provider]
    observations = _live_observations(history)
    windows = sorted({w for e in observations if (w := _window(e)) is not None})
    out = []
    measured: list[tuple[int, Optional[datetime], Optional[datetime]]] = []
    for w in windows:
        obs = [e for e in observations if _window(e) == w]
        if not obs:
            continue
        valid = []
        for candidate in obs:
            try:
                value = float(candidate["used_fraction"])
                if not math.isfinite(value) or not 0 <= value <= 1.5:
                    continue
                reset = _parse(candidate.get("resets_at"))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            valid.append((candidate, value, reset))
        if not valid:
            continue
        last, raw_used, resets = valid[-1]
        measured.append((w, _measurement_at(last), resets))
        used = 0.0 if (resets and resets <= now) else raw_used
        forecast_avg = None if (resets and resets <= now) else _forecast(used, int(w), resets, now)
        recent = (_recent_forecast(obs, int(w), resets, used, now)
                  if forecast_avg is not None and resets and int(w) >= RED_FORECAST_MIN_WINDOW else None)
        forecast = recent if recent is not None else forecast_avg      # the last day's pace wins when the ledger covers it
        out.append({"window_minutes": int(w), "used_fraction": used, "forecast_fraction": forecast,
                    "forecast_average": forecast_avg, "forecast_basis": ("recent" if recent is not None else "average") if forecast is not None else None,
                    "state": _state_for(used, forecast, provider, int(w)),
                    "reserve": reserve_for(provider, int(w)),
                    "usable": exhausted_at(provider, int(w)),
                    "resets_at": last.get("resets_at"),
                    "observed_age_minutes": int((now - (_measurement_at(last) or now)).total_seconds() // 60),
                    "stale": int((now - (_measurement_at(last) or now)).total_seconds() // 60) > _stale_after_minutes(int(w)),
                    "source": last.get("source")})
    return _drop_superseded_windows(out, measured, now)


STALE_WINDOW_GAP = timedelta(hours=2)


def _stale_after_minutes(window_minutes: int) -> int:
    """A reading older than this no longer says how much of the window is used (collectors run every 2-10 min). The panel shows
    'no fresh reading' instead of a green number (owner 2026-12-07: the Claude 5-hour bar sat at 0 for 3 days after the CLI logged out)."""
    return 60 if window_minutes <= 1440 else 360


def _drop_superseded_windows(out: list[dict[str, Any]], measured: list[tuple[int, Optional[datetime], Optional[datetime]]],
                             now: datetime) -> list[dict[str, Any]]:
    """A plan can change its window length (Cursor went monthly -> weekly, 2026-11): the old window is then never re-measured,
    yet its last row (and a reset date in the past) would live on the panel for the whole history span as if it were current.
    A window is superseded when its reset has passed and the provider's other windows were measured much later than it."""
    stamps = [m for _, m, _ in measured if m is not None]
    if len(out) < 2 or not stamps:
        return out
    newest = max(stamps)
    gone = {w for w, m, r in measured if r is not None and r <= now and m is not None and newest - m > STALE_WINDOW_GAP}
    return [row for row in out if row["window_minutes"] not in gone]


def assess(provider: str, now: Optional[datetime] = None) -> Assessment:
    now = now or _now()
    if provider in UNBUDGETED or provider not in WINDOWS:
        return Assessment(provider, GREEN, "unbudgeted")
    windows = WINDOWS[provider]["windows"]
    history = events(provider, now - timedelta(minutes=max(windows) + 60))
    all_for_provider = events(provider)
    voids = [e for e in all_for_provider if e.get("type") == "limit_hit_void"]

    for hit in [e for e in all_for_provider if e.get("type") == "limit_hit"]:
        if _limit_hit_is_voided(hit, voids):
            continue
        try:
            until = _parse(hit.get("resets_at")) or (
                _parse(hit.get("at")) + timedelta(minutes=DEFAULT_LIMIT_RESET_MINUTES))
        except (TypeError, ValueError, OverflowError):
            continue
        if until is None:
            continue
        if until > now:
            return Assessment(provider, EXHAUSTED, "limit_hit", 1.0, 1.0, min(windows), _iso(until),
                              detail=f"refused at {hit.get('at', 'unknown')}: {str(hit.get('detail', ''))[:120]}")

    observed_windows = window_assessments(provider, now, history)
    if observed_windows:
        # Each plan window is an independent limit. The collector may append a
        # healthy weekly observation after an exhausted five-hour observation.
        severity = {GREEN: 0, UNDER: 0, YELLOW: 1, RED: 2, EXHAUSTED: 3}
        worst = max(observed_windows, key=lambda w: (severity[w["state"]], w["used_fraction"]))
        reset = _parse(worst["resets_at"])
        return Assessment(provider, worst["state"], "observed", worst["used_fraction"],
                          worst["forecast_fraction"], worst["window_minutes"],
                          worst["resets_at"] if not reset or reset > now else None,
                          worst["observed_age_minutes"], detail=f"source {worst['source']}")

    hits = [e for e in all_for_provider
            if e["type"] == "limit_hit" and e.get("consumed_at_hit") and not _limit_hit_is_voided(e, voids)]
    cons = {str(w): consumption(provider, w, now) for w in windows}
    for w in windows:
        ceilings = [h["consumed_at_hit"].get(str(w), {}).get("tokens", 0) for h in hits]
        ceiling = max(ceilings, default=0)
        if ceiling > 0:
            used = cons[str(w)]["tokens"] / ceiling
            return Assessment(provider, _state_for(used, None, provider, w), "estimated", round(used, 4), None, w,
                              consumption=cons, detail=f"ceiling learned from {len(hits)} refusal(s): {ceiling} tokens")
    return Assessment(provider, UNKNOWN, "unknown", consumption=cons,
                      detail="no observation and no learned ceiling yet")


def surplus(provider: str, now: Optional[datetime] = None) -> dict[str, Any]:
    """Read-only score from ledger observations, never collectors or consumption caches.

    Every observed window vetoes a bonus under pressure. Expired observations
    cannot manufacture surplus in a new, unobserved window.
    """
    now = now or _now()
    history = events(provider)
    enabled = surplus_enabled()
    windows = window_assessments(provider, now, history)
    states = {w["state"] for w in windows}
    state = next((s for s in (EXHAUSTED, RED, YELLOW, GREEN, UNDER) if s in states), UNKNOWN)
    voids = [e for e in history if e.get("type") == "limit_hit_void"]
    hits = [e for e in history if e.get("type") == "limit_hit" and not _limit_hit_is_voided(e, voids)]
    for hit in hits:
        try:
            until = _parse(hit.get("resets_at")) or (
                _parse(hit.get("at")) + timedelta(minutes=DEFAULT_LIMIT_RESET_MINUTES))
        except (TypeError, ValueError, OverflowError):
            continue
        if until is None:
            continue
        if until > now:
            state = EXHAUSTED
            break
    # The override may narrow the subscription allowlist, never add paid paths.
    enabled_providers = surplus_provider_allowlist()
    by_window = {w["window_minutes"]: w for w in windows}
    required = (tuple(by_window) if provider == "opencode"
                else SURPLUS_REQUIRED_WINDOWS.get(provider))
    incomplete = not required or any(
        w not in by_window or (age := by_window[w]["observed_age_minutes"]) < 0
        or age > SURPLUS_MAX_OBSERVATION_AGE_MINUTES
        or (obs := next((e for e in reversed(_live_observations(history)) if _window(e) == w), None)) is None
        or (measured := _measurement_at(obs)) is None
        or not 0 <= (now - measured).total_seconds() <= SURPLUS_MAX_OBSERVATION_AGE_MINUTES * 60
        for w in required)
    eligible = (enabled and not incomplete and provider in SURPLUS_PROVIDERS & enabled_providers
                and state in (GREEN, UNDER))          # UNDER is exactly the case surplus exists for: a tail that will otherwise be lost
    reason = "off" if not enabled else (
        "pressure" if state not in (GREEN, UNDER, UNKNOWN) else
        "no observation" if not windows else
        "provider disabled" if provider not in SURPLUS_PROVIDERS & enabled_providers else
        "missing or stale required window" if incomplete else
        "no fresh qualifying observation")
    reserves = provider_reserves(provider)
    result = {"provider": provider, "state": state, "window": None, "used": None,
              "reserve": reserve_for(provider), "usable": exhausted_at(provider),
              "reserves": reserves,
              "forecast": None, "hours_to_reset": None, "headroom": None,
              "bonus": 0.0, "eligible": False, "observed_age_minutes": None,
              "reason": reason}
    for w in windows:
        resets = _parse(w["resets_at"])
        if resets is None or resets <= now:
            continue
        age = w["observed_age_minutes"]
        observed = next((e for e in reversed(_live_observations(history))
                         if _window(e) == w["window_minutes"]), None)
        measured = _measurement_at(observed) if observed else None
        age_seconds = (now - measured).total_seconds() if measured else float("inf")
        if age_seconds < 0 or age_seconds > SURPLUS_MAX_OBSERVATION_AGE_MINUTES * 60:
            if result["window"] is None:
                result["reason"] = "stale observation (>30m)" if enabled else "off"
                result["observed_age_minutes"] = age
            continue
        hours = (resets - now).total_seconds() / 3600
        horizon = min(surplus_setting("SURPLUS_HORIZON_HOURS"),
                      surplus_setting("SURPLUS_HORIZON_FRACTION") * w["window_minutes"] / 60)
        urgency = max(0.0, min(1.0, (horizon - hours) / horizon)) if horizon else 0.0
        headroom = max(0.0, 1.0 - max(w["used_fraction"], w["forecast_fraction"] or 0.0))
        counts = eligible and headroom >= surplus_setting("SURPLUS_MIN_HEADROOM")
        bonus = surplus_setting("SURPLUS_MAX_BONUS") * headroom * urgency if counts else 0.0
        if result["window"] is None or bonus > result["bonus"]:
            result.update(window=w["window_minutes"], used=w["used_fraction"],
                          forecast=w["forecast_fraction"], hours_to_reset=hours,
                          headroom=headroom, bonus=bonus, eligible=counts,
                          observed_age_minutes=age,
                          reserve=reserve_for(provider, w["window_minutes"]),
                          usable=exhausted_at(provider, w["window_minutes"]),
                          reason="eligible" if counts else reason)
    return result


def order(candidates: list[tuple[str, Any]], now: Optional[datetime] = None) -> tuple[list[tuple[str, Any]], dict[str, dict]]:
    """Reorder (budget_key, payload) candidates by pressure; exhausted ones are dropped.

    The original order still breaks ties, so the routing table keeps its say while budgets are healthy.
    """
    now = now or _now()
    seen: dict[str, Assessment] = {}
    scores: dict[str, float] = {}
    # Ineligible providers cannot earn a bonus, so do not read their ledgers.
    enabled_providers = surplus_provider_allowlist()
    surplus_keys = SURPLUS_PROVIDERS & enabled_providers if surplus_enabled() else set()
    ranked = []
    for idx, (key, payload) in enumerate(candidates):
        if key not in seen:
            seen[key] = assess(key, now)
        a = seen[key]
        if a.state == EXHAUSTED:
            continue
        if a.state in (GREEN, UNDER) and key in surplus_keys and key not in scores:
            scores[key] = surplus(key, now)["bonus"]
        bonus = scores.get(key, 0.0)
        ranked.append((idx + PENALTY[a.state] - bonus, idx, key, payload))
    ranked.sort(key=lambda r: (r[0], r[1]))
    return [(k, p) for _, _, k, p in ranked], {k: a.to_dict() for k, a in seen.items()}


def status(now: Optional[datetime] = None) -> dict[str, dict[str, Any]]:
    return {p: assess(p, now).to_dict() for p in WINDOWS}
