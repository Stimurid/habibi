"""Run the hub unit suite module-by-module in parallel, with one unittest summary.

Why not ``python -m unittest discover`` directly: the suite is ~1190 tests and
takes 482.8 s in one process, and it runs inside every hub pipeline step, so
every order waits on it. The tests are already hermetic per module
(``test_support`` scrubs ``AIYE_*`` per test), and the modules do not share
state, so they can run at the same time: 123.4 s here, same pass/skip set.
Measurements and per-module numbers are in TEST_TIMINGS.md.

Shape (HUB-TEST-SPEED-001):

* the parent discovers test modules the same way ``discover -p test_*.py`` does
  (top-level ``test_*.py`` plus ``test_*.py`` inside importable sub-packages);
* a ``ProcessPoolExecutor`` of ``--workers`` processes (default ``min(4, cpu)``;
  this machine is RAM-limited, so the default is capped at 4) runs one task per
  module;
* each task launches **its own interpreter** for that module
  (``run_tests_parallel.py --worker <module>``), so ``test_support``'s
  process-wide ``AIYE_*`` scrub and its ``TestCase.run`` wrapper stay exactly as
  isolated as they are under plain discovery. The pool worker itself is only a
  launcher: that is what lets one module time out or crash the interpreter
  without taking the pool - and the other modules' results - down with it;
* the child writes its counts and tracebacks as JSON to a result file (not
  stdout, which the tests themselves write to), and the parent merges everything
  into the usual ``Ran N tests in X s`` / ``FAILED (failures=.., errors=..)``
  report and exit code.

The pass/skip set is identical to discovery: the child uses the stock
``unittest`` loader and result, and reports ``testsRun``, failures, errors,
skips, expected failures and unexpected successes unchanged.

Fallback (always available, no behaviour difference, just slower):

    python -m unittest discover -p "test_*.py"
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
SELF = str(Path(__file__).resolve())
DEFAULT_WORKERS = min(4, os.cpu_count() or 1)

# List scheduling: start the long modules first, or the run ends with one worker
# finishing a 55 s module while the other three idle. Alphabetically test_new_repo
# and test_plan are submitted 48th and 54th of 78, which measured 154.2 s against
# 123.4 s for this order (2026-10-22, --workers 1 seconds in TEST_TIMINGS.md).
# A hint only: a stale or missing entry costs packing, never correctness, and
# test_run_tests_parallel.py checks that every name here still exists.
SLOW_FIRST = ("test_new_repo", "test_plan", "test_executor", "test_code_deliverable",
              "test_hub_plan_loop", "test_acceptance_gates", "test_default_base", "test_report",
              "test_pipeline", "test_ecology_preflight", "test_supervisor_lifecycle", "test_hermetic_env")
DEFAULT_TIMEOUT = 300.0
SEPARATOR1 = "=" * 70
SEPARATOR2 = "-" * 70


# ---- discovery ----------------------------------------------------------------------------------------

def discover_modules(start: Path, pattern: str = "test_*.py") -> list[str]:
    """Importable module names for the test files ``unittest discover`` would pick up.

    Mirrors discovery: files in ``start`` itself, and files in sub-directories
    that are importable packages all the way down (every level has ``__init__.py``).
    """
    modules = [p.stem for p in start.glob(pattern)]
    for path in start.rglob(pattern):
        parts = path.relative_to(start).parts[:-1]
        if not parts:
            continue
        if all((start.joinpath(*parts[:i]) / "__init__.py").is_file() for i in range(1, len(parts) + 1)):
            modules.append(".".join((*parts, path.stem)))
    return sorted(modules)


def order_modules(modules: list[str], slow_first: tuple[str, ...] = SLOW_FIRST) -> list[str]:
    """The known-slow modules first (in SLOW_FIRST order), then everything else alphabetically."""
    known = [m for m in slow_first if m in set(modules)]
    return known + sorted(set(modules) - set(known))


# ---- child: run one module ----------------------------------------------------------------------------

class TimingResult(unittest.TestResult):
    """Stock result, plus the wall-clock duration of every test (for ``--durations``)."""

    def __init__(self):
        super().__init__()
        self.timings: list[list] = []
        self._started = 0.0

    def startTest(self, test):
        self._started = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        self.timings.append([test.id(), time.perf_counter() - self._started])


def run_module(module: str, failfast: bool = False) -> dict:
    """Run one test module in this process and return a JSON-able result record."""
    started = time.perf_counter()
    result = TimingResult()
    result.failfast = failfast
    try:
        suite = unittest.defaultTestLoader.loadTestsFromName(module)
    except Exception:                                    # loader normally reports this as _FailedTest
        import traceback
        return {"module": module, "tests": 0, "duration": time.perf_counter() - started, "timings": [],
                "failures": [], "errors": [[module, traceback.format_exc()]],
                "skipped": [], "expected_failures": 0, "unexpected_successes": []}
    suite.run(result)
    return {
        "module": module,
        "tests": result.testsRun,
        "duration": time.perf_counter() - started,
        "timings": result.timings,
        "failures": [[t.id(), tb] for t, tb in result.failures],
        "errors": [[t.id(), tb] for t, tb in result.errors],
        "skipped": [[t.id(), reason] for t, reason in result.skipped],
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": [t.id() for t in result.unexpectedSuccesses],
    }


def _child_main(module: str, result_file: str, failfast: bool) -> int:
    sys.path.insert(0, os.getcwd())                      # the start directory, not this script's directory
    record = run_module(module, failfast=failfast)
    Path(result_file).write_text(json.dumps(record), encoding="utf-8")
    return 0


# ---- parent: one task = one child interpreter -----------------------------------------------------------

def crash_record(module: str, duration: float, reason: str, output: str) -> dict:
    """A module whose interpreter died or timed out, shaped like a normal result record."""
    detail = f"{reason}\n{output.strip()}" if output.strip() else reason
    return {"module": module, "tests": 0, "duration": duration, "timings": [], "failures": [],
            "errors": [[module, detail]], "skipped": [], "expected_failures": 0,
            "unexpected_successes": []}


def run_module_in_subprocess(module: str, failfast: bool = False,
                             timeout: float = DEFAULT_TIMEOUT, start: str = str(HERE)) -> dict:
    """Run one module in a fresh interpreter; never raise - a dead child becomes an error record."""
    started = time.perf_counter()
    handle, result_file = tempfile.mkstemp(prefix="hubtest-", suffix=".json")
    os.close(handle)
    argv = [sys.executable, SELF, "--worker", module, "--result-file", result_file]
    if failfast:
        argv.append("--failfast")
    try:
        proc = subprocess.run(argv, cwd=start, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
        output = proc.stdout + proc.stderr
        try:
            record = json.loads(Path(result_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return crash_record(module, time.perf_counter() - started,
                                f"module interpreter wrote no result (exit code {proc.returncode})", output)
        record["duration"] = time.perf_counter() - started
        return record
    except subprocess.TimeoutExpired as exc:
        return crash_record(module, time.perf_counter() - started,
                            f"module timed out after {timeout:g}s", (exc.stdout or "") + (exc.stderr or ""))
    finally:
        try:
            os.unlink(result_file)
        except OSError:
            pass


# ---- parent: merge and report ----------------------------------------------------------------------------

def _is_bad(record: dict) -> bool:
    return bool(record["failures"] or record["errors"] or record["unexpected_successes"])


def slowest_tests(records: list[dict], count: int) -> list[list]:
    """The ``count`` slowest individual tests across every module, slowest first."""
    everything = [entry for record in records for entry in record["timings"]]
    return sorted(everything, key=lambda entry: -entry[1])[:count]


def format_report(records: list[dict], total: float, durations: int = 0) -> tuple[str, bool]:
    """Merged unittest-style report plus whether the run was successful.

    Records are sorted by module name, so the output does not depend on the order
    the workers happened to finish in.
    """
    records = sorted(records, key=lambda r: r["module"])
    lines = []
    for record in records:
        state = "FAILED" if _is_bad(record) else "ok"
        lines.append(f"{record['module']} ... {state} "
                     f"({record['tests']} tests, {record['duration']:.1f}s)")
    if durations:
        lines += ["", f"slowest {durations} tests:"]
        lines += [f"  {seconds:7.2f}s  {test_id}" for test_id, seconds in slowest_tests(records, durations)]
        lines.append("")
    for record in records:
        for kind, entries in (("FAIL", record["failures"]), ("ERROR", record["errors"])):
            for test_id, trace in entries:
                lines += [SEPARATOR1, f"{kind}: {test_id}", SEPARATOR2, trace.rstrip()]
        for test_id in record["unexpected_successes"]:
            lines += [SEPARATOR1, f"UNEXPECTED SUCCESS: {test_id}", SEPARATOR2]

    counts = {key: sum(len(r[key]) for r in records) for key in ("failures", "errors", "skipped")}
    counts["expected failures"] = sum(r["expected_failures"] for r in records)
    counts["unexpected successes"] = sum(len(r["unexpected_successes"]) for r in records)
    tests = sum(r["tests"] for r in records)
    successful = not counts["failures"] and not counts["errors"] and not counts["unexpected successes"]

    lines += [SEPARATOR2, "", f"Ran {tests} test{'s' if tests != 1 else ''} in {total:.3f}s", ""]
    detail = ", ".join(f"{name}={value}" for name, value in counts.items() if value)
    lines.append("OK" if successful else "FAILED")
    if detail:
        lines[-1] += f" ({detail})"
    return "\n".join(lines), successful


# ---- parent: drive the pool -------------------------------------------------------------------------------

def run_suite(modules: list[str], workers: int, failfast: bool = False, timeout: float = DEFAULT_TIMEOUT,
              start: str = str(HERE), durations: int = 0, stream=None) -> tuple[list[dict], bool]:
    """Run every module in parallel; return the records and whether the run was successful.

    ``run_module_in_subprocess`` never raises, so one bad module cannot break the
    pool: every other module still produces a record.
    """
    stream = stream or sys.stdout
    records: list[dict] = []
    started = time.perf_counter()
    pool = ProcessPoolExecutor(max_workers=max(1, min(workers, len(modules))))
    try:
        futures = [pool.submit(run_module_in_subprocess, m, failfast, timeout, start)
                   for m in order_modules(modules)]
        for future in as_completed(futures):
            record = future.result()
            records.append(record)
            if failfast and _is_bad(record):
                break
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    report, successful = format_report(records, time.perf_counter() - started, durations)
    print(report, file=stream)
    return records, successful


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"parallel test interpreters (default {DEFAULT_WORKERS}; this machine is RAM-limited)")
    parser.add_argument("--module", action="append", default=[], metavar="NAME",
                        help="run only this test module (repeatable)")
    parser.add_argument("--failfast", action="store_true", help="stop once a module fails")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help=f"seconds one module may take (default {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--durations", type=int, default=0, metavar="N",
                        help="also list the N slowest individual tests")
    parser.add_argument("--start", default=str(HERE), help="directory to discover test modules in")
    parser.add_argument("--worker", metavar="MODULE", help=argparse.SUPPRESS)
    parser.add_argument("--result-file", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.worker:
        return _child_main(args.worker, args.result_file, args.failfast)

    start = str(Path(args.start).resolve())
    modules = args.module or discover_modules(Path(start))
    if not modules:
        print("NO TESTS RAN", file=sys.stderr)
        return 1
    _records, successful = run_suite(modules, args.workers, failfast=args.failfast, timeout=args.timeout,
                                     start=start, durations=args.durations)
    return 0 if successful else 1


if __name__ == "__main__":
    raise SystemExit(main())
