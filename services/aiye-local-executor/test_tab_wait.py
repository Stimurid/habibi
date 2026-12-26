import test_support  # noqa: F401  (must be first)
import tempfile
import unittest
from pathlib import Path

import tab_wait

G = "gemini:" + "a" * 16
C1 = "chatgpt:11111111-2222-3333-4444-555555555555"


def rd(busy=False, total=4, role="assistant", text="ответ", ok=True):
    if not ok:
        return {"ok": False, "error": "NO_TARGET_TAB"}
    return {"ok": True, "busy": busy, "total_turns": total, "title": "Арена",
            "turns": [{"role": "user", "text": "q"}, {"role": role, "text": text}]}


class TabWait(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.sent = []
        self.now = 1_800_000_000.0

    def reg(self):
        return tab_wait.register(self.root, G, C1, 2, "k1", "d1", now=self.now)["wait"]

    def tick(self, res, dt):
        self.now += dt
        return tab_wait.tick(self.root, now=self.now, read=lambda c: res,
                             send=lambda chat, text, key: self.sent.append((chat, text, key)) or {"ok": True, "delivery_id": "dx"})

    def test_waits_until_stable_then_delivers_once(self):
        w = self.reg()
        self.tick(rd(busy=True), 61)
        self.tick(rd(total=3), 61)                  # only our message so far
        self.tick(rd(), 61)                         # first sight of the answer: text not yet confirmed stable
        self.assertEqual(self.sent, [])
        out = self.tick(rd(), 61)                   # same text twice
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], C1)
        self.assertIn("ответ", self.sent[0][1])
        self.tick(rd(), 400)
        self.assertEqual(len(self.sent), 1)         # never twice
        self.assertEqual(tab_wait.list_waits(self.root)["waits"][0]["status"], "DELIVERED")
        self.assertTrue((self.root / "tab-wait" / "answers" / f"{w['id']}.txt").exists())

    def test_long_answer_cut_with_path(self):
        self.reg()
        big = "x" * 5000
        self.tick(rd(text=big), 61)
        self.tick(rd(text=big), 61)
        text = self.sent[0][1]
        self.assertLess(len(text), 2600)
        self.assertIn("5000 симв.", text)

    def test_changing_text_not_final(self):
        self.reg()
        self.tick(rd(text="a"), 61)
        self.tick(rd(text="ab"), 61)
        self.assertEqual(self.sent, [])

    def test_backoff_and_expire(self):
        self.reg()
        self.tick(rd(busy=True), 61)
        w = tab_wait.list_waits(self.root)["waits"][0]
        self.assertEqual(w["polls"], 1)
        self.tick(rd(busy=True), 5)                 # not due yet
        self.assertEqual(tab_wait.list_waits(self.root)["waits"][0]["polls"], 1)
        self.tick(rd(busy=True), tab_wait.MAX_WAIT_S)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("не дала законченного", self.sent[0][1])

    def test_unreadable_tab_keeps_waiting(self):
        self.reg()
        self.tick(rd(ok=False), 61)
        self.assertEqual(tab_wait.list_waits(self.root)["waits"][0]["status"], "WAITING")

    def test_one_message_for_a_batch(self):
        tab_wait.register(self.root, G, C1, 2, "k1", "", now=self.now)
        tab_wait.register(self.root, "gemini:" + "b" * 16, C1, 2, "k2", "", now=self.now)
        self.tick(rd(), 61)
        self.tick(rd(), 61)
        self.assertEqual(len(self.sent), 1)

    def test_user_labelled_answer_accepted_when_not_our_text(self):
        import send_ops
        tab_wait.register(self.root, C1.replace("1111", "9999"), C1, 2, "k9", "", now=self.now, sent_sha=send_ops.text_sha("q"))
        # all turns labelled user (live ChatGPT reader): last text is not our message -> an answer
        self.tick(rd(role="user", text="ответ"), 61)
        self.tick(rd(role="user", text="ответ"), 61)
        self.assertEqual(len(self.sent), 1)

    def test_user_labelled_own_message_not_answer(self):
        import send_ops
        tab_wait.register(self.root, C1.replace("1111", "9999"), C1, 2, "k9", "", now=self.now, sent_sha=send_ops.text_sha("q"))
        self.tick(rd(role="user", text="q"), 61)
        self.tick(rd(role="user", text="q"), 61)
        self.assertEqual(self.sent, [])

    def test_register_rejects_self_and_bad(self):
        self.assertFalse(tab_wait.register(self.root, C1, C1, 1)["ok"])
        self.assertFalse(tab_wait.register(self.root, "foo", C1, 1)["ok"])

    def test_send_and_wait_registers_and_hints(self):
        calls = []
        out = tab_wait.send_and_wait(self.root, G, lambda op_key: calls.append(op_key) or {"ok": True, "sent": True, "delivery_id": "d9"},
                                     reply_to=C1)
        self.assertTrue(calls[0].startswith("tw-"))
        self.assertEqual(out["reply_wait"]["target"], G)
        self.assertIn("автопроверку", out["caller_hint"])
        self.assertEqual(len(tab_wait.list_waits(self.root)["waits"]), 1)

    def test_failed_send_registers_nothing(self):
        out = tab_wait.send_and_wait(self.root, G, lambda op_key: {"ok": False, "sent": False, "error": "NO_TARGET_TAB"}, reply_to=C1)
        self.assertNotIn("reply_wait", out)
        self.assertEqual(tab_wait.list_waits(self.root)["waits"], [])

    def test_no_reply_chat_changes_nothing(self):
        out = tab_wait.send_and_wait(self.root, G, lambda op_key: {"ok": True, "sent": True})
        self.assertEqual(out, {"ok": True, "sent": True})

    def test_the_wait_is_a_day_now(self):
        """Owner 2026-12-22 (audit H22/K16): the wait gave up after 6 h and cut a long answer without his command."""
        self.assertEqual(tab_wait.MAX_WAIT_S, 24 * 3600)


if __name__ == "__main__":
    unittest.main()
