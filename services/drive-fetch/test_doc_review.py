"""doc_review: request shapes of the Docs API comments/suggestions (2026-09-30) against a fake Docs service."""
import sys
import json
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doc_review as r  # noqa: E402

DOC = {"revisionId": "rev-1", "body": {"content": [
    {"paragraph": {"elements": [{"startIndex": 1, "endIndex": 20, "textRun": {"content": "Hello world, hello\n"}}]}},
    {"paragraph": {"elements": [{"startIndex": 20, "endIndex": 24, "textRun": {"content": "😀 x\n"}}]}},   # the emoji takes 2 UTF-16 units
]}}


class Fake:
    def __init__(self, doc=None, response=None):
        self.gets, self.batches = [], []
        self.doc = doc or DOC
        self.response = response or {"replies": [{"insertComment": {"commentThread": {"commentId": "c1"}}}],
                                     "writeControl": {"requiredRevisionId": "rev-2"}, "commentUpdateState": "ALL_SAVED"}

    def documents(self):
        return self

    def get(self, **kw):
        self.gets.append(kw)
        return _Exec(self.doc)

    def batchUpdate(self, documentId, body):
        self.batches.append((documentId, body))
        return _Exec(self.response)


class _Exec:
    def __init__(self, v):
        self.v = v

    def execute(self):
        return self.v


class _Http:
    def __init__(self, document):
        self.document = document
        self.calls = []

    def request(self, url, method):
        self.calls.append((url, method))
        return type("Response", (), {"status": 200})(), json.dumps(self.document).encode()


class _FailHttp:
    def __init__(self, status=429):
        self.status = status
        self.calls = []

    def request(self, url, method):
        self.calls.append((url, method))
        return type("Response", (), {"status": self.status})(), b"rate limited"


