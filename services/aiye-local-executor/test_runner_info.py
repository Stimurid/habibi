"""bug-01MAAN36KB13PJAR27VX52JD6R: the receipt names the runner and why a direct-eligible job went to the agent CLI."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import executor as ex

SPEC = {"agent": "tyumgu", "mode": "audit", "kind": "extraction", "role": "classify"}


class RunnerInfo(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.prompt = Path(d.name) / "p.txt"; self.prompt.write_text("extract gdrive:1QsjVwPZ5gsxry_QxNj6K2jZ", encoding="utf-8")

    def test_direct(self):
        info = ex._runner_info([sys.executable, "direct_run.py"], "local", SPEC, SPEC, self.prompt)
        self.assertEqual(info, {"kind": "direct_run"})

    def test_cli_blocked_by_attached_drive(self):
        launch = {**SPEC, "job_tools": ["drive"], "drive_tools": True}
        info = ex._runner_info(["opencode.cmd", "run"], "local", SPEC, launch, self.prompt)
        self.assertEqual(info["kind"], "cli")
        self.assertEqual(info["direct_blocked_by"], ["drive_tools", "job_tools"])

    def test_cli_plain_has_no_blocker(self):
        info = ex._runner_info(["codex", "exec"], "local", {**SPEC, "agent": "codex"}, {**SPEC, "agent": "codex"}, self.prompt)
        self.assertEqual(info, {"kind": "cli"})


if __name__ == "__main__":
    unittest.main()
