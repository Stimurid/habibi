"""Hermetic environment for the hub test suite.

The hub reads AIYE_* variables from the process environment at call time
(AIYE_EXEC_JOB_ID in ``submit``/``validate``, AIYE_MODEL_GUARD,
AIYE_CODING_CEILING, AIYE_BALANCE,
AIYE_SURPLUS, ...) and a few at import time (AIYE_EXECUTOR_ROOT, ...). When the
suite runs inside a hub job - as agents do while working - the ambient values
(a real parent job id, depth) leak into the tests and fail them.

Every test module imports this module as its FIRST statement (a guard test in
``test_hermetic_env.py`` checks the module source with ``ast``). Importing it:

1. saves the caller's ORIGINAL AIYE_* variables (once per process);
2. removes every AIYE_* variable from ``os.environ`` and applies ``TEST_BASELINE``,
   so import-time reads in the hub modules see a clean environment (and
   subprocesses spawned by tests inherit it);
3. wraps ``unittest.TestCase.run`` once, so that EVERY test - including future
   test classes - runs inside ``hermetic_env()``: all AIYE_* variables are
   cleared, the fixed ``TEST_BASELINE`` is applied, and the previous state is
   restored afterwards, whatever the test did to it;
4. wraps the outermost ``unittest.TestSuite.run`` so that the caller's ORIGINAL
   AIYE_* variables are put back when the suite finishes (and re-scrubbed if
   another suite starts in the same process), and registers the same restore
   with ``atexit`` for runners that do not go through ``TestSuite.run``.

``setUpClass``/``setUpModule`` run outside ``TestCase.run`` and are NOT covered;
the guard test fails if a test module uses them.

The scrub is by PREFIX, so it covers every AIYE_* name without a list to keep up to
date - the owner's machine-wide tuning (AIYE_RESERVE_TOP, AIYE_CODING_CEILING,
AIYE_TOP_GATE, AIYE_SAMPLING, AIYE_TYUMGU_*, ...) included. ``AMBIENT`` in
test_hermetic_env.py names them one by one so a narrowed scrub cannot pass the guard.

One hole it cannot close from here: ``executor.child_env`` fills names the process does
NOT have from HKCU\\Environment, so a value persisted with setx comes back for a child
even after this scrub. That is deliberate for agent processes; for the hub's own test
commands ``pipeline.sanitised_env`` removes it again (HUB-TEST-ENV-001).

``TEST_BASELINE`` is the only deliberate AIYE_* set: the ticket gate is off
(the gate itself is tested in test_ticket_gate.py with an explicit "1"), and
the SESHAT prepaid knobs are the documented defaults (``off`` / ``service``)
so ``seshat_setting()`` does not fall through to the live hub
``seshat_config.json``. Tests that need another SESHAT state set the env
themselves.

``ISOLATED_SOURCES`` is the same idea for the paths that are NOT named
AIYE_*: the budget ledger (``AORUS_BUDGET_DIR``) and the local provider
sources (``CLAUDE_PROJECTS_DIR``, ``CODEX_SESSIONS_DIR``,
``CODEX2_SESSIONS_DIR``). They are set once, at import, into the isolated
root, and they are not part of ``TEST_BASELINE`` (which stays AIYE_* only,
so the guard test can compare it with the scrubbed environment).

Why it matters - two failures that are the machine's state, not the code's:

* the live ledger can REFUSE a submit. ``validate()`` reads the agent's
  budget row and raises ``BUDGET_RESERVE_EXHAUSTED`` when the owner's
  reserve is spent (codex was exhausted on 2026-12-23), so a test that
  submits a job failed for a reason that had nothing to do with the test;
* the live Claude transcripts are read on every claude assessment:
  ``collectors.claude_transcript_tokens`` walks every local session file
  (hundreds of MB, ~30 s measured). Every submit paid that scan, so a
  20-second race test lost its race and a whole module ran past the
  300-second module timeout.

Tests that need the real sources patch them themselves (``test_executor.isolate_budget``).

Git identity is NOT process-wide here: a test (or ``ExecBase.setUp``) that makes
commits calls ``use_git_identity(self)``, which sets GIT_AUTHOR_*/GIT_COMMITTER_*
for that one test and removes them with ``addCleanup``.
"""
from __future__ import annotations

import atexit
import contextlib
import os
import unittest
from unittest import mock

PREFIX = "AIYE_"
import tempfile as _tempfile

# The live hub root holds state/project-registry-active (since 2eb15bb): with it the registry is STRICT (live projects.json
# only, no source fallback), which broke ~60 registry-dependent tests run outside a hub job. The suite gets an empty root.
_ISOLATED_ROOT = _tempfile.mkdtemp(prefix="aiye-test-root-")
atexit.register(lambda: __import__("shutil").rmtree(_ISOLATED_ROOT, ignore_errors=True))

TEST_BASELINE = {
    "AIYE_EXECUTOR_ROOT": _ISOLATED_ROOT,
    # without it branch_manager.manager() opens the LIVE C:/AI/llm/aiye-executor/branch-manager database and every code-job
    # admission a test makes (POLICY_OBSERVED, PATH_SCOPED_ADMISSION, consumed exceptions) lands in the owner's ledger
    "AIYE_BRANCH_MANAGER_ROOT": _ISOLATED_ROOT + "/branch-manager",
    "AIYE_TICKET_REQUIRED": "0",
    "AIYE_SESHAT_PREPAID_GATE": "off",
    "AIYE_SESHAT_ISSUER_MODE": "service",
    "AIYE_IN_PLACE_DEFAULT": "off",   # code jobs default to the project folder in production; the suite's worktree tests opt in below
    "AIYE_PLAN_PROBES": "off",     # the hourly subscription probe runs a real CLI; tests opt in explicitly
}

