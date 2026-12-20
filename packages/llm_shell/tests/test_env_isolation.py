"""The suite ignores the caller's AIYE_*/AORUS_* tuning (HUB-TEST-ENV-001).

The hub runs these tests with the supervisor's environment, so any machine-wide tuning value used to
decide their outcome: with AIYE_RESERVE_TOP=0.10 a cursor reading of 0.90 counted as exhausted and
test_budget.py::test_order_keeps_table_when_healthy_and_bends_under_pressure failed on correct code.
The root conftest scrubs those variables; these tests check the scrub from inside the session and,
for the real failure mode, by running a child pytest with the variables set in its parent environment.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from aorus_llm import budget

PACKAGE = Path(__file__).resolve().parent.parent
# The values that made the hub report TESTS_FAILED on 2026-10-22, plus names of both prefixes that no
# test sets itself, so a narrowed scrub cannot pass this file.
LEAKY = {"AIYE_RESERVE_TOP": "0.10", "AIYE_CODING_CEILING": "off", "AIYE_SAMPLING": "1",
         "AIYE_TOP_GATE": "off", "AORUS_BUDGET_DIR": r"C:\nonexistent-budget-dir"}
# Marks the child pytest below. Deliberately not an AIYE_/AORUS_ name: those are scrubbed, and the
# child must be able to see this one in order not to spawn a grandchild for every nested run.
CHILD_MARKER = "LLM_SHELL_ENV_ISOLATION_CHILD"
in_child = pytest.mark.skipif(os.environ.get(CHILD_MARKER) == "1",
                              reason="already the child run of this test; spawning again would not terminate")


def child_env(**extra: str) -> dict[str, str]:
    return {**os.environ, **LEAKY, "PYTHONPATH": "src", CHILD_MARKER: "1", **extra}


def test_no_tuning_variable_is_visible_inside_a_test(env_isolation):
    assert [k for k in os.environ if k.upper().startswith(env_isolation.prefixes)] == []


def test_the_session_fixture_reports_exactly_what_it_took_from_the_caller(env_isolation, hermetic_env):
    assert all(name.upper().startswith(env_isolation.prefixes) for name in hermetic_env)
    assert not set(hermetic_env) & set(os.environ)


def test_the_reserve_is_the_code_default_not_the_machines():
    assert budget.reserve_top() == budget.RESERVE_TOP
    assert budget.exhausted_at() == pytest.approx(1.0 - budget.RESERVE_TOP)


def test_a_test_may_still_set_a_variable_for_itself(monkeypatch):
    monkeypatch.setenv("AIYE_RESERVE_TOP", "0.25")
    assert budget.reserve_top() == pytest.approx(0.25)


def test_scrub_returns_what_it_removed_and_leaves_other_names_alone(env_isolation, monkeypatch):
    monkeypatch.setenv("AIYE_SOMETHING", "1")
    monkeypatch.setenv("AORUS_SOMETHING", "2")
    monkeypatch.setenv("KEEP_ME", "3")
    assert env_isolation.scrub_environ() == {"AIYE_SOMETHING": "1", "AORUS_SOMETHING": "2"}
    assert os.environ["KEEP_ME"] == "3"
    assert env_isolation.scrub_environ() == {}


@in_child
def test_the_suite_passes_with_the_tuning_variables_set_in_the_parent_environment():
    """The regression itself: a child pytest whose parent carries the burn settings is still green."""
    proc = subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"],
                          cwd=str(PACKAGE), env=child_env(), capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]


@in_child
def test_the_callers_values_are_put_back_when_the_session_ends():
    """A child session started with the burn settings reports them again at exit, unchanged."""
    probe = ("import os, sys, pytest\n"
             "code = pytest.main(['-q', '-p', 'no:cacheprovider', 'tests/test_profiles.py'])\n"
             "print('AFTER', sorted((k, v) for k, v in os.environ.items() "
             "if k.upper().startswith(('AIYE_', 'AORUS_'))))\n"
             "sys.exit(code)\n")
    proc = subprocess.run([sys.executable, "-c", probe], cwd=str(PACKAGE), env=child_env(),
                          capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]
    assert "AFTER " + repr(sorted(LEAKY.items())) in proc.stdout, proc.stdout[-4000:]
