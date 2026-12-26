import test_support  # noqa: F401
import json
import sys
import sqlite3
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import thoth_code
thoth_code.use()
from thoth.chat_memory import db
import topic_enter as te


class TopicEnterTests(unittest.TestCase):
    def test_grouping_is_per_chat(self):
        from unittest.mock import patch
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript(db.DDL)
        con.create_function("ulower", 1, lambda v: v.lower() if isinstance(v, str) else v)
        try:
            con.execute("INSERT INTO chats(source,chat_id,title,updated_at,msg_count) VALUES('s','c','J3 work','2026-12-22',3)")
            for i, (role, text) in enumerate((("user", "J3 alpha"), ("assistant", "J3 beta"), ("user", "tail"))):
                cur = con.execute("INSERT INTO chunks(source,chat_id,idx,role,ts,text,sha256) VALUES('s','c',?,?,?,?,'x'||?)",
                                  (i, role, f"2026-12-{20+i}", text, i))
                from thoth.chat_memory.textnorm import stem_text
                con.execute("INSERT INTO chunks_fts(rowid,stem) VALUES(?,?)", (cur.lastrowid, stem_text(text)))
            con.execute("INSERT INTO meta VALUES('last_success_utc','2026-12-23T00:00:00Z')"); con.commit()
            from thoth.chat_memory.search import grouped_chats
            class NoClose:
                def __init__(self, inner): self.inner = inner
                def __getattr__(self, name): return getattr(self.inner, name)
                def close(self): pass
            with patch("thoth.chat_memory.search.dbm.connect", return_value=NoClose(con)):
                r = grouped_chats(["J3"], "2026-12-01")
            self.assertEqual(len(r["chats"]), 1)
            self.assertEqual(r["chats"][0]["matched_fragments"], 2)
        finally:
            con.close()

    def test_section_failure_and_size_limit(self):
        big = "x" * 10000
        collectors = {"anchor": lambda: {"current": None}, "claims": lambda: {"items": [{"text": big}] * 8},
                      "chats": lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                      "repos": lambda: {"items": []}, "documents": lambda: {"items": []}}
        r = te.topic_enter("продолжаем J3", ["Симондон"], max_chars=3000, mode="narrow", collectors=collectors)
        self.assertTrue(r["ok"]); self.assertIn("error", r["chats"])
        self.assertLessEqual(len(json.dumps(r, ensure_ascii=False)), 3000)
        self.assertEqual(r["topic"], "J3")

    def test_project_path_forms(self):
        from thoth.chat_memory.search import normalize_project
        cases = {"C:/projects-aorus-ecosystem-live": "aorus-ecosystem-live",
                 r"C:\projects\alpha-beta\.claude\worktrees\w1": "alpha-beta",
                 r"\\?\C:\Users\<user>\Documents\Codex\2026-10-30\new-chat": "вне проектов",
                 "file:///c%3A/projects/zarathustra-push": "zarathustra-push",
                 r"C:\x\.minimax\bunny\spaces\Bunny-space-12345678-1234-1234-1234-123456789abc\artifacts\id-Bunny": "Bunny-space",
                 "ИИ СРТ": "ИИ СРТ", "МПС": "МПС", None: "вне проектов"}
        for raw, expected in cases.items(): self.assertEqual(normalize_project(raw), expected)

    def world(self, root):
        def entity(name, display, claims=()):
            d = root / name; d.mkdir()
            (d / "identity.json").write_text(json.dumps({"display_name": display, "aliases": [display]}), encoding="utf-8")
            (d / "claims.jsonl").write_text("".join(json.dumps({"topic": t, "text": x, "recorded_utc": u}) + "\n"
                                                    for t, x, u in claims), encoding="utf-8")
        entity("entity.subject.shumpa", "ШУМПА", [("note", "что-то", "2026-12-01T00:00:00Z"),
               ("work-line-1", "о чём: старое", "2026-12-02T00:00:00Z"),
               ("work-line-2", "темы: предпринимательство, экономика | о чём: машина предпринимательства | состояние: собирается | где: Drive ШУМПА", "2026-12-23T00:00:00Z")])
        entity("entity.project.bare", "Bare — длинный хвост")
        entity("entity.computer.pc", "PC")
        entity("entity.project.pantheon", "SUPERSEDED: ошибка")

    def test_registry_from_proteus(self):
        import tempfile
        from unittest.mock import patch
        def forbidden(): raise AssertionError("chats, documents or repos were read for a broad theme")
        collectors = {"anchor": lambda: {"current": None}, "chats": forbidden, "documents": forbidden, "repos": forbidden}
        with tempfile.TemporaryDirectory() as tmp, patch.object(te, "WORLD", Path(tmp)), patch.object(te, "PROJECT_ROOTS", ()):
            self.world(Path(tmp))
            r = te.topic_enter("продолжаем предпринимательство", collectors=collectors)
            self.assertEqual(r["mode"], "registry")
            self.assertEqual(r["totals"], {"lines": 2, "without_about": 1})
            # the date is the line's last movement, not the day its registry row was written
            self.assertEqual(r["lines"], ["ШУМПА — машина предпринимательства [темы: предпринимательство, экономика] · Drive ШУМПА · 12-01", "Bare"])
            self.assertEqual(te.topic_enter("x", mode="map")["mode"], "registry")
            named = te.topic_enter("шумпа", collectors={"anchor": forbidden, "claims": lambda: {"items": []},
                                   "chats": lambda: {"chats": []}, "documents": lambda: {"items": []},
                                   "repos": lambda: {"items": []}})
            self.assertEqual(named["mode"], "narrow")
            self.assertTrue(te._known_line("bare"))  # a line name, not only an entity alias

    def test_current_document_makes_the_topic_narrow(self):
        from unittest.mock import patch
        anchor = {"current": {"name": "J3 00_CURRENT", "modifiedTime": "2026-12-01"}}
        collectors = {"anchor": lambda: anchor, "claims": lambda: {"items": []}, "chats": lambda: {"chats": []},
                      "documents": lambda: {"items": []}, "repos": lambda: {"items": []}}
        with patch.object(te, "PROJECT_ROOTS", ()):
            r = te.topic_enter("J3-nowhere-else", collectors=collectors)
        self.assertEqual((r["mode"], r["anchor"]), ("narrow", anchor))

    def test_registry_is_capped_without_dropping_lines(self):
        from unittest.mock import patch
        rows = [{"name": f"линия {i}", "about": "о" * 300, "where": "C:/projects/x", "date": "2026-12-23"} for i in range(60)]
        with patch.object(te, "registry_lines", lambda: rows):
            r = te.topic_enter("тема", mode="registry")
        self.assertEqual(len(r["lines"]), 60)
        self.assertLessEqual(len(json.dumps(r, ensure_ascii=False).encode("utf-8")), te.REGISTRY_BYTES)

    def test_registry_sheds_where_then_date_then_about(self):
        from unittest.mock import patch
        rows = [{"name": f"линия {i}", "topics": "быт, образование", "about": "о" * 300,
                 "where": "C:/" + "x" * 300, "date": "2026-12-23"} for i in range(60)]
        with patch.object(te, "registry_lines", lambda: rows):
            r = te.topic_enter("тема", mode="registry")
        wire = json.dumps(r, ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(wire), te.REGISTRY_BYTES)
        self.assertEqual(len(r["lines"]), len(rows))
        self.assertTrue(all("[темы: быт, образование]" in line for line in r["lines"]))
        self.assertTrue(all("C:/" not in line for line in r["lines"]))
        self.assertIn("Просмотри ВЕСЬ список", r["next"])
        self.assertIn("ещё касаются", r["next"])

    def test_line_fields_include_topics(self):
        fields = te._line_fields("название: X | темы: память, интерфейсы | о чём: Y")
        self.assertEqual(fields, {"name": "X", "topics": "память, интерфейсы", "about": "Y"})

    def test_anchor_must_name_the_topic(self):
        doc = {"id": "d1", "name": "00 CURRENT of another line", "modifiedTime": "2026-12-17T00:00:00Z"}
        class Client:
            def list(self, *a): return [doc]
        class Dm:
            def google(self): return Client()
        real = te._drive_module
        te._drive_module = lambda: Dm()
        try:
            found = te.collect_anchor(["zarathustra"])
        finally:
            te._drive_module = real
        self.assertIsNone(found["current"])
        self.assertEqual([x["id"] for x in found["others"]], ["d1"])

    def test_tool_registered_read_only(self):
        try: import mcp_server
        except Exception as exc: self.skipTest(str(exc))
        tool = {t.name: t for t in mcp_server.mcp._tool_manager.list_tools()}["executor_topic_enter"]
        self.assertTrue(tool.annotations.read_only_hint)


if __name__ == "__main__": unittest.main()