# Sources that are read through env vars that are not named AIYE_* (the scrub only covers the AIYE_ prefix,
# so these would otherwise point at the owner's LIVE machine): the budget ledger and the local provider sources.
# They are read at import time by budget.py / collectors.py, and test_support is imported first by every test
# module, so setting them here is enough for the whole suite.
ISOLATED_SOURCES = {
    "AORUS_BUDGET_DIR": _ISOLATED_ROOT + "/budget",        # budget.BUDGET_DIR: the live ledger can refuse a submit
    "CLAUDE_PROJECTS_DIR": _ISOLATED_ROOT + "/no-claude",  # collectors.CLAUDE_PROJECTS: the transcript scan costs ~30 s
    "CODEX_SESSIONS_DIR": _ISOLATED_ROOT + "/no-codex",    # collectors.CODEX_SESSIONS
    "CODEX2_SESSIONS_DIR": _ISOLATED_ROOT + "/no-codex2",  # collectors.CODEX2_SESSIONS
}
# Child processes the tests start (fake agents are `python -c ...`) print Cyrillic; without UTF-8 mode a Windows python
# writes it in cp1251 and the hub reads it as UTF-8, so a test passes or fails with the caller's shell. The hub starts its
# own agents with PYTHONUTF8=1 (executor.child_env), and so does the suite.
os.environ.setdefault("PYTHONUTF8", "1")

GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def _aiye_keys() -> list[str]:
    return [k for k in os.environ if k.upper().startswith(PREFIX)]


def scrub_environ() -> dict[str, str]:
    """Remove every AIYE_* variable; return what was removed."""
    removed = {k: os.environ[k] for k in _aiye_keys()}
    for k in removed:
        del os.environ[k]
    return removed


@contextlib.contextmanager
def hermetic_env(extra: dict[str, str] | None = None):
    """Clear all AIYE_* variables, apply the baseline (+extra), restore on exit."""
    saved = scrub_environ()
    os.environ.update(TEST_BASELINE)
    if extra:
        os.environ.update(extra)
    try:
        yield
    finally:
        scrub_environ()
        os.environ.update(saved)


def use_git_identity(case: unittest.TestCase) -> None:
    """Give THIS test a git identity (for throwaway repos); removed again when the test ends."""
    patcher = mock.patch.dict(os.environ, GIT_IDENTITY)
    patcher.start()
    case.addCleanup(patcher.stop)


# ---- process-wide state: the caller's original AIYE_* values -------------------------------------------
# Kept on the installed wrapper so a reload of this module reuses it instead of mistaking the
# already-scrubbed environment for the caller's.
_STATE: dict = getattr(unittest.TestCase.run, "_aiye_state", None) or {}


def original_environ() -> dict[str, str]:
    """The AIYE_* variables the process had before the first import of this module."""
    return dict(_STATE["original"])


def enter_hermetic() -> None:
    """Scrub AIYE_* and apply the baseline (no-op when already scrubbed)."""
    if not _STATE["scrubbed"]:
        _STATE["original"] = scrub_environ()
        os.environ.update(TEST_BASELINE)
        _STATE["scrubbed"] = True


def restore_original_environ() -> None:
    """Put the caller's original AIYE_* variables back (no-op when already restored)."""
    if _STATE["scrubbed"]:
        scrub_environ()
        os.environ.update(_STATE["original"])
        _STATE["scrubbed"] = False


def install() -> None:
    """Make every unittest.TestCase hermetic and restore the caller's AIYE_* afterwards (idempotent)."""
    original = unittest.TestCase.run
    if getattr(original, "_aiye_hermetic", False):
        return

    def run(self, result=None):
        with hermetic_env():
            return original(self, result)

    run._aiye_hermetic = True  # type: ignore[attr-defined]
    run._aiye_original = original  # type: ignore[attr-defined]
    run._aiye_state = _STATE  # type: ignore[attr-defined]
    run.__doc__ = original.__doc__
    unittest.TestCase.run = run  # type: ignore[method-assign]

    original_suite_run = unittest.TestSuite.run

    def suite_run(self, result, debug=False):
        if _STATE["depth"] == 0:
            enter_hermetic()
        _STATE["depth"] += 1
        try:
            return original_suite_run(self, result, debug)
        finally:
            _STATE["depth"] -= 1
            if _STATE["depth"] == 0:
                restore_original_environ()

    suite_run._aiye_original = original_suite_run  # type: ignore[attr-defined]
    suite_run.__doc__ = original_suite_run.__doc__
    unittest.TestSuite.run = suite_run  # type: ignore[method-assign]
    atexit.register(restore_original_environ)


if not _STATE:
    _STATE.update(original=scrub_environ(), scrubbed=True, depth=0)
    os.environ.update(TEST_BASELINE)
os.environ.update(ISOLATED_SOURCES)   # the budget ledger and the provider sources are the owner's, not the suite's
install()
