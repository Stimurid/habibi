import tempfile
import unittest
from pathlib import Path

import drive_upload_big as big

FOLDER = "application/vnd.google-apps.folder"


class Req:
    def __init__(self, fn): self.fn = fn
    def execute(self): return self.fn()


class Files:
    def __init__(self, visible, created=None):
        self.visible, self.created, self.calls = visible, created if created is not None else [], []

    def get(self, fileId, fields=None, supportsAllDrives=None, **kw):
        def run():
            if fileId not in self.visible:
                raise RuntimeError("404")
            return self.visible[fileId]
        return Req(run)

    def list(self, q, **kw):
        return Req(lambda: {"files": []})

    def create(self, body, media_body=None, fields=None):
        self.calls.append("create")
        def run():
            m = {"id": "new1", "name": body["name"], "parents": body.get("parents"), "size": str(Path(media_body._filename).stat().st_size)}
            import hashlib
            m["md5Checksum"] = hashlib.md5(Path(media_body._filename).read_bytes()).hexdigest()
            return m
        r = Req(run); r.next_chunk = lambda num_retries=0: (None, run()); return r

    def get_media(self, fileId): return None


class Svc:
    def __init__(self, files): self._f = files
    def files(self): return self._f


class TestFolders(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(); self.p = Path(d) / "a.txt"; self.p.write_text("hello", encoding="utf-8")

    def _run(self, narrow, wide, folder):
        return big.upload_local_source(str(self.p), folder, readback=False, svc=Svc(narrow), wide_svc=Svc(wide))

    def test_own_folder_uses_narrow(self):
        n = Files({"F1": {"id": "F1", "name": "own", "mimeType": FOLDER}}); w = Files({})
        r = self._run(n, w, "F1")
        self.assertEqual((r["status"], r["token_scope"], r["folder_verified"], r["parents"]), ("OK", "drive.file", True, ["F1"]))
        self.assertEqual(w.calls, [])

    def test_manual_folder_falls_back_to_wide(self):
        n = Files({}); w = Files({"M1": {"id": "M1", "name": "manual", "mimeType": FOLDER}})
        r = self._run(n, w, "M1")
        self.assertEqual((r["status"], r["token_scope"], r["parents"]), ("OK", "drive", ["M1"]))
        self.assertEqual(n.calls, [])

    def test_trashed_or_not_folder_refused(self):
        w = Files({"T": {"id": "T", "name": "x", "mimeType": FOLDER, "trashed": True}, "D": {"id": "D", "name": "d", "mimeType": "text/plain"}})
        for fid in ("T", "D", "NOPE"):
            r = self._run(Files({}), w, fid)
            self.assertEqual((r["error_code"], r["folder_verified"]), ("FOLDER_NOT_FOUND", False))
        self.assertEqual(w.calls, [])


if __name__ == "__main__":
    unittest.main()
