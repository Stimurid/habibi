import test_support  # noqa: F401  (must be first)
import time
import unittest
from pathlib import Path
from unittest import mock

import thoth_code
import tab_registry as T

thoth_code.use()
from thoth.chat_memory import service as C  # noqa: E402


class FastSearch(unittest.TestCase):
    def test_slow_hybrid_degrades_to_exact(self):
        class S:
            @staticmethod
            def search(*a):
                if a[-1] == "exact":
                    return {"hits": [1], "mode": "exact"}
                time.sleep(3)
                return {"hits": [], "mode": a[-1]}
        with mock.patch.object(C, "_search_mod", lambda: S), mock.patch.object(C, "HYBRID_SLICE_S", 0.2):
            t = time.time()
            r = C.chat_search("Арена Гимназиум")
        self.assertLess(time.time() - t, 1.5)
        self.assertTrue(r["ok"]); self.assertTrue(r["degraded"]); self.assertEqual(r["hits"], [1])
        self.assertIn("executor_tabs_list", r["note"])

    def test_tabs_not_found_names_the_path(self):
        snap = {"ok": True, "host": "aorustim", "serverNow": 1000, "clients": [{"clientId": "c", "browser": "Chrome", "receivedAt": 1000,
                "windows": [{"key": "w", "tabs": [{"tabId": 1, "provider": "chatgpt", "conversationId": "6b207b27-50b4-83e8-9ac7-6dbb1b99eaac", "title": "x"},
                                                  {"tabId": 2, "title": "Арена Гимназиум - Gemini", "url": "https://gemini.google.com/app"}]}]}]}
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            r = T.list_tabs(Path(d), q="Арена", fetch=lambda: snap)
            self.assertEqual(r["unaddressed_matches"][0]["title"], "Арена Гимназиум - Gemini")
            r = T.list_tabs(Path(d), q="Нет такой", fetch=lambda: snap)
        self.assertEqual(r["not_found"]["status"], "NOT_OPEN_OR_NOT_REPORTED")
        self.assertIn("executor_chat_send", " ".join(r["not_found"]["how"]))


if __name__ == "__main__":
    unittest.main()
