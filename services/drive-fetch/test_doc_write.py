"""doc_write: create / replace / append a Google Doc with retry, read-back and duplicate protection, against fake Drive and Docs services."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doc_write as dw  # noqa: E402


class Http(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.resp = SimpleNamespace(status=status)


class Exec:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class FakeDrive:
    """files().list/create/get/update/export + revisions().list. `text` is what the doc 'contains' after create/update."""
    def __init__(self, existing=None, mime=dw.DOC_MIME, export_override=None, fail_first=0, fail_status=503, ignore_parents=False):
        self.existing = existing or []
        self.parents, self.ignore_parents = [], ignore_parents
        self.mime, self.export_override = mime, export_override
        self.calls, self.text = [], ""
        self.fail_first, self.fail_status = fail_first, fail_status

    def files(self):
        return self

    def revisions(self):
        return SimpleNamespace(list=lambda **kw: Exec(lambda: {"revisions": [{"id": "r1"}, {"id": "r2"}]}))

    def list(self, **kw):
        self.calls.append(("list", kw))
        return Exec(lambda: {"files": self.existing})

    def create(self, body, media_body, **kw):
        self.calls.append(("create", body))

        def go():
            if self.fail_first:
                self.fail_first -= 1
                raise Http(self.fail_status)
            self.text = dw.html_to_text(media_body._fd.getvalue().decode("utf-8"))
            self.parents = [] if self.ignore_parents else list(body.get("parents") or ["root"])
            return {"id": "doc1", "name": body["name"], "webViewLink": "https://docs.google.com/document/d/doc1/edit", "parents": self.parents}
        return Exec(go)

    def get(self, **kw):
        return Exec(lambda: {"id": kw["fileId"], "name": "Old", "mimeType": self.mime, "webViewLink": "https://docs.google.com/document/d/x/edit",
                                 "parents": self.parents or ["root"]})

    def update(self, fileId, media_body, **kw):
        self.calls.append(("update", fileId))

        def go():
            self.text = dw.html_to_text(media_body._fd.getvalue().decode("utf-8"))
            return {"id": fileId}
        return Exec(go)

    def export(self, fileId, mimeType):
        return Exec(lambda: (self.export_override if self.export_override is not None else self.text).encode("utf-8"))


class MetaDrive:
    """A tiny Drive for info/move: files dict id -> metadata; update(addParents/removeParents) mutates parents."""
    def __init__(self, files, perms=None, lose_move=False, perms_error=None):
        self.f, self.perms, self.lose_move, self.perms_error, self.updates = files, perms or [], lose_move, perms_error, []

    def files(self):
        return self

    def permissions(self):
        return self

    def get(self, fileId, **kw):
        def go():
            if fileId not in self.f:
                raise Http(404)
            return dict(self.f[fileId])
        return Exec(go)

    def list(self, **kw):
        def go():
            if self.perms_error:
                raise Http(self.perms_error)
            return {"permissions": self.perms}
        return Exec(go)

    def update(self, fileId, addParents, supportsAllDrives=True, fields="", removeParents=""):
        def go():
            self.updates.append((fileId, addParents, removeParents))
            if not self.lose_move:
                self.f[fileId]["parents"] = [p for p in self.f[fileId]["parents"] if p not in removeParents.split(",")] + [addParents]
            return {"id": fileId}
        return Exec(go)


def _files():
    return {"F1": {"id": "F1", "name": "Target", "mimeType": dw.FOLDER_MIME},
            "F0": {"id": "F0", "name": "Old", "mimeType": dw.FOLDER_MIME},
            "D1": {"id": "D1", "name": "Doc", "mimeType": dw.DOC_MIME, "parents": ["F0"], "webViewLink": "u", "trashed": False,
                   "owners": [{"displayName": "Owner", "emailAddress": "o@example.com"}], "modifiedTime": "t"},
            "TXT": {"id": "TXT", "name": "notes", "mimeType": "text/plain"}}


class FakeDocs:
    def __init__(self, end=11, fail_times=0, status=503, lands_anyway=False):
        self.end, self.batches, self.fail_times, self.status, self.lands = end, [], fail_times, status, lands_anyway
        self.flat = "Existing text\n"

    def documents(self):
        return self

    def get(self, documentId, fields=None):
        content = [{"endIndex": self.end, "paragraph": {"elements": [{"textRun": {"content": self.flat}}]}}]
        return Exec(lambda: {"body": {"content": content}})

    def batchUpdate(self, documentId, body):
        def go():
            ins = body["requests"][0]["insertText"]
            if self.fail_times:
                self.fail_times -= 1
                if self.lands:
                    self.batches.append(body)
                    self.flat += ins["text"]
                raise Http(self.status)
            self.batches.append(body)
            self.end += dw.u16(ins["text"])
            self.flat += ins["text"]
            return {}
        return Exec(go)


class Base(unittest.TestCase):
    def setUp(self):
        self.slept = []
        dw.SLEEP = self.slept.append
        self.addCleanup(lambda: setattr(dw, "SLEEP", __import__("time").sleep))


class MarkdownTests(Base):
    def test_blocks_and_inline(self):
        h = dw.md_to_html("# Title\n\nSome **bold** and *it* and `code` with [link](https://a.b/c) <x>\n\n- one\n- two\n\n1. a\n2. b\n\n> quote\n\n---\n\n```\nraw <b>\n```\n")
        for part in ("<h1>Title</h1>", "<b>bold</b>", "<i>it</i>", "<code>code</code>", '<a href="https://a.b/c">link</a>', "&lt;x&gt;",
                     "<ul><li>one</li><li>two</li></ul>", "<ol><li>a</li><li>b</li></ol>", "<blockquote>quote</blockquote>", "<hr>", "<pre>raw &lt;b&gt;</pre>"):
            self.assertIn(part, h)

    def test_table(self):
        h = dw.md_to_html("| A | B |\n|---|---|\n| 1 | 2 |\n")
        self.assertIn("<th>A</th><th>B</th>", h)
        self.assertIn("<td>1</td><td>2</td>", h)

    def test_text_and_html_formats(self):
        self.assertIn("<p>one</p><p>two</p>", dw.to_html("one\n\ntwo", "text"))
        self.assertEqual(dw.to_html("<html><body>x</body></html>", "html"), "<html><body>x</body></html>")
        with self.assertRaises(dw.DocWriteError):
            dw.to_html("x", "rtf")


class CreateTests(Base):
    def test_create_with_folder_key_and_verification(self):
        d = FakeDrive()
        r = dw.create_doc(d, "Report", "# Hi\n\nBody text here.", folder_id="F1")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["document_id"], r["duplicate_reused"]), ("doc1", False))
        self.assertTrue(r["verification"]["verified"])
        body = next(c[1] for c in d.calls if c[0] == "create")
        self.assertEqual(body["parents"], ["F1"])
        self.assertEqual(body["mimeType"], dw.DOC_MIME)
        self.assertEqual(body["appProperties"]["aiye_doc_key"], r["idempotency_key"])

    def test_the_same_call_again_reuses_the_document(self):
        d = FakeDrive(existing=[{"id": "doc9", "name": "Report", "webViewLink": "u"}])
        r = dw.create_doc(d, "Report", "Body")
        self.assertTrue(r["duplicate_reused"])
        self.assertEqual(r["document_id"], "doc9")
        self.assertFalse(any(c[0] == "create" for c in d.calls))

    def test_key_changes_with_content_and_can_be_given(self):
        a = dw.create_doc(FakeDrive(), "T", "one")["idempotency_key"]
        b = dw.create_doc(FakeDrive(), "T", "two")["idempotency_key"]
        self.assertNotEqual(a, b)
        self.assertEqual(dw.create_doc(FakeDrive(), "T", "one", idempotency_key="mine")["idempotency_key"], "mine")

    def test_a_transient_503_is_retried_and_a_404_is_not(self):
        d = FakeDrive(fail_first=2, fail_status=503)
        r = dw.create_doc(d, "T", "Body words")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.slept, [1.0, 2.0])
        with self.assertRaises(Http):
            dw.create_doc(FakeDrive(fail_first=1, fail_status=404), "T", "Body words")

    def test_a_write_whose_readback_differs_is_reported_not_hidden(self):
        r = dw.create_doc(FakeDrive(export_override="something else entirely"), "T", "alpha beta gamma delta epsilon zeta")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "READBACK_MISMATCH")
        self.assertEqual(r["document_id"], "doc1")

    def test_numbering_in_the_export_is_not_a_mismatch(self):
        r = dw.create_doc(FakeDrive(export_override="Steps\n1. first thing\n2. second thing\n"), "T", "# Steps\n\n1. first thing\n2. second thing")
        self.assertTrue(r["ok"], r)

    def test_limits(self):
        with self.assertRaises(dw.DocWriteError) as cm:
            dw.create_doc(FakeDrive(), "T", "x" * (dw.MAX_CHARS + 1))
        self.assertEqual(cm.exception.code, "DOC_TOO_LARGE")
        with self.assertRaises(dw.DocWriteError):
            dw.create_doc(FakeDrive(), "  ", "body")


class CreateFolderTests(Base):
    def test_create_reports_parents_and_folder_verified(self):
        r = dw.create_doc(FakeDrive(), "T", "Body words", folder_id="F1")
        self.assertEqual((r["parents"], r["folder_verified"]), (["F1"], True))
        self.assertIsNone(dw.create_doc(FakeDrive(), "T", "Body words")["folder_verified"])

    def test_document_that_landed_elsewhere_is_not_a_silent_success(self):
        r = dw.create_doc(FakeDrive(ignore_parents=True), "T", "Body words", folder_id="F1")
        self.assertFalse(r["ok"])
        self.assertEqual((r["error_code"], r["folder_verified"], r["document_id"]), ("FOLDER_MISMATCH", False, "doc1"))

    def test_missing_folder_creates_nothing(self):
        d = FakeDrive(fail_first=1, fail_status=404)
        with self.assertRaises(dw.DocWriteError) as cm:
            dw.create_doc(d, "T", "Body words", folder_id="NOPE")
        self.assertEqual(cm.exception.code, "FOLDER_NOT_FOUND")

    def test_reused_document_in_another_folder_is_flagged(self):
        d = FakeDrive(existing=[{"id": "doc9", "name": "R", "webViewLink": "u", "parents": ["F0"]}])
        r = dw.create_doc(d, "R", "Body", folder_id="F1")
        self.assertFalse(r["ok"])
        self.assertEqual((r["error_code"], r["parents"]), ("FOLDER_MISMATCH", ["F0"]))
        ok = dw.create_doc(FakeDrive(existing=[{"id": "doc9", "parents": ["F1"]}]), "R", "Body", folder_id="F1")
        self.assertTrue(ok["ok"] and ok["folder_verified"])


class InfoTests(Base):
    def test_info_has_parents_with_names_and_access_summary(self):
        perms = [{"type": "anyone", "role": "reader", "allowFileDiscovery": False}, {"type": "user", "role": "writer"},
                 {"type": "user", "role": "writer"}, {"type": "domain", "role": "reader", "domain": "example.com"}]
        r = dw.doc_info(MetaDrive(_files(), perms), "D1")
        self.assertEqual(r["parents"], [{"id": "F0", "name": "Old"}])
        self.assertEqual(r["parent_ids"], ["F0"])
        a = r["access"]
        self.assertTrue(a["anyone_with_link"])
        self.assertEqual((a["anyone_role"], a["users"], a["domains"]), ("reader", {"writer": 2}, [{"domain": "example.com", "role": "reader"}]))
        self.assertNotIn("emailAddress", str(a))

    def test_private_file_and_hidden_permissions(self):
        self.assertFalse(dw.doc_info(MetaDrive(_files(), []), "D1")["access"]["anyone_with_link"])
        r = dw.doc_info(MetaDrive(_files(), perms_error=403), "D1")
        self.assertFalse(r["access"]["available"])
        self.assertTrue(r["ok"])


class MoveTests(Base):
    def test_move_then_readback_confirms_parents(self):
        d = MetaDrive(_files())
        r = dw.move_doc(d, "D1", "F1", "k")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["moved"], r["already_there"], r["parents"], r["parents_before"]), (True, False, ["F1"], ["F0"]))
        self.assertEqual(d.updates, [("D1", "F1", "F0")])

    def test_repeat_is_already_there_and_writes_nothing(self):
        d = MetaDrive(_files())
        dw.move_doc(d, "D1", "F1")
        n = len(d.updates)
        r = dw.move_doc(d, "D1", "F1")
        self.assertTrue(r["ok"] and r["already_there"] and not r["moved"])
        self.assertEqual(len(d.updates), n)

    def test_readback_mismatch_is_reported(self):
        r = dw.move_doc(MetaDrive(_files(), lose_move=True), "D1", "F1")
        self.assertFalse(r["ok"])
        self.assertEqual((r["error_code"], r["parents"]), ("READBACK_MISMATCH", ["F0"]))

    def test_folder_problems_change_nothing(self):
        d = MetaDrive(_files())
        for folder, code in (("NOPE", "FOLDER_NOT_FOUND"), ("TXT", "NOT_A_FOLDER"), ("", "NO_FOLDER")):
            with self.assertRaises(dw.DocWriteError) as cm:
                dw.move_doc(d, "D1", folder)
            self.assertEqual(cm.exception.code, code)
        with self.assertRaises(dw.DocWriteError) as cm:
            dw.move_doc(d, "GONE", "F1")
        self.assertEqual(cm.exception.code, "FILE_NOT_FOUND")
        self.assertEqual(d.updates, [])

    def test_trashed_file_is_not_moved(self):
        f = _files()
        f["D1"]["trashed"] = True
        d = MetaDrive(f)
        with self.assertRaises(dw.DocWriteError) as cm:
            dw.move_doc(d, "D1", "F1")
        self.assertEqual(cm.exception.code, "FILE_TRASHED")
        self.assertEqual(d.updates, [])


class ToolLayerTests(Base):
    def test_no_write_token_gives_a_typed_hint_for_move(self):
        import drive_mcp
        class G:
            def writer(self, *a):
                raise drive_mcp.ToolError("WRITE_TOKEN_MISSING: no token")
        old = drive_mcp.GOOGLE
        drive_mcp.GOOGLE = G()
        self.addCleanup(lambda: setattr(drive_mcp, "GOOGLE", old))
        with self.assertRaises(drive_mcp.ToolError) as cm:
            drive_mcp.t_doc_move("D1", "F1")
        self.assertIn("WRITE_TOKEN_MISSING", str(cm.exception))


class ReplaceTests(Base):
    def test_replace_keeps_the_id_and_reports_the_previous_revision(self):
        d = FakeDrive()
        r = dw.replace_doc(d, "doc7", "# New\n\nFresh body words")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["document_id"], r["previous_revision_id"]), ("doc7", "r2"))
        self.assertIn(("update", "doc7"), d.calls)
        self.assertIn("version history", r["undo"])

    def test_not_a_google_doc_is_refused_before_any_write(self):
        d = FakeDrive(mime="application/pdf")
        with self.assertRaises(dw.DocWriteError) as cm:
            dw.replace_doc(d, "doc7", "x")
        self.assertEqual(cm.exception.code, "NOT_A_DOC")
        self.assertFalse(any(c[0] == "update" for c in d.calls))


class AppendTests(Base):
    def test_request_indices_and_styles(self):
        paras = dw.md_lite("# Head\n\nPlain **bold** end\n\n- item\n")
        text, reqs = dw.build_append(paras, 10)
        self.assertEqual(text, "Head\nPlain bold end\nitem\n")
        self.assertEqual(reqs[0], {"insertText": {"location": {"index": 10}, "text": text}})
        heading = next(r for r in reqs if "updateParagraphStyle" in r and r["updateParagraphStyle"]["paragraphStyle"]["namedStyleType"] == "HEADING_1")
        self.assertEqual(heading["updateParagraphStyle"]["range"], {"startIndex": 10, "endIndex": 15})
        bold = next(r for r in reqs if "updateTextStyle" in r and r["updateTextStyle"]["textStyle"].get("bold") is True)
        self.assertEqual(bold["updateTextStyle"]["range"], {"startIndex": 21, "endIndex": 25})
        bullet = next(r for r in reqs if "createParagraphBullets" in r)
        self.assertEqual(bullet["createParagraphBullets"]["range"], {"startIndex": 30, "endIndex": 35})

    def test_a_document_ending_in_text_gets_a_new_paragraph_and_no_spilled_bullets(self):
        paras = dw.md_lite("## Head\n\nPlain")
        text, reqs = dw.build_append(paras, 10, lead_newline=True)
        self.assertEqual(text, "\nHead\nPlain\n")
        heading = next(r for r in reqs if "updateParagraphStyle" in r and r["updateParagraphStyle"]["paragraphStyle"]["namedStyleType"] == "HEADING_2")
        self.assertEqual(heading["updateParagraphStyle"]["range"], {"startIndex": 11, "endIndex": 16})        # after the leading newline
        cleared = [r["deleteParagraphBullets"]["range"] for r in reqs if "deleteParagraphBullets" in r]
        self.assertIn({"startIndex": 11, "endIndex": 16}, cleared)                                              # headings and plain text carry no bullet
        self.assertIn({"startIndex": 22, "endIndex": 23}, cleared)                                              # the left-over empty paragraph at the end

    def test_insertion_preserves_the_following_paragraph_and_scopes_every_request_to_tab(self):
        text, reqs = dw.build_append(dw.md_lite("## New section\n\nBody"), 10, reset_following=False)
        self.assertEqual(text, "New section\nBody\n")
        self.assertFalse(any((r.get("updateParagraphStyle") or {}).get("range") == {"startIndex": 27, "endIndex": 28}
                             for r in reqs))
        scoped = dw._tab_requests(reqs, "t.2")
        for request in scoped:
            payload = next(iter(request.values()))
            if "location" in payload:
                self.assertEqual(payload["location"]["tabId"], "t.2")
            if "range" in payload:
                self.assertEqual(payload["range"]["tabId"], "t.2")

    def test_append_starts_a_new_paragraph_only_when_the_last_one_has_text(self):
        docs, drive = FakeDocs(end=11), FakeDrive()
        drive.text = "Existing text\nNew line"
        dw.append_doc(drive, docs, "doc1", "New line", fmt="text")
        self.assertTrue(docs.batches[0]["requests"][0]["insertText"]["text"].startswith("\n"))
        empty = FakeDocs(end=2)
        empty.flat = "\n"
        dw.append_doc(drive, empty, "doc1", "New line", fmt="text")
        self.assertFalse(empty.batches[0]["requests"][0]["insertText"]["text"].startswith("\n"))

    def test_indices_count_utf16_units(self):
        text, reqs = dw.build_append(dw.md_lite("a \U0001F600 **b**"), 1)
        bold = next(r for r in reqs if "updateTextStyle" in r and r["updateTextStyle"]["textStyle"].get("bold") is True)
        self.assertEqual(bold["updateTextStyle"]["range"], {"startIndex": 6, "endIndex": 7})

    def test_append_writes_and_verifies(self):
        docs, drive = FakeDocs(end=11), FakeDrive()
        drive.text = "Existing text\nNew words appended here\n"
        r = dw.append_doc(drive, docs, "doc1", "New words appended here")
        self.assertTrue(r["ok"], r)
        self.assertEqual(docs.batches[0]["requests"][0]["insertText"]["location"]["index"], 10)

    def test_long_text_goes_in_chunks_each_at_the_fresh_end(self):
        docs, drive = FakeDocs(end=5), FakeDrive()
        content = "\n".join(f"line {i} " + "w" * 90 for i in range(900))
        drive.text = content
        r = dw.append_doc(drive, docs, "doc1", content, fmt="text")
        self.assertGreaterEqual(r["chunks"], 3)
        self.assertEqual(len(docs.batches), r["chunks"])
        starts = [b["requests"][0]["insertText"]["location"]["index"] for b in docs.batches]
        self.assertEqual(starts, sorted(set(starts)))
        self.assertTrue(r["ok"], r)

    def test_a_transient_error_is_retried(self):
        docs, drive = FakeDocs(end=5, fail_times=1, status=503), FakeDrive()
        drive.text = "hello there"
        r = dw.append_doc(drive, docs, "doc1", "hello there", fmt="text")
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(docs.batches), 1)

    def test_a_write_that_landed_but_raised_is_not_written_twice(self):
        docs, drive = FakeDocs(end=5, fail_times=10, status=500, lands_anyway=True), FakeDrive()
        drive.text = "unique marker sentence"
        r = dw.append_doc(drive, docs, "doc1", "unique marker sentence", fmt="text")
        self.assertTrue(r["ok"], r)
        self.assertLessEqual(len(docs.batches), 4)

    def test_html_is_not_an_append_format(self):
        with self.assertRaises(dw.DocWriteError):
            dw.append_doc(FakeDrive(), FakeDocs(), "d", "<p>x</p>", fmt="html")


if __name__ == "__main__":
    unittest.main()
