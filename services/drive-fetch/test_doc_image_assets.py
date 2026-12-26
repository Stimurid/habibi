import tempfile
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doc_image_assets as assets


PNG = b"\x89PNG\r\n\x1a\n" + b"test-image"


class DocImageAssetsTest(unittest.TestCase):
    def test_stage_read_release(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(assets, "ASSET_DIR", Path(tmp)):
            staged = assets.stage_bytes(PNG, "scheme.png", "https://hub.example")
            self.assertEqual(staged["mime_type"], "image/png")
            self.assertTrue(staged["uri"].startswith("https://hub.example/doc-image/"))
            meta, data = assets.read_asset(staged["token"])
            self.assertEqual(data, PNG)
            self.assertEqual(meta["sha256"], staged["sha256"])
            assets.release(staged["token"])
            with self.assertRaisesRegex(assets.ImageAssetError, "NOT_FOUND"):
                assets.read_asset(staged["token"])

    def test_rejects_non_image_and_non_https(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(assets, "ASSET_DIR", Path(tmp)):
            with self.assertRaisesRegex(assets.ImageAssetError, "FORMAT_UNSUPPORTED"):
                assets.stage_bytes(b"not an image", "x.txt", "https://hub.example")
            with self.assertRaisesRegex(assets.ImageAssetError, "PUBLIC_HTTPS_REQUIRED"):
                assets.stage_bytes(PNG, "x.png", "http://localhost")


if __name__ == "__main__":
    unittest.main()
