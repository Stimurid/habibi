"""Project-declared interpreter in .aiye/pipeline.json ("python"): explicit, validated, default unchanged."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline


def _fake_python(root: Path, name: str = "python.exe") -> Path:
    p = root / name
    p.write_bytes(b"")
    return p


class DeclaredPythonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wt = self.root / "wt"
        self.wt.mkdir()
        self.outside = self.root / "tools"
        self.outside.mkdir()

    def test_default_is_hub_interpreter(self):
        argv, why = pipeline._resolve_exe(["python", "-c", "pass"], self.wt)
        self.assertIsNone(why)
        self.assertEqual(argv[0], sys.executable)

    def test_declared_python_replaces_hub_interpreter_for_python_commands(self):
        exe = _fake_python(self.outside)
        for name in ("python", "python3"):
            argv, why = pipeline._resolve_exe([name, "-m", "pytest"], self.wt, str(exe))
            self.assertIsNone(why)
            self.assertEqual(argv, [str(exe), "-m", "pytest"])

    def test_declared_python_does_not_touch_node_or_py_launcher(self):
        exe = _fake_python(self.outside)
        argv, _ = pipeline._resolve_exe(["py", "-3", "-c", "pass"], self.wt, str(exe))
        self.assertNotEqual(argv[0], str(exe))

    def test_refusals(self):
        inside = _fake_python(self.wt)
        cases = {
            "relative": "python.exe",
            "missing": str(self.outside / "python.exe"),
            "badname": str(_fake_python(self.outside, "evil.exe")),
            "inside worktree": str(inside),
            "empty": "",
        }
        for label, value in cases.items():
            with self.subTest(label):
                argv, why = pipeline._resolve_exe(["python", "-c", "pass"], self.wt, value)
                self.assertIsNone(argv)
                self.assertTrue(why)

    def test_config_top_level_and_per_command_python(self):
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / ".aiye").mkdir()
        cfg = {"python": "C:/top/python.exe", "tests": [
            {"name": "a", "argv": ["python", "-c", "pass"]},
            {"name": "b", "argv": ["python", "-c", "pass"], "python": "C:/own/python.exe"}]}
        (repo / ".aiye" / "pipeline.json").write_text(json.dumps(cfg), encoding="utf-8")
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        import os
        full = {**os.environ, **env}
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=full)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "x"], check=True, env=full)
        plan = pipeline.resolve_commands(repo, "HEAD", repo)
        self.assertEqual([c["python"] for c in plan["commands"]], ["C:/top/python.exe", "C:/own/python.exe"])

    def test_run_tests_uses_declared_interpreter_and_sees_its_packages(self):
        # Dry run of the hub procedure: a declared interpreter (here a copy-less alias: the real one) runs the command.
        real = Path(sys.executable)
        if not real.name.lower().startswith("python"):
            self.skipTest("hub interpreter is not named python*")
        plan = {"commands": [{"name": "who", "argv": ["python", "-c", "import sys; print(sys.executable)"],
                              "timeout": 60, "cwd": ".", "env": {}, "python": str(real)}]}
        res = pipeline.run_tests(plan, self.wt, {})
        self.assertEqual(res["verdict"], "PASS", res)


if __name__ == "__main__":
    unittest.main()
