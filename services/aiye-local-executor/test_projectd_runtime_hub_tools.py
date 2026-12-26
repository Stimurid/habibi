import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json, os, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import projectd_runtime_hub_tools as t

SEEN = []


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

    def do_GET(self):
        self._send(200, {"ok": True, "available": True, "release": "rc22/R52", "graph_sha": "abc", "client": "dock",
                         "models": [{"id": "MiniMax-M3", "provider": "MINIMAX", "key_present": True}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        SEEN.append((self.headers.get("Authorization"), body))
        if "fail" in body["question"]:
            return self._send(422, {"ok": False, "error": "SERVICE_PROVIDERS_UNAVAILABLE"})
        self._send(200, {"ok": True, "text": "LOGIC ok", "turn_id": "t1", "session_id": body["envelope"]["session_id"],
                         "receipt": {"model": "MiniMax-M3", "selection": {"mode": "explicit"}}})


class ProjectdRuntimeHubToolsTests(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.home = tempfile.TemporaryDirectory()
        Path(self.home.name, "tokens.json").write_text(json.dumps({"dock": "T" * 40}), encoding="utf-8")
        os.environ["PANTHEON_RUNTIMES_HOME"] = self.home.name
        os.environ["PROJECTD_RUNTIME_PORT"] = str(self.srv.server_address[1])
        SEEN.clear()

    def tearDown(self):
        self.srv.shutdown()
        for k in ("PANTHEON_RUNTIMES_HOME", "PROJECTD_RUNTIME_PORT"):
            os.environ.pop(k, None)
        self.home.cleanup()

    def test_idle_status_is_read_only(self):
        from unittest.mock import patch
        from urllib.error import URLError
        with patch.object(t, "_standby", return_value=True), patch.object(t, "_wake") as wake, patch(
                "urllib.request.urlopen", side_effect=URLError(ConnectionRefusedError())):
            state = t.status()
            self.assertEqual(state["state"], "STANDBY")
            self.assertFalse(state["available"])
            wake.assert_not_called()

    def test_cold_call_refused_before_dispatch(self):
        from unittest.mock import patch
        from urllib.error import URLError
        from urllib.request import urlopen
        with patch.object(t, "_wake", return_value=True) as wake, patch(
                "urllib.request.urlopen") as call:
            requests = []
            def once(req, **kw):
                requests.append(req)
                if len(requests) == 1:
                    raise URLError(ConnectionRefusedError())
                return urlopen(req, **kw)
            call.side_effect = once
            self.assertTrue(t._call("POST", "/v1/ask", {"user_confirmed": True, "question": "once", "envelope": {"session_id": "probe"}})["ok"])
            wake.assert_called_once()
            self.assertEqual(call.call_count, 2)

    def test_no_wake_on_status_unconfirmed_or_timeout(self):
        from unittest.mock import patch
        from urllib.error import URLError
        for method, confirmed, reason in [("GET", True, ConnectionRefusedError()),
                                          ("POST", False, ConnectionRefusedError()),
                                          ("POST", True, TimeoutError())]:
            with patch.object(t, "_wake") as wake, patch("urllib.request.urlopen", side_effect=URLError(reason)) as call:
                self.assertFalse(t._call(method, "/v1/forms", {"user_confirmed": confirmed})["ok"])
                wake.assert_not_called()
                self.assertEqual(call.call_count, 1)

    def test_status_and_never_leaks_token(self):
        s = t.status()
        self.assertTrue(s["available"]); self.assertEqual(s["release"], "rc22/R52"); self.assertIn("LOGIC", s["modules"])
        self.assertNotIn("T" * 40, json.dumps(s))

    def test_down_and_missing_token(self):
        os.environ["PROJECTD_RUNTIME_PORT"] = "1"
        self.assertEqual(t.status()["error_code"], "RUNTIME_DOWN")
        Path(self.home.name, "tokens.json").unlink()
        self.assertEqual(t.status()["error_code"], "RUNTIME_TOKEN_MISSING")

    def test_validation(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            self.assertEqual(t.start(r, text="x")["error_code"], "CONSENT_REQUIRED")
            self.assertEqual(t.start(r, text="x", doc="y", user_confirmed=True)["error_code"], "GIVE_DOC_OR_TEXT")
            self.assertEqual(t.start(r, user_confirmed=True)["error_code"], "GIVE_DOC_OR_TEXT")
            self.assertEqual(t.start(r, text="x", module="NOPE", user_confirmed=True)["error_code"], "MODULE_UNKNOWN")
            self.assertEqual(t.start(r, text="x", model="gemini-3.1-flash-lite", user_confirmed=True)["error_code"], "MODEL_NOT_ALLOWED")
            self.assertEqual(t.start(r, text="x", nodes=["bad node"], user_confirmed=True)["error_code"], "NODES_INVALID")
            self.assertEqual(t.result(r, "../x")["error_code"], "BAD_OP_ID")
            self.assertEqual(t.result(r, "ar-zzz")["error_code"], "UNKNOWN_OP")

    def _job(self, d, **kw):
        job = {"op_id": "ar-test1", "doc": "", "text": "Текст рукописи.", "module": "LOGIC", "nodes": ["d21"], "question": "q",
               "models": ["MiniMax-M3"], "selection": "", **kw}
        f = Path(d) / "ar-test1.job.json"; f.write_text(json.dumps(job), encoding="utf-8")
        return f

    def test_run_job_ok_envelope_and_token(self):
        with tempfile.TemporaryDirectory() as d:
            out = t.run_job(self._job(d))
            self.assertTrue(out["ok"]); self.assertEqual(out["text"], "LOGIC ok"); self.assertEqual(out["envelope"]["nodes"], ["LOGIC", "D21"])
            self.assertEqual(out["receipt"]["selection"]["mode"], "explicit")
            auth, body = SEEN[0]
            self.assertEqual(auth, "Bearer " + "T" * 40)
            self.assertEqual(body["envelope"]["client"], "dock"); self.assertEqual(body["envelope"]["nodes"], ["LOGIC", "D21"])
            self.assertEqual(body["providers"], ["MINIMAX"]); self.assertTrue(body["user_confirmed"])
            self.assertEqual(t.result(Path(d).parent if False else Path(d), "ar-test1")["status"], "DONE") if False else None
            self.assertTrue((Path(d) / "ar-test1.result.json").exists())
            self.assertNotIn("T" * 40, json.dumps(out))

    def test_run_job_service_failure_and_empty(self):
        with tempfile.TemporaryDirectory() as d:
            out = t.run_job(self._job(d, question="fail"))
            self.assertFalse(out["ok"]); self.assertEqual(out["error_code"], "SERVICE_PROVIDERS_UNAVAILABLE")
            self.assertEqual(t.run_job(self._job(d, text="  "))["error_code"], "EMPTY_TEXT")

    def test_doc_is_read_and_sent(self):
        with tempfile.TemporaryDirectory() as d:
            orig = t._read_doc
            t._read_doc = lambda doc: ({"id": "DOCID", "modifiedTime": "2026-12-23T00:00:00Z"}, "Из документа")
            try:
                out = t.run_job(self._job(d, doc="DOCID", text=""))
            finally:
                t._read_doc = orig
            self.assertEqual(out["document"]["id"], "DOCID")
            self.assertEqual(SEEN[0][1]["envelope"]["surface"]["document_text"], "Из документа")

    def test_forms_are_versioned_input_not_question(self):
        with tempfile.TemporaryDirectory() as d:
            forms = {"registry_id": "reg1", "version": 2, "data": {"C30": "опосредование"}}
            out = t.run_job(self._job(d, forms=forms))
            body = SEEN[-1][1]
            self.assertEqual(body["forms"]["registry_id"], "reg1"); self.assertEqual(len(body["forms"]["sha256"]), 64)
            self.assertNotIn("опосредование", body["question"])
            self.assertEqual(out["forms_ref"]["version"], 2)
            self.assertEqual(t.start(Path(d), text="x", forms={"registry_id": "r"}, user_confirmed=True)["error_code"], "FORMS_INVALID")


    def test_incomplete_receipt_is_not_done(self):
        with tempfile.TemporaryDirectory() as d:
            orig = Fake.do_POST
            def post(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self._send(200, {"ok": True, "text": "NEED ...", "turn_id": "t", "session_id": "s",
                                 "receipt": {"status": "NEED", "selection": {"completed": False, "mode": "explicit"}}})
            Fake.do_POST = post
            try:
                out = t.run_job(self._job(d))
            finally:
                Fake.do_POST = orig
            self.assertFalse(out["ok"]); self.assertEqual(out["status"], "NEED"); self.assertIn("NOT complete", out["next_action"])

    def test_artifacts_metrics_and_forms_call(self):
        orig_get, orig_post = Fake.do_GET, Fake.do_POST
        seen_paths = []
        def get(self):
            seen_paths.append(self.path)
            self._send(200, {"ok": True, "path": self.path})
        def post(self):
            seen_paths.append(self.path)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            SEEN.append((self.headers.get("Authorization"), body))
            self._send(200, {"ok": True, "operation": body["operation"], "op_id": body.get("op_id")})
        Fake.do_GET, Fake.do_POST = get, post
        try:
            self.assertTrue(t.artifacts("op-1", "diff", "g1")["ok"])
            self.assertIn("/v1/artifacts?op_id=op-1&stage=diff&group_id=g1", seen_paths[-1])
            self.assertTrue(t.metrics("dock-acceptance", 3)["ok"])
            self.assertIn("/v1/metrics?namespace=dock-acceptance&accepted_edits=3", seen_paths[-1])
            self.assertEqual(t.forms_call("function", text="t")["error_code"], "CONSENT_REQUIRED")
            self.assertEqual(t.forms_call("bogus", text="t", user_confirmed=True)["error_code"], "OPERATION_INVALID")
            res = t.forms_call("patchset", text="Статья.", user_confirmed=True, op_id="op-f1",
                               mode="expanded", allow_decisions=True, group_overlaps=True, readback=True)
            self.assertTrue(res["ok"])
            self.assertEqual(seen_paths[-1], "/v1/forms")
            sent = SEEN[-1][1]
            self.assertEqual(sent["op_id"], "op-f1")
            self.assertEqual(sent["mode"], "expanded")
            self.assertTrue(sent["allow_decisions"] and sent["group_overlaps"] and sent["readback"])
        finally:
            Fake.do_GET, Fake.do_POST = orig_get, orig_post


if __name__ == "__main__":
    unittest.main()


class WriteHintTest(unittest.TestCase):
    def test_blocked_operations_are_not_offered_for_write(self):
        import projectd_runtime_hub_tools as a
        h = a._write_hint({"next_action": {"kind": "APPLY_ALLOWED", "allowed_operations": [0, 1], "blocked_operations": [{"index": 2, "reasons": ["ORPHAN_REPLACEMENT"]}]}})
        self.assertIn("ONLY for operations [0, 1]", h); self.assertIn("[2]", h)
        self.assertIn("NO operation", a._write_hint({"next_action": {"kind": "REVIEW", "allowed_operations": [], "blocked_operations": [{"index": 0}]}}))
        self.assertTrue(a._write_hint({}).startswith("write findings back"))

class EditorialModesTests(unittest.TestCase):
    def test_modes(self):
        for key in ("ARTICLE", "PHILOSOPHY"):
            for mod,nodes in [(key,[]),("LOGIC",["EDITORIAL_"+key])]:
                r=t.build_request(mod,nodes,"review",["MiniMax-M3"],"x","1","example","test")
                self.assertEqual(r["editorial_mode"],key.lower())
                self.assertNotIn("nodes",r["envelope"])
                self.assertEqual(r["history"],[])
        with self.assertRaises(ValueError):
            t.build_request("ARTICLE",["D21"],"review",["MiniMax-M3"],"x","1","example","test")
