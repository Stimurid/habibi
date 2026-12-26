"""Guard: the hub suite must not depend on, or change, the environment of the process that runs it.

Reason: run inside a hub job (as agents do), AIYE_EXEC_JOB_ID names a real parent job and
``submit``/``validate`` fail with ``AGENTS-SPAWN refused: parent job ... not found``.

Three contracts are checked here:

* every test runs with only the documented AIYE_* baseline, and the caller's ORIGINAL AIYE_* values
  come back when the suite (or the process) finishes;
* ``test_support`` is the FIRST statement of every test module (checked on the module source with ``ast``,
  so no earlier import can read or change AIYE_* first);
* no test module writes ``os.environ`` at import time (git identity and the like are per test, with cleanup).
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import ast
import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

import test_support as ts

HERE = Path(__file__).resolve().parent
# default unittest discovery pattern is test*.py, so guard every such file
TEST_FILES = sorted(p for p in HERE.glob("test*.py") if p.name != "test_support.py")
AMBIENT = {"AIYE_EXEC_JOB_ID": "jx-fake000000", "AIYE_EXEC_DEPTH": "1", "AIYE_MODEL_GUARD": "off",
           "AIYE_BALANCE": "off", "AIYE_SURPLUS": "on", "AIYE_DUPLICATE_GATE": "off",
           "AIYE_HTTP_BUDGET_ROUTING": "off", "AIYE_TICKET_REQUIRED": "1", "AIYE_LOOPS": "off",
           # Tuning the owner may leave on the machine (HUB-TEST-ENV-001: AIYE_RESERVE_TOP=0.10 was set
           # for the burn and failed packages/llm_shell on correct code). The scrub is by prefix, so the
           # list is here to prove these names in particular, not to be consulted by the scrub.
           "AIYE_RESERVE_TOP": "0.10", "AIYE_RESERVE_MODE": "global", "AIYE_RESERVE_WAIT_HOURS": "8",
           "AIYE_CODING_CEILING": "off", "AIYE_CODING_FLOOR": "off",
           "AIYE_TOP_GATE": "off", "AIYE_SAFE_SHELL": "off", "AIYE_DELIVERED_STATUS": "off",
           "AIYE_SAMPLING": "1", "AIYE_TURNS_FLOOR": "0", "AIYE_TYUMGU_QUEUE": "off",
           "AIYE_TYUMGU_MINIAGENT": "off", "AIYE_AUTO_PLAN": "off", "AIYE_PLAN_SELF_REPAIR": "off",
           "AIYE_UNIT_SIZE": "off", "AIYE_TOO_BIG": "off", "AIYE_JOB_ATTRIBUTION": "off",
           "AIYE_REACHABILITY": "off", "AIYE_OUTSIDE_WATCH": "off", "AIYE_EVOLUTION": "off",
           "AIYE_ORGAN_JOBS": "on", "AIYE_ORGAN_ROUTE": "enforce", "AIYE_EXPECTED_OUTPUTS": "on"}

ENV_WRITE_METHODS = {"setdefault", "update", "pop", "popitem", "clear"}
ENV_WRITE_FUNCTIONS = {"putenv", "unsetenv"}


# ---- static checks on a test module's source ----------------------------------------------------------

def _is_environ(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (isinstance(node, ast.Name) and node.id == "environ")


def _import_time_nodes(tree: ast.Module):
    """Every node that runs when the module is imported: the module body and class bodies, not function bodies."""
    stack = list(reversed(tree.body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # default values run at import time, the body does not; a decorator such as
            # @patch.dict(os.environ, ...) only builds a patcher that is applied per call
            children = [node.args]
        else:
            children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))


def _env_write_reason(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        attr = node.func.attr
        if attr in ENV_WRITE_FUNCTIONS:
            return f"os.{attr}()"
        if attr in ENV_WRITE_METHODS and _is_environ(node.func.value):
            return f"os.environ.{attr}()"
        if attr == "dict" and node.args and _is_environ(node.args[0]):
            return "patch.dict(os.environ)"
    targets: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
        targets = [node.target]
    elif isinstance(node, ast.Delete):
        targets = list(node.targets)
    for target in targets:
        if isinstance(target, ast.Subscript) and _is_environ(target.value):
            return "os.environ[...] write"
    return None


def module_violations(source: str, name: str = "<module>") -> list[str]:
    """Why a test module breaks the hermetic contract (empty list = fine)."""
    tree = ast.parse(source)
    body = list(tree.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]                                  # docstring
    while body and isinstance(body[0], ast.ImportFrom) and body[0].module == "__future__":
        body = body[1:]                                  # must precede everything else by language rule
    offenders = []
    first = body[0] if body else None
    plain_support = (isinstance(first, ast.Import) and len(first.names) == 1
                     and first.names[0].name == "test_support" and first.names[0].asname is None)
    if not plain_support:
        where = f"line {first.lineno}" if first is not None else "an empty module"
        offenders.append(f"{name}: first statement ({where}) is not `import test_support`")
    for node in _import_time_nodes(tree):
        reason = _env_write_reason(node)
        if reason:
            offenders.append(f"{name}:{node.lineno}: {reason} at import time (do it per test, with cleanup)")
    return offenders


def run_child(code: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AIYE_")}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-B", "-c", textwrap.dedent(code)], cwd=str(HERE), env=env,
                          capture_output=True, text=True, timeout=300)


class HermeticContextTests(unittest.TestCase):
    def test_every_test_runs_with_only_the_baseline(self):
        """The global wrapper is active: no AIYE_* variable except the documented baseline."""
        self.assertEqual({k: v for k, v in os.environ.items() if k.upper().startswith("AIYE_")},
                         ts.TEST_BASELINE)
        self.assertTrue(getattr(unittest.TestCase.run, "_aiye_hermetic", False))

    def test_install_is_idempotent(self):
        before, suite_before = unittest.TestCase.run, unittest.TestSuite.run
        ts.install()
        self.assertIs(unittest.TestCase.run, before)
        self.assertIs(unittest.TestSuite.run, suite_before)

    def test_context_clears_applies_baseline_and_restores_exactly(self):
        os.environ.update(AMBIENT)
        os.environ["AIYE_BRAND_NEW"] = "x"
        try:
            before = dict(os.environ)
            with ts.hermetic_env():
                inside = {k: v for k, v in os.environ.items() if k.upper().startswith("AIYE_")}
                self.assertEqual(inside, ts.TEST_BASELINE)
                os.environ["AIYE_LEAKED_BY_TEST"] = "1"
                os.environ["AIYE_EXEC_JOB_ID"] = "jx-changed"
            self.assertEqual(dict(os.environ), before)
            self.assertNotIn("AIYE_LEAKED_BY_TEST", os.environ)
        finally:
            for k in [*AMBIENT, "AIYE_BRAND_NEW", "AIYE_LEAKED_BY_TEST"]:
                os.environ.pop(k, None)

    def test_context_restores_after_exception(self):
        os.environ["AIYE_EXEC_JOB_ID"] = "jx-keep"
        try:
            with self.assertRaises(RuntimeError):
                with ts.hermetic_env():
                    raise RuntimeError("boom")
            self.assertEqual(os.environ["AIYE_EXEC_JOB_ID"], "jx-keep")
        finally:
            os.environ.pop("AIYE_EXEC_JOB_ID", None)

    def test_wrapper_covers_a_test_that_leaks_and_one_that_clears_the_baseline(self):
        class Leaky(unittest.TestCase):
            def test_leak(self):
                os.environ["AIYE_LEAK"] = "1"
                os.environ.pop("AIYE_TICKET_REQUIRED", None)

        os.environ["AIYE_EXEC_JOB_ID"] = "jx-outer"
        try:
            result = unittest.TestResult()
            Leaky("test_leak").run(result)
            self.assertTrue(result.wasSuccessful())
            self.assertNotIn("AIYE_LEAK", os.environ)
            self.assertEqual(os.environ["AIYE_EXEC_JOB_ID"], "jx-outer")
        finally:
            os.environ.pop("AIYE_EXEC_JOB_ID", None)

    def test_git_identity_is_per_test_and_removed_afterwards(self):
        names = list(ts.GIT_IDENTITY)
        outer = {k: os.environ.get(k) for k in names}

        class Commits(unittest.TestCase):
            seen: dict = {}

            def test_it(self):
                ts.use_git_identity(self)
                Commits.seen = {k: os.environ.get(k) for k in names}

        result = unittest.TestResult()
        Commits("test_it").run(result)
        self.assertTrue(result.wasSuccessful(), result.errors)
        self.assertEqual(Commits.seen, ts.GIT_IDENTITY)
        self.assertEqual({k: os.environ.get(k) for k in names}, outer)


class OriginalEnvironmentTests(unittest.TestCase):
    """The caller's own AIYE_* values must survive a run of the suite in its process."""

    ORIGINAL = {"AIYE_EXEC_JOB_ID": "jx-0123456789ab", "AIYE_MODEL_GUARD": "off", "AIYE_BALANCE": "off",
                "AIYE_TICKET_REQUIRED": "1", "AIYE_SOMETHING_ELSE": "kept"}

    def test_original_values_return_after_unittest_main_in_the_same_process(self):
        proc = run_child("""
            import os, sys, unittest
            import test_support
            def aiye(): return {k: v for k, v in os.environ.items() if k.startswith("AIYE_")}
            original = {"AIYE_EXEC_JOB_ID": "jx-0123456789ab", "AIYE_MODEL_GUARD": "off", "AIYE_BALANCE": "off",
                        "AIYE_TICKET_REQUIRED": "1", "AIYE_SOMETHING_ELSE": "kept"}
            assert test_support.original_environ() == original, test_support.original_environ()
            assert aiye() == test_support.TEST_BASELINE, aiye()          # scrubbed right after the import
            seen = []
            class T(unittest.TestCase):
                def test_a(self):
                    seen.append(aiye())
                    os.environ["AIYE_EXEC_JOB_ID"] = "jx-clobbered-by-test"
                def test_b(self):
                    seen.append(aiye())
            program = unittest.main(argv=["x"], exit=False, module=sys.modules["__main__"], verbosity=0)
            assert program.result.wasSuccessful(), program.result.errors
            assert seen == [test_support.TEST_BASELINE] * 2, seen         # hermetic while it runs
            assert aiye() == original, aiye()                              # original after the suite
            sys.exit(0)
        """, self.ORIGINAL)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_a_second_suite_is_hermetic_again_and_picks_up_the_callers_changes(self):
        proc = run_child("""
            import os, sys, unittest
            import test_support
            def aiye(): return {k: v for k, v in os.environ.items() if k.startswith("AIYE_")}
            seen = []
            class T(unittest.TestCase):
                def test_it(self): seen.append(aiye())
            def run_suite():
                r = unittest.TextTestRunner(stream=open(os.devnull, "w")).run(unittest.defaultTestLoader.loadTestsFromTestCase(T))
                assert r.wasSuccessful(), r.errors
            run_suite()
            assert aiye()["AIYE_EXEC_JOB_ID"] == "jx-0123456789ab", aiye()    # original back after the first suite
            os.environ["AIYE_EXEC_JOB_ID"] = "jx-changed-between-suites"
            run_suite()
            assert seen == [test_support.TEST_BASELINE] * 2, seen
            assert aiye()["AIYE_EXEC_JOB_ID"] == "jx-changed-between-suites", aiye()
            sys.exit(0)
        """, self.ORIGINAL)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_a_nested_suite_does_not_restore_early(self):
        proc = run_child("""
            import os, sys, unittest
            import test_support
            def aiye(): return {k: v for k, v in os.environ.items() if k.startswith("AIYE_")}
            during = []
            class Inner(unittest.TestCase):
                def test_it(self): during.append(aiye())
            class Probe(unittest.TestSuite):
                def run(self, result, debug=False):
                    r = super().run(result, debug)
                    during.append(("after inner suite", aiye()))              # outer suite still running
                    return r
            outer = unittest.TestSuite([Probe([Inner("test_it")]), Inner("test_it")])
            unittest.TextTestRunner(stream=open(os.devnull, "w")).run(outer)
            assert during[1] == ("after inner suite", test_support.TEST_BASELINE), during
            assert aiye()["AIYE_EXEC_JOB_ID"] == "jx-0123456789ab", aiye()
            sys.exit(0)
        """, self.ORIGINAL)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_original_values_return_at_process_exit_for_runners_without_testsuite(self):
        """pytest-style: the import scrubs, nothing goes through TestSuite.run, atexit puts the values back."""
        proc = run_child("""
            import atexit, os
            def report():                    # registered BEFORE test_support, so atexit runs it AFTER the restore
                print("FINAL", sorted((k, v) for k, v in os.environ.items() if k.startswith("AIYE_")))
            atexit.register(report)
            import test_support
            assert {k for k in os.environ if k.startswith("AIYE_")} == set(test_support.TEST_BASELINE)
        """, self.ORIGINAL)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("FINAL " + repr(sorted(self.ORIGINAL.items())), proc.stdout)

    def test_a_reload_keeps_the_callers_original_values(self):
        proc = run_child("""
            import importlib, os
            import test_support
            before = test_support.original_environ()
            importlib.reload(test_support)
            assert test_support.original_environ() == before == {"AIYE_EXEC_JOB_ID": "jx-0123456789ab", "AIYE_MODEL_GUARD": "off", "AIYE_BALANCE": "off", "AIYE_TICKET_REQUIRED": "1", "AIYE_SOMETHING_ELSE": "kept"}, test_support.original_environ()
        """, self.ORIGINAL)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class AmbientEnvironmentTests(unittest.TestCase):
    """A fresh interpreter with hub-job-like AIYE_* variables must see none of them."""

    def test_ambient_vars_are_invisible_at_import_and_in_tests(self):
        proc = run_child("""
            import os, sys, unittest
            import test_support
            def aiye(): return {k: v for k, v in os.environ.items() if k.startswith("AIYE_")}
            assert aiye() == test_support.TEST_BASELINE, aiye()   # import-time scrub
            import executor as ex                                   # reads AIYE_* at import
            seen = {}
            class T(unittest.TestCase):
                def test_it(self):
                    seen.update(aiye())
                    self.assertIsNone(os.environ.get("AIYE_EXEC_JOB_ID"))
                    self.assertIsNone(os.environ.get("AIYE_MODEL_GUARD"))
            r = unittest.TestResult(); T("test_it").run(r)
            assert r.wasSuccessful(), r.failures + r.errors
            assert seen == test_support.TEST_BASELINE, seen
            sys.exit(0)
        """, AMBIENT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_modules_that_failed_inside_a_hub_job_pass_with_ambient_job_env(self):
        """Regression for `AGENTS-SPAWN refused: parent job jx-... not found` (submit/validate read AIYE_EXEC_JOB_ID)."""
        env = {**os.environ, **AMBIENT}
        proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_ticket_gate", "test_ecology_preflight"],
                              cwd=str(HERE), env=env, capture_output=True, text=True, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("AGENTS-SPAWN refused", proc.stdout + proc.stderr)


class IsolatedSourcesTests(unittest.TestCase):
    """The budget ledger and the local provider sources belong to the owner's machine, not to the suite.

    They are read through env vars that are not named AIYE_*, so the prefix scrub cannot reach them.
    Left pointing at the live machine, the suite inherits two failures that have nothing to do with the
    code under test: a submit is refused when the owner's reserve is spent (BUDGET_RESERVE_EXHAUSTED),
    and every claude assessment walks all local transcripts (~30 s), which pushes a module past the
    300 s module timeout.
    """

    def test_the_isolated_sources_are_in_the_environment(self):
        for key, value in ts.ISOLATED_SOURCES.items():
            self.assertEqual(os.environ.get(key), value, key)

    def test_the_hub_reads_the_isolated_ledger_and_the_isolated_sources(self):
        import executor as ex
        root = str(ts._ISOLATED_ROOT)
        for path, what in ((ex.budget.BUDGET_DIR, "budget ledger"),
                           (ex.collectors.CLAUDE_PROJECTS, "claude transcripts"),
                           (ex.collectors.CODEX_SESSIONS, "codex sessions"),
                           (ex.collectors.CODEX2_SESSIONS, "codex2 sessions")):
            self.assertTrue(str(path).startswith(root), f"{what}: {path}")

    def test_the_live_ledger_and_the_live_transcripts_are_not_read(self):
        import executor as ex
        self.assertNotEqual(str(ex.budget.BUDGET_DIR), r"C:\AI\llm\budget")
        self.assertNotEqual(str(ex.collectors.CLAUDE_PROJECTS), str(Path.home() / ".claude" / "projects"))


class GuardCheckerTests(unittest.TestCase):
    """The static guard itself: it must catch what it claims to catch."""

    GOOD = '"""doc"""\nfrom __future__ import annotations\nimport test_support  # noqa\nimport os\n\n\nclass T:\n    def test(self):\n        os.environ["X"] = "1"\n'

    def bad(self, source: str) -> list[str]:
        return module_violations(textwrap.dedent(source), "t.py")

    def test_a_well_formed_module_passes(self):
        self.assertEqual(module_violations(self.GOOD, "t.py"), [])

    def test_test_support_must_be_the_very_first_statement(self):
        for source in ("import os\nimport test_support\n",
                       "import json\nimport test_support\n",
                       "import helper_module\nimport test_support\n",
                       "x = 1\nimport test_support\n",
                       "import os; os.environ['AIYE_X'] = '1'\nimport test_support\n",
                       "from os import environ\nimport test_support\n",
                       "import test_support as ts\n",
                       "import test_support, os\n",
                       "from test_support import hermetic_env\n",
                       "import unittest\n",
                       ""):
            with self.subTest(source=source):
                self.assertTrue(any("first statement" in v for v in self.bad(source)), source)

    def test_docstring_and_future_import_may_precede(self):
        self.assertEqual(self.bad('"""d"""\nfrom __future__ import annotations\nimport test_support\n'), [])
        self.assertEqual(self.bad("import test_support\n"), [])

    def test_import_time_environment_writes_are_caught(self):
        prefix = "import test_support\nimport os\nfrom unittest import mock\n"
        for line in ("os.environ['GIT_AUTHOR_NAME'] = 't'",
                     "os.environ.setdefault('GIT_AUTHOR_NAME', 't')",
                     "os.environ.update(A='1')",
                     "os.environ.pop('A', None)",
                     "os.environ.clear()",
                     "os.putenv('A', '1')",
                     "os.unsetenv('A')",
                     "del os.environ['A']",
                     "os.environ['A'] += 'x'",
                     "import os as _os; _os.environ.setdefault('AIYE_TICKET_REQUIRED', '0')",
                     "for k in ('A', 'B'):\n    os.environ.setdefault(k, 'v')",
                     "with mock.patch.dict(os.environ, {'A': '1'}):\n    pass",
                     "if True:\n    os.environ['A'] = '1'",
                     "class Late:\n    os.environ['A'] = '1'",
                     "try:\n    os.environ['A'] = '1'\nexcept Exception:\n    pass"):
            with self.subTest(line=line):
                self.assertTrue(any("at import time" in v for v in self.bad(prefix + line + "\n")), line)

    def test_environment_use_inside_functions_and_reads_are_allowed(self):
        source = ("import test_support\nimport os\nfrom unittest import mock\n"
                  "HOME = os.environ.get('HOME')\n"
                  "SKIP = os.environ.get('AIYE_STRESS') == '1'\n"
                  "class T:\n"
                  "    def setUp(self):\n"
                  "        mock.patch.dict(os.environ, {'A': '1'}).start()\n"
                  "        os.environ['B'] = '2'\n"
                  "    @mock.patch.dict(os.environ, {'C': '1'})\n"
                  "    def test(self):\n"
                  "        os.environ.setdefault('D', '1')\n")
        self.assertEqual(self.bad(source), [])


class EveryTestModuleIsHermeticTests(unittest.TestCase):
    def test_the_test_module_list_is_not_empty(self):
        self.assertGreater(len(TEST_FILES), 20)
        self.assertIn("test_hermetic_env.py", {p.name for p in TEST_FILES})

    def test_test_support_is_the_first_statement_and_nothing_writes_the_environment_at_import(self):
        offenders = []
        for path in TEST_FILES:
            offenders += module_violations(path.read_bytes().decode("utf-8-sig"), path.name)
        self.assertEqual(offenders, [])

    def test_no_class_level_fixtures_that_would_bypass_the_per_test_wrapper(self):
        offenders = []
        for path in TEST_FILES:
            if path.name == Path(__file__).name:
                continue
            text = path.read_bytes().decode("utf-8-sig")
            for token in ("def setUpClass", "def setUpModule", "addClassCleanup", "addModuleCleanup"):
                if token in text:
                    offenders.append(f"{path.name}: {token}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
