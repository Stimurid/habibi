import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import windows_shell as ws


class WindowsShellTests(unittest.TestCase):
    def test_windows_apps_alias_detected(self):
        p = r"C:\Users\<user>\AppData\Local\Microsoft\WindowsApps\pwsh.exe"
        self.assertTrue(ws.is_windows_app_execution_alias(p))

    def test_real_path_not_alias(self):
        p = r"C:\Program Files\PowerShell\7\pwsh.exe"
        self.assertFalse(ws.is_windows_app_execution_alias(p))

    def test_canonical_prefers_non_windows_apps(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "pwsh.exe"
            real.write_bytes(b"")
            with mock.patch.object(ws, "_pwsh_candidates", return_value=[real]):
                with mock.patch.object(ws.shutil, "which", return_value=None):
                    self.assertEqual(ws.canonical_windows_shell(), str(real.resolve()))

    def test_codex_env_replaces_windows_apps_shell(self):
        alias = r"C:\Users\<user>\AppData\Local\Microsoft\WindowsApps\pwsh.exe"
        real = r"C:\Program Files\PowerShell\7\pwsh.exe"
        with mock.patch.object(ws, "canonical_windows_shell", return_value=real):
            patch = ws.codex_child_shell_env({"CODEX_SHELL": alias, "SHELL": alias})
        self.assertEqual(patch["CODEX_SHELL"], real)
        self.assertEqual(patch["SHELL"], real)

    def test_codex_env_skips_when_canonical_missing(self):
        with mock.patch.object(ws, "canonical_windows_shell", return_value=None):
            self.assertEqual(ws.codex_child_shell_env({}), {})

    @unittest.skipUnless(os.name == "nt", "windows only")
    def test_installed_codex_binary_advertises_shell_knob(self):
        exe = ws.codex_native_binary()
        if not exe:
            self.skipTest("codex not installed")
        data = exe.read_bytes()
        has_cli = b"--shell" in data
        has_env = b"CODEX_SHELL" in data
        has_config = b"shell_environment_policy" in data
        self.assertTrue(
            has_cli or has_env or has_config,
            "expected --shell, CODEX_SHELL, or shell_environment_policy in codex.exe",
        )


if __name__ == "__main__":
    unittest.main()
