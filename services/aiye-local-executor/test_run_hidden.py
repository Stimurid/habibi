"""The Task Scheduler launcher (scripts/run-hidden.pyw) must give the child valid
stdin/stdout/stderr handles, otherwise a printing child dies with exit code 120
(``pythonw run-hidden.pyw python.exe -c \"print('x')\"`` reproduces that on the
real scheduler where pythonw itself has no console). The fix routes the child's
stdout/stderr to subprocess.DEVNULL by default or, when AIYE_RUN_HIDDEN_LOG names
a file, appends the merged stream to that file as utf-8; stdin stays DEVNULL.
The child's exit code still reaches the caller."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LAUNCHER = REPO / "scripts" / "run-hidden.pyw"
PYTHON = sys.executable           # the python that is running this test
# On Windows the launcher is meant to be driven by pythonw. shutil.which finds it
# on PATH; pyw.exe alone (without args) cannot launch a .pyw. If pythonw is absent
# (cross-platform) we skip the pythonw-specific path. The default-Devnull/devnull
# tests still run because they only need python.exe.
PYTHONW = shutil.which("pythonw") or shutil.which("pythonw.exe")


def _run(parent_argv: list[str], child_argv: list[str], *, env_overrides: dict[str, str] | None = None,
         stdin=None, stdout=None, stderr=None) -> subprocess.CompletedProcess:
    """Spawn `parent_argv + child_argv` and wait. The launcher returns the child's
    exit code; the surrounding stdout/stderr capture stays empty because the
    launcher's own output goes to DEVNULL / a log file."""
    env = {**os.environ, **(env_overrides or {})}
    return subprocess.run(parent_argv + child_argv, stdin=stdin, stdout=stdout, stderr=stderr,
                           env=env, timeout=120)


class RunHiddenLauncherTests(unittest.TestCase):
    def test_default_devnull_lets_a_printing_child_keep_its_exit_code(self):
        """No AIYE_RUN_HIDDEN_LOG: stdout/stderr go to DEVNULL, child can write
        without crashing. Exit code is the child's, never 120."""
        argv = [PYTHON, str(LAUNCHER), PYTHON, "-c",
                "import sys; print('hello'); sys.exit(7)"]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 7, r)
        self.assertNotEqual(r.returncode, 120, r)

    def test_default_devnull_lets_a_silent_child_keep_its_exit_code(self):
        argv = [PYTHON, str(LAUNCHER), PYTHON, "-c", "import sys; sys.exit(3)"]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 3, r)

    def test_AIYE_RUN_HIDDEN_LOG_captures_stdout_and_stderr_and_returns_child_exit_code(self):
        """When the operator names a log path, both streams append to it. The launcher
        opens the file in binary append mode so non-ascii reaches it intact; line
        endings reflect whatever the child wrote (CRLF on Windows, LF elsewhere)."""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "child.log"
            argv = [PYTHON, str(LAUNCHER), PYTHON, "-c",
                    "import sys; print('hello-stdout'); sys.stderr.write('hello-stderr\\n'); sys.exit(5)"]
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               env={**os.environ, "AIYE_RUN_HIDDEN_LOG": str(log)}, timeout=120)
            self.assertEqual(r.returncode, 5, r)
            blob = log.read_bytes()
            text = blob.decode("utf-8")
            self.assertIn("hello-stdout", text, text)
            self.assertIn("hello-stderr", text, text)

    def test_AIYE_RUN_HIDDEN_LOG_appends_across_runs_and_uses_utf8(self):
        """Two runs in a row append to the same file; non-ascii reaches it intact
        when the child uses utf-8 (PYTHONIOENCODING). The launcher does not change
        the child's locale by itself; it just relays raw bytes to a binary file."""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "child.log"
            env = {**os.environ, "AIYE_RUN_HIDDEN_LOG": str(log), "PYTHONIOENCODING": "utf-8"}
            for run, msg in enumerate(("alpha", "брат-2")):
                argv = [PYTHON, str(LAUNCHER), PYTHON, "-c",
                        f"import sys; print({msg!r}); sys.exit(0)"]
                r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env=env, timeout=120)
                self.assertEqual(r.returncode, 0, (run, r))
            text = log.read_bytes().decode("utf-8")
            self.assertIn("alpha", text, text)
            self.assertIn("брат-2", text, text)
            self.assertEqual(text.count("alpha"), 1)
            self.assertEqual(text.count("брат-2"), 1)

    def test_no_args_exits_2(self):
        r = subprocess.run([PYTHON, str(LAUNCHER)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        self.assertEqual(r.returncode, 2, r)

    @unittest.skipUnless(PYTHONW, "pythonw only ships on Windows")
    def test_under_pythonw_a_printing_child_returns_its_exit_code_not_120(self):
        """The actual failure mode is Task Scheduler -> pythonw (no console) ->
        launcher -> child. The launcher must still surface the child's code."""
        argv = [PYTHONW, str(LAUNCHER), PYTHON, "-c",
                "import sys; print('from-pyw-child'); sys.exit(11)"]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 11, r)
        self.assertNotEqual(r.returncode, 120, r)

    @unittest.skipUnless(PYTHONW, "pythonw only ships on Windows")
    def test_under_pythonw_a_silent_child_returns_its_exit_code(self):
        argv = [PYTHONW, str(LAUNCHER), PYTHON, "-c", "import sys; sys.exit(13)"]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 13, r)


if __name__ == "__main__":
    unittest.main()
