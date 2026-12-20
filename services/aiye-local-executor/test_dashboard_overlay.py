import test_support  # noqa: F401
import unittest
import dashboard
from test_executor import ExecBase
import block
from aorus_llm import gates


class Overlay(unittest.TestCase):
    def tearDown(self):
        dashboard._OVERLAY.clear()

    def test_owner_write_wins_over_stale_snapshot(self):
        stale = {"blocked": {"agents": ["codex", "codex2"]}, "x": 1}
        dashboard.overlay_set(blocked={"agents": []})
        self.assertEqual(dashboard.overlay_apply(stale)["blocked"]["agents"], [])
        self.assertEqual(stale["blocked"]["agents"], ["codex", "codex2"])   # snapshot itself untouched

    def test_expired_overlay_is_dropped(self):
        dashboard.overlay_set(blocked={"agents": []})
        k = list(dashboard._OVERLAY)[0]
        dashboard._OVERLAY[k] = (dashboard._OVERLAY[k][0], 0.0)
        self.assertEqual(dashboard.overlay_apply({"blocked": {"agents": ["a"]}})["blocked"]["agents"], ["a"])


class ProviderStopTests(ExecBase):
    def test_mai_can_be_released_without_a_preexisting_default_open(self):
        self.assertFalse(gates.is_open("mai"))
        block.set_blocked(self.root, ["kimi", "claude"], dashboard.AGENTS)
        before = gates._load()
        result = dashboard.apply_block(self.root, {"agent": "mai", "blocked": False})
        self.assertTrue(gates.is_open("mai"))
        self.assertNotIn("mai", result["gated_closed"])
        self.assertEqual(result["agents"], ["kimi", "claude"])
        after = gates._load()
        self.assertEqual(before.get("tyumgu"), after.get("tyumgu"))
        self.assertEqual(before.get("anthropic_api"), after.get("anthropic_api"))
        self.assertFalse(gates.is_open("tyumgu"))

    def test_stop_release_roundtrip_persists_and_preserves_other_controls(self):
        dashboard.apply_block(self.root, {"agent": "mai", "blocked": False})
        stopped = dashboard.apply_block(self.root, {"agent": "mai", "blocked": True})
        self.assertIn("mai", stopped["gated_closed"])
        self.assertFalse(gates.is_open("mai"))
        released = dashboard.apply_block(self.root, {"agent": "mai", "blocked": False})
        self.assertNotIn("mai", released["gated_closed"])
        self.assertTrue(gates.is_open("mai"))

    def test_unrelated_click_does_not_open_a_closed_mai_gate(self):
        dashboard.apply_block(self.root, {"agent": "codex", "blocked": True})
        self.assertFalse(gates.is_open("mai"))
        self.assertEqual(block.get(self.root)["agents"], ["codex"])

    def test_cursor_pool_release_can_lift_an_old_whole_cursor_stop(self):
        block.set_blocked(self.root, ["cursor", "kimi"], dashboard.AGENTS)
        result = dashboard.apply_block(self.root, {"agent": "cursor_auto", "blocked": False})
        self.assertEqual(result["agents"], ["kimi"])

    def test_invalid_control_request_does_not_change_any_gate(self):
        before = gates._load()
        for request in ({"agent": "mai", "blocked": "false"}, {"agent": "bad", "blocked": False}, []):
            with self.assertRaises(ValueError):
                dashboard.apply_block(self.root, request)
        self.assertEqual(gates._load(), before)


if __name__ == "__main__":
    unittest.main()
