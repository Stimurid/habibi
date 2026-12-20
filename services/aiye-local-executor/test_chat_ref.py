"""executor_chat_read / executor_chat_send / executor_chat_follow accept the chat under any of its usual names."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest
from unittest.mock import patch

try:
    import mcp_server as ms
except ImportError:  # the hub's own python has no `mcp` package; the facade venv has
    ms = None


@unittest.skipIf(ms is None, "mcp package not installed in this interpreter")
class ChatRefNamesTests(unittest.TestCase):
    LINK = "https://chatgpt.com/c/abc-123"

    def test_chat_ref_takes_the_first_non_empty_name(self):
        self.assertEqual(ms._chat_ref(chat=self.LINK), self.LINK)
        self.assertEqual(ms._chat_ref(address="chatgpt:abc-123"), "chatgpt:abc-123")
        self.assertEqual(ms._chat_ref("", " ", self.LINK), self.LINK)
        self.assertEqual(ms._chat_ref(chat_id="abc"), "abc")

    def test_no_chat_is_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, "no chat given"):
            ms._chat_ref()

    def test_read_and_send_accept_address_and_link(self):
        with patch.object(ms._tabs, "chat_read", return_value={"ok": True}) as r:
            ms.executor_chat_read(address=self.LINK, turns=3)
            self.assertEqual(r.call_args.args[1:], (self.LINK, 3))
        with patch.object(ms._tabs, "chat_send", return_value={"ok": True}) as s:
            ms.executor_chat_send(text="hi", link=self.LINK)
            self.assertEqual(s.call_args.args[1:], (self.LINK, "hi"))
        with patch.object(ms._tabs, "chat_read", return_value={"ok": True}) as r:
            ms.executor_chat_read(chat=self.LINK)
            self.assertEqual(r.call_args.args[1], self.LINK)


if __name__ == "__main__":
    unittest.main()
