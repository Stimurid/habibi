"""Regression tests for host CLI/model compatibility admission."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import subprocess
from unittest.mock import Mock, patch

import executor as ex
from test_executor import ExecBase


class CliModelCompatibilityTests(ExecBase):
    @staticmethod
    def version_result(version: str, returncode: int = 0) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(["claude.exe", "--version"], returncode, stdout=version, stderr="")

    def test_catalogued_model_rejects_old_claude_before_model_process_spawn(self):
        jid = ex.submit(self.root, self.spec())
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        # Reproduce the queued job from the evolution case: this explicit id is
        # accepted at intake, but Claude Code 2.1.268 cannot dispatch it.
        spec["model"] = "claude-opus-5-5"
        ex.json_write(folder / "spec.json", spec)
        model_spawn = Mock(side_effect=AssertionError("model process must not start"))

        with patch.object(ex, "agent_args", return_value=(["claude.exe", "-p"], b"prompt")), \
                patch.object(ex.subprocess, "run", return_value=self.version_result("2.1.268 (Claude Code)")) as version_probe, \
                patch.object(ex.subprocess, "Popen", model_spawn):
            ex.execute(self.root, jid)

        version_probe.assert_called_once()
        model_spawn.assert_not_called()
        status = ex.job_status(self.root, jid)
        self.assertEqual(status["state"], "FAILED")
        self.assertIn("CLI_MODEL_INCOMPATIBLE", status["reason"])
        self.assertIn("requires CLI >= 2.1.280", status["reason"])
        self.assertFalse((folder / "launch.json").exists())

    def test_catalogued_model_allows_minimum_claude_version(self):
        with patch.object(ex.subprocess, "run", return_value=self.version_result("2.1.280 (Claude Code)")):
            ex.assert_cli_model_compatible("claude", "claude-opus-5-5", "claude.exe")

    def test_uncatalogued_model_does_not_probe_cli(self):
        with patch.object(ex.subprocess, "run", side_effect=AssertionError("unexpected version probe")):
            ex.assert_cli_model_compatible("claude", "opus", "claude.exe")

    def test_unparseable_version_fails_closed_for_catalogued_model(self):
        with patch.object(ex.subprocess, "run", return_value=self.version_result("Claude Code unknown")), \
                self.assertRaisesRegex(RuntimeError, "CLI_VERSION_PREFLIGHT_FAILED"):
            ex.assert_cli_model_compatible("claude", "claude-opus-5-5", "claude.exe")


if __name__ == "__main__":
    import unittest
    unittest.main()
