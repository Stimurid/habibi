import unittest
from unittest.mock import patch

import _health


class PreflightVramTest(unittest.TestCase):
    def test_unloaded_requires_5000(self) -> None:
        with patch.object(_health, "whisper_health", return_value={"ok": True, "data": {"status": "idle", "model_loaded": False}}),              patch.object(_health, "gpu_state", return_value={"ok": True, "free_mib": 3149}):
            res = _health.preflight()
            self.assertFalse(res["ok"])
            self.assertIn("5000", res["reasons"][0])

    def test_loaded_allows_3149(self) -> None:
        with patch.object(_health, "whisper_health", return_value={"ok": True, "data": {"status": "healthy", "model_loaded": True}}),              patch.object(_health, "gpu_state", return_value={"ok": True, "free_mib": 3149}):
            res = _health.preflight()
            self.assertTrue(res["ok"])
            self.assertEqual(res["reasons"], [])

    def test_loaded_still_rejects_under_1000(self) -> None:
        with patch.object(_health, "whisper_health", return_value={"ok": True, "data": {"status": "healthy", "model_loaded": True}}),              patch.object(_health, "gpu_state", return_value={"ok": True, "free_mib": 800}):
            res = _health.preflight()
            self.assertFalse(res["ok"])
            self.assertIn("1000", res["reasons"][0])


if __name__ == "__main__":
    unittest.main()
