from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import subprocess
import unittest
from unittest import mock

import chrome_memory_limit_bridge as bridge


class ChromeMemoryLimitBridgeTests(unittest.TestCase):
    def test_status_parses_tool_receipt(self):
        receipt = {"state": "off", "requested_enabled": False, "verified": False}
        completed = subprocess.CompletedProcess([], 0, json.dumps(receipt, indent=2), "")
        with mock.patch.object(bridge, "TOOL", mock.Mock(is_file=mock.Mock(return_value=True))), mock.patch.object(
            bridge.subprocess, "run", return_value=completed
        ):
            self.assertEqual(bridge.status(), receipt)

    def test_set_enabled_uses_idempotent_actions(self):
        with mock.patch.object(bridge, "_invoke", return_value={"verified": True}) as invoke:
            bridge.set_enabled(True)
            bridge.set_enabled(False)
        self.assertEqual(invoke.call_args_list[0].args[0], "on-api")
        self.assertEqual(invoke.call_args_list[1].args[0], "off-api")

    def test_tool_error_is_not_reported_as_success(self):
        completed = subprocess.CompletedProcess([], 1, '{"state":"error","error":"broken"}\n', "")
        with mock.patch.object(bridge, "TOOL", mock.Mock(is_file=mock.Mock(return_value=True))), mock.patch.object(
            bridge.subprocess, "run", return_value=completed
        ):
            with self.assertRaisesRegex(bridge.ChromeMemoryLimitError, "broken"):
                bridge.set_enabled(True)


if __name__ == "__main__":
    unittest.main()
