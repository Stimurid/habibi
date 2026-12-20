"""Entry-point handshake (owner rule 2026-12-01): a chat order must say what it takes itself (own_share) or why nothing (reason)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_reason as cr  # noqa: E402


class OwnShareTest(unittest.TestCase):
    def test_chat_without_answer_is_refused(self):
        r = cr.own_share_refusal("chatgpt_facade", "", "", "")
        self.assertEqual((r["ok"], r["error"]), (False, "OWN_SHARE_REQUIRED"))
        self.assertIn("own_share", r["what_to_do"])
        self.assertIsNotNone(cr.own_share_refusal("chatgpt_facade", None, None, None))
        self.assertIsNotNone(cr.own_share_refusal("chatgpt_facade", "ok", None, None))   # too short to be an answer

    def test_any_answer_passes(self):
        self.assertIsNone(cr.own_share_refusal("chatgpt_facade", "I write the migration, the hub reviews it", None, None))
        self.assertIsNone(cr.own_share_refusal("chatgpt_facade", None, "independent_judge", None))
        self.assertIsNone(cr.own_share_refusal("chatgpt_facade", None, None, "nothing for me: no repo access"))

    def test_other_sources_are_not_asked(self):
        for src in ("mcp", "cli", "hestia", None, ""):
            self.assertIsNone(cr.own_share_refusal(src, None, None, None))

    def test_kill_switch(self):
        with mock.patch.dict(os.environ, {"AIYE_OWN_SHARE": "off"}):
            self.assertIsNone(cr.own_share_refusal("chatgpt_facade", None, None, None))


if __name__ == "__main__":
    unittest.main()
