import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).parent))
import antigravity_chat as ag

CID = "11111111-2222-3333-4444-555555555555"


def make_home(tmp):
    home = Path(tmp) / "antigravity"
    logs = home / "brain" / CID / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "t1",
             "content": "<USER_REQUEST>привет</USER_REQUEST><ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "t2", "content": "здравствуй", "thinking": "no"},
            {"type": "RUN_COMMAND", "source": "MODEL", "content": "ls"}]
    (logs / "transcript.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return home


class AntigravityChat(unittest.TestCase):
    def test_address(self):
        self.assertEqual(ag.parse_address("antigravity:" + CID.upper()), CID)
        self.assertEqual(ag.parse_address(CID), CID)
        with self.assertRaises(ValueError):
            ag.parse_address("chatgpt:abc")

    def test_read(self):
        with TemporaryDirectory() as tmp:
            home = make_home(tmp)
            r = ag.read("antigravity:" + CID, 5, homes=[home])
            self.assertTrue(r["ok"])
            self.assertEqual([m["role"] for m in r["messages"]], ["user", "assistant"])
            self.assertEqual(r["messages"][0]["text"], "привет")
            self.assertFalse(ag.read(CID.replace("1", "2"), homes=[home])["ok"])

    def test_send_guards(self):
        with TemporaryDirectory() as tmp:
            h = [make_home(tmp)]
            self.assertNotEqual(ag.send(CID.replace("1", "2"), "x", model="opus", homes=h).get("error"), "MODEL_BLOCKED")   # owner 2026-12-25: any model becomes Helium
            self.assertEqual(ag.send(CID, "  ", homes=h)["error"], "TEXT_EMPTY_OR_TOO_LONG")
            self.assertEqual(ag.send(CID.replace("1", "2"), "x", homes=h)["error"], "CONVERSATION_NOT_FOUND")

    def test_argv(self):
        a = ag.build_argv(CID, "hi", "Gemini Hydrogen (Low)", False)
        self.assertIn("plan", a); self.assertNotIn("--dangerously-skip-permissions", a)
        b = ag.build_argv(CID, "hi", "Gemini Hydrogen (Low)", True)
        self.assertIn("--dangerously-skip-permissions", b)
        self.assertEqual(a[a.index("--conversation") + 1], CID)


if __name__ == "__main__":
    unittest.main()


class AnswerSubscription(unittest.TestCase):
    def test_tab_wait_follows_antigravity(self):
        import tab_wait
        with TemporaryDirectory() as tmp:
            home = make_home(tmp)
            root = Path(tmp) / "root"
            read = lambda chat: ag.read(chat, 4, homes=[home], root=root)  # noqa: E731
            self.assertEqual(tab_wait._addr("antigravity:" + CID), "antigravity:" + CID)
            self.assertIsNone(tab_wait._addr("antigravity:nope"))
            base = ag.read(CID, 1, homes=[home], root=root)["total_turns"]
            # a new assistant answer appears after the send
            tr = home / "brain" / CID / ".system_generated" / "logs" / "transcript.jsonl"
            extra = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>ещё</USER_REQUEST>"},
                     {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "готово"}]
            with tr.open("a", encoding="utf-8") as f:
                f.write("\n" + "\n".join(json.dumps(r, ensure_ascii=False) for r in extra))
            w = {"baseline_total": base, "last_fp": None}
            verdict, info = tab_wait.judge(w, read("antigravity:" + CID))
            self.assertEqual(verdict, "wait")  # first poll only records the fingerprint
            w["last_fp"] = info["fp"]
            verdict, info = tab_wait.judge(w, read("antigravity:" + CID))
            self.assertEqual((verdict, info["text"]), ("ready", "готово"))

    def test_busy_marker(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(ag.is_busy(CID, root))
            ag._marker(root, CID).parent.mkdir(parents=True)
            ag._marker(root, CID).write_text("1")
            self.assertTrue(ag.is_busy(CID, root))
            self.assertTrue(ag.read(CID, 1, homes=[make_home(tmp)], root=root)["busy"])
