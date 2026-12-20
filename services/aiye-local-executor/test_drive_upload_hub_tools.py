import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json, tempfile, unittest
from pathlib import Path
import drive_upload_hub_tools as t


class DriveUploadHubToolsTests(unittest.TestCase):
    def test_refuses_missing_source_and_bad_ids(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(t.start(Path(d), str(Path(d) / "nope.pdf"), "abc")["error_code"], "NO_SOURCE")
            f = Path(d) / "a.pdf"; f.write_bytes(b"%PDF-")
            self.assertEqual(t.start(Path(d), str(f), "bad folder!")["error_code"], "BAD_FOLDER_ID")
            self.assertEqual(t.status(Path(d), "../x")["error_code"], "BAD_OP_ID")
            self.assertEqual(t.status(Path(d), "up-zzz")["error_code"], "UNKNOWN_OP")

    def test_status_reads_final_json_and_running_tail(self):
        with tempfile.TemporaryDirectory() as d:
            (t._dir(Path(d)) / "up-aaa.json").write_text(json.dumps({"status": "OK", "file_id": "F"}), encoding="utf-8")
            self.assertEqual(t.status(Path(d), "up-aaa")["file_id"], "F")
            (t._dir(Path(d)) / "up-bbb.json").write_text("", encoding="utf-8")
            self.assertEqual(t.status(Path(d), "up-bbb")["status"], "RUNNING")


if __name__ == "__main__":
    unittest.main()
