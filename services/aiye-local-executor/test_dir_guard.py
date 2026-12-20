"""ONE_PROJECT_ONE_DIR guard in host_exec: new folders under C:\\projects refused, everything else passes."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest
from unittest import mock

import dir_guard as dg
import host_relay_hub_tools as H

EXISTING = {r"C:\projects\pallada", r"C:\projects\hestia"}


def fake_exists(p):
    return p in EXISTING


class CheckTests(unittest.TestCase):
    def refused(self, cmd):
        return dg.check(cmd, exists=fake_exists)

    def test_creating_commands_on_new_first_level_folder_refused(self):
        for cmd in (
            r"git -C C:\projects\pallada worktree add -b x C:\projects\pallada-qa HEAD",
            r"git clone https://x/y.git C:\projects\newproj",
            r"gh repo clone OWNER/pallada C:\projects\pallada2",
            r"New-Item -ItemType Directory -Force -Path 'C:\projects\pallada-w2'",
            r"mkdir C:/projects/scratch-1",
            r"robocopy C:\projects\pallada C:\projects\pallada-copy /E",
            r'Copy-Item -Recurse "C:\projects\pallada" "C:\projects\pallada-backup"',
            r"git init C:\projects\fresh",
        ):
            v = self.refused(cmd)
            self.assertIsNotNone(v, cmd)
            self.assertEqual(v["rule"], "ONE_PROJECT_ONE_DIR")
            self.assertFalse(v["ok"])

    def test_allowed_commands_pass(self):
        for cmd in (
            r"git -C C:\projects\pallada status",
            r"git -C C:\projects\pallada worktree add D:\AI\_pallada-qa HEAD",
            r"git -C C:\projects\pallada worktree add C:\AI\llm\aiye-executor\worktrees\x HEAD",
            r"mkdir C:\projects\pallada\docs\new",                       # sub-folder of an existing project
            r"New-Item -ItemType Directory -Path C:\projects\hestia\services\x -Force",
            r"Get-ChildItem C:\projects\pallada-qa",                     # not a creating command
            r"git clone https://x/y.git D:\AI\_tmp\y",
            r"robocopy C:\projects\pallada D:\AI\_snap /E",
            r"git -C C:\projects\aorus-ecosystem-live log -1",
        ):
            self.assertIsNone(self.refused(cmd), cmd)

    def test_allow_names_config_lets_owner_start_a_project(self):
        cfg = {**dg.DEFAULTS, "allow_names": ["brand-new"]}
        with mock.patch.object(dg, "config", return_value=cfg):
            self.assertIsNone(dg.check(r"mkdir C:\projects\brand-new", exists=fake_exists))
            self.assertIsNotNone(dg.check(r"mkdir C:\projects\brand-new2", exists=fake_exists))


class HostExecTests(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(H, "_audit"), mock.patch.object(dg, "log_refusal"),
                  mock.patch.object(dg.os.path, "exists", side_effect=fake_exists)):
            p.start()
            self.addCleanup(p.stop)

    def test_refused_command_is_not_run(self):
        with mock.patch.object(H, "_exec", return_value=(0, "ran")) as run:
            r = H.host_exec("aorustim", r"git -C C:\projects\pallada worktree add C:\projects\pallada-x HEAD")
            run.assert_not_called()
        self.assertFalse(r["ok"])
        self.assertEqual(r["rule"], "ONE_PROJECT_ONE_DIR")
        self.assertIn("pallada-x", r["new_dirs"][0])

    def test_allowed_command_runs_and_kill_switch_and_other_hosts(self):
        bad = r"mkdir C:\projects\zzz-new"
        with mock.patch.object(H, "_exec", return_value=(0, "ran")) as run:
            self.assertTrue(H.host_exec("aorustim", r"git -C C:\projects\pallada status")["ok"])
            with mock.patch.dict("os.environ", {"AIYE_DIR_GUARD": "off"}):
                self.assertTrue(H.host_exec("aorustim", bad)["ok"])
            self.assertTrue(H.host_exec("linux-box", "mkdir -p /home/user/x")["ok"])   # Linux host not guarded
            self.assertEqual(run.call_count, 3)


if __name__ == "__main__":
    unittest.main()
