"""H02 — deterministic fixture regression for the one-call local route.

This pins the OBSERVABLE REQUEST CONTRACT of the `local` + `local_direct` route
(the only route whose invocation shape is a single model call, no agent CLI):

  * exactly ONE model request per invocation
  * the request carries exactly one user message and NO system message
    (no hidden context injected by the adapter)
  * the output token cap is pinned (`max_tokens` / `num_predict` / `-n`)
  * a failed call is NOT retried: one attempt, then the error surfaces
  * no reasoning/thinking channel is opened on this path

No model, provider, socket or GPU is contacted: `urllib.request.urlopen` and
`subprocess.run` are replaced by local recorders, so the test is hermetic,
deterministic and offline.

KNOWN GAP, now closed for the HTTP backends and still open for the process backends:
`call_with_usage` returns the provider's own counters where the backend reports them
(ollama: `prompt_eval_count` / `eval_count`; the resident server: the `usage` object).
llama.cpp is run with `-lv 0`, so the one-shot backend still reports no split -- for it
the `-c 8192` context window is the enforced bound and the meter stays explicitly
unmeasured. A bound is therefore no longer arithmetic alone: it is refused before the
call, clamped by the runtime, and reconciled against the meter where a meter exists.
See services/aiye-local-executor/H02_BOUNDED_ROUTE_20261213.md.

H02 is READY_OFFLINE_LIVE_BLOCKED: this test contacts nothing.
"""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import local_backends  # noqa: E402
import local_mm  # noqa: E402


class _UrlopenRecorder:
    """Replaces urllib.request.urlopen and records every request that is made."""

    def __init__(self, response: dict | None = None, fail: Exception | None = None):
        self.calls: list[dict] = []
        self._response = response if response is not None else {
            "response": "ok", "prompt_eval_count": 11, "eval_count": 7}
        self._fail = fail

    def __call__(self, req, timeout=None):
        body = req.data.decode("utf-8") if req.data else ""
        self.calls.append({"url": req.full_url, "body": body,
                           "json": json.loads(body) if body else None})
        if self._fail is not None:
            raise self._fail
        payload = json.dumps(self._response).encode("utf-8")

        class _Resp(io.BytesIO):
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                self_inner.close()
                return False

        return _Resp(payload)


