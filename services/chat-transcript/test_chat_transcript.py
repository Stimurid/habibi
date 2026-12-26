"""Offline tests: synthetic archive fixtures only (no real conversations, no Drive)."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_transcript as ct  # noqa: E402

U1 = "11111111-2222-3333-4444-555555555555"
U2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
U3 = "99999999-8888-7777-6666-555555555555"
T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def node(nid, parent, role, parts, t, ctype="text", children=(), meta=None):
    return {"id": nid, "parent": parent, "children": list(children),
            "message": {"id": nid, "author": {"role": role}, "create_time": t.timestamp(), "content": {"content_type": ctype, "parts": parts},
                        "metadata": meta or {}}}


def conv_json(upd, with_branch=True):
    m = {"root": {"id": "root", "message": None, "parent": None, "children": ["u1"]},
         "u1": node("u1", "root", "user", ["Привет\n# не заголовок диалога"], T0, children=["t1"]),
         "t1": node("t1", "u1", "assistant", ["{\"q\":1}"], T0 + timedelta(seconds=1), ctype="code", children=["a1"]),
         "a1": node("a1", "t1", "assistant", ["Вот код:\n```python\nprint(1)\n```\n- пункт\nciteturn0"], T0 + timedelta(seconds=5), children=["u2", "u2b"]),
         "u2": node("u2", "a1", "user", ["вторая", ], T0 + timedelta(minutes=1), children=["a2"]),
         "a2": node("a2", "u2", "assistant", ["конец"], T0 + timedelta(minutes=2))}
    if with_branch:
        m["u2b"] = node("u2b", "a1", "user", ["правка, ушла в ветку"], T0 + timedelta(seconds=30))
    return {"title": "Тест", "create_time": T0.timestamp(), "update_time": upd.timestamp(), "conversation_id": U1,
            "current_node": "a2", "mapping": m}


class Archive:
    def __init__(self, tmp):
        self.root = Path(tmp) / "acc"
        (self.root / "conversations").mkdir(parents=True)
        self.rows = []

    def add(self, uuid, conv=None, pending=None, meta=None, listing_upd=None):
        d = self.root / "conversations" / uuid
        d.mkdir()
        if conv is not None:
            (d / "conversation.json").write_text(json.dumps(conv, ensure_ascii=False), encoding="utf-8")
        if pending is not None:
            (d / "conversation.pending.json").write_text(json.dumps(pending, ensure_ascii=False), encoding="utf-8")
        if meta is not None:
            (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        self.listing(uuid, listing_upd)

    def listing(self, uuid, upd):
        self.rows.append({"conversation_id": uuid, "title": "t", "update_time": (upd or T0).strftime("%Y-%m-%dT%H:%M:%SZ")})
        (self.root / "conversations.jsonl").write_text("\n".join(json.dumps(r) for r in self.rows), encoding="utf-8")

    def rts(self):
        return {"gpt-second": self.root}


def meta_ok(acq):
    return {"classification": "COMPLETE", "source_acquired_at": acq.strftime("%Y-%m-%dT%H:%M:%SZ")}


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.a = Archive(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_dry(self, chat, **kw):
        return ct.run(chat, dry_run=True, rts=self.a.rts(), now=NOW, **kw)

    def test_parse_chat(self):
        self.assertEqual(ct.parse_chat(f"https://chatgpt.com/c/{U1.upper()}?x=1"), U1)
        self.assertEqual(ct.parse_chat(U1), U1)
        with self.assertRaises(ct.ChatError) as cm:
            ct.parse_chat("https://chatgpt.com/")
        self.assertEqual(cm.exception.code, "BAD_CHAT")

    def test_complete_branch_order_and_text(self):
        upd = T0 + timedelta(minutes=2)
        self.a.add(U1, conv_json(upd), meta=meta_ok(T0 + timedelta(days=1)), listing_upd=upd)
        r = self.run_dry(f"https://chatgpt.com/c/{U1}")
        self.assertEqual(r["status"], "COMPLETE")
        self.assertEqual([t["text"].split("\n")[0] for t in r["turns"]], ["Привет", "Вот код:", "вторая", "конец"])
        self.assertEqual(r["messages"], 4)
        md = "\n".join(r["markdown_parts"])
        self.assertIn("```python\nprint(1)\n```", md)          # code block kept
        self.assertIn("#### не заголовок диалога", md)           # reply headings never collide with message headers
        self.assertIn("⟦cite|turn0⟧", md)                        # citation markers kept, private-use chars made visible
        self.assertNotIn("правка, ушла в ветку", md)             # alternative branch not shown ...
        self.assertIn("альтернативных ветках", md)               # ... but declared
        self.assertIn("assistant/code ×1", md)                   # tool turn declared, not silent
        self.assertIn("## 4. ChatGPT", md)

    def test_incomplete_listing_newer_than_body(self):
        upd = T0 + timedelta(minutes=2)
        self.a.add(U1, conv_json(upd), meta=meta_ok(T0 + timedelta(days=1)), listing_upd=upd + timedelta(hours=3))
        r = self.run_dry(U1)
        self.assertEqual(r["status"], "INCOMPLETE_ARCHIVE")
        self.assertTrue(any("опись сервера новее" in x for x in r["reasons"]))

    def test_incomplete_pending_only_and_classification(self):
        upd = T0 + timedelta(minutes=2)
        self.a.add(U2, None, pending=conv_json(upd), meta={"classification": "PENDING", "source_acquired_at": "2026-12-11T00:00:00Z"})
        r = self.run_dry(U2)
        self.assertEqual(r["status"], "INCOMPLETE_ARCHIVE")
        self.assertTrue(any("pending" in x for x in r["reasons"]))
        self.assertGreater(r["messages"], 0)

    def test_incomplete_active_at_snapshot(self):
        upd = T0 + timedelta(minutes=2)
        self.a.add(U1, conv_json(upd), meta=meta_ok(upd + timedelta(minutes=5)), listing_upd=upd)
        r = self.run_dry(U1)
        self.assertEqual(r["status"], "INCOMPLETE_ARCHIVE")
        self.assertTrue(any("активна в момент снимка" in x for x in r["reasons"]))

    def test_not_found_and_not_archived_yet(self):
        with self.assertRaises(ct.ChatError) as cm:
            self.run_dry(U3)
        self.assertEqual(cm.exception.code, "NOT_FOUND")
        self.a.listing(U3, T0)                                   # in the inventory, no body
        with self.assertRaises(ct.ChatError) as cm:
            self.run_dry(U3)
        self.assertEqual(cm.exception.code, "NOT_ARCHIVED_YET")

    def test_bad_account(self):
        with self.assertRaises(ct.ChatError) as cm:
            self.run_dry(U1, account="nope")
        self.assertEqual(cm.exception.code, "BAD_ACCOUNT")

    def test_split_keeps_every_block(self):
        blocks = [f"## {i}\n" + "x" * 50 for i in range(40)]
        parts = ct.split_parts("HEAD", blocks, limit=500)
        self.assertGreater(len(parts), 1)
        joined = "\n".join(parts)
        for b in blocks:
            self.assertIn(b, joined)

    def test_write_docs_uses_doc_write(self):
        calls = []

        class FakeDW:
            class DocWriteError(Exception):
                pass

            @staticmethod
            def create_doc(drive, title, body, fmt, folder):
                calls.append((title, fmt, folder))
                return {"ok": True, "url": "https://docs.google.com/document/d/X/edit", "document_id": "X"}

        sys.modules["doc_write"] = FakeDW
        try:
            out = ct.write_docs(["a", "b"], "Тест", U1, "", drive_factory=lambda f: ("drv", "FOLDER"))
        finally:
            del sys.modules["doc_write"]
        self.assertEqual(len(out), 2)
        self.assertEqual(calls[0][2], "FOLDER")
        self.assertIn("часть 1/2", calls[0][0])


if __name__ == "__main__":
    unittest.main()
