"""The parallel test runner itself: discovery, merged report, and failure isolation.

The cases that matter are the ones a plain ``ProcessPoolExecutor.map`` would get
wrong: a module whose interpreter dies, and a module that hangs. Neither may hide
the modules that ran fine next to it.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import atexit
import functools
import shutil
import tempfile
import unittest
from pathlib import Path

import run_tests_parallel as rp

# The fixtures every test here shares: one directory of fake test modules, written
# once per process by fake_suite_dir(). test_crash kills its interpreter, so it may
# only be run through a subprocess, never with run_module() in this process.
FAKES = {
    "test_pass": "import unittest\n"
                 "class T(unittest.TestCase):\n"
                 "    def test_one(self): pass\n"
                 "    def test_two(self): pass\n",
    "test_fail": "import unittest\n"
                 "class T(unittest.TestCase):\n"
                 "    def test_a(self): self.fail('deliberate')\n"
                 "    def test_b(self): self.fail('also deliberate')\n",
    "test_error": "import unittest\n"
                  "class T(unittest.TestCase):\n"
                  "    def test_boom(self): raise ValueError('deliberate')\n",
    "test_skip": "import unittest\n"
                 "class T(unittest.TestCase):\n"
                 "    @unittest.skip('deliberate')\n"
                 "    def test_skipped(self): pass\n"
                 "    def test_ran(self): pass\n",
    "test_crash": "import os, unittest\n"
                  "class T(unittest.TestCase):\n"
                  "    def test_dies(self): os._exit(3)\n",
    "test_slow": "import time, unittest\n"
                 "class T(unittest.TestCase):\n"
                 "    def test_hangs(self): time.sleep(60)\n",
}


@functools.lru_cache(maxsize=1)
def fake_suite_dir() -> str:
    """Directory holding FAKES; built once per process and removed at exit."""
    path = Path(tempfile.mkdtemp(prefix="rtp-fakes-"))
    for name, source in FAKES.items():
        (path / f"{name}.py").write_text(source, encoding="utf-8")
    atexit.register(shutil.rmtree, path, True)
    return str(path)


def flatten(suite):
    """Every TestCase in a (nested) suite."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def record(module, tests=0, duration=0.0, failures=(), errors=(), skipped=(),
           expected_failures=0, unexpected_successes=(), timings=()):
    """A result record as the worker would return it (for report tests)."""
    return {"module": module, "tests": tests, "duration": duration,
            "timings": [list(t) for t in timings],
            "failures": [list(f) for f in failures], "errors": [list(e) for e in errors],
            "skipped": [list(s) for s in skipped], "expected_failures": expected_failures,
            "unexpected_successes": list(unexpected_successes)}


class DiscoveryTests(unittest.TestCase):
    CASE = "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n"

    def tree(self) -> Path:
        """test_rtp_top, the package rtp_pkg.test_rtp_inner, and a plain (non-package) directory."""
        path = Path(tempfile.mkdtemp(prefix="rtp-tree-"))
        self.addCleanup(shutil.rmtree, path, True)
        (path / "test_rtp_top.py").write_text(self.CASE, encoding="utf-8")
        (path / "rtp_helper.py").write_text("", encoding="utf-8")
        package = path / "rtp_pkg"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "test_rtp_inner.py").write_text(self.CASE, encoding="utf-8")
        plain = path / "rtp_plain"
        plain.mkdir()
        (plain / "test_rtp_invisible.py").write_text(self.CASE, encoding="utf-8")
        return path

    def test_top_level_and_package_modules_are_found_plain_directories_are_not(self):
        self.assertEqual(rp.discover_modules(self.tree()), ["rtp_pkg.test_rtp_inner", "test_rtp_top"])

    def test_it_matches_what_unittest_discover_would_load(self):
        """The contract that keeps the pass/skip set identical to the fallback command."""
        path = self.tree()
        suite = unittest.defaultTestLoader.discover(str(path), pattern="test_*.py")
        loaded = {case.__class__.__module__ for case in flatten(suite)}
        self.assertEqual(set(rp.discover_modules(path)), loaded)

    def test_known_slow_modules_are_started_first_and_the_rest_keep_a_stable_order(self):
        ordered = rp.order_modules(["test_b", "test_plan", "test_a", "test_new_repo"],
                                   slow_first=("test_new_repo", "test_plan"))
        self.assertEqual(ordered, ["test_new_repo", "test_plan", "test_a", "test_b"])

    def test_a_stale_slow_first_hint_costs_packing_not_tests(self):
        """Names that no longer exist are skipped, and unknown modules still run."""
        self.assertEqual(rp.order_modules(["test_a"], slow_first=("test_gone", "test_a")), ["test_a"])
        self.assertEqual(rp.order_modules(["test_a", "test_b"], slow_first=()), ["test_a", "test_b"])

    def test_the_slow_first_hint_only_names_modules_that_exist(self):
        self.assertEqual([m for m in rp.SLOW_FIRST if not (rp.HERE / f"{m}.py").is_file()], [])
        self.assertEqual(sorted(rp.order_modules(rp.discover_modules(rp.HERE))),
                         rp.discover_modules(rp.HERE))

    def test_the_real_hub_directory_discovers_every_test_module(self):
        modules = rp.discover_modules(rp.HERE)
        self.assertIn("test_run_tests_parallel", modules)
        self.assertEqual(len(modules), len(list(rp.HERE.glob("test_*.py"))))
        self.assertEqual(modules, sorted(modules))


