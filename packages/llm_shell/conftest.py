"""Hermetic environment for the aorus_llm suite: the caller's AIYE_*/AORUS_* tuning never reaches a test.

Why (HUB-TEST-ENV-001, owner 2026-10-22): these tests inherit the environment of whoever starts them -
an interactive shell, or the hub, whose test commands carry the supervisor's environment. One machine-wide
tuning value was enough to fail a correct order: with AIYE_RESERVE_TOP=0.10 set during the burn,
``budget.exhausted_at()`` drops to 0.90, a cursor reading of exactly 0.90 counts as exhausted, and
``test_order_keeps_table_when_healthy_and_bends_under_pressure`` sees two providers instead of three.
The tests state their own assumptions; the machine must not add any.

The scrub runs at IMPORT time, not only in the fixture: ``aorus_llm`` reads AORUS_BUDGET_DIR and
AORUS_LLM_GATES_FILE into module constants when it is imported, and ``tests/conftest.py`` imports the
package. This file is the package-root conftest, so pytest loads it first. The session fixture keeps the
scrub in place for the whole run and puts the caller's own values back at the end.

Values a test sets itself (``monkeypatch.setenv``) are untouched: the fixture acts once at session start
and once at session end, and monkeypatch undoes its own changes per test.
"""
from __future__ import annotations

import os
import types
from collections.abc import Iterator

import pytest

PREFIXES = ("AIYE_", "AORUS_")


def scrub_environ() -> dict[str, str]:
    """Remove every AIYE_*/AORUS_* variable from os.environ; return what was removed."""
    removed = {k: os.environ[k] for k in list(os.environ) if k.upper().startswith(PREFIXES)}
    for key in removed:
        del os.environ[key]
    return removed


CALLER_ENV = scrub_environ()


@pytest.fixture(autouse=True, scope="session")
def hermetic_env() -> Iterator[dict[str, str]]:
    """Run the whole session without the caller's tuning variables; restore them afterwards."""
    scrub_environ()          # anything a plugin or another conftest set between the import above and now
    yield CALLER_ENV
    scrub_environ()
    os.environ.update(CALLER_ENV)


@pytest.fixture(scope="session")
def env_isolation() -> types.SimpleNamespace:
    """What this file scrubs and how, for the tests that check the scrub itself.

    Both conftest files are imported under the module name ``conftest`` and the deeper one wins, so a
    test cannot reach these helpers with ``import conftest``; it asks for them here instead.
    """
    return types.SimpleNamespace(prefixes=PREFIXES, scrub_environ=scrub_environ)
