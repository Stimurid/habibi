"""H02 C1+C2+C3 — the bound of the one-call local route is ENFORCED, not computed.

The 2026-12-13 determination (H02_BOUNDED_ROUTE_20261213.md) left three holes:

  * the meter:               provider counters were discarded, so any bound was a claim;
  * the input side:          nothing refused an oversized prompt before the call;
  * the resident exclusion:  the resident llama-server model was kept off this route
                             only by a caller-side flag in executor.py.

This regression pins the repair, deterministically and offline. It contacts no model:
`urllib.request.urlopen`, `subprocess.run` and `local_mm` are replaced by recorders.

What is asserted, and why it is a bound rather than an estimate:

1. `num_ctx` is sent, so the context window is a property of the request.
2. A prompt above the byte cap is refused with a typed error BEFORE any call is made
   -- and a byte is an upper bound on a token for every BPE tokenizer.
3. `one_call_only=True` refuses the resident backend explicitly.
4. When the provider reports more tokens than the declared bound, `bound_violation`
   returns a reason, so the caller fails the job instead of trusting the claim.
5. An unmeasured backend produces no verdict at all: nothing is inferred from silence.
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


class _Recorder:
    """Replaces urlopen; records requests and answers with a fixed payload."""

    def __init__(self, response: dict | None = None, fail: Exception | None = None):
        self.calls: list[dict] = []
        self._response = response if response is not None else {"response": "ok"}
        self._fail = fail

    def __call__(self, req, timeout=None):
        body = req.data.decode("utf-8") if req.data else ""
        self.calls.append({"url": req.full_url, "json": json.loads(body) if body else None})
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


class OneCallBoundTests(unittest.TestCase):
    def setUp(self):
        self._orig_urlopen = local_backends.urllib.request.urlopen

    def tearDown(self):
        local_backends.urllib.request.urlopen = self._orig_urlopen

    # -- C2: the input cap is a refusal, and it happens before the call -----
    def test_prompt_over_cap_is_refused_before_any_request(self):
        rec = _Recorder()
        local_backends.urllib.request.urlopen = rec
        oversized = "x" * (local_backends.ONE_CALL_INPUT_CAP_BYTES + 1)
        with self.assertRaises(local_backends.PromptOverCap) as ctx:
            local_backends.call_with_usage("phi4-mini", oversized, one_call_only=True)
        self.assertEqual(ctx.exception.prompt_bytes, len(oversized))
        self.assertEqual(ctx.exception.cap_bytes, local_backends.ONE_CALL_INPUT_CAP_BYTES)
        self.assertEqual(rec.calls, [], "a refused prompt must not reach the model")

    def test_prompt_exactly_at_the_cap_is_allowed(self):
        rec = _Recorder()
        local_backends.urllib.request.urlopen = rec
        at_cap = "x" * local_backends.ONE_CALL_INPUT_CAP_BYTES
        answer, usage = local_backends.call_with_usage("phi4-mini", at_cap, one_call_only=True)
        self.assertEqual(answer, "ok")
        self.assertEqual(len(rec.calls), 1, "the cap is inclusive, not exclusive")
        self.assertTrue(usage["bound"]["input_within_cap"])
        self.assertEqual(usage["bound"]["prompt_bytes"], local_backends.ONE_CALL_INPUT_CAP_BYTES)

    def test_the_cap_counts_bytes_and_not_characters(self):
        """A Cyrillic character is 2 UTF-8 bytes: counting characters would under-count."""
        rec = _Recorder()
        local_backends.urllib.request.urlopen = rec
        chars = local_backends.ONE_CALL_INPUT_CAP_BYTES // 2 + 1
        with self.assertRaises(local_backends.PromptOverCap):
            local_backends.call_with_usage("phi4-mini", "я" * chars, one_call_only=True)
        self.assertEqual(rec.calls, [])

    # -- C1: the meter is returned and reconciled against the bound ---------
    def test_ollama_counters_are_returned(self):
        rec = _Recorder(response={"response": "ok", "prompt_eval_count": 40, "eval_count": 12})
        local_backends.urllib.request.urlopen = rec
        _, usage = local_backends.call_with_usage("phi4-mini", "say hi", one_call_only=True)
        self.assertTrue(usage["measured"])
        self.assertEqual(usage["prompt_tokens"], 40)
        self.assertEqual(usage["completion_tokens"], 12)
        self.assertEqual(usage["total_tokens"], 52)
        self.assertEqual(usage["bound"]["total_upper_bound_tokens"], local_backends.ONE_CALL_CONTEXT_TOKENS)

    def test_a_measured_call_inside_the_bound_is_not_a_violation(self):
        rec = _Recorder(response={"response": "ok", "prompt_eval_count": 4000, "eval_count": 100})
        local_backends.urllib.request.urlopen = rec
        _, usage = local_backends.call_with_usage("phi4-mini", "say hi", one_call_only=True)
        self.assertIsNone(local_backends.bound_violation(usage))

    def test_a_measured_call_above_the_bound_is_a_violation(self):
        """If the provider ever reports more than the route may consume, the caller must fail."""
        over = local_backends.ONE_CALL_CONTEXT_TOKENS + 1
        rec = _Recorder(response={"response": "ok", "prompt_eval_count": over, "eval_count": 0})
        local_backends.urllib.request.urlopen = rec
        _, usage = local_backends.call_with_usage("phi4-mini", "say hi", one_call_only=True)
        reason = local_backends.bound_violation(usage)
        self.assertIsNotNone(reason, "consumption above the declared bound must be reported")
        self.assertIn(str(over), reason)

    def test_an_unmeasured_backend_yields_no_verdict(self):
        """Silence is not evidence: a backend that reports nothing must not 'pass' a check."""
        usage = {"measured": False, "total_tokens": None, "backend": "llama-oneshot",
                 "bound": {"total_upper_bound_tokens": local_backends.ONE_CALL_CONTEXT_TOKENS}}
        self.assertIsNone(local_backends.bound_violation(usage))

    def test_missing_counters_are_reported_as_unmeasured(self):
        rec = _Recorder(response={"response": "ok"})     # a server that omits its counters
        local_backends.urllib.request.urlopen = rec
        _, usage = local_backends.call_with_usage("phi4-mini", "say hi", one_call_only=True)
        self.assertFalse(usage["measured"])
        self.assertIsNone(usage["total_tokens"])
        self.assertTrue(usage["source"], "an unmeasured result must say why")

    # -- C3: the resident backend is refused on this route ------------------
    def test_resident_model_is_refused_on_the_one_call_route(self):
        rec = _Recorder()
        local_backends.urllib.request.urlopen = rec
        with self.assertRaises(local_backends.ResidentRouteRefused):
            local_backends.call_with_usage(local_backends.RESIDENT_MODEL, "say hi", one_call_only=True)
        self.assertEqual(rec.calls, [], "the refusal must happen before any request")

    def test_the_refusal_is_not_triggered_for_a_one_call_backend(self):
        self.assertEqual(local_backends.backend_for(local_backends.RESIDENT_MODEL), "llama-server")
        rec = _Recorder()
        local_backends.urllib.request.urlopen = rec
        local_backends.call_with_usage("phi4-mini", "say hi", one_call_only=True)
        self.assertEqual(len(rec.calls), 1)

    # -- the declared bound itself -----------------------------------------
    def test_bound_is_the_context_window_not_a_sum_of_estimates(self):
        bound = local_backends.one_call_bound(1000, 4096)
        self.assertEqual(bound["total_upper_bound_tokens"], local_backends.ONE_CALL_CONTEXT_TOKENS)
        self.assertEqual(bound["max_output_tokens"], local_backends.ONE_CALL_MAX_OUTPUT_TOKENS)
        self.assertLessEqual(bound["max_output_tokens"], bound["context_tokens"])
        self.assertIn("num_ctx", bound["derivation"])

    def test_output_cap_cannot_be_raised_above_the_pinned_value(self):
        bound = local_backends.one_call_bound(10, 999999)
        self.assertEqual(bound["max_output_tokens"], local_backends.ONE_CALL_MAX_OUTPUT_TOKENS)

    # -- the one-shot backend keeps its runtime bound ----------------------
    def test_llama_oneshot_still_pins_context_and_output_caps(self):
        seen: list[list[str]] = []
        orig_run, orig_vram, orig_lock = local_mm.subprocess.run, local_mm.free_vram_gb, local_mm.lock
        orig_lockfile = local_mm.LOCK
        local_mm.free_vram_gb = lambda: 99.0
        local_mm.lock = lambda: True
        local_mm.LOCK = HERE / ".test-local_mm-bound.lock"

        def fake_run(cmd, **kw):
            seen.append(list(cmd))
            return type("R", (), {"returncode": 0, "stdout": "answer", "stderr": ""})()

        local_mm.subprocess.run = fake_run
        try:
            answer, usage = local_backends.call_with_usage(
                "granite-40-h-tiny", "say hi",
                max_tokens=local_backends.ONE_CALL_MAX_OUTPUT_TOKENS, one_call_only=True)
        finally:
            local_mm.subprocess.run, local_mm.free_vram_gb, local_mm.lock = orig_run, orig_vram, orig_lock
            local_mm.LOCK = orig_lockfile
        self.assertEqual(answer, "answer")
        argv = seen[0]
        self.assertEqual(argv[argv.index("-c") + 1], str(local_backends.ONE_CALL_CONTEXT_TOKENS))
        self.assertEqual(argv[argv.index("-n") + 1], str(local_backends.ONE_CALL_MAX_OUTPUT_TOKENS))
        self.assertFalse(usage["measured"], "llama.cpp runs with -lv 0 and reports no split")
        self.assertIn("8192", usage["source"])


if __name__ == "__main__":
    unittest.main()