class RunModuleTests(unittest.TestCase):
    """The child half: counts come straight from unittest."""

    def run_fake(self, module, **kw):
        import sys
        path = fake_suite_dir()
        sys.path.insert(0, path)
        self.addCleanup(sys.path.remove, path)
        return rp.run_module(module, **kw)

    def test_pass_fail_error_and_skip_are_counted_as_unittest_counts_them(self):
        self.assertEqual(self.run_fake("test_pass")["tests"], 2)
        self.assertEqual(len(self.run_fake("test_fail")["failures"]), 2)
        self.assertEqual(len(self.run_fake("test_error")["errors"]), 1)
        skipped = self.run_fake("test_skip")
        self.assertEqual(skipped["tests"], 2)
        self.assertEqual([entry[1] for entry in skipped["skipped"]], ["deliberate"])

    def test_failfast_stops_the_module_at_the_first_failure(self):
        self.assertEqual(self.run_fake("test_fail", failfast=True)["tests"], 1)

    def test_every_test_is_timed_so_the_slow_ones_can_be_found(self):
        timings = self.run_fake("test_pass")["timings"]
        self.assertEqual([test_id for test_id, _ in timings],
                         ["test_pass.T.test_one", "test_pass.T.test_two"])
        self.assertTrue(all(seconds >= 0 for _, seconds in timings), timings)

    def test_an_unimportable_module_is_one_error_not_an_exception(self):
        """The loader turns an ImportError into a _FailedTest; anything else is caught here."""
        result = rp.run_module("no_such_test_module_at_all")
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["failures"], [])


class ReportTests(unittest.TestCase):
    def test_a_clean_run_reports_ok_and_success(self):
        report, successful = rp.format_report([record("test_a", tests=3), record("test_b", tests=1)], 2.5)
        self.assertTrue(successful)
        self.assertIn("Ran 4 tests in 2.500s", report)
        self.assertTrue(report.endswith("OK"), report)

    def test_counts_and_tracebacks_are_merged(self):
        records = [record("test_b", tests=2, failures=[("test_b.T.test_x", "Traceback: boom")]),
                   record("test_a", tests=2, errors=[("test_a.T.test_y", "Traceback: bang")],
                          skipped=[("test_a.T.test_z", "why")], expected_failures=1)]
        report, successful = rp.format_report(records, 1.0)
        self.assertFalse(successful)
        self.assertIn("FAIL: test_b.T.test_x", report)
        self.assertIn("Traceback: bang", report)
        self.assertIn("Ran 4 tests in 1.000s", report)
        self.assertIn("FAILED (failures=1, errors=1, skipped=1, expected failures=1)", report)

    def test_an_unexpected_success_fails_the_run(self):
        report, successful = rp.format_report(
            [record("test_a", tests=1, unexpected_successes=["test_a.T.test_x"])], 1.0)
        self.assertFalse(successful)
        self.assertIn("UNEXPECTED SUCCESS: test_a.T.test_x", report)
        self.assertIn("FAILED (unexpected successes=1)", report)

    def test_module_lines_are_sorted_so_output_does_not_depend_on_finish_order(self):
        records = [record("test_c", tests=1), record("test_a", tests=1), record("test_b", tests=1)]
        lines = [line.split(" ")[0] for line in rp.format_report(records, 1.0)[0].splitlines()[:3]]
        self.assertEqual(lines, ["test_a", "test_b", "test_c"])
        self.assertEqual(rp.format_report(records, 1.0)[0],
                         rp.format_report(list(reversed(records)), 1.0)[0])

    def test_one_test_is_not_pluralised(self):
        self.assertIn("Ran 1 test in", rp.format_report([record("test_a", tests=1)], 1.0)[0])

    def test_durations_lists_the_slowest_tests_across_all_modules(self):
        records = [record("test_a", tests=2, timings=[("test_a.T.quick", 0.1), ("test_a.T.slow", 9.0)]),
                   record("test_b", tests=1, timings=[("test_b.T.middling", 4.0)])]
        self.assertEqual(rp.slowest_tests(records, 2), [["test_a.T.slow", 9.0], ["test_b.T.middling", 4.0]])
        report = rp.format_report(records, 1.0, durations=2)[0]
        self.assertIn("slowest 2 tests:", report)
        self.assertIn("9.00s  test_a.T.slow", report)
        self.assertNotIn("test_a.T.quick", report)

    def test_without_durations_no_timing_section_is_printed(self):
        self.assertNotIn("slowest", rp.format_report([record("test_a", tests=1, timings=[("x", 1.0)])], 1.0)[0])


