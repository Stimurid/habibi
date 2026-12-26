"""Owner 2026-12-26: agents do not open windows in the owner's Chrome to inspect chats; they use tab_css."""
from __future__ import annotations

import test_support  # noqa: F401
import unittest
from unittest.mock import patch

import browser_window_door as door
import host_relay_hub_tools as hr

SWARM = ("Set-Location C:/x; Start-Process -FilePath \"$env:ProgramFiles/Google/Chrome/Application/chrome.exe\" -ArgumentList "
         "'--profile-directory=Default','--new-window','--start-minimized','chrome-extension://efhldjbfkgndfnhipndodmkbaagkmend/swarm_fixture.html#recover'")


class DoorTest(unittest.TestCase):
    def test_refuses_what_swarm_v1_sent_and_names_the_way(self):
        for cmd in (SWARM, SWARM.replace("'--new-window',", "").replace("'chrome-ext", "'--app=chrome-ext"),
                    "& 'C:/Program Files/Google/Chrome/Application/chrome.exe' chrome-extension://abc/page.html"):
            v = door.check(cmd)
            self.assertEqual(v["rule"], door.RULE)
            self.assertIn("tab_css", v["error"])

    def test_passes_everything_else(self):
        for cmd in ("git grep -n 'chrome-extension://' -- '*.js'", "Get-Content a.js | select-string chrome-extension://",
                    "Start-Process chrome.exe https://example.com", SWARM.replace("'--new-window'", "'--headless=new'"),
                    "git commit -m 'Start chrome-extension:// page notes'", ""):
            self.assertIsNone(door.check(cmd), cmd)

    def test_wired_into_host_exec(self):
        with patch.object(door, "enabled", return_value=True), patch.object(door, "log_refusal"), patch.object(hr, "_audit"):
            self.assertEqual(hr.guard_refusal("aorustim", SWARM, "exec")["rule"], door.RULE)


if __name__ == "__main__":
    unittest.main()