class DocReviewTest(unittest.TestCase):
    def test_locate_quote_and_occurrence(self):
        self.assertEqual(r.locate(DOC, "world"), (7, 12))
        self.assertEqual(r.locate(DOC, "ello", 2), (15, 19))
        with self.assertRaisesRegex(r.DocReviewError, "QUOTE_NOT_FOUND"):
            r.locate(DOC, "absent")
        with self.assertRaisesRegex(r.DocReviewError, "OCCURRENCE_OUT_OF_RANGE"):
            r.locate(DOC, "ello", 3)

    def test_utf16_after_an_emoji(self):
        self.assertEqual(r.locate(DOC, "x"), (23, 24))     # "😀 " is 3 units: 20,21 emoji, 22 space, x at 23
        self.assertEqual(r.locate(DOC, "😀"), (20, 22))

    def test_insert_comment_request_shape(self):
        d = Fake()
        res = r.insert_comment(d, "D1", "check this", quote="world", assignee="a@b.c")
        doc_id, body = d.batches[0]
        self.assertEqual(doc_id, "D1")
        self.assertEqual(body, {"requests": [{"insertComment": {"content": "check this", "range": {"startIndex": 7, "endIndex": 12},
                                                              "assigneeEmailAddress": "a@b.c"}}],
                                "writeControl": {"writeMode": "EDIT", "requiredRevisionId": "rev-1"}})
        self.assertEqual(d.gets[0]["suggestionsViewMode"], "SUGGESTIONS_INLINE")
        self.assertTrue(d.gets[0]["includeTabsContent"])
        self.assertEqual(res["comment_id"], "c1")
        self.assertEqual(res["comment_update_state"], "ALL_SAVED")
        self.assertTrue(res["ok"])

    def test_comment_needs_content_and_range(self):
        d = Fake()
        with self.assertRaisesRegex(r.DocReviewError, "CONTENT_EMPTY"):
            r.insert_comment(d, "D1", " ", quote="world")
        with self.assertRaisesRegex(r.DocReviewError, "RANGE_REQUIRED"):
            r.insert_comment(d, "D1", "x", start=5, end=5)
        self.assertEqual(d.batches, [])

    def test_comment_utf8_limit_is_preflighted_before_write(self):
        self.assertEqual(len(("я" * 1024).encode("utf-8")), r.COMMENT_UTF8_CODE_UNIT_LIMIT)
        d = Fake()
        with self.assertRaisesRegex(r.DocReviewError, "COMMENT_REPLY_TOO_LONG.*2048"):
            r.reply_comment(d, "D1", "c1", "я" * 1025)
        self.assertEqual(d.gets, [], "single-operation preflight must happen before the document read")
        self.assertEqual(d.batches, [])

    def test_review_batch_rejects_long_reply_before_any_write(self):
        d = Fake()
        with self.assertRaisesRegex(r.DocReviewError, "COMMENT_REPLY_TOO_LONG: operation 1"):
            r.apply_review_batch(d, "D1", [
                {"kind": "suggest", "quote": "world", "replacement": "Earth"},
                {"kind": "comment", "op": "reply", "comment_id": "c1", "content": "😀" * 513},
            ])
        self.assertEqual(d.batches, [], "all comment limits must be validated before the first batch write")

    def test_reply_resolve_edit_delete(self):
        d = Fake()
        r.reply_comment(d, "D1", "c1", "ok")
        r.reply_comment(d, "D1", "c1", action="resolve")
        r.edit_comment(d, "D1", "c1", "p1", "new")
        r.delete_comment(d, "D1", "c1")
        r.delete_comment(d, "D1", "c1", "p1")
        reqs = [b[1]["requests"][0] for b in d.batches]
        self.assertEqual(reqs[0], {"addCommentReply": {"commentId": "c1", "post": {"content": "ok"}}})
        self.assertEqual(reqs[1], {"addCommentReply": {"commentId": "c1", "post": {"commentAction": "RESOLVE"}}})
        self.assertEqual(reqs[2], {"updateCommentPost": {"commentId": "c1", "postId": "p1", "content": "new"}})
        self.assertEqual(reqs[3], {"deleteComment": {"commentId": "c1"}})
        self.assertEqual(reqs[4], {"deleteCommentReply": {"commentId": "c1", "postId": "p1"}})
        with self.assertRaises(r.DocReviewError):
            r.reply_comment(d, "D1", "c1", action="CLOSE")

    def test_suggestion_is_an_edit_in_suggest_mode_insert_first_then_delete(self):
        d = Fake()
        r.suggest_edit(d, "D1", "world", "Earth")
        _, body = d.batches[0]
        self.assertEqual(body["writeControl"], {"writeMode": "SUGGEST", "requiredRevisionId": "rev-1"})
        self.assertEqual(body["requests"], [{"insertText": {"text": "Earth", "location": {"index": 12}}},
                                            {"deleteContentRange": {"range": {"startIndex": 7, "endIndex": 12}}}])

    def test_suggest_delete_and_insert_after(self):
        d = Fake()
        r.suggest_edit(d, "D1", "world", mode="delete")
        r.suggest_edit(d, "D1", "world", " big", mode="insert_after")
        self.assertEqual(d.batches[0][1]["requests"], [{"deleteContentRange": {"range": {"startIndex": 7, "endIndex": 12}}}])
        self.assertEqual(d.batches[1][1]["requests"], [{"insertText": {"text": " big", "location": {"index": 12}}}])
        with self.assertRaisesRegex(r.DocReviewError, "REPLACEMENT_EMPTY"):
            r.suggest_edit(d, "D1", "world", "", mode="replace")

    def test_manage_suggestion(self):
        d = Fake()
        r.manage_suggestion(d, "D1", "s1", "accept")
        self.assertEqual(d.batches[0][1]["requests"], [{"acceptSuggestion": {"suggestionId": "s1"}}])
        with self.assertRaises(r.DocReviewError):
            r.manage_suggestion(d, "D1", "s1", "burn")

    def test_tab_id_is_used_for_lookup_and_both_request_ranges(self):
        tab_doc = {"revisionId": "rev-tabs", "tabs": [
            {"tabProperties": {"tabId": "t1", "title": "One"}, "documentTab": {"body": DOC["body"]}},
            {"tabProperties": {"tabId": "t2", "title": "Two"}, "documentTab": {"body": {"content": [
                {"paragraph": {"elements": [{"startIndex": 1, "textRun": {"content": "Target text\n"}}]}}
            ]}}}
        ]}
        d = Fake(tab_doc)
        result = r.suggest_edit(d, "D1", "Target", "New", tab_id="t2")
        body = d.batches[0][1]
        self.assertEqual(body["requests"], [
            {"insertText": {"text": "New", "location": {"index": 7, "tabId": "t2"}}},
            {"deleteContentRange": {"range": {"startIndex": 1, "endIndex": 7, "tabId": "t2"}}},
        ])
        self.assertEqual(result["range"]["tabId"], "t2")
        with self.assertRaisesRegex(r.DocReviewError, "TAB_NOT_FOUND"):
            r.insert_comment(d, "D1", "x", quote="Target", tab_id="missing")

    def test_revision_mismatch_is_rejected_before_write(self):
        d = Fake()
        with self.assertRaisesRegex(r.DocReviewError, "REVISION_MISMATCH"):
            r.insert_comment(d, "D1", "x", quote="world", required_revision_id="older")
        self.assertEqual(d.batches, [])

    def test_suggestion_responses_are_returned(self):
        d = Fake(response={
            "replies": [{}, {}],
            "writeControl": {"requiredRevisionId": "rev-2", "writeMode": "SUGGEST"},
            "suggestionResponses": [
                {"createdSuggestionIds": ["s2", "s1"]},
                {"updatedSummarySuggestionIds": ["s1"]},
            ],
            "commentUpdateState": "ALL_SAVED",
        })
        result = r.suggest_edit(d, "D1", "world", "Earth")
        self.assertEqual(result["created_suggestion_ids"], ["s1", "s2"])
        self.assertEqual(result["affected_suggestion_ids"], ["s1", "s2"])
        self.assertEqual(result["comment_update_state"], "ALL_SAVED")

    def test_review_batch_inserts_image_as_native_suggestion(self):
        final = {
            "revisionId": "rev-image",
            "body": {"content": [{"paragraph": {"elements": [
                {"startIndex": 1, "textRun": {"content": "Hello ", "suggestedDeletionIds": ["s-img"]}},
                {"startIndex": 7, "inlineObjectElement": {
                    "inlineObjectId": "img-1", "suggestedInsertionIds": ["s-img"],
                }},
                {"startIndex": 8, "textRun": {"content": "\n"}},
            ]}}]},
            "inlineObjects": {"img-1": {"inlineObjectProperties": {"embeddedObject": {
                "title": "Scheme", "size": {"width": {"magnitude": 240, "unit": "PT"}},
                "imageProperties": {},
            }}}},
        }

        class ImageFake(Fake):
            def __init__(self):
                super().__init__()
                self._http = _Http(final)

            def batchUpdate(self, documentId, body):
                self.batches.append((documentId, body))
                return _Exec({
                    "replies": [{"insertInlineImage": {"objectId": "img-1"}}, {}],
                    "writeControl": {"requiredRevisionId": "rev-image"},
                    "suggestionResponses": [
                        {"createdSuggestionIds": ["s-img"]},
                        {"updatedSummarySuggestionIds": ["s-img"]},
                    ],
                    "commentUpdateState": "ALL_SAVED",
                })

        d = ImageFake()
        result = r.apply_review_batch(d, "D1", [{
            "kind": "suggest_image", "mode": "replace", "quote": "world",
            "uri": "https://hub.example/doc-image/token", "width_pt": 240, "tab_id": "",
            "image_source_kind": "local_path", "image_source_sha256": "a" * 64,
            "image_source_bytes": 123, "image_mime_type": "image/png",
        }])
        requests = d.batches[0][1]["requests"]
        self.assertEqual(requests[0], {"insertInlineImage": {
            "uri": "https://hub.example/doc-image/token",
            "location": {"index": 12},
            "objectSize": {"width": {"magnitude": 240.0, "unit": "PT"}},
        }})
        self.assertEqual(requests[1], {"deleteContentRange": {"range": {"startIndex": 7, "endIndex": 12}}})
        self.assertEqual(result["suggestion_operation_results"], [{
            "operation_index": 0, "request_indexes": [0, 1], "suggestion_ids": ["s-img"],
            "object_ids": ["img-1"],
        }])
        self.assertEqual(result["suggestions"][0]["image_source_sha256"], "a" * 64)
        self.assertNotIn("uri", result["suggestions"][0])

    def test_review_batch_preflights_then_writes_comments_and_suggestions_once(self):
        final = {"revisionId": "rev-3", "comments": [{"commentId": "c-batch"}],
                 "suggestions": [{"suggestionId": "s-batch", "status": "OPEN"}], "body": DOC["body"]}

        class BatchFake(Fake):
            def __init__(self):
                super().__init__()
                self._http = _Http(final)

            def batchUpdate(self, documentId, body):
                self.batches.append((documentId, body))
                if body["writeControl"]["writeMode"] == "EDIT":
                    response = {"replies": [{"insertComment": {"commentThread": {"commentId": "c-batch"}}}],
                                "writeControl": {"requiredRevisionId": "rev-2"},
                                "commentUpdateState": "ALL_SAVED"}
                else:
                    response = {"replies": [{}, {}, {}, {}],
                                "writeControl": {"requiredRevisionId": "rev-3"},
                                "suggestionResponses": [
                                    {"createdSuggestionIds": ["s-high"]},
                                    {"updatedSummarySuggestionIds": ["s-high"]},
                                    {"createdSuggestionIds": ["s-batch"]},
                                    {"updatedSummarySuggestionIds": ["s-batch"]},
                                ],
                                "commentUpdateState": "ALL_SAVED"}
                return _Exec(response)

        d = BatchFake()
        result = r.apply_review_batch(d, "D1", [
            {"kind": "comment", "op": "add", "content": "Check", "quote": "world"},
            {"kind": "suggest", "mode": "replace", "quote": "world", "replacement": "Earth"},
            {"kind": "suggest", "mode": "replace", "quote": "ello", "occurrence": 2, "replacement": "hi"},
        ], required_revision_id="rev-1")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["comment_count"], result["suggestion_count"]), (1, 2))
        self.assertEqual(result["created_suggestion_ids"], ["s-batch", "s-high"])
        self.assertEqual(result["comments"][0]["comment_id"], "c-batch")
        self.assertEqual(result["comments"][0]["content_utf8_bytes"], 5)
        self.assertEqual(len(result["comments"][0]["content_sha256"]), 64)
        self.assertEqual(result["suggestions"][0]["quote_utf8_bytes"], 4)
        self.assertEqual(len(result["suggestions"][0]["replacement_sha256"]), 64)
        self.assertEqual(len(d.batches), 2)
        self.assertEqual(d.batches[0][1]["writeControl"], {"writeMode": "EDIT", "requiredRevisionId": "rev-1"})
        self.assertEqual(d.batches[1][1]["writeControl"], {"writeMode": "SUGGEST", "requiredRevisionId": "rev-2"})
        requests = d.batches[1][1]["requests"]
        self.assertEqual(requests[0]["insertText"]["location"]["index"], 19, "higher range must be applied first")
        self.assertEqual(requests[2]["insertText"]["location"]["index"], 12)
        self.assertEqual(result["final_revision_id"], "rev-3")
        self.assertEqual(result["readback"]["suggestion_ids"], ["s-batch"])
        self.assertEqual(result["before_suggestion_ids"], [])
        self.assertEqual(result["after_suggestion_ids"], ["s-batch"])
        self.assertEqual(result["suggestion_id_diff"], {
            "added": ["s-batch"], "removed": [], "preserved_count": 0,
        })
        self.assertTrue(result["suggestion_request_mapping_complete"])
        self.assertEqual(result["suggestion_request_count"], 4)
        self.assertEqual(result["suggestion_response_count"], 4)
        self.assertEqual(result["suggestion_operation_results"], [
            {"operation_index": 1, "request_indexes": [2, 3], "suggestion_ids": ["s-batch"]},
            {"operation_index": 2, "request_indexes": [0, 1], "suggestion_ids": ["s-high"]},
        ])
        self.assertNotIn("suggestions", result["readback"], "readback must stay bounded for ChatGPT tool sessions")

    def test_review_batch_keeps_confirmed_write_complete_when_readback_is_rate_limited(self):
        d = Fake(response={
            "replies": [{}, {}],
            "writeControl": {"requiredRevisionId": "rev-2", "writeMode": "SUGGEST"},
            "suggestionResponses": [{"createdSuggestionIds": ["s-new"]}],
            "commentUpdateState": "ALL_SAVED",
        })
        d._http = _FailHttp(429)
        result = r.apply_review_batch(d, "D1", [
            {"kind": "suggest", "mode": "replace", "quote": "world", "replacement": "Earth"},
        ])
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["writes_confirmed"])
        self.assertFalse(result["readback_verified"])
        self.assertEqual(result["readback"]["error_code"], "LIST_REFUSED")
        self.assertIn("do not replay", result["readback"]["next_action"])
        self.assertEqual(result["final_revision_id"], "rev-2")

    def test_review_batch_preserves_confirmed_comment_evidence_when_suggestions_fail(self):
        class BadRequest(RuntimeError):
            def __init__(self):
                super().__init__("invalid suggestion request")
                self.resp = type("Response", (), {"status": 400})()

        class PartialFake(Fake):
            def batchUpdate(self, documentId, body):
                self.batches.append((documentId, body))
                if body["writeControl"]["writeMode"] == "EDIT":
                    return _Exec({
                        "replies": [{"insertComment": {"commentThread": {"commentId": "c-confirmed"}}}],
                        "writeControl": {"requiredRevisionId": "rev-2"},
                        "commentUpdateState": "ALL_SAVED",
                    })
                raise BadRequest()

        d = PartialFake()
        with self.assertRaises(r.ReviewBatchStageError) as raised:
            r.apply_review_batch(d, "D1", [
                {"kind": "comment", "op": "add", "content": "Check", "quote": "world"},
                {"kind": "suggest", "mode": "replace", "quote": "world", "replacement": "Earth"},
            ])
        error = raised.exception
        self.assertEqual(error.stage, "suggestions")
        self.assertTrue(error.partial_result["partial_write_confirmed"])
        self.assertTrue(error.partial_result["comments_write_confirmed"])
        self.assertIsNone(error.partial_result["suggestions_write_confirmed"])
        self.assertEqual(error.partial_result["comments"][0]["comment_id"], "c-confirmed")

    def test_review_batch_rejects_overlap_and_destructive_comment_before_write(self):
        d = Fake()
        with self.assertRaisesRegex(r.DocReviewError, "OVERLAPPING_SUGGESTIONS"):
            r.apply_review_batch(d, "D1", [
                {"kind": "suggest", "quote": "Hello world", "replacement": "A"},
                {"kind": "suggest", "quote": "world", "replacement": "B"},
            ])
        self.assertEqual(d.batches, [])
        with self.assertRaisesRegex(r.DocReviewError, "BAD_COMMENT_OP"):
            r.apply_review_batch(d, "D1", [{"kind": "comment", "op": "delete", "comment_id": "c1"}])
        self.assertEqual(d.batches, [])

    def test_list_returns_threads_and_tab_anchors(self):
        document = {
            "revisionId": "rev-list",
            "comments": [{"commentId": "c1", "anchorId": "a1", "plainTextQuote": "Target"}],
            "suggestions": [{"suggestionId": "s-thread", "status": "OPEN"}],
            "tabs": [{
                "tabProperties": {"tabId": "t2", "title": "Review"},
                "documentTab": {
                    "commentAnchors": {"a1": {"range": {"startIndex": 1, "endIndex": 7}}},
                    "body": {"content": [{"paragraph": {"elements": [{
                        "startIndex": 1,
                        "textRun": {"content": "Target\n", "suggestedInsertionIds": ["s-inline"]},
                    }]}}]},
                },
            }],
        }
        d = Fake()
        d._http = _Http(document)
        result = r.list_review(d, "D1")
        self.assertEqual(result["comments"][0]["commentId"], "c1")
        self.assertEqual(result["suggestions"][0]["suggestionId"], "s-thread")
        self.assertEqual(result["comment_anchors"], [{
            "tab_id": "t2", "anchor_id": "a1", "anchor": {"range": {"startIndex": 1, "endIndex": 7}},
        }])
        self.assertEqual(result["suggestion_ids"], ["s-inline", "s-thread"])
        self.assertIn("commentsViewMode=COMMENTS_VIEW_MODE_INCLUDED", d._http.calls[0][0])

    def test_projection_reads_one_tab_in_accepted_mode_without_mutation(self):
        document = {
            "revisionId": "rev-projection",
            "tabs": [
                {"tabProperties": {"tabId": "t1", "title": "One"}, "documentTab": {"body": DOC["body"]}},
                {"tabProperties": {"tabId": "t2", "title": "Two"}, "documentTab": {
                    "body": {"content": [{"paragraph": {"elements": [
                        {"startIndex": 1, "textRun": {"content": "Accepted text\n"}},
                        {"startIndex": 15, "endIndex": 16, "inlineObjectElement": {"inlineObjectId": "img-1"}},
                    ]}}]},
                    "inlineObjects": {"img-1": {"inlineObjectProperties": {"embeddedObject": {
                        "title": "Scheme", "description": "A diagram", "imageProperties": {},
                    }}}},
                }},
            ],
        }
        d = Fake()
        d._http = _Http(document)
        result = r.read_projection(d, "D1", "t2", "accepted", offset=2, max_chars=5)
        self.assertEqual(result["suggestions_view_mode"], "PREVIEW_SUGGESTIONS_ACCEPTED")
        self.assertEqual(result["tab_title"], "Two")
        self.assertEqual(result["text"], "cepte")
        self.assertEqual(result["next_offset"], 7)
        self.assertEqual(result["inline_object_count"], 1)
        self.assertEqual(result["inline_objects"][0]["object_id"], "img-1")
        self.assertTrue(result["inline_objects"][0]["image"])
        self.assertEqual(d.batches, [])
        self.assertIn("suggestionsViewMode=PREVIEW_SUGGESTIONS_ACCEPTED", d._http.calls[0][0])
        self.assertNotIn("commentsViewMode", d._http.calls[0][0])

    def test_projection_rejects_unknown_mode_before_network(self):
        d = Fake()
        d._http = _Http(DOC)
        with self.assertRaisesRegex(r.DocReviewError, "BAD_PROJECTION_MODE"):
            r.read_projection(d, "D1", mode="maybe")
        self.assertEqual(d._http.calls, [])

    def test_review_state_filters_threads_and_omits_document_body(self):
        document = {
            "revisionId": "rev-state",
            "comments": [
                {"commentId": "c1", "anchorId": "a1", "status": "OPEN", "plainTextQuote": "Target",
                 "headPost": {"postId": "p0", "content": "Head"},
                 "replies": [{"postId": "p1", "content": "Reason one"}]},
                {"commentId": "c2", "status": "RESOLVED", "replies": []},
            ],
            "suggestions": [{"suggestionId": "s1", "status": "OPEN", "summaryText": "Change"}],
            "body": DOC["body"],
        }
        d = Fake()
        d._http = _Http(document)
        result = r.review_state(d, "D1", ["c1"], include_content=True)
        self.assertEqual(result["comment_count"], 2)
        self.assertEqual(result["selected_comment_count"], 1)
        self.assertEqual(result["comments"][0]["reply_count"], 1)
        self.assertEqual(result["comments"][0]["replies"][0]["content"], "Reason one")
        self.assertEqual(result["suggestion_ids"], ["s1"])
        self.assertNotIn("body", result)

    def test_partial_comment_failure_is_not_reported_as_ok(self):
        d = Fake(response={"commentUpdateState": "ALL_FAILED_UNKNOWN_REASON"})
        result = r.insert_comment(d, "D1", "x", quote="world")
        self.assertFalse(result["ok"])

    def test_patch_text_is_scoped_non_cascading_and_verified(self):
        before = {"revisionId": "r1", "tabs": [{"tabProperties": {"tabId": "t2"}, "documentTab": {"body": {"content": [
            {"paragraph": {"elements": [{"startIndex": 1, "textRun": {"content": "II.7 and II.8\n"}}]}}
        ]}}}]}
        after = {"revisionId": "r2", "tabs": [{"tabProperties": {"tabId": "t2"}, "documentTab": {"body": {"content": [
            {"paragraph": {"elements": [{"startIndex": 1, "textRun": {"content": "II.8 and II.9\n"}}]}}
        ]}}}]}

        class PatchFake(Fake):
            def batchUpdate(self, documentId, body):
                self.batches.append((documentId, body))

                class Apply:
                    def execute(inner):
                        self.doc = after
                        return self.response
                return Apply()

        d = PatchFake(before)
        result = r.patch_text(d, "D1", [
            {"find": "II.8", "replace": "II.9", "expected_occurrences": 1},
            {"find": "II.7", "replace": "II.8", "expected_occurrences": 1},
        ], tab_id="t2")
        self.assertTrue(result["ok"], result)
        requests = d.batches[0][1]["requests"]
        self.assertEqual(requests[0]["deleteContentRange"]["range"], {"startIndex": 10, "endIndex": 14, "tabId": "t2"})
        self.assertEqual(requests[1]["insertText"]["location"], {"index": 10, "tabId": "t2"})
        self.assertEqual(requests[2]["deleteContentRange"]["range"], {"startIndex": 1, "endIndex": 5, "tabId": "t2"})
        self.assertTrue(result["verification"]["verified"])


if __name__ == "__main__":
    unittest.main()
