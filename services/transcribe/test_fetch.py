from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _fetch  # noqa: E402


class FetchYoutubeTest(unittest.TestCase):
    def test_reuses_existing_nonempty_flac(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp)
            cached = raw / "yt_abc123.flac"
            cached.write_bytes(b"x" * 2048)
            with mock.patch("subprocess.run") as run_mock:
                out = _fetch.fetch({"type": "youtube", "value": "https://youtu.be/abc123"}, raw)
                self.assertEqual(out, cached)
                run_mock.assert_not_called()

    def test_surfaces_stderr_tail_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp)
            fake_proc = subprocess.CompletedProcess(
                args=["yt-dlp"], returncode=1, stdout="", stderr="ERROR: HTTP Error 403: Forbidden"
            )
            with mock.patch("shutil.which", return_value="yt-dlp"), mock.patch("subprocess.run", return_value=fake_proc):
                with self.assertRaises(_fetch.FetchError) as ctx:
                    _fetch.fetch({"type": "youtube", "value": "https://youtu.be/abc123"}, raw)
                self.assertIn("HTTP Error 403", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()