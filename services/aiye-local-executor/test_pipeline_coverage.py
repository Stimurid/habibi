"""Keep new service/package tests visible to the hub's declared test pipeline."""

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import ast
import json
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / ".aiye" / "pipeline.json"
PARALLEL_RUNNER = "run_tests_parallel.py"

# These scripts are integration checks, not unattended unit tests.
# engine_local writes/deletes Windows Credential Manager entries and launches
# a browser against a loopback fixture; mcp_smoke calls actual authenticated
# services. Neither may be pulled into an automatic discovery root. Retain
# both for explicitly authorized, separately isolated integration acceptance.
LIVE_MANUAL_TESTS = {
    "services/login-broker/tests/test_engine_local.py",
    "services/login-broker/tests/test_mcp_smoke.py",
}

# These suites belong to separate services and are deliberately outside this
# repository's hub test commands. Any new test file needs a command or review.
EXCEPTIONS = {
    "services/drive-sync/test_sync_service.py",
    "services/drive-upload/test_drive_upload.py",
    "services/uepplan/tests/test_scenarios.py",
} | LIVE_MANUAL_TESTS


def explicit_pytest_files(repo, config):
    """Named files run by pytest, not merely found by unittest discovery."""
    result = set()
    for command in config["tests"]:
        argv = command["argv"]
        if argv[:3] != ["python", "-m", "pytest"]:
            continue
        cwd = repo / command.get("cwd", ".")
        for arg in argv[3:]:
            if arg.startswith("-") or not arg.endswith(".py"):
                continue
            path = (cwd / arg).resolve()
            if path.is_relative_to(repo.resolve()) and path.is_file():
                result.add(path)
    return result


def unregistered_hub_function_tests(repo, config):
    """The hub's unittest runner does not execute module-level pytest tests."""
    covered = explicit_pytest_files(repo, config)
    hub = repo / "services" / "aiye-local-executor"
    result = []
    for path in hub.rglob("test_*.py"):
        if any(part in (".venv", "site-packages", "__pycache__")
               or part.startswith(".venv") for part in path.parts):
            continue
        tree = ast.parse(path.read_bytes())
        if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name.startswith("test_") for n in tree.body):
            if path.resolve() not in covered:
                result.append(path.relative_to(repo).as_posix())
    return sorted(result)


def uncovered_tests(repo, config, exceptions):
    """Return test paths missed by the pipeline's pytest/unittest discovery roots."""
    commands = config["tests"]
    covered = []
    exact_scripts = explicit_pytest_files(repo, config)
    for command in commands:
        argv = command["argv"]
        cwd = repo / command.get("cwd", ".")
        if argv[:4] == ["python", "-m", "pytest", "tests"]:
            covered.append(("pytest", cwd / "tests", cwd))
        elif (len(argv) == 2 and argv[0] == "python"
              and Path(argv[1]).name.startswith("test_")
              and Path(argv[1]).suffix == ".py"):
            # Some legacy checks are scripts with main(), not pytest nodes.
            # Register the exact script, never all its siblings.
            target = (cwd / argv[1]).resolve()
            if target.is_relative_to(repo.resolve()):
                exact_scripts.add(target)
        elif argv[:4] == ["python", "-m", "unittest", "discover"]:
            start = "."
            if "-s" in argv:
                start = argv[argv.index("-s") + 1]
            covered.append(("unittest", cwd / start, cwd))
        elif argv[:2] == ["python", PARALLEL_RUNNER]:
            # run_tests_parallel.py discovers the same roots as `unittest discover`
            # (top-level test_*.py plus test_*.py in importable sub-packages).
            start = argv[argv.index("--start") + 1] if "--start" in argv else "."
            covered.append(("unittest", cwd / start, cwd))

    missing = []
    for parent in (repo / "services", repo / "packages"):
        for path in parent.rglob("test_*.py"):
            rel = path.relative_to(repo).as_posix()
            if any(part in (".venv", "site-packages", "__pycache__") or part.startswith(".venv") for part in path.parts):
                continue
            if rel in exceptions or path.resolve() in exact_scripts:
                continue
            found = False
            for kind, root, cwd in covered:
                try:
                    within = path.relative_to(root)
                except ValueError:
                    continue
                if kind == "pytest":
                    found = True
                else:
                    # unittest discover recurses only into importable packages.
                    dirs = within.parts[:-1]
                    found = all((root.joinpath(*dirs[:i]) / "__init__.py").is_file()
                                for i in range(1, len(dirs) + 1))
                if found:
                    break
            if not found:
                missing.append(rel)
    return sorted(missing)


