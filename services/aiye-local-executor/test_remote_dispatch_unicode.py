"""Regression: full MCP reports must survive Windows cp1251 stdout pipes."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from remote_dispatch import serialize_result


class RemoteDispatchWindowsEncodingTests(unittest.TestCase):
    def test_unicode_hub_report_is_lossless_and_cp1251_safe(self):
        data = {"ok": True, "result": {
            "ok": True, "outcome": "ANSWER_ONLY",
            "report": "План → проверка — готово ✅",
        }}
        encoded = serialize_result(data)
        self.assertTrue(encoded.isascii(), "outer JSON must be ASCII-safe")
        # The old ensure_ascii=False emitted raw arrows/emoji; this threw an
        # uncaught UnicodeEncodeError in AORUS's redirected Python stdout.
        encoded.encode("cp1251", errors="strict")
        self.assertEqual(json.loads(encoded), data)

    def test_exception_message_with_unicode_never_breaks_dispatch(self):
        data = {"ok": False, "error": "Запрещено: файл → результат"}
        self.assertEqual(json.loads(serialize_result(data)), data)
        self.assertTrue(serialize_result(data).isascii())


if __name__ == "__main__":
    unittest.main()
