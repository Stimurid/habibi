"""Hermetic tests for tyumgu_bench.py: the harness logic (unit checkers, scoring, table rendering, the request
budget) runs without network. Live mode (AIYE_TYUMGU_BENCH_LIVE=1) is never exercised here."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tyumgu_agent as ta  # noqa: E402
import tyumgu_bench as tb  # noqa: E402


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _resp(tool_calls=None, content=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return 200, {"id": "x", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tool_calls else "stop"}], "usage": {}}


class CheckerTests(unittest.TestCase):
    """Every unit's checker must FAIL on the untouched starting files and PASS once a correct solution is applied,
    so a bench run that reports PASS is evidence the agent actually did the work, not a tautological checker."""

    def _workspace(self, unit, overrides=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        files = {**unit["files"], **(overrides or {})}
        for rel, content in files.items():
            (ws / rel).write_text(content, encoding="utf-8")
        return ws

    def test_every_unit_checker_fails_on_the_untouched_starting_files(self):
        for unit in tb.UNITS:
            ws = self._workspace(unit)
            passed, _ = unit["check"](ws)
            self.assertFalse(passed, unit["name"])

    def test_add_function_with_test_passes_on_a_correct_solution(self):
        unit = next(u for u in tb.UNITS if u["name"] == "add_function_with_test")
        ws = self._workspace(unit, {"calc.py": "def add(a, b):\n    return a + b\n\n\ndef multiply(a, b):\n    return a * b\n"})
        self.assertTrue(unit["check"](ws)[0])

    def test_fix_failing_assertion_passes_once_fixed(self):
        unit = next(u for u in tb.UNITS if u["name"] == "fix_failing_assertion")
        ws = self._workspace(unit, {"calc2.py": "def square(x):\n    return x * x\n"})
        self.assertTrue(unit["check"](ws)[0])

    def test_rename_field_passes_once_renamed_in_both_files(self):
        unit = next(u for u in tb.UNITS if u["name"] == "rename_field_across_two_files")
        ws = self._workspace(unit, {
            "model.py": "class User:\n    def __init__(self, uname):\n        self.username = uname\n",
            "report.py": "from model import User\n\n\ndef describe(u):\n    return 'user=' + u.username\n"})
        self.assertTrue(unit["check"](ws)[0])

    def test_add_argparse_flag_passes_once_added(self):
        unit = next(u for u in tb.UNITS if u["name"] == "add_argparse_flag")
        ws = self._workspace(unit, {"tool.py": (
            "import argparse\n\n\ndef build_parser():\n    p = argparse.ArgumentParser()\n"
            "    p.add_argument('--name', default='world')\n    p.add_argument('--loud', action='store_true')\n    return p\n\n\n"
            "def greet(args):\n    g = f'hello {args.name}'\n    return g.upper() if args.loud else g\n")})
        self.assertTrue(unit["check"](ws)[0])

    def test_write_unit_test_passes_once_a_passing_test_file_exists(self):
        unit = next(u for u in tb.UNITS if u["name"] == "write_unit_test_for_existing_function")
        ws = self._workspace(unit, {"test_stringutils.py": (
            "from stringutils import is_palindrome\nassert is_palindrome('level')\nassert not is_palindrome('hello')\n")})
        self.assertTrue(unit["check"](ws)[0])

    def test_fix_off_by_one_passes_once_fixed(self):
        unit = next(u for u in tb.UNITS if u["name"] == "fix_off_by_one")
        ws = self._workspace(unit, {"seq.py": "def last_n(items, n):\n    return items[len(items) - n:]\n"})
        self.assertTrue(unit["check"](ws)[0])

    def test_change_a_constant_passes_once_changed(self):
        unit = next(u for u in tb.UNITS if u["name"] == "change_a_constant")
        ws = self._workspace(unit, {"discount.py": "def price_after_discount(price):\n    return price - price * 0.15\n"})
        self.assertTrue(unit["check"](ws)[0])


class RequestBudgetTests(unittest.TestCase):
    def test_the_budget_caps_calls_regardless_of_how_many_ask(self):
        budget = tb.RequestBudget(2)
        calls = []
        wrapped = budget.wrap(lambda *a, **kw: calls.append(1) or (200, {}))
        for _ in range(5):
            status, _ = wrapped("u", {}, {})
        self.assertEqual(len(calls), 2)
        self.assertEqual(status, 429)


class RunBenchHermeticTests(unittest.TestCase):
    def test_a_scripted_fake_server_runs_end_to_end_and_renders_a_table(self):
        def post(url, headers, body, timeout=180):
            # a trivial scripted model: on turn 1 write the known-good file for the unit under test, then call done.
            n_tool_msgs = sum(1 for m in body["messages"] if m["role"] == "tool")
            if n_tool_msgs == 0:
                task = body["messages"][1]["content"]
                target = next((u for u in tb.UNITS if u["task"] == task), None)
                path = next(iter(target["files"])) if target else "x.py"
                return _resp(tool_calls=[_tool_call("c1", "write_file", {"path": path, "content": "placeholder"})])
            return _resp(tool_calls=[_tool_call("c2", "done", {"summary": "done"})])

        records = tb.run_bench(units=tb.UNITS[:1], base_url="http://unused", post=post, max_requests=10)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["stop_reason"], "done")
        self.assertIn("name", records[0])
        table = tb.render_table(records)
        self.assertIn(records[0]["name"], table)
        self.assertIn("/1 units passed", table)

    def test_a_scripted_fake_server_that_writes_the_correct_solution_passes_the_checker(self):
        unit = next(u for u in tb.UNITS if u["name"] == "add_function_with_test")
        solution = "def add(a, b):\n    return a + b\n\n\ndef multiply(a, b):\n    return a * b\n"

        def post(url, headers, body, timeout=180):
            n_tool_msgs = sum(1 for m in body["messages"] if m["role"] == "tool")
            if n_tool_msgs == 0:
                return _resp(tool_calls=[_tool_call("c1", "write_file", {"path": "calc.py", "content": solution})])
            return _resp(tool_calls=[_tool_call("c2", "done", {"summary": "added multiply"})])

        records = tb.run_bench(units=[unit], base_url="http://unused", post=post, max_requests=10)
        self.assertTrue(records[0]["passed"], records[0]["detail"])
        self.assertIn("1/1 units passed", tb.render_table(records))

    def test_main_refuses_to_run_without_the_live_opt_in(self):
        with mock.patch.dict(tb.os.environ, {}, clear=False):
            tb.os.environ.pop("AIYE_TYUMGU_BENCH_LIVE", None)
            self.assertEqual(tb.main(), 1)


if __name__ == "__main__":
    unittest.main()
