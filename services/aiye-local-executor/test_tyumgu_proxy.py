"""The local adapter for TyumGU: streaming in, non-streaming upstream, SSE out; the gate and the token stay on this side."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
# start_default() imports aorus_llm; executor.py is what normally puts it on the path, so this
# module would otherwise only pass when some other test module happened to be imported first.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "llm_shell" / "src"))
import tyumgu_proxy as tp
import tyumgu_queue as tq


class FakeUpstream(BaseHTTPRequestHandler):
    seen: list = []
    answer: dict = {}
    status = 200
    context_check = False
    input_tokens = 0

    def log_message(self, *_):
        pass

    def do_POST(self):
        state = type(self)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        state.seen.append({"auth": self.headers.get("Authorization"), "body": body, "path": self.path})
        if state.context_check and body.get("max_tokens", 0) + state.input_tokens > 32768:
            data = (b'{"error":{"message":"This model maximum context length is 32768 tokens and your request has too many; the prompt contains at least '
                    + str(state.input_tokens).encode() + b' input tokens (parameter=input_tokens, value=' + str(state.input_tokens).encode() + b')"}}')
            self.send_response(502)                                  # the real queue API wraps an upstream 400 in a 502
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if body.get("stream"):
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"streaming is not supported through queue-api yet"}}')
            return
        data = json.dumps(state.answer).encode()
        self.send_response(state.status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        data = b'{"data":[{"id":"qwen3.8-27b-w4a16-awq"}]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.upstream = type("CaseUpstream", (FakeUpstream,), {})
        self.upstream.seen = []
        self.upstream.status = 200
        self.upstream.context_check = False
        self.upstream.input_tokens = 0
        self.upstream.answer = {"id": "x1", "model": "qwen", "choices": [{"index": 0, "message": {"role": "assistant", "content": "billing"}, "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}}
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), self.upstream)
        self.addCleanup(self.up.server_close)
        self.up_thread = threading.Thread(target=self.up.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.up_thread.start()
        self.addCleanup(self.up_thread.join)
        self.addCleanup(self.up.shutdown)
        self.gate = {"open": True}
        self.proxy = tp.serve(lambda: "SECRET-TOKEN", lambda: self.gate["open"], 0, f"http://127.0.0.1:{self.up.server_address[1]}/v1")
        self.addCleanup(self.proxy.server_close)
        self.addCleanup(self.proxy.shutdown)
        self.base = f"http://127.0.0.1:{self.proxy.server_address[1]}/v1"

    def post(self, payload):
        req = urllib.request.Request(self.base + "/chat/completions", json.dumps(payload).encode(), {"Content-Type": "application/json", "Authorization": "Bearer local"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def events(self, text):
        return [json.loads(l[6:]) for l in text.split("\n\n") if l.startswith("data: ") and l != "data: [DONE]"]

    def test_a_streaming_request_is_sent_upstream_without_streaming_and_replayed_as_sse(self):
        code, text = self.post({"model": "m", "stream": True, "stream_options": {"include_usage": True}, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(code, 200)
        self.assertFalse(self.upstream.seen[0]["body"]["stream"])
        self.assertNotIn("stream_options", self.upstream.seen[0]["body"])
        ev = self.events(text)
        self.assertEqual("".join(e["choices"][0]["delta"].get("content", "") for e in ev if e["choices"]), "billing")
        self.assertEqual([e["choices"][0]["finish_reason"] for e in ev if e["choices"]][-1], "stop")
        self.assertEqual(ev[-1]["usage"]["total_tokens"], 6)
        self.assertTrue(text.endswith("data: [DONE]\n\n"))

    def test_tool_calls_are_replayed_with_indexes(self):
        self.upstream.answer = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{\"p\":1}"}},
            {"id": "c2", "type": "function", "function": {"name": "grep", "arguments": "{\"q\":\"a\"}"}}]}, "finish_reason": "tool_calls"}]}
        _, text = self.post({"model": "m", "stream": True, "messages": []})
        calls = [e["choices"][0]["delta"]["tool_calls"][0] for e in self.events(text) if e["choices"] and e["choices"][0]["delta"].get("tool_calls")]
        self.assertEqual([(c["index"], c["id"], c["function"]["name"]) for c in calls], [(0, "c1", "read"), (1, "c2", "grep")])
        self.assertEqual([e["choices"][0]["finish_reason"] for e in self.events(text) if e["choices"]][-1], "tool_calls")

    def test_a_non_streaming_request_passes_through_and_the_token_is_added_upstream_only(self):
        code, text = self.post({"model": "m", "messages": []})
        self.assertEqual((code, json.loads(text)["choices"][0]["message"]["content"]), (200, "billing"))
        self.assertEqual(self.upstream.seen[0]["auth"], "Bearer SECRET-TOKEN")
        self.assertNotIn("SECRET-TOKEN", text)

    def test_the_output_budget_is_clamped_so_input_plus_output_fits_the_servers_context(self):
        self.post({"model": "m", "stream": True, "max_tokens": 32000, "messages": []})
        self.assertEqual(self.upstream.seen[-1]["body"]["max_tokens"], tp.MAX_OUTPUT)
        self.post({"model": "m", "messages": []})                                                  # none given: a bounded default, never the server's own
        self.assertEqual(self.upstream.seen[-1]["body"]["max_tokens"], tp.MAX_OUTPUT)
        self.post({"model": "m", "max_tokens": 100, "messages": []})                               # a smaller ask is kept
        self.assertEqual(self.upstream.seen[-1]["body"]["max_tokens"], 100)

    def test_a_context_overflow_answer_triggers_one_retry_with_a_smaller_output_budget(self):
        self.upstream.context_check, self.upstream.input_tokens = True, 30000
        code, text = self.post({"model": "m", "stream": True, "max_tokens": 32000, "messages": []})
        self.assertEqual(code, 200)
        self.assertEqual([s["body"]["max_tokens"] for s in self.upstream.seen], [tp.MAX_OUTPUT, 32768 - 30000 - tp.MARGIN])      # clamped, refused, retried smaller
        self.assertIn("billing", text)
        self.upstream.context_check = False

    def test_an_input_that_alone_fills_the_context_is_passed_on_as_the_error_it_is(self):
        self.upstream.context_check, self.upstream.input_tokens = True, 32760
        code, text = self.post({"model": "m", "max_tokens": 100, "messages": []})
        self.assertEqual(code, 502)
        self.assertEqual(len(self.upstream.seen), 1, text)                                                                    # no pointless retry
        self.upstream.context_check = False

    def test_a_closed_gate_stops_everything_before_anything_leaves(self):
        self.gate["open"] = False
        code, text = self.post({"model": "m", "stream": True, "messages": []})
        self.assertEqual(code, 503)
        self.assertIn("gate is closed", text)
        self.assertEqual(self.upstream.seen, [])

    def test_a_broker_failure_returns_json_503(self):
        def boom():
            raise RuntimeError("broker down")
        proxy = tp.serve(boom, lambda: True, 0, f"http://127.0.0.1:{self.up.server_address[1]}/v1")
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        req = urllib.request.Request(
            f"http://127.0.0.1:{proxy.server_address[1]}/v1/chat/completions",
            json.dumps({"model": "m", "messages": []}).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer local"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 503)
        body = cm.exception.read().decode("utf-8")
        self.assertIn("token unavailable", body)
        self.assertNotIn("SECRET-TOKEN", body)
        self.assertEqual(self.upstream.seen, [])

    def test_non_numeric_content_length_returns_400(self):
        import socket
        host, port = "127.0.0.1", self.proxy.server_address[1]
        payload = (
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Content-Type: application/json\r\nContent-Length: nope\r\n\r\n{}"
        ).encode()
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(payload)
            sock.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
            reply = b"".join(chunks).decode("utf-8", "replace")
        self.assertTrue(reply.startswith("HTTP/1.0 400") or reply.startswith("HTTP/1.1 400"), reply)
        self.assertIn("bad content-length", reply)

    def test_upstream_errors_are_passed_on(self):
        self.upstream.status = 429
        self.upstream.answer = {"error": {"message": "rate limit"}}
        code, text = self.post({"model": "m", "stream": True, "messages": []})
        self.assertEqual(code, 429)
        self.assertIn("rate limit", text)


class ProxyRepetitionTests(unittest.TestCase):
    def test_upstream_is_closed_when_proxy_setup_fails(self):
        resources = {}

        class FailedSetup(ProxyTests):
            def setUp(self):
                try:
                    super().setUp()
                finally:
                    resources["server"] = self.up
                    resources["thread"] = self.up_thread

        with mock.patch.object(tp, "serve", side_effect=RuntimeError("proxy startup failed")):
            result = unittest.TestResult()
            FailedSetup("test_upstream_errors_are_passed_on").run(result)

        self.assertEqual(len(result.errors), 1, result.failures)
        self.assertIn("proxy startup failed", result.errors[0][1])
        self.assertEqual(resources["server"].socket.fileno(), -1)
        self.assertFalse(resources["thread"].is_alive())

    def test_failed_context_case_does_not_contaminate_the_next_case(self):
        class InterruptedOverflow(ProxyTests):
            def runTest(self):
                state = self.up.RequestHandlerClass
                state.context_check, state.input_tokens = True, 32760
                code, _ = self.post({"model": "m", "max_tokens": 100, "messages": []})
                self.assertEqual(code, 502)
                self.fail("forced failure before context state reset")

        interrupted = unittest.TestResult()
        InterruptedOverflow().run(interrupted)
        self.assertEqual(len(interrupted.failures), 1, interrupted.errors)
        self.assertIn("forced failure before context state reset", interrupted.failures[0][1])

        following = unittest.TestResult()
        ProxyTests("test_upstream_errors_are_passed_on").run(following)
        self.assertTrue(following.wasSuccessful(), following.errors + following.failures)

    @unittest.skipUnless(os.environ.get("AIYE_STRESS") == "1", "set AIYE_STRESS=1 for repeated proxy tests")
    def test_three_regressions_repeat_30_times(self):
        names = (
            "test_an_input_that_alone_fills_the_context_is_passed_on_as_the_error_it_is",
            "test_tool_calls_are_replayed_with_indexes",
            "test_upstream_errors_are_passed_on",
        )
        for iteration in range(30):
            for name in names:
                with self.subTest(iteration=iteration + 1, test=name):
                    result = unittest.TestResult()
                    ProxyTests(name).run(result)
                    self.assertTrue(result.wasSuccessful(), result.errors + result.failures)


class SlowUpstream(BaseHTTPRequestHandler):
    """Tracks how many requests are inside do_POST at once (the number tyumgu_proxy's semaphore must bound)."""
    lock = threading.Lock()
    inflight = 0
    peak = 0
    delay = 0.1

    def log_message(self, *_):
        pass

    def do_POST(self):
        state = type(self)
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with state.lock:
            state.inflight += 1
            state.peak = max(state.peak, state.inflight)
        time.sleep(state.delay)
        with state.lock:
            state.inflight -= 1
        data = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.upstream_cls = type("CaseSlowUpstream", (SlowUpstream,), {})
        self.upstream_cls.inflight = 0
        self.upstream_cls.peak = 0
        self.upstream_cls.delay = 0.15
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), self.upstream_cls)
        self.addCleanup(self.up.server_close)
        self.up_thread = threading.Thread(target=self.up.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.up_thread.start()
        self.addCleanup(self.up_thread.join)
        self.addCleanup(self.up.shutdown)

    def start_proxy(self, max_parallel):
        proxy = tp.serve(lambda: "T", lambda: True, 0, f"http://127.0.0.1:{self.up.server_address[1]}/v1", max_parallel=max_parallel)
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        return f"http://127.0.0.1:{proxy.server_address[1]}/v1"

    def fire(self, base, n):
        results = []
        barrier = threading.Barrier(n)

        def one():
            barrier.wait(timeout=10)      # all callers reach the proxy at nearly the same instant
            req = urllib.request.Request(base + "/chat/completions", json.dumps({"model": "m", "messages": []}).encode(),
                                         {"Content-Type": "application/json", "Authorization": "Bearer local"})
            with urllib.request.urlopen(req, timeout=20) as r:
                results.append(r.status)
        threads = [threading.Thread(target=one) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        return results

    def test_default_max_parallel_of_one_serializes_upstream_calls(self):
        base = self.start_proxy(1)
        results = self.fire(base, 4)
        self.assertEqual(results, [200] * 4)
        self.assertEqual(self.upstream_cls.peak, 1)

    def test_max_parallel_bounds_concurrent_upstream_calls_below_the_caller_count(self):
        base = self.start_proxy(2)
        results = self.fire(base, 4)
        self.assertEqual(results, [200] * 4)
        self.assertGreater(self.upstream_cls.peak, 1)          # some real overlap happened...
        self.assertLessEqual(self.upstream_cls.peak, 2)        # ...but never more than max_parallel


class StartDefaultWiringTests(unittest.TestCase):
    """start_default() reads max_parallel from routing_rules.json (tyumgu_queue), honouring the kill switch."""

    def test_max_parallel_comes_from_the_queue_config_when_the_switch_is_on(self):
        with mock.patch.object(tq, "enabled", return_value=True), \
             mock.patch.object(tq, "config", return_value={"max_queued": 5, "max_parallel": 3, "stats_ttl_seconds": 10}), \
             mock.patch.object(tp, "serve") as served:
            tp.start_default(port=0)
        self.assertEqual(served.call_args.kwargs.get("max_parallel"), 3)

    def test_the_kill_switch_keeps_max_parallel_at_one(self):
        with mock.patch.object(tq, "enabled", return_value=False), \
             mock.patch.object(tq, "config", return_value={"max_queued": 5, "max_parallel": 3, "stats_ttl_seconds": 10}), \
             mock.patch.object(tp, "serve") as served:
            tp.start_default(port=0)
        self.assertEqual(served.call_args.kwargs.get("max_parallel"), 1)


if __name__ == "__main__":
    unittest.main()