class PipelineCoverageTests(unittest.TestCase):
    def test_all_service_and_package_test_files_are_accounted_for(self):
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
        self.assertEqual(uncovered_tests(REPO, config, EXCEPTIONS), [])

    def test_hub_function_tests_have_real_pytest_invocations(self):
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
        self.assertEqual(unregistered_hub_function_tests(REPO, config), [])

    def test_unittest_file_discovery_does_not_count_as_function_execution(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            hub = repo / "services" / "aiye-local-executor"
            hub.mkdir(parents=True)
            (hub / "test_function.py").write_text("def test_case(): pass\n", encoding="utf-8")
            config = {"tests": [{"argv": ["python", PARALLEL_RUNNER],
                                "cwd": "services/aiye-local-executor"}]}
            self.assertEqual(unregistered_hub_function_tests(repo, config),
                             ["services/aiye-local-executor/test_function.py"])
            config["tests"].append({"argv": ["python", "-m", "pytest", "test_function.py", "-q"],
                                    "cwd": "services/aiye-local-executor"})
            self.assertEqual(unregistered_hub_function_tests(repo, config), [])

    def test_live_manual_checks_are_not_in_an_automatic_discovery_root(self):
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
        missing = set(uncovered_tests(REPO, config, set()))
        self.assertTrue(LIVE_MANUAL_TESTS <= missing,
                        "live credential/browser checks must not run in automatic unit pipeline")

    def test_direct_script_covers_only_the_named_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            folder = repo / "services" / "login-broker" / "tests"
            folder.mkdir(parents=True)
            for name in ("test_redact.py", "test_live.py"):
                (folder / name).write_text("", encoding="utf-8")
            config = {"tests": [{"argv": ["python", "tests/test_redact.py"],
                                "cwd": "services/login-broker"}]}
            self.assertEqual(uncovered_tests(repo, config, set()),
                             ["services/login-broker/tests/test_live.py"])

    def test_new_file_outside_discovery_fails(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            test = repo / "services" / "new-service" / "test_feature.py"
            test.parent.mkdir(parents=True)
            test.write_text("", encoding="utf-8")
            config = {"tests": [{"argv": ["python", "-m", "unittest", "discover"], "cwd": "services/hub"}]}
            self.assertEqual(uncovered_tests(repo, config, set()), ["services/new-service/test_feature.py"])

    def test_the_parallel_runner_counts_as_discovery_for_its_cwd(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            hub = repo / "services" / "hub"
            hub.mkdir(parents=True)
            (hub / "test_feature.py").write_text("", encoding="utf-8")
            (repo / "services" / "other").mkdir()
            (repo / "services" / "other" / "test_elsewhere.py").write_text("", encoding="utf-8")
            config = {"tests": [{"argv": ["python", PARALLEL_RUNNER], "cwd": "services/hub"}]}
            self.assertEqual(uncovered_tests(repo, config, set()), ["services/other/test_elsewhere.py"])

    def test_unittest_nested_directory_needs_init(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            nested = repo / "services" / "hub" / "tests"
            nested.mkdir(parents=True)
            (nested / "test_feature.py").write_text("", encoding="utf-8")
            config = {"tests": [{"argv": ["python", "-m", "unittest", "discover"], "cwd": "services/hub"}]}
            self.assertEqual(uncovered_tests(repo, config, set()), ["services/hub/tests/test_feature.py"])
            (nested / "__init__.py").write_text("", encoding="utf-8")
            self.assertEqual(uncovered_tests(repo, config, set()), [])


if __name__ == "__main__":
    unittest.main()
