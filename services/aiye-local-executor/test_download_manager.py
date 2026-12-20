import test_support  # noqa: F401
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import download_manager as dm


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, url: str, status: int, headers: dict[str, str]):
        super().__init__(body)
        self._url = url
        self.status = status
        self.headers = headers

    def geturl(self):
        return self._url

    def getcode(self):
        return self.status


class FakeOpener:
    def __init__(self, response):
        self.response = response

    def open(self, request, timeout=0):
        return self.response


class DownloadManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dest_root = root / "downloads"
        self.state_root = root / "state"
        self.dest_root.mkdir()
        self.patches = [
            mock.patch.object(dm, "ALLOWED_ROOTS", (self.dest_root,)),
            mock.patch.object(dm, "STATE_DIR", self.state_root),
            mock.patch.object(dm, "_pid_alive", return_value=False),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def test_rejects_shell_like_authority_private_urls_and_outside_paths(self):
        for url in ("http://example.com/a", "https://user:pass@example.com/a", "https://127.0.0.1/a"):
            with self.assertRaises(ValueError):
                dm.validate_url(url)
        with self.assertRaises(ValueError):
            dm.validate_destination(str(Path(self.tmp.name).parent / "outside.iso"))

    def test_transfer_and_atomic_finish(self):
        body = b"abcdef"
        destination = self.dest_root / "archive.iso"
        part = self.dest_root / "archive.iso.part"
        state = {
            "download_id": "dl-" + "a" * 16,
            "url": "https://example.com/archive.iso",
            "destination": str(destination), "part_path": str(part),
            "expected_size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "pid": 1,
        }
        response = FakeResponse(body, state["url"], 200, {
            "Content-Length": str(len(body)), "ETag": '"v1"', "Last-Modified": "Wed, 10 Dec 2026 00:00:00 GMT",
        })
        with mock.patch.object(dm, "validate_url", side_effect=lambda value, resolve_host=False: value):
            dm._transfer_once(state, FakeOpener(response))
        dm._finish(state)
        self.assertEqual(destination.read_bytes(), body)
        self.assertFalse(part.exists())
        self.assertEqual(dm.status(state["download_id"])["state"], "COMPLETE")

    def test_resume_refuses_changed_source_before_writing(self):
        destination = self.dest_root / "large.bin"
        part = self.dest_root / "large.bin.part"
        part.write_bytes(b"abc")
        state = {
            "download_id": "dl-" + "b" * 16, "url": "https://example.com/large.bin",
            "destination": str(destination), "part_path": str(part), "expected_size": 6,
            "sha256": "0" * 64, "remote_etag": '"old"', "pid": 1,
        }
        response = FakeResponse(b"def", state["url"], 206, {
            "Content-Range": "bytes 3-5/6", "ETag": '"new"',
        })
        with mock.patch.object(dm, "validate_url", side_effect=lambda value, resolve_host=False: value):
            with self.assertRaisesRegex(dm.DownloadError, "REMOTE_CHANGED_ETAG"):
                dm._transfer_once(state, FakeOpener(response))
        self.assertEqual(part.read_bytes(), b"abc")

    def test_same_request_has_one_stable_id(self):
        dest = self.dest_root / "x.bin"
        one = dm._download_id("https://example.com/x", dest, 10, "a" * 64)
        two = dm._download_id("https://example.com/x", dest, 10, "a" * 64)
        self.assertEqual(one, two)

    def test_remote_handshake_routes_all_large_files_to_one_api(self):
        import remote_dispatch as rd
        self.assertIn("executor_download_start/status/list", rd.READ_FIRST)
        self.assertIn("Never make a per-file procedure", rd.READ_FIRST)


if __name__ == "__main__":
    unittest.main()