class LocalDirectRequestContractTests(unittest.TestCase):
    """The route contract. Every assertion here is about ONE model call."""

    def setUp(self):
        self._orig_urlopen = local_backends.urllib.request.urlopen

    def tearDown(self):
        local_backends.urllib.request.urlopen = self._orig_urlopen

    # -- ollama backend (HTTP, no agent CLI) --------------------------------
    def test_ollama_route_issues_exactly_one_request(self):
        rec = _UrlopenRecorder()
        local_backends.urllib.request.urlopen = rec
        answer = local_backends.call("phi4-mini", "say hi")
        self.assertEqual(answer, "ok")
        self.assertEqual(len(rec.calls), 1, "the route must make exactly one model request")
        call = rec.calls[0]
        self.assertEqual(call["url"], "http://127.0.0.1:11434/api/generate")
        body = call["json"]
        self.assertEqual(body["prompt"], "say hi")
        self.assertIs(body["stream"], False)
        # no hidden context: no messages array, no system role, no chat template
        for forbidden in ("messages", "system", "template"):
            self.assertNotIn(forbidden, body, f"{forbidden!r} would add hidden context")

    def test_ollama_route_pins_the_output_cap_and_deterministic_sampling(self):
        rec = _UrlopenRecorder()
        local_backends.urllib.request.urlopen = rec
        local_backends.call("phi4-mini", "say hi", max_tokens=4096)
        opts = rec.calls[0]["json"]["options"]
        self.assertEqual(opts["num_predict"], 4096, "the output token cap must be explicit")
        self.assertEqual(opts["temperature"], 0, "sampling must be deterministic")

    def test_ollama_route_does_not_retry_on_failure(self):
        rec = _UrlopenRecorder(fail=urllib.error.URLError("connection refused"))
        local_backends.urllib.request.urlopen = rec
        with self.assertRaises(local_backends.BackendError):
            local_backends.call("phi4-mini", "say hi")
        self.assertEqual(len(rec.calls), 1, "a failed call must not be retried")

    # -- llama-oneshot backend (one process per call) -----------------------
    def test_llama_oneshot_route_issues_exactly_one_process(self):
        seen: list[list[str]] = []
        orig_run, orig_vram, orig_lock = local_mm.subprocess.run, local_mm.free_vram_gb, local_mm.lock
        orig_lockfile = local_mm.LOCK
        local_mm.free_vram_gb = lambda: 99.0
        local_mm.lock = lambda: True
        local_mm.LOCK = HERE / ".test-local_mm.lock"

        def fake_run(cmd, **kw):
            seen.append(list(cmd))
            return type("R", (), {"returncode": 0, "stdout": "answer", "stderr": ""})()

        local_mm.subprocess.run = fake_run
        try:
            answer = local_backends.call("granite-40-h-tiny", "say hi", max_tokens=4096)
        finally:
            local_mm.subprocess.run, local_mm.free_vram_gb, local_mm.lock = orig_run, orig_vram, orig_lock
            local_mm.LOCK = orig_lockfile
        self.assertEqual(answer, "answer")
        self.assertEqual(len(seen), 1, "the route must start exactly one process")
        argv = seen[0]
        self.assertIn("-n", argv)
        self.assertEqual(argv[argv.index("-n") + 1], "4096", "the output token cap must be explicit")
        self.assertIn("-c", argv)
        self.assertEqual(argv[argv.index("-c") + 1], "8192", "the context window is a hard input bound")
        self.assertIn("--temp", argv)
        self.assertEqual(argv[argv.index("--temp") + 1], "0")
        self.assertEqual(argv[argv.index("-p") + 1], "say hi")

    def test_llama_oneshot_route_does_not_retry_on_failure(self):
        orig_run, orig_vram, orig_lock = local_mm.subprocess.run, local_mm.free_vram_gb, local_mm.lock
        orig_lockfile = local_mm.LOCK
        local_mm.free_vram_gb = lambda: 99.0
        local_mm.lock = lambda: True
        # keep the cleanup `LOCK.unlink()` away from the live executor lock file
        local_mm.LOCK = HERE / ".test-local_mm.lock"
        calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            raise OSError("boom")

        local_mm.subprocess.run = fake_run
        try:
            with self.assertRaises((local_backends.BackendError, OSError)):
                local_backends.call("granite-40-h-tiny", "say hi")
        finally:
            local_mm.subprocess.run, local_mm.free_vram_gb = orig_run, orig_vram
            local_mm.lock, local_mm.LOCK = orig_lock, orig_lockfile
        self.assertEqual(len(calls), 1, "a failed call must not be retried")

    # -- the meter (closed by H02 C1) ---------------------------------------
    def test_provider_usage_is_captured(self):
        """The provider's counters are returned with the answer instead of discarded.

        Ollama reports `prompt_eval_count` / `eval_count` in the same response the
        adapter already reads; `call_with_usage` returns them, and `call` still
        answers with text only for callers that do not need the meter.
        """
        rec = _UrlopenRecorder(response={"response": "ok", "prompt_eval_count": 11, "eval_count": 7})
        local_backends.urllib.request.urlopen = rec
        answer, usage = local_backends.call_with_usage("phi4-mini", "say hi")
        self.assertEqual(answer, "ok")
        self.assertEqual(usage["prompt_tokens"], 11)
        self.assertEqual(usage["completion_tokens"], 7)
        self.assertEqual(usage["total_tokens"], 18)
        self.assertTrue(usage["measured"])
        self.assertEqual(usage["backend"], "ollama")
        self.assertIsInstance(local_backends.call("phi4-mini", "say hi"), str,
                              "call() keeps its text-only contract for existing callers")
        body = rec.calls[0]["json"]
        self.assertIs(body["stream"], False,
                      "streaming must stay off: a streamed answer hides the per-request accounting")

    def test_ollama_request_pins_the_context_window(self):
        """The context window must be a property of the request, not a server default.

        It is the actual upper bound of one invocation, so it is sent explicitly.
        """
        rec = _UrlopenRecorder()
        local_backends.urllib.request.urlopen = rec
        local_backends.call("phi4-mini", "say hi")
        opts = rec.calls[0]["json"]["options"]
        self.assertEqual(opts["num_ctx"], local_backends.ONE_CALL_CONTEXT_TOKENS)

    def test_local_direct_is_not_reachable_for_the_resident_model(self):
        """The resident llama-server model keeps the opencode AGENT path.

        That path is NOT a single call (opencode adds a session-title request
        and a summary request and carries its own tool schemas), so it can
        never be bounded the way the one-shot backends are. It must therefore
        never be claimed as a bounded route.
        """
        self.assertEqual(local_backends.backend_for(local_backends.RESIDENT_MODEL), "llama-server")
        for model in ("phi4-mini", "granite-40-h-tiny"):
            self.assertNotEqual(local_backends.backend_for(model), "llama-server")


if __name__ == "__main__":
    unittest.main()
