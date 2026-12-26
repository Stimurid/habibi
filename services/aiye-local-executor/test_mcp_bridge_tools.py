"""Offline unit tests for the allow-listed MCP bridge dispatch."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* environment; must stay the first import

from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parent))
import mcp_bridge_tools as bridge  # noqa: E402


class McpBridgeToolsTests(unittest.TestCase):
    def test_call_dispatches_allowed_tool_to_fake_upstream(self):
        arguments = {"file": "doc-123"}
        upstream_result = {
            "ok": True,
            "server": "drive-fetch",
            "tool": "drive_fetch_meta",
            "result": {"name": "Offline fixture"},
        }
        fake_upstream = AsyncMock(return_value=upstream_result)

        with patch.object(bridge, "_run", fake_upstream):
            result = bridge.call("drive-fetch", "drive_fetch_meta", arguments)

        self.assertEqual(result, upstream_result)
        fake_upstream.assert_awaited_once_with("drive-fetch", "drive_fetch_meta", arguments)

    def test_tools_dispatches_listing_to_fake_upstream(self):
        upstream_result = {"ok": True, "server": "proteus", "tools": []}
        fake_upstream = AsyncMock(return_value=upstream_result)

        with patch.object(bridge, "_run", fake_upstream):
            result = bridge.tools("proteus")

        self.assertEqual(result, upstream_result)
        fake_upstream.assert_awaited_once_with("proteus", None, {})

    def test_malformed_or_disallowed_payloads_never_reach_upstream(self):
        fake_upstream = AsyncMock(side_effect=AssertionError("upstream must not run"))

        with patch.object(bridge, "_run", fake_upstream):
            cases = (
                (bridge.call("unknown", "drive_fetch_meta", {}), "server_not_allowed"),
                (bridge.call("drive-fetch", "unknown", {}), "tool_not_allowed"),
                (bridge.call("drive-fetch", "drive_fetch_meta", []), "arguments_must_be_object"),
                (bridge.call("drive-fetch", "drive_fetch_meta", "bad"), "arguments_must_be_object"),
                (bridge.tools("unknown"), "server_not_allowed"),
            )

        for result, expected_error in cases:
            with self.subTest(expected_error=expected_error, result=result):
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], expected_error)
        fake_upstream.assert_not_awaited()

    def test_timeout_is_returned_as_bounded_error(self):
        fake_upstream = AsyncMock(side_effect=TimeoutError("offline timeout"))

        with patch.object(bridge, "_run", fake_upstream):
            result = bridge.call("drive-fetch", "drive_fetch_body", {"file": "doc-123"})

        self.assertEqual(result, {
            "ok": False,
            "error": f"mcp_call_timeout_{bridge.TIMEOUT}s",
            "server": "drive-fetch",
            "tool": "drive_fetch_body",
        })
        fake_upstream.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
