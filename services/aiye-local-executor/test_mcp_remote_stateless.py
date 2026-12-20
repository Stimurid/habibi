"""Offline test: the remote facade must not keep MCP sessions, so an idle chat is never told 'unknown or expired session ID'."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import asyncio
import importlib.util
import inspect
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parent))
mcp_remote = None


def _load_facade():
    """Import mcp_remote with a temp AIYE_REMOTE_STATE: STATE_DIR is read at import, and the live state dir must stay untouched.
    The env change lives only for the import (hermetic rule: no environment writes at module import time)."""
    if importlib.util.find_spec("mcp") is None:  # the hub's own python has no `mcp`; the facade venv (C:/AI/llm/.venv) has
        raise unittest.SkipTest("mcp package not installed in this interpreter")
    with mock.patch.dict(os.environ, {"AIYE_REMOTE_STATE": tempfile.mkdtemp(prefix="mcp_remote_test_")}):
        import mcp_remote as module
    return module

class FacadeIsStateless(unittest.TestCase):
    def setUp(self):  # per test, not setUpModule: the hermetic wrapper must cover the import
        global mcp_remote
        mcp_remote = mcp_remote or _load_facade()

    def test_session_manager_is_stateless(self):
        mcp_remote.build_app()
        self.assertTrue(mcp_remote.mcp._lowlevel_server.session_manager.stateless)

    def test_short_lived_doc_image_route_serves_validated_bytes(self):
        request = Request({
            "type": "http", "method": "GET", "path": "/doc-image/token", "headers": [],
            "path_params": {"token": "token"},
        })
        with mock.patch.object(mcp_remote.doc_image_assets, "read_asset",
                               return_value=({"mime_type": "image/png"}, b"png-bytes")):
            response = asyncio.run(mcp_remote.doc_image(request))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, "image/png")
        self.assertEqual(response.body, b"png-bytes")

    def test_facade_exposes_stable_general_and_editorial_tools(self):
        self.assertEqual(mcp_remote._registered, [
            "hub_catalog", "hub_call", "hub_read",
            "hub_doc_review_batch", "hub_doc_review_batch_status", "hub_doc_review_state", "hub_doc_review_projection", "hub_doc_insert", "hub_doc_create", "hub_doc_patch_text",
            "hub_host_exec", "hub_host_run", "hub_process_action", "hub_job_deliver",
        ])

    def test_review_facade_has_no_generic_operation_selector(self):
        parameters = inspect.signature(mcp_remote.hub_doc_review_batch).parameters
        self.assertNotIn("operation", parameters)
        self.assertNotIn("arguments", parameters)
        self.assertEqual("file", next(iter(parameters)))

    def test_review_facade_dispatches_only_the_review_batch(self):
        operation = mcp_remote.DocSuggestionOperation(
            kind="suggest", mode="replace", quote="old", replacement="new", tab_id="t.1"
        )
        with mock.patch.object(mcp_remote, "_dispatch", return_value={"ok": True}) as dispatch:
            result = mcp_remote.hub_doc_review_batch(
                "doc-1", [operation], "review-1", "rev-1", "Simondon", "J3", "chatgpt:1"
            )
        self.assertTrue(result["ok"])
        dispatch.assert_called_once_with({
            "op": "call", "tool": "executor_doc_review_batch",
            "arguments": {
                "file": "doc-1",
                "operations": [{
                    "kind": "suggest", "mode": "replace", "quote": "old", "replacement": "new",
                    "occurrence": 1, "tab_id": "t.1",
                }],
                "idempotency_key": "review-1", "required_revision_id": "rev-1",
            },
            "project": "Simondon", "chat_label": "J3", "chat": "chatgpt:1",
        })

    def test_review_operation_schema_refuses_arbitrary_action(self):
        with self.assertRaises(ValueError):
            mcp_remote.DocSuggestionOperation(
                kind="suggest", mode="replace", quote="old", replacement="new", action="accept"
            )

    def test_review_operation_variants_refuse_incomplete_shapes(self):
        with self.assertRaises(ValueError):
            mcp_remote.DocSuggestionOperation(kind="suggest", mode="replace", quote="old")
        with self.assertRaises(ValueError):
            mcp_remote.DocCommentAddOperation(kind="comment", op="add", content="note")
        with self.assertRaises(ValueError):
            mcp_remote.DocCommentReplyOperation(kind="comment", op="reply", comment_id="c1", content="")
        with self.assertRaises(ValueError):
            mcp_remote.DocImageSuggestionOperation(
                kind="suggest_image", quote="scheme", uri="https://example/a.png", local_path="C:/a.png"
            )

    def test_image_suggestion_accepts_exactly_one_source(self):
        item = mcp_remote.DocImageSuggestionOperation(
            kind="suggest_image", mode="replace", quote="scheme", drive_file="drive:abc", width_pt=300
        )
        self.assertEqual(item.kind, "suggest_image")
        self.assertEqual(item.drive_file, "drive:abc")

    def test_fastmcp_raw_json_validates_and_dispatches_exact_review_shape(self):
        arguments = {
            "file": "doc-1",
            "operations": [{
                "kind": "comment", "op": "add", "content": "note", "quote": "anchor", "tab_id": "t.1",
            }],
            "idempotency_key": "review-raw-1",
        }
        with mock.patch.object(mcp_remote, "_dispatch", return_value={"ok": True}) as dispatch:
            asyncio.run(mcp_remote.mcp._tool_manager.call_tool(
                "hub_doc_review_batch", arguments, None, convert_result=False,
            ))
        call = dispatch.call_args.args[0]
        self.assertEqual("executor_doc_review_batch", call["tool"])
        self.assertEqual("comment", call["arguments"]["operations"][0]["kind"])
        self.assertEqual("add", call["arguments"]["operations"][0]["op"])

    def test_fastmcp_raw_json_refuses_bad_review_key_and_shape(self):
        bad = {
            "file": "doc-1",
            "operations": [{"kind": "suggest", "mode": "replace", "quote": "old"}],
            "idempotency_key": "x",
        }
        with self.assertRaises(Exception):
            asyncio.run(mcp_remote.mcp._tool_manager.call_tool(
                "hub_doc_review_batch", bad, None, convert_result=False,
            ))

    def test_editorial_annotations_separate_additive_and_direct_writes(self):
        tools = mcp_remote.mcp._tool_manager._tools
        review = tools["hub_doc_review_batch"].annotations.model_dump(by_alias=True)
        status = tools["hub_doc_review_batch_status"].annotations.model_dump(by_alias=True)
        state = tools["hub_doc_review_state"].annotations.model_dump(by_alias=True)
        projection = tools["hub_doc_review_projection"].annotations.model_dump(by_alias=True)
        insert = tools["hub_doc_insert"].annotations.model_dump(by_alias=True)
        create = tools["hub_doc_create"].annotations.model_dump(by_alias=True)
        patch = tools["hub_doc_patch_text"].annotations.model_dump(by_alias=True)
        for annotations in (review, insert, create):
            self.assertFalse(annotations["readOnlyHint"])
            self.assertFalse(annotations["destructiveHint"])
            self.assertTrue(annotations["idempotentHint"])
            self.assertFalse(annotations["openWorldHint"])
        self.assertTrue(patch["destructiveHint"])
        self.assertTrue(patch["idempotentHint"])
        self.assertFalse(patch["openWorldHint"])
        for annotations in (status, state, projection):
            self.assertTrue(annotations["readOnlyHint"])
            self.assertFalse(annotations["destructiveHint"])
            self.assertFalse(annotations["openWorldHint"])

    def test_review_state_facade_dispatches_only_the_bounded_read(self):
        with mock.patch.object(mcp_remote, "_dispatch", return_value={"ok": True}) as dispatch:
            result = mcp_remote.hub_doc_review_state(
                "doc-1", ["c1", "c2"], True, "Simondon", "J3", "chatgpt:1"
            )
        self.assertTrue(result["ok"])
        dispatch.assert_called_once_with({
            "op": "call", "tool": "executor_doc_review_state",
            "arguments": {"file": "doc-1", "comment_ids": ["c1", "c2"], "include_content": True},
            "project": "Simondon", "chat_label": "J3", "chat": "chatgpt:1",
        })

    def test_review_projection_facade_dispatches_only_the_read_projection(self):
        with mock.patch.object(mcp_remote, "_dispatch", return_value={"ok": True}) as dispatch:
            result = mcp_remote.hub_doc_review_projection(
                "doc-1", "t.1", "accepted", 40000, 1000, "Simondon", "J3", "chatgpt:1"
            )
        self.assertTrue(result["ok"])
        dispatch.assert_called_once_with({
            "op": "call", "tool": "executor_doc_review_projection",
            "arguments": {"file": "doc-1", "tab_id": "t.1", "mode": "accepted",
                          "offset": 40000, "max_chars": 1000},
            "project": "Simondon", "chat_label": "J3", "chat": "chatgpt:1",
        })

    def test_read_facade_dispatches_only_fixed_read_operations(self):
        with mock.patch.object(mcp_remote, "_dispatch", return_value={"ok": True}) as dispatch:
            result = mcp_remote.hub_read("executor_doc_review_batch_status", {"idempotency_key": "J3"})
        self.assertTrue(result["ok"])
        dispatch.assert_called_once_with({
            "op": "call", "tool": "executor_doc_review_batch_status",
            "arguments": {"idempotency_key": "J3"},
        })

    def test_host_exec_keeps_free_form_powershell_as_data_for_the_hub(self):
        with mock.patch.object(mcp_remote, "_dispatch", return_value={"ok": True}) as dispatch:
            result = mcp_remote.hub_host_exec("aorustim", "Get-Process", 30, "status-1")
        self.assertTrue(result["ok"])
        dispatch.assert_called_once_with({
            "op": "call", "tool": "executor_host_exec",
            "arguments": {"host": "aorustim", "command": "Get-Process", "timeout_s": 30,
                          "idempotency_key": "status-1"},
        })


class DispatchInProcess(unittest.TestCase):
    """_dispatch asks the warm pool inside the facade process; the fresh subprocess is only the fallback."""
    CMD = {"op": "call", "tool": "executor_status", "arguments": {}, "project": "P", "chat_label": "L", "chat": ""}

    def setUp(self):
        global mcp_remote
        mcp_remote = mcp_remote or _load_facade()

    def test_warm_answer_is_used_and_no_subprocess_started(self):
        wd = mock.Mock(__file__=mcp_remote.__file__)
        wd.call.return_value = {"ok": True, "result": 1}
        with mock.patch.object(mcp_remote, "_warm_module", return_value=wd), \
             mock.patch.object(mcp_remote, "_dispatch_fresh") as fresh, \
             mock.patch.dict(os.environ, {"AIYE_WARM_DISABLE": "0"}):
            out = mcp_remote._dispatch(dict(self.CMD))
        self.assertEqual(out, {"ok": True, "result": 1})
        fresh.assert_not_called()
        root, cmd, t0 = wd.call.call_args.args
        self.assertEqual(cmd["project"], "P")           # caller identity travels unchanged
        self.assertAlmostEqual(t0, __import__("time").time(), delta=5)   # AIYE_DISPATCH_T0 source

    def test_no_free_worker_falls_back_to_fresh_process(self):
        wd = mock.Mock(__file__=mcp_remote.__file__)
        wd.call.return_value = None                      # BUSY / STALE / no slot file: nothing ran
        with mock.patch.object(mcp_remote, "_warm_module", return_value=wd), \
             mock.patch.object(mcp_remote, "_dispatch_fresh", return_value={"ok": True, "fresh": 1}) as fresh, \
             mock.patch.dict(os.environ, {"AIYE_WARM_DISABLE": "0"}):
            out = mcp_remote._dispatch(dict(self.CMD))
        self.assertEqual(out, {"ok": True, "fresh": 1})
        fresh.assert_called_once()

    def test_client_exception_falls_back_not_fails(self):
        with mock.patch.object(mcp_remote, "_warm_module", side_effect=ImportError("x")), \
             mock.patch.object(mcp_remote, "_dispatch_fresh", return_value={"ok": True, "fresh": 1}), \
             mock.patch.dict(os.environ, {"AIYE_WARM_DISABLE": "0"}):
            self.assertEqual(mcp_remote._dispatch(dict(self.CMD))["fresh"], 1)

    def test_accepted_then_lost_is_uncertain_and_never_rerun(self):
        wd = mock.Mock(__file__=mcp_remote.__file__)
        lost = {"ok": False, "status": "UNCERTAIN", "error": "warm hub worker was lost while running this call"}
        wd.call.return_value = lost
        with mock.patch.object(mcp_remote, "_warm_module", return_value=wd), \
             mock.patch.object(mcp_remote, "_dispatch_fresh") as fresh, \
             mock.patch.dict(os.environ, {"AIYE_WARM_DISABLE": "0"}):
            self.assertEqual(mcp_remote._dispatch(dict(self.CMD)), lost)
        fresh.assert_not_called()

    def test_timeout_answer_of_the_pool_is_returned_as_is(self):
        wd = mock.Mock(__file__=mcp_remote.__file__)
        wd.call.return_value = {"ok": False, "error": "hub call exceeded 110s; use executor_status/report to follow long jobs"}
        with mock.patch.object(mcp_remote, "_warm_module", return_value=wd), \
             mock.patch.object(mcp_remote, "_dispatch_fresh") as fresh, \
             mock.patch.dict(os.environ, {"AIYE_WARM_DISABLE": "0"}):
            self.assertIn("exceeded", mcp_remote._dispatch(dict(self.CMD))["error"])
        fresh.assert_not_called()

    def test_warm_disable_goes_straight_to_fresh(self):
        with mock.patch.object(mcp_remote, "_warm_module") as warm, \
             mock.patch.object(mcp_remote, "_dispatch_fresh", return_value={"ok": True}), \
             mock.patch.dict(os.environ, {"AIYE_WARM_DISABLE": "1"}):
            mcp_remote._dispatch(dict(self.CMD))
        warm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
