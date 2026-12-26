"""Idempotent receipt behavior of the Hub-facing Google Docs review batch."""
import tempfile
import unittest
import sys
import os
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drive_mcp
import doc_review
import doc_image_assets


DOC = "1ExampleDocIdExampleDocIdExampleDocId0000000"


class _Google:
    def writer(self, api, version):
        return object()


class ReviewBatchToolTest(unittest.TestCase):
    def test_same_key_returns_saved_result_without_a_second_write(self):
        operations = [{"kind": "suggest", "quote": "old", "replacement": "new"}]
        result = {"ok": True, "document_id": DOC, "created_suggestion_ids": ["s1"]}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(drive_mcp, "CACHE_DIR", Path(tmp)), \
                patch.object(drive_mcp, "GOOGLE", _Google()), \
                patch.object(doc_review, "apply_review_batch", return_value=result) as apply:
            first = drive_mcp.t_doc_review_batch(DOC, operations, "J3-pass-1")
            status = drive_mcp.t_doc_review_batch_status("J3-pass-1")
            second = drive_mcp.t_doc_review_batch(DOC, operations, "J3-pass-1")
        self.assertTrue(first["ok"])
        self.assertFalse(first["duplicate_reused"])
        self.assertEqual(first["receipt_schema"], "AIYE_DOC_REVIEW_BATCH_v2")
        self.assertEqual(len(first["request_fingerprint"]), 64)
        self.assertTrue(second["duplicate_reused"])
        self.assertEqual(status["receipt_status"], "COMPLETE")
        self.assertEqual(status["receipt_schema"], "AIYE_DOC_REVIEW_BATCH_v2")
        self.assertEqual(status["request_fingerprint"], first["request_fingerprint"])
        self.assertEqual(status["created_suggestion_ids"], ["s1"])
        self.assertEqual(second["created_suggestion_ids"], ["s1"])
        apply.assert_called_once()

    def test_status_distinguishes_call_that_never_reached_the_hub(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(drive_mcp, "CACHE_DIR", Path(tmp)):
            status = drive_mcp.t_doc_review_batch_status("never-arrived")
        self.assertFalse(status["ok"])
        self.assertEqual(status["receipt_status"], "NOT_FOUND")

    def test_status_keeps_existing_v1_receipts_readable(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(drive_mcp, "CACHE_DIR", Path(tmp)):
            _, path = drive_mcp._review_batch_state_path("old-receipt")
            drive_mcp._review_batch_write(path, {
                "schema": "AIYE_DOC_REVIEW_BATCH_v1", "status": "COMPLETE", "fingerprint": "f" * 64,
                "started_at": 1.0, "finished_at": 2.0, "result": {"ok": True},
            })
            status = drive_mcp.t_doc_review_batch_status("old-receipt")
        self.assertTrue(status["ok"])
        self.assertEqual(status["receipt_schema"], "AIYE_DOC_REVIEW_BATCH_v1")
        self.assertEqual(status["request_fingerprint"], "f" * 64)

    def test_confirmed_write_with_failed_readback_is_complete_not_unknown(self):
        operations = [{"kind": "suggest", "quote": "old", "replacement": "new"}]
        result = {"ok": True, "writes_confirmed": True, "readback_verified": False,
                  "readback": {"ok": False, "error_code": "LIST_REFUSED"}}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(drive_mcp, "CACHE_DIR", Path(tmp)), \
                patch.object(drive_mcp, "GOOGLE", _Google()), \
                patch.object(doc_review, "apply_review_batch", return_value=result):
            first = drive_mcp.t_doc_review_batch(DOC, operations, "readback-429")
            status = drive_mcp.t_doc_review_batch_status("readback-429")
        self.assertEqual(first["receipt_status"], "COMPLETE")
        self.assertEqual(status["receipt_status"], "COMPLETE")
        self.assertTrue(status["writes_confirmed"])
        self.assertFalse(status["readback_verified"])

    def test_key_cannot_be_reused_for_different_operations(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(drive_mcp, "CACHE_DIR", Path(tmp)), \
                patch.object(drive_mcp, "GOOGLE", _Google()), \
                patch.object(doc_review, "apply_review_batch", return_value={"ok": True}):
            drive_mcp.t_doc_review_batch(DOC, [{"kind": "suggest", "quote": "a", "replacement": "b"}], "same-key")
            with self.assertRaisesRegex(drive_mcp.ToolError, "IDEMPOTENCY_KEY_CONFLICT"):
                drive_mcp.t_doc_review_batch(DOC, [{"kind": "suggest", "quote": "x", "replacement": "y"}], "same-key")

    def test_unknown_outcome_is_cached_and_not_blindly_retried(self):
        operations = [{"kind": "comment", "op": "reply", "comment_id": "c1", "content": "done"}]
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(drive_mcp, "CACHE_DIR", Path(tmp)), \
                patch.object(drive_mcp, "GOOGLE", _Google()), \
                patch.object(doc_review, "apply_review_batch", side_effect=RuntimeError("connection lost")) as apply:
            first = drive_mcp.t_doc_review_batch(DOC, operations, "unknown-key")
            second = drive_mcp.t_doc_review_batch(DOC, operations, "unknown-key")
        self.assertEqual(first["receipt_status"], "UNKNOWN")
        self.assertEqual(first["error_code"], "UNKNOWN_WRITE_OUTCOME")
        self.assertTrue(second["duplicate_reused"])
        apply.assert_called_once()

    def test_google_400_is_failed_atomic_validation_not_unknown(self):
        class BadRequest(RuntimeError):
            def __init__(self):
                super().__init__("Invalid requests[3].addCommentReply")
                self.resp = type("Response", (), {"status": 400})()

        operations = [{"kind": "comment", "op": "reply", "comment_id": "c1", "content": "done"}]
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(drive_mcp, "CACHE_DIR", Path(tmp)), \
                patch.object(drive_mcp, "GOOGLE", _Google()), \
                patch.object(doc_review, "apply_review_batch", side_effect=BadRequest()) as apply:
            first = drive_mcp.t_doc_review_batch(DOC, operations, "bad-request-key")
            second = drive_mcp.t_doc_review_batch(DOC, operations, "bad-request-key")
        self.assertEqual(first["receipt_status"], "FAILED")
        self.assertEqual(first["error_code"], "GOOGLE_VALIDATION_FAILED")
        self.assertTrue(second["duplicate_reused"])
        apply.assert_called_once()

    def test_suggestion_400_after_confirmed_comments_is_durable_partial(self):
        class BadRequest(RuntimeError):
            def __init__(self):
                super().__init__("invalid suggestion")
                self.resp = type("Response", (), {"status": 400})()

        operations = [
            {"kind": "comment", "op": "add", "content": "note", "quote": "old"},
            {"kind": "suggest", "quote": "old", "replacement": "new"},
        ]
        stage_error = doc_review.ReviewBatchStageError("suggestions", BadRequest(), {
            "ok": False, "writes_confirmed": False, "partial_write_confirmed": True,
            "comments_write_confirmed": True, "suggestions_write_confirmed": None,
            "document_id": DOC, "operation_count": 2,
            "comments": [{"operation_index": 0, "comment_id": "c-confirmed"}],
        })
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(drive_mcp, "CACHE_DIR", Path(tmp)), \
                patch.object(drive_mcp, "GOOGLE", _Google()), \
                patch.object(doc_review, "apply_review_batch", side_effect=stage_error) as apply:
            first = drive_mcp.t_doc_review_batch(DOC, operations, "partial-key")
            second = drive_mcp.t_doc_review_batch(DOC, operations, "partial-key")
            status = drive_mcp.t_doc_review_batch_status("partial-key")
        self.assertEqual(first["receipt_status"], "PARTIAL")
        self.assertEqual(first["failed_stage"], "suggestions")
        self.assertEqual(first["error_code"], "GOOGLE_SUGGESTION_VALIDATION_FAILED_AFTER_COMMENTS")
        self.assertTrue(first["comments_write_confirmed"])
        self.assertFalse(first["suggestions_write_confirmed"])
        self.assertTrue(second["duplicate_reused"])
        self.assertEqual(status["receipt_status"], "PARTIAL")
        apply.assert_called_once()

    def test_local_image_is_staged_for_google_then_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "scheme.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"scheme")
            operations = [{
                "kind": "suggest_image", "mode": "replace", "quote": "old",
                "local_path": str(image), "width_pt": 240,
            }]
            result = {"ok": True, "document_id": DOC}
            with patch.object(drive_mcp, "CACHE_DIR", root / "cache"), \
                    patch.object(doc_image_assets, "ASSET_DIR", root / "assets"), \
                    patch.dict(os.environ, {"AIYE_REMOTE_PUBLIC_URL": "https://hub.example"}), \
                    patch.object(drive_mcp, "GOOGLE", _Google()), \
                    patch.object(doc_review, "apply_review_batch", return_value=result) as apply:
                written = drive_mcp.t_doc_review_batch(DOC, operations, "image-stage-key")
            prepared = apply.call_args.args[2]
            self.assertTrue(prepared[0]["uri"].startswith("https://hub.example/doc-image/"))
            self.assertNotIn("local_path", prepared[0])
            self.assertEqual(written["image_assets"][0]["mime_type"], "image/png")
            self.assertEqual(list((root / "assets").glob("*")), [], "staged capability must be removed after Docs copied it")


if __name__ == "__main__":
    unittest.main()
