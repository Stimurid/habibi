"""Keep new service/package tests visible to the hub's declared test pipeline."""

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / ".aiye" / "pipeline.json"
PARALLEL_RUNNER = "run_tests_parallel.py"

# These suites belong to separate services and are deliberately outside this
# repository's hub test commands. Any new test file needs a command or review.
EXCEPTIONS = {
    "services/drive-sync/test_sync_service.py",
    "services/drive-upload/test_drive_upload.py",
    "services/uepplan/tests/test_scenarios.py",
    # login-broker's checks are run-by-hand scripts (python -X utf8 tests/<file>.py), not unittest cases: test_engine_local
    # writes throw-away entries to Windows Credential Manager with cmdkey and test_mcp_smoke starts the MCP server over stdio.
    "services/login-broker/tests/test_engine_local.py",
    "services/login-broker/tests/test_mcp_smoke.py",
    "services/login-broker/tests/test_redact.py",
}


def uncovered_tests(repo, config, exceptions):
    """Return test paths missed by the pipeline's pytest/unittest discovery roots."""
    commands = config["tests"]
    covered = []
    for command in commands:
        argv = command["argv"]
        cwd = repo / command.get("cwd", ".")
        if argv[:4] == ["python", "-m", "pytest", "tests"]:
            covered.append(("pytest", cwd / "tests", cwd))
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
            if rel in exceptions:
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
