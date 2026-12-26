"""Offline unit tests for the remote-facade transcription helpers."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import unittest
from pathlib import Path
from unittest import mock

import transcribe_hub_tools as tr


class TranscribeHubToolsTests(unittest.TestCase):
    JOB_ID = "20261220T010203-abcdef"

    def test_argument_validation_does_not_invoke_cli(self):
        with mock.patch.object(tr, "_cli") as cli:
            self.assertEqual(tr.submit("")["error"], "invalid_source")
            self.assertEqual(tr.submit(r"C:\Windows\win.ini")["error"], "source_not_allowed")
            self.assertEqual(tr.submit("url:https://example.test/a.wav", "Russian")["error"], "invalid_language")
            self.assertEqual(tr.start("../bad")["error"], "invalid_job_id")
            self.assertEqual(tr.status(None)["error"], "invalid_job_id")
            self.assertEqual(tr.text("not-a-job")["error"], "invalid_job_id")
        cli.assert_not_called()

    def test_service_unreachable_is_reported_without_network(self):
        with mock.patch.object(tr, "_cli", return_value=(127, "", "ConnectionRefusedError: service unreachable")):
            health = tr.health()
            submitted = tr.submit("url:https://example.test/a.wav")

        self.assertEqual(health["error"], "health_not_json")
        self.assertEqual(health["exit_code"], 127)
        self.assertIn("service unreachable", health["stderr"])
        self.assertEqual(submitted["error"], "submit_failed")
        self.assertIn("service unreachable", submitted["stderr"])

    def test_listing_parses_json_lines_and_ignores_non_json_preview_noise(self):
        rows = [
            {"job_id": "old", "state": "done", "preview": "first"},
            {"job_id": "new", "state": "transcribing", "preview": "latest"},
        ]
        output = "\n".join((json.dumps(rows[0]), "service banner", json.dumps(rows[1])))
        with mock.patch.object(tr, "_cli", return_value=(0, output, "")):
            result = tr.listing(limit=1)

        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["jobs"], [rows[1]])

    def test_text_returns_a_bounded_preview_chunk(self):
        with mock.patch.object(tr, "DATA", Path("offline-test-data")), \
             mock.patch.object(Path, "is_file", return_value=True), \
             mock.patch.object(Path, "read_text", return_value="0123456789"):
            result = tr.text(self.JOB_ID, offset=2, limit=4)

        self.assertEqual(result["text"], "2345")
        self.assertEqual(result["chars_total"], 10)
        self.assertEqual(result["next_offset"], 6)


if __name__ == "__main__":
    unittest.main()
