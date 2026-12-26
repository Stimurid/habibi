import ast
import tempfile
import unittest
from pathlib import Path

import drive_upload as du


class FakeReq:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class FakeFiles:
    def __init__(self):
        self.store = {}
        self.calls = []
        self.n = 0

    def list(self, q, **kw):
        self.calls.append("list")
        def run():
            hits = []
            for f in self.store.values():
                is_folder = f["mimeType"] == du.FOLDER_MIME
                if f"name = '{f['name']}'" not in q:
                    continue
                if "mimeType = '%s'" % du.FOLDER_MIME in q and not is_folder:
                    continue
                if "mimeType != '%s'" % du.FOLDER_MIME in q and is_folder:
                    continue
                par = f["parents"][0] if f.get("parents") else "root"
                if f"'{par}' in parents" not in q:
                    continue
                hits.append(f)
            return {"files": hits}
        return FakeReq(run)

    def create(self, body, media_body=None, fields=None):
        self.calls.append("create")
        def run():
            self.n += 1
            f = {"id": f"id{self.n}", "webViewLink": "x", **body}
            f.setdefault("mimeType", "text/plain")
            self.store[f["id"]] = f
            return f
        return FakeReq(run)

    def update(self, fileId, media_body=None, fields=None):
        self.calls.append("update")
        return FakeReq(lambda: self.store[fileId])


class FakeService:
    def __init__(self):
        self.f = FakeFiles()

    def files(self):
        return self.f


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "a.txt").write_text("a")
        (self.tmp / "sub").mkdir()
        (self.tmp / "sub" / "b.txt").write_text("b")
        self.s = FakeService()

    def test_create_then_update_no_duplicate(self):
        r1, a1 = du.upload_file(self.s, self.tmp / "a.txt", "F1")
        r2, a2 = du.upload_file(self.s, self.tmp / "a.txt", "F1")
        self.assertEqual((a1, a2), ("created", "updated"))
        self.assertEqual(r1["id"], r2["id"])
        self.assertEqual(len(self.s.f.store), 1)

    def test_same_name_other_folder_creates(self):
        du.upload_file(self.s, self.tmp / "a.txt", "F1")
        _, a = du.upload_file(self.s, self.tmp / "a.txt", "F2")
        self.assertEqual(a, "created")

    def test_dry_run_makes_no_calls(self):
        res = du.upload_dir(self.s, self.tmp, "R", apply=False)
        self.assertEqual(len(res), 2)
        self.assertEqual(self.s.f.calls, [])

    def test_apply_creates_subfolder_and_is_idempotent(self):
        du.upload_dir(self.s, self.tmp, "R", apply=True)
        n = len(self.s.f.store)
        res = du.upload_dir(self.s, self.tmp, "R", apply=True)
        self.assertEqual(len(self.s.f.store), n)
        self.assertTrue(all(r["action"] == "updated" for r in res))

    def test_ensure_folder_reuses(self):
        f1, c1 = du.ensure_folder(self.s, "X", None)
        f2, c2 = du.ensure_folder(self.s, "X", None)
        self.assertEqual((c1, c2, f1["id"]), (True, False, f2["id"]))

    def test_no_delete_anywhere(self):
        src = Path(du.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        for bad in ("delete", "trash", "emptyTrash", "permissions", "unlink", "rmtree", "remove"):
            self.assertNotIn(bad, names)
        self.assertEqual(du.SCOPES, ["https://www.googleapis.com/auth/drive.file"])
        self.assertNotIn("delete", self.s.f.calls)


if __name__ == "__main__":
    unittest.main()
