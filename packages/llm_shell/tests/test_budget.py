"""Budget ledger: observations beat estimates, refusals exhaust a provider until reset,
pressure reorders candidates without overriding a healthy routing table."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from aorus_llm import budget, collectors

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(budget, "BUDGET_DIR", tmp_path / "budget")
    monkeypatch.setattr(collectors, "CLAUDE_PROJECTS", tmp_path / "no-claude")
    monkeypatch.setattr(collectors, "CODEX_SESSIONS", tmp_path / "no-codex")
    monkeypatch.setattr(budget, "_now", lambda: NOW)
    # Threshold tests pin the documented 7% interactive reserve; the host may set AIYE_RESERVE_TOP elsewhere.
    monkeypatch.setenv("AIYE_RESERVE_TOP", "0.07")
    with budget._events_lock:
        budget._EV_CACHE["key"], budget._EV_CACHE["rows"] = None, []


def iso(dt):
    return dt.isoformat(timespec="seconds")


def at(minutes_ago, event):
    """Append an event stamped in the past."""
    import json
    budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    with (budget.BUDGET_DIR / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": iso(NOW - timedelta(minutes=minutes_ago)), **event}) + "\n")


def _slow_scan(monkeypatch, calls, seconds=0.4, tokens=777):
    import time

    def scan(since, now):
        calls.append(1)
        time.sleep(seconds)
        return tokens
    monkeypatch.setattr(collectors, "claude_transcript_tokens", scan)


def test_concurrent_dashboard_requests_share_one_transcript_scan(monkeypatch):
    """2026-10-13: every request started its own multi-minute scan once the cache expired, and the hub's panel stopped answering."""
    import threading
    calls, got = [], []
    _slow_scan(monkeypatch, calls)
    since = NOW - timedelta(days=7)
    ts = [threading.Thread(target=lambda: got.append(budget._extra_tokens("claude", since, NOW))) for _ in range(8)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert len(calls) == 1 and got == [777] * 8


def test_expired_figure_is_served_while_one_background_scan_refreshes_it(monkeypatch):
    import json
    import time
    calls = []
    _slow_scan(monkeypatch, calls, tokens=900)
    since = NOW - timedelta(days=7)
    key = str(int((NOW - since).total_seconds() // 60))
    budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    old = NOW - timedelta(seconds=budget.CLAUDE_SCAN_TTL_SECONDS + 60)
    (budget.BUDGET_DIR / "claude_tokens_cache.json").write_text(json.dumps({key: {"at": iso(old), "tokens": 111}}), encoding="utf-8")
    t0 = time.monotonic()
    assert budget._extra_tokens("claude", since, NOW) == 111          # stale value at once, no waiting for the scan
    assert budget._extra_tokens("claude", since, NOW) == 111          # a second request does not start a second scan
    assert time.monotonic() - t0 < 0.3
    time.sleep(0.8)
    assert len(calls) == 1
    assert budget._extra_tokens("claude", since, NOW) == 900          # the background scan stored the fresh figure


def test_non_claude_providers_never_scan(monkeypatch):
    calls = []
    _slow_scan(monkeypatch, calls)
    assert budget._extra_tokens("cursor", NOW - timedelta(days=1), NOW) == 0 and not calls


def test_unknown_until_any_evidence():
    budget.record_usage("cursor", tokens=0)
    a = budget.assess("cursor")
    assert a.state == budget.UNKNOWN and a.basis == "unknown"
    assert a.consumption["43200"]["requests"] == 1


def test_local_models_are_never_budgeted():
    assert budget.assess("ollama").basis == "unbudgeted"
    budget.record_usage("ollama", tokens=10_000)
    assert not budget.events("ollama")


def test_observation_thresholds_and_forecast():
    # 90 h into a 168 h window with 60% used: average pace says 60% * 168/90 = 1.12 -> red although only 60% used now
    reset = iso(NOW + timedelta(hours=78))
    at(0, {"type": "observation", "provider": "codex", "used_fraction": 0.60, "window": 10080, "resets_at": reset, "source": "t"})
    a = budget.assess("codex")
    assert a.basis == "observed" and a.used_fraction == 0.60
    assert a.forecast_fraction == pytest.approx(0.60 * 168 / 90, abs=0.01)
    assert a.state == budget.RED


def test_early_burst_is_not_extrapolated_over_the_whole_window():
    # 24% used 15 h into a week-long window (9% elapsed): too early to forecast, must not turn the provider red
    reset = iso(NOW + timedelta(hours=153))
    at(10, {"type": "observation", "provider": "codex", "used_fraction": 0.05, "window": 10080, "resets_at": reset, "source": "t"})
    at(0, {"type": "observation", "provider": "codex", "used_fraction": 0.24, "window": 10080, "resets_at": reset, "source": "t"})
    a = budget.assess("codex")
    assert a.forecast_fraction is None and a.state == budget.GREEN


def test_window_reset_clears_old_observation():
    at(60, {"type": "observation", "provider": "codex", "used_fraction": 0.95, "window": 10080,
            "resets_at": iso(NOW - timedelta(minutes=5)), "source": "t"})
    assert budget.assess("codex").state == budget.GREEN


@pytest.mark.parametrize("exhausted_window,healthy_window", [(300, 10080), (10080, 300)])
def test_every_plan_window_can_exhaust_provider(exhausted_window, healthy_window):
    reset = iso(NOW + timedelta(hours=2))
    at(1, {"type": "observation", "provider": "claude", "used_fraction": .93,
           "window": exhausted_window, "resets_at": reset, "source": "stub collector"})
    at(0, {"type": "observation", "provider": "claude", "used_fraction": .10,
           "window": healthy_window, "resets_at": reset, "source": "stub collector"})
    assessment = budget.assess("claude")
    assert assessment.state == budget.EXHAUSTED
    assert assessment.window_minutes == exhausted_window
    assert assessment.used_fraction == .93


def test_reset_short_window_does_not_hide_live_weekly_reserve():
    at(60, {"type": "observation", "provider": "claude", "used_fraction": .98,
            "window": 300, "resets_at": iso(NOW - timedelta(minutes=5)), "source": "stub collector"})
    at(0, {"type": "observation", "provider": "claude", "used_fraction": .94,
           "window": 10080, "resets_at": iso(NOW + timedelta(days=2)), "source": "stub collector"})
    assert budget.assess("claude").window_minutes == 10080
    assert budget.assess("claude").state == budget.EXHAUSTED


def test_limit_hit_exhausts_until_reset_then_recovers():
    budget.record_limit_hit("claude", "Claude usage limit reached", resets_at=iso(NOW + timedelta(hours=2)))
    assert budget.assess("claude").state == budget.EXHAUSTED
    later = NOW + timedelta(hours=3)
    assert budget.assess("claude", now=later).state != budget.EXHAUSTED


def test_limit_hit_without_reset_uses_short_default_not_plan_window():
    # OLD behaviour (wrong): fell back to the provider's shortest plan window (claude=300 min,
    # anthropic_api=43200). NEW: DEFAULT_LIMIT_RESET_MINUTES so a bad marker heals itself.
    at(30, {"type": "limit_hit", "provider": "claude", "detail": "429", "resets_at": None, "consumed_at_hit": {}})
    assert budget.assess("claude").state == budget.EXHAUSTED  # 30 min < 60 min default
    at(90, {"type": "limit_hit", "provider": "opencode", "detail": "429", "resets_at": None, "consumed_at_hit": {}})
    assert budget.assess("opencode").state != budget.EXHAUSTED  # 90 min > 60 min default


def test_void_limit_hit_by_ref_stops_exhaustion():
    budget.record_limit_hit("tyumgu", "false quota from stdout prose",
                            resets_at=iso(NOW + timedelta(hours=24)), ref="jx-false-quota")
    assert budget.assess("tyumgu").state == budget.EXHAUSTED
    budget.void_limit_hit("tyumgu", "jx-false-quota", "context_overflow misclassified as limit")
    assert budget.assess("tyumgu").state != budget.EXHAUSTED


def test_void_limit_hit_by_same_at_stops_exhaustion():
    import json
    stamp = iso(NOW - timedelta(minutes=5))
    budget.BUDGET_DIR.mkdir(parents=True, exist_ok=True)
    with (budget.BUDGET_DIR / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "limit_hit", "provider": "claude", "detail": "bad",
                            "resets_at": iso(NOW + timedelta(hours=2)), "consumed_at_hit": {},
                            "at": stamp, "ref": ""}) + "\n")
        f.write(json.dumps({"type": "limit_hit_void", "provider": "claude", "ref": "",
                            "reason": "planted false positive", "at": stamp}) + "\n")
    assert budget.assess("claude").state != budget.EXHAUSTED


def test_ceiling_learned_from_refusal_turns_unknown_into_estimate():
    at(20000, {"type": "limit_hit", "provider": "opencode", "detail": "quota", "resets_at": iso(NOW - timedelta(days=13)),
               "consumed_at_hit": {"300": {"tokens": 100_000, "requests": 40}, "10080": {"tokens": 100_000, "requests": 40}}})
    budget.record_usage("opencode", tokens=70_000)
    a = budget.assess("opencode")
    assert a.basis == "estimated" and a.used_fraction == pytest.approx(0.70)
    assert a.state == budget.YELLOW     # an estimate has no forecast, so the old used-based band applies


def test_order_keeps_table_when_healthy_and_bends_under_pressure():
    cands = [("cursor", "c"), ("codex", "x"), ("opencode", "o")]
    ordered, _ = budget.order(cands)
    assert [k for k, _ in ordered] == ["cursor", "codex", "opencode"]
    budget.record_observation("cursor", 0.90, 43200, iso(NOW + timedelta(days=5)), "dashboard")
    ordered, info = budget.order(cands)
    assert [k for k, _ in ordered] == ["codex", "opencode", "cursor"]
    assert info["cursor"]["state"] == budget.RED
    budget.record_limit_hit("codex", "usage limit")
    ordered, _ = budget.order(cands)
    assert [k for k, _ in ordered] == ["opencode", "cursor"]


def test_codex_collector_records_snapshot_once(tmp_path, monkeypatch):
    import json
    d = tmp_path / "codex" / "2026" / "10" / "11"
    d.mkdir(parents=True)
    rec = {"timestamp": "2026-10-11T11:00:00Z", "type": "event_msg",
           "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 27.0, "window_minutes": 10080,
                                                                          "resets_at": 1791976052}}}}
    (d / "rollout-x.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    monkeypatch.setattr(collectors, "CODEX_SESSIONS", tmp_path / "codex")
    assert collectors.collect_codex()["used_fraction"] == 0.27
    assert collectors.collect_codex() is None
    assert budget.assess("codex").state in (budget.GREEN, budget.UNDER)   # 27% of a week: depending on where the window stands, corridor or a tail


def test_void_discards_earlier_observations_so_a_wrong_source_stops_driving_state():
    reset = iso(NOW + timedelta(hours=10))
    at(30, {"type": "observation", "provider": "opencode", "used_fraction": 0.01, "window": 10080, "resets_at": reset, "source": "token_plan/remains"})
    assert budget.assess("opencode").basis == "observed"
    budget.record_void("opencode", "token_plan/remains is not a balance")
    a = budget.assess("opencode")
    assert a.basis != "observed" and not budget.window_assessments("opencode")
    at(0, {"type": "observation", "provider": "opencode", "used_fraction": 0.4, "window": 43200, "resets_at": None, "source": "console estimate"})
    assert budget.assess("opencode").used_fraction == 0.4        # observations AFTER the void count again


def test_events_see_an_in_place_rewrite_of_the_last_record():
    import json
    budget.record_usage("cursor", tokens=1)
    assert budget.events()[0]["tokens"] == 1
    path = budget._events_path()
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[-1]["tokens"] = 99
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert budget.events()[0]["tokens"] == 99


def test_events_reread_only_when_the_ledger_file_changes(monkeypatch):
    calls = []
    real = budget._parse_events

    def wrapped(text):
        calls.append(1)
        return real(text)

    monkeypatch.setattr(budget, "_parse_events", wrapped)
    budget.record_usage("cursor", tokens=1)
    assert len(budget.events()) == 1
    assert len(budget.events()) == 1
    assert calls == [1]
    budget.record_usage("cursor", tokens=2)
    assert len(budget.events()) == 2
    assert calls == [1, 1]


def test_append_parses_only_the_new_lines_and_provider_filter_matches(monkeypatch):
    sizes = []
    real = budget._parse_events

    def wrapped(text):
        sizes.append(len(text.splitlines()))
        return real(text)

    monkeypatch.setattr(budget, "_parse_events", wrapped)
    for i in range(5):
        budget.record_usage("cursor", tokens=i + 1)
    budget.record_usage("codex", tokens=7)
    assert len(budget.events()) == 6                      # first read: full parse of 6 lines
    budget.record_usage("cursor", tokens=9)
    budget.record_usage("codex", tokens=8)
    assert sizes == [6]
    assert len(budget.events()) == 8
    assert sizes == [6, 2]                                # only the two appended lines were parsed
    assert [e["tokens"] for e in budget.events("codex")] == [7, 8]
    assert len(budget.events("cursor")) == 6 and budget.events("nobody") == []
    path = budget._events_path()                          # a foreign rewrite of earlier bytes falls back to a full parse
    path.write_text(path.read_text(encoding="utf-8").replace('"tokens": 9', '"tokens": 90'), encoding="utf-8")
    assert [e["tokens"] for e in budget.events("cursor")][-1] == 90


def test_concurrent_window_scans_keep_each_others_cache_keys(monkeypatch):
    import json
    import threading
    barrier = threading.Barrier(2)

    def scan(since, now):
        barrier.wait(timeout=5)
        return int((now - since).total_seconds())

    monkeypatch.setattr(collectors, "claude_transcript_tokens", scan)
    cache_path = budget.BUDGET_DIR / "claude_tokens_cache.json"
    got = {}

    def one(minutes):
        since = NOW - timedelta(minutes=minutes)
        got[minutes] = budget._scan_and_store(str(minutes), since, NOW, cache_path)

    threads = [threading.Thread(target=one, args=(m,)) for m in (300, 10080)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert set(cache) >= {"300", "10080"}
    assert got[300] and got[10080]


# --- overburn / corridor / underburn (owner 2026-11-26) ---------------------------------------------------------------

def _weekly(used, hours_left, provider="codex"):
    reset = iso(NOW + timedelta(hours=hours_left))
    budget.record_observation(provider, used, 10080, reset, "t")
    return budget.assess(provider)


def test_corridor_is_green_not_yellow():
    # 48% used with 71 h left: forecast 0.48*168/97 = 0.83, i.e. 89% of the usable 0.93 -> the corridor
    a = _weekly(0.48, 71)
    assert a.state == budget.GREEN


def test_underburn_when_the_forecast_leaves_a_tail():
    # 30% used with 71 h left: forecast 0.52 < 0.8 * 0.93 -> a tail of about 40% will be left
    a = _weekly(0.30, 71)
    assert a.state == budget.UNDER


def test_overburn_when_it_ends_before_the_reset():
    # 70% used with 71 h left: forecast 1.21 > 0.93 -> runs out before the reset
    a = _weekly(0.70, 71)
    assert a.state == budget.RED


def test_thresholds_are_relative_to_the_usable_budget_not_to_100_percent(monkeypatch):
    monkeypatch.delenv("AIYE_RESERVE_TOP", raising=False)      # the per-window reserve table applies only without the global override
    # same pace for both: 0.58 used with 60 h left of 168 -> forecast 0.58*168/108 = 0.902.
    # Claude weekly keeps 10% (usable 0.90): 0.902 > 0.90 -> overburn. Codex keeps 7% (usable 0.93): 0.902 is inside the corridor.
    reset = iso(NOW + timedelta(hours=60))
    budget.record_observation("claude", 0.58, 10080, reset, "t")
    budget.record_observation("codex", 0.58, 10080, reset, "t")
    cl = {x["window_minutes"]: x for x in budget.window_assessments("claude")}[10080]
    cx = {x["window_minutes"]: x for x in budget.window_assessments("codex")}[10080]
    assert cl["forecast_fraction"] == pytest.approx(0.902, abs=0.002) and cl["state"] == budget.RED
    assert cx["state"] == budget.GREEN


def test_five_hour_windows_never_show_underburn():
    reset = iso(NOW + timedelta(hours=2))
    budget.record_observation("codex2", 0.05, 300, reset, "t")
    w = {x["window_minutes"]: x for x in budget.window_assessments("codex2")}[300]
    assert w["state"] != budget.UNDER


def test_underburn_is_eligible_for_surplus_not_blocked_as_pressure():
    reset = iso(NOW + timedelta(hours=40))                 # inside the 48 h horizon, forecast low
    budget.record_observation("codex", 0.25, 10080, reset, "t")
    s = budget.surplus("codex")
    assert s["state"] == budget.UNDER and s["reason"] != "pressure"


def test_order_does_not_penalise_underburn():
    reset = iso(NOW + timedelta(hours=71))
    budget.record_observation("codex", 0.30, 10080, reset, "t")
    ordered, info = budget.order([("cursor", "c"), ("codex", "x")])
    assert info["codex"]["state"] == budget.UNDER
    assert budget.PENALTY[budget.UNDER] == 0


# --- the pace is the last day's, not the whole window's (owner 2026-11-26) ----------------------------------------------

def _obs(minutes_ago, used, hours_left, provider="codex", window=10080):
    at(minutes_ago, {"type": "observation", "provider": provider, "used_fraction": used, "window": window,
                     "resets_at": iso(NOW + timedelta(hours=hours_left)), "source": "t"})


def test_four_idle_days_then_a_burst_is_overburn_not_corridor():
    # day 5 of 7 (48 h left): nothing for four days, then 0 -> 25% -> 50% over the last day.
    # whole-window average says 0.5*168/120 = 0.70 (corridor); the last day's pace says 0.5 + 0.5*48/24 = 1.5 -> runs out.
    _obs(1440, 0.0, 48); _obs(720, 0.25, 48); _obs(0, 0.50, 48)
    w = budget.window_assessments("codex")[0]
    assert w["forecast_average"] == pytest.approx(0.70, abs=0.01)
    assert w["forecast_basis"] == "recent" and w["forecast_fraction"] > 1.0
    assert w["state"] == budget.RED


def test_early_burst_then_a_day_of_silence_is_underburn_not_corridor():
    # 55% used long ago, nothing since: the average says 0.55*168/120 = 0.77 (corridor), the last day says it stays 0.55 -> a tail.
    _obs(1440, 0.55, 48); _obs(720, 0.55, 48); _obs(0, 0.55, 48)
    w = budget.window_assessments("codex")[0]
    assert w["forecast_average"] == pytest.approx(0.77, abs=0.01)
    assert w["forecast_fraction"] == pytest.approx(0.55) and w["forecast_basis"] == "recent"
    assert w["state"] == budget.UNDER


def test_too_short_a_ledger_falls_back_to_the_average():
    _obs(60, 0.40, 48); _obs(0, 0.42, 48)          # only an hour of history: not enough to call a pace
    w = budget.window_assessments("codex")[0]
    assert w["forecast_basis"] == "average" and w["forecast_fraction"] == w["forecast_average"]


def test_observations_of_the_previous_cycle_are_not_a_pace():
    # last cycle ended 40 h ago at 95%; the new cycle started from 0 and sits at 10% now: the old 95% must not count as consumption
    at(1500, {"type": "observation", "provider": "codex", "used_fraction": 0.95, "window": 10080,
              "resets_at": iso(NOW - timedelta(hours=26)), "source": "t"})
    _obs(1300, 0.0, 168 - 4); _obs(0, 0.10, 168 - 4)   # new cycle: 4 h in... resets_at 164 h ahead
    w = budget.window_assessments("codex")[0]
    assert w["used_fraction"] == pytest.approx(0.10)
    assert w["state"] != budget.RED


def test_a_dip_in_a_noisy_reading_is_not_negative_consumption():
    _obs(1440, 0.50, 48); _obs(0, 0.49, 48)
    w = budget.window_assessments("codex")[0]
    assert w["forecast_fraction"] == pytest.approx(0.49)


def test_five_hour_windows_still_use_the_average_only():
    reset = 3
    at(240, {"type": "observation", "provider": "codex2", "used_fraction": 0.10, "window": 300, "resets_at": iso(NOW + timedelta(hours=reset)), "source": "t"})
    at(0, {"type": "observation", "provider": "codex2", "used_fraction": 0.20, "window": 300, "resets_at": iso(NOW + timedelta(hours=reset)), "source": "t"})
    w = [x for x in budget.window_assessments("codex2") if x["window_minutes"] == 300][0]
    assert w["forecast_basis"] in ("average", None)
