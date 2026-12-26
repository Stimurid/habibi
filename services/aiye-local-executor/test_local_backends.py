import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib
import json
import unittest
from unittest.mock import patch

import local_backends as lb
import local_mm
import local_torch


class BackendRoutingTests(unittest.TestCase):
    def test_every_model_resolves_to_its_own_substrate(self):
        self.assertEqual(lb.backend_for("qwen4-35b-a3b"), "llama-server")
        self.assertEqual(lb.backend_for("local/qwen4-35b-a3b"), "llama-server")      # the hub's own model id form
        self.assertEqual(lb.backend_for("qwen3-vl-2b"), "llama-oneshot")
        self.assertEqual(lb.backend_for("florence2-large"), "torch")
        self.assertEqual(lb.backend_for("phi4-mini"), "ollama")
        self.assertEqual(lb.backend_for("bge-m3"), "ollama")

    def test_a_model_no_substrate_runs_fails_at_once_with_the_reason(self):
        with self.assertRaisesRegex(lb.BackendError, "inkling2"):
            lb.backend_for("Inkling-2-Mini")
        with self.assertRaisesRegex(lb.BackendError, "not a known local model"):
            lb.backend_for("no-such-model")

    def test_no_model_is_registered_on_two_substrates(self):
        names = [lb.RESIDENT_MODEL, *local_mm.MODELS, *local_torch.M, *[n for n in lb.OLLAMA_MODELS if ":" in n]]
        self.assertEqual(len(names), len(set(names)))
        self.assertFalse(set(lb.BLOCKED) & set(names))

    def test_call_dispatches_to_the_substrate(self):
        with patch.object(local_mm, "run", return_value="mm-answer") as mm:
            self.assertEqual(lb.call("qwen3-vl-2b", "read", image="a.png", max_tokens=10), "mm-answer")
        mm.assert_called_once_with("qwen3-vl-2b", "read", "a.png", None, 10)
        with patch.object(lb, "_ollama", return_value=("ol-answer", {})) as ol:
            self.assertEqual(lb.call("phi4-mini", "hi"), "ol-answer")
        ol.assert_called_once_with("phi4-mini", "hi", 1024)
        with patch.object(lb, "_resident", return_value=("q-answer", {})) as rs:
            self.assertEqual(lb.call("local/qwen4-35b-a3b", "hi"), "q-answer")
        rs.assert_called_once()

    def test_a_substrate_refusal_becomes_a_backend_error_not_a_crash(self):
        with patch.object(local_mm, "run", side_effect=SystemExit("GPU_BUSY: 1.0 GB VRAM free")):
            with self.assertRaisesRegex(lb.BackendError, "GPU_BUSY"):
                lb.call("qwen3-vl-2b", "read", image="a.png")

    def test_an_image_to_a_text_only_backend_is_refused(self):
        with self.assertRaisesRegex(lb.BackendError, "text only"):
            lb.call("phi4-mini", "describe", image="a.png")

    def test_the_uncensored_spellings_reach_the_resident_qwen(self):
        for name in ("Qwen3.6-Uncensored", "local/qwen4-35b-a3b-uncensored", "HauhauCS",
                     "OpenUncensored-Qwen4-35B-A3B-Uncensored-IQ3_XXS", "qwen3.6-35b-a3b"):
            self.assertEqual(lb.backend_for(name), "llama-server", name)
        row = next(r for r in lb.listing() if r["model"] == lb.RESIDENT_MODEL)
        self.assertIn("Uncensored", row["why"])

    def test_the_listing_names_every_backend_and_the_blocked_model(self):
        rows = lb.listing()
        self.assertEqual({r["backend"] for r in rows}, {"llama-server", "llama-oneshot", "torch", "ollama", "BLOCKED"} | ({"file-only"} & {r["backend"] for r in rows}))
        self.assertIn("inkling-2-mini", [r["model"] for r in rows])

    def test_the_resident_call_holds_a_lease_so_the_model_survives_the_shorter_idle_window(self):
        import local_llm
        held = {"now": 0, "peak": 0}

        @contextlib.contextmanager
        def fake_lease(*args, **kwargs):
            held["now"] += 1
            held["peak"] = max(held["peak"], held["now"])
            try:
                yield
            finally:
                held["now"] -= 1

        class _Resp:
            def __init__(self, body):
                self._body = body

            def read(self):
                return json.dumps(self._body).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        body = {"usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "choices": [{"message": {"content": "answer"}}]}
        with patch.object(local_llm, "lease", fake_lease), patch.object(local_llm, "ensure_up", return_value=False), \
                patch("urllib.request.urlopen", return_value=_Resp(body)):
            answer, _usage = lb.call_with_usage("local/qwen4-35b-a3b", "hi")
        self.assertEqual(answer, "answer")
        self.assertEqual(held["peak"], 1)          # the lease is held for the whole call
        self.assertEqual(held["now"], 0)           # and released after it


if __name__ == "__main__":
    unittest.main()
