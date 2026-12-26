import unittest

import agy_run as a


class HeliumOnly(unittest.TestCase):
    def test_everything_becomes_helium_and_keeps_a_named_level(self):
        self.assertEqual(a.resolve_model("helium"), "Gemini Helium (Medium)")
        self.assertEqual(a.resolve_model("helium-high"), "Gemini Helium (High)")
        self.assertEqual(a.resolve_model("helium-xhigh"), "Gemini Helium (XHigh)")
        self.assertEqual(a.resolve_model("hydrogen-low"), "Gemini Helium (Low)")
        for other in ("", "opus", "gemini-3-pro", "Gemini Hydrogen (Medium)"):
            self.assertTrue(a.resolve_model(other).startswith("Gemini Helium ("), other)

    def test_default_and_allowed_are_helium(self):
        self.assertEqual(a.DEFAULT_MODEL, "Gemini Helium (Medium)")
        self.assertTrue(all("Helium" in m for m in a.ALLOWED_MODELS))


if __name__ == "__main__":
    unittest.main()