class SubprocessIsolationTests(unittest.TestCase):
    """One bad module must not hide the modules that ran next to it."""

    def test_a_module_whose_interpreter_dies_becomes_an_error_record(self):
        result = rp.run_module_in_subprocess("test_crash", start=fake_suite_dir())
        self.assertEqual(result["tests"], 0)
        self.assertIn("wrote no result", result["errors"][0][1])

    def test_a_module_that_hangs_becomes_a_timeout_error_record(self):
        result = rp.run_module_in_subprocess("test_slow", timeout=3, start=fake_suite_dir())
        self.assertIn("timed out after 3s", result["errors"][0][1])

    def test_a_healthy_module_runs_in_its_own_interpreter(self):
        result = rp.run_module_in_subprocess("test_pass", start=fake_suite_dir())
        self.assertEqual((result["tests"], result["failures"], result["errors"]), (2, [], []))


class RunSuiteTests(unittest.TestCase):
    def run_suite(self, modules, **kw):
        import io
        stream = io.StringIO()
        records, successful = rp.run_suite(modules, kw.pop("workers", 2), start=fake_suite_dir(),
                                           stream=stream, **kw)
        return {r["module"]: r for r in records}, successful, stream.getvalue()

    def test_every_module_reports_even_when_one_crashes_and_one_times_out(self):
        modules = ["test_pass", "test_skip", "test_crash", "test_slow"]
        by_module, successful, report = self.run_suite(modules, timeout=3)
        self.assertEqual(sorted(by_module), sorted(modules))
        self.assertFalse(successful)
        self.assertEqual(by_module["test_pass"]["tests"], 2)
        self.assertEqual(by_module["test_skip"]["tests"], 2)
        self.assertIn("timed out", by_module["test_slow"]["errors"][0][1])
        self.assertIn("Ran 4 tests in", report)
        self.assertIn("FAILED (errors=2, skipped=1)", report)

    def test_failfast_stops_the_run_and_still_reports_what_finished(self):
        by_module, successful, report = self.run_suite(["test_fail"], failfast=True, workers=1)
        self.assertFalse(successful)
        self.assertEqual(by_module["test_fail"]["tests"], 1)
        self.assertIn("Ran 1 test in", report)


class MainTests(unittest.TestCase):
    def main(self, argv) -> int:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return rp.main(argv)

    def test_module_filter_runs_only_that_module_and_exits_zero(self):
        self.assertEqual(self.main(["--module", "test_pass", "--start", fake_suite_dir(), "--workers", "2"]), 0)

    def test_a_failing_module_gives_a_non_zero_exit_code(self):
        self.assertEqual(self.main(["--module", "test_error", "--start", fake_suite_dir(), "--workers", "1"]), 1)

    def test_an_empty_start_directory_is_not_silently_green(self):
        path = tempfile.mkdtemp(prefix="rtp-empty-")
        self.addCleanup(shutil.rmtree, path, True)
        self.assertEqual(self.main(["--start", path]), 1)

    def test_the_default_worker_count_stays_within_this_machines_ram_budget(self):
        self.assertLessEqual(rp.DEFAULT_WORKERS, 4)
        self.assertGreaterEqual(rp.DEFAULT_WORKERS, 1)
        self.assertEqual(rp.build_parser().parse_args([]).workers, rp.DEFAULT_WORKERS)


if __name__ == "__main__":
    unittest.main()
