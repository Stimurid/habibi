"""Per-window reserve arithmetic (HUB-5H-GUARD-001).

The global 7% cutoff is today's emergency/global mode. Per-window mode keeps
Claude's 5-hour window at 30% reserve so the owner and orchestrator keep room.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from aorus_llm import budget

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(budget, "BUDGET_DIR", tmp_path / "budget")
    monkeypatch.setattr(budget, "_now", lambda: NOW)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def test_default_mode_is_per_window():
    assert budget.reserve_mode() == "per_window"


def test_per_window_defaults():
    assert budget.reserve_for("claude", 300) == pytest.approx(0.30)
    assert budget.reserve_for("claude", 10080) == pytest.approx(0.10)
    assert budget.reserve_for("codex", 10080) == pytest.approx(0.05)
    assert budget.reserve_for("codex2", 300) == pytest.approx(0.05)
    assert budget.reserve_for("codex2", 10080) == pytest.approx(0.05)
    assert budget.reserve_for("cursor", 43200) == pytest.approx(0.05)
    assert budget.reserve_for("opencode", 300) == pytest.approx(0.05)


def test_claude_five_hour_window_exhausts_at_seventy_percent(monkeypatch):
    monkeypatch.delenv("AIYE_RESERVE_TOP", raising=False)
    reset = iso(NOW + timedelta(hours=2))
    budget.record_observation("claude", 0.70, 300, reset, "stub")
    budget.record_observation("claude", 0.10, 10080, reset, "stub")
    a = budget.assess("claude")
    assert a.state == budget.EXHAUSTED
    assert a.window_minutes == 300
    windows = {w["window_minutes"]: w for w in budget.window_assessments("claude")}
    assert windows[300]["reserve"] == pytest.approx(0.30)
    assert windows[300]["usable"] == pytest.approx(0.70)
    assert windows[10080]["reserve"] == pytest.approx(0.10)
    assert windows[10080]["state"] in (budget.GREEN, budget.UNDER)   # 10% used, healthy: the corridor or a tail


def test_claude_five_hour_just_under_reserve_is_not_exhausted(monkeypatch):
    monkeypatch.delenv("AIYE_RESERVE_TOP", raising=False)
    reset = iso(NOW + timedelta(hours=2))
    budget.record_observation("claude", 0.69, 300, reset, "stub")
    a = budget.assess("claude")
    assert a.state != budget.EXHAUSTED
    assert a.window_minutes == 300


def test_global_mode_restores_the_single_seven_percent_reserve(monkeypatch):
    monkeypatch.setenv("AIYE_RESERVE_MODE", "global")
    monkeypatch.delenv("AIYE_RESERVE_TOP", raising=False)
    assert budget.reserve_mode() == "global"
    assert budget.reserve_for("claude", 300) == pytest.approx(budget.RESERVE_TOP)
    assert budget.reserve_for("claude", 10080) == pytest.approx(budget.RESERVE_TOP)
    assert budget.reserve_for("cursor", 43200) == pytest.approx(budget.RESERVE_TOP)
    reset = iso(NOW + timedelta(hours=2))
    budget.record_observation("claude", 0.70, 300, reset, "stub")
    assert budget.assess("claude").state != budget.EXHAUSTED
    budget.record_observation("claude", 0.95, 300, reset, "stub")
    assert budget.assess("claude").state == budget.EXHAUSTED


def test_env_override_wins_in_both_modes(monkeypatch):
    monkeypatch.setenv("AIYE_RESERVE_TOP", "0.01")
    for mode in ("per_window", "global"):
        monkeypatch.setenv("AIYE_RESERVE_MODE", mode)
        assert budget.reserve_for("claude", 300) == pytest.approx(0.05)
        assert budget.exhausted_at("claude", 300) == pytest.approx(0.95)


def test_surplus_reports_the_active_reserve_of_the_displayed_window(monkeypatch):
    monkeypatch.delenv("AIYE_RESERVE_TOP", raising=False)
    reset = iso(NOW + timedelta(hours=10))
    budget.record_observation("claude", 0.20, 300, reset, "stub")
    budget.record_observation("claude", 0.05, 10080, reset, "stub")
    score = budget.surplus("claude", NOW)
    assert score["reserve"] == pytest.approx(budget.reserve_for("claude", score["window"]))
    assert score["reserves"][300] == pytest.approx(0.30)
    assert score["reserves"][10080] == pytest.approx(0.10)


def test_collect_interval_is_two_minutes_when_hot_or_running():
    assert budget.collect_interval_seconds(newest_used=0.49, running=False) == 600
    assert budget.collect_interval_seconds(newest_used=0.50, running=False) == 120
    assert budget.collect_interval_seconds(newest_used=0.10, running=True) == 120
    assert budget.collect_interval_seconds(newest_used=None, running=False) == 600


def test_providers_due_for_collect_honours_per_provider_interval():
    last = {"claude": 1000.0, "codex": 1000.0}
    now = 1000.0 + 180
    due = budget.providers_due_for_collect(
        last_collected=last, now=now,
        newest_used={"claude": 0.60, "codex": 0.10},
        running=set())
    assert "claude" in due
    assert "codex" not in due
    due_running = budget.providers_due_for_collect(
        last_collected=last, now=now,
        newest_used={"claude": 0.10, "codex": 0.10},
        running={"codex"})
    assert "codex" in due_running


def test_running_job_estimate_adds_tokens_per_job_between_readings():
    extra = budget.running_job_used_estimate(2, 80_000, 400_000)
    assert extra == pytest.approx(0.40)
    assert budget.adjust_used(0.40, extra) == pytest.approx(0.80)
    assert budget.running_job_used_estimate(0, 80_000, 400_000) == 0.0
    assert budget.running_job_used_estimate(2, None, 400_000) == 0.0
    assert budget.running_job_used_estimate(2, 80_000, None) == 0.0


def test_claude_parallel_cap_table():
    assert budget.claude_parallel_cap(0.00) == 3
    assert budget.claude_parallel_cap(0.39) == 3
    assert budget.claude_parallel_cap(0.40) == 2
    assert budget.claude_parallel_cap(0.54) == 2
    assert budget.claude_parallel_cap(0.55) == 1
    assert budget.claude_parallel_cap(0.69) == 1
    assert budget.claude_parallel_cap(0.70) == 0
    assert budget.claude_parallel_cap(0.90) == 0


def test_window_superseded_by_a_plan_change_is_dropped_not_shown_as_current():
    """Cursor monthly -> weekly (2026-11): the old monthly row (reset in the past, never re-measured) must not stay on the panel."""
    old_at = NOW - timedelta(days=19)
    budget.record_observation("cursor", 0.97, 43200, iso(NOW - timedelta(days=16)), "old monthly")
    ev = budget.events("cursor")
    assert ev
    path = budget._events_path()
    import json
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[-1]["at"] = iso(old_at)
    rows[-1]["observed_at"] = iso(old_at)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    budget.record_observation("cursor", 0.32, 10080, iso(NOW + timedelta(days=1)), "weekly")
    windows = budget.window_assessments("cursor")
    assert [w["window_minutes"] for w in windows] == [10080]
    assert budget.assess("cursor").window_minutes == 10080


def test_window_that_merely_expired_between_collections_is_kept():
    budget.record_observation("claude", 0.5, 300, iso(NOW - timedelta(minutes=5)), "stub")
    budget.record_observation("claude", 0.1, 10080, iso(NOW + timedelta(days=2)), "stub")
    assert {w["window_minutes"] for w in budget.window_assessments("claude")} == {300, 10080}
