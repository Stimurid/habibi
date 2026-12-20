"""Self-limiting read of the shared university TyumGU queue: a short-TTL cache over GET /queue/stats, and the
may_dispatch() gate built on it (see tyumgu_proxy.py for the per-connection concurrency limit this queue state
informs, via routing_rules.json `tyumgu_queue`)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tyumgu_queue as tq


class FakeStatsServer(BaseHTTPRequestHandler):
    seen: list = []
    status = 200
    body: dict = {}
    delay = 0.0

    def log_message(self, *_):
        pass

    def do_GET(self):
        state = type(self)
        state.seen.append({"path": self.path, "token": self.headers.get("X-Queue-Token")})
        if state.delay:
            time.sleep(state.delay)
        data = json.dumps(state.body).encode()
        self.send_response(state.status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class QueueStatsTests(unittest.TestCase):
    def setUp(self):
        tq.wait_refresh(0.2)
        tq._refresh_threads.clear()
        tq._refreshing.clear()
        tq._stats_cache.clear()        # the OS can reuse a just-freed ephemeral port across tests; never trust a stale cache entry for it
        self.handler = type("CaseHandler", (FakeStatsServer,), {})
        self.handler.seen = []
        self.handler.status = 200
        self.handler.body = {"queued": 0, "running": 1, "done": 10, "failed": 0, "cancelled": 0,
                              "active": 1, "total": 11, "max_in_flight": 4, "server_time": "2026-10-21T00:00:00Z"}
        self.handler.delay = 0.0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/queue/stats"
        self.key = lambda: "TOKEN"

    def warm(self, url=None, key=None, **kw):
        tq.stats(url or self.url, key or self.key, **kw)
        tq.wait_refresh()
        return tq.stats(url or self.url, key or self.key, **kw)

    def test_a_quiet_queue_reads_clean_and_allows_dispatch(self):
        s = self.warm()
        self.assertEqual((s["queued"], s["running"], s["max_in_flight"], s["unknown"]), (0, 1, 4, False))
        self.assertTrue(tq.may_dispatch(self.url, self.key))
        self.assertEqual(self.handler.seen[0]["token"], "TOKEN")

    def test_a_busy_queue_refuses_dispatch(self):
        self.handler.body["queued"] = 6
        self.warm()
        self.assertFalse(tq.may_dispatch(self.url, self.key))

    def test_queued_at_exactly_the_configured_limit_still_dispatches(self):
        self.handler.body["queued"] = 5           # the administrator's rule is queued > 5, not >=
        self.warm()
        self.assertTrue(tq.may_dispatch(self.url, self.key))

    def test_an_upstream_error_comes_back_unknown_and_never_blocks(self):
        self.handler.status, self.handler.body = 500, {"error": "boom"}
        s = self.warm(ttl=0)
        self.assertTrue(s["unknown"])
        self.assertIsNone(s["queued"])
        self.assertTrue(tq.may_dispatch(self.url, self.key))

    def test_a_slow_server_times_out_and_comes_back_unknown(self):
        self.handler.delay = 0.3
        s = self.warm(ttl=0, timeout=0.05)
        self.assertTrue(s["unknown"])

    def test_an_unreachable_host_comes_back_unknown(self):
        s = self.warm("http://127.0.0.1:1/queue/stats", ttl=0, timeout=0.5)
        self.assertTrue(s["unknown"])
        self.assertTrue(tq.may_dispatch("http://127.0.0.1:1/queue/stats", self.key))

    def test_the_cache_avoids_refetching_inside_the_ttl_and_refreshes_once_it_expires(self):
        self.warm(ttl=60)
        tq.stats(self.url, self.key, ttl=60)
        self.assertEqual(len(self.handler.seen), 1)
        tq.stats(self.url, self.key, ttl=0)
        tq.wait_refresh()
        self.assertEqual(len(self.handler.seen), 2)

    def test_the_kill_switch_restores_unconditional_dispatch_without_reading_the_queue(self):
        self.handler.body["queued"] = 999
        with mock.patch.dict(os.environ, {"AIYE_TYUMGU_QUEUE": "off"}):
            self.assertTrue(tq.may_dispatch(self.url, self.key))
        self.assertEqual(self.handler.seen, [])

    def test_the_token_header_is_sent_and_never_appears_in_the_returned_stats(self):
        s = self.warm(key=lambda: "SECRET-QUEUE-TOKEN", ttl=0)
        self.assertEqual(self.handler.seen[-1]["token"], "SECRET-QUEUE-TOKEN")
        self.assertNotIn("SECRET-QUEUE-TOKEN", json.dumps(s))

    def test_a_slow_fetch_does_not_block_the_caller(self):
        self.handler.delay = 0.4
        t0 = time.monotonic()
        s = tq.stats(self.url, self.key, ttl=0, timeout=2)
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertTrue(s["unknown"])
        tq.wait_refresh()

    def test_unknown_uses_a_longer_backoff_before_the_next_fetch(self):
        self.handler.status, self.handler.body = 500, {"error": "boom"}
        self.warm(ttl=0)
        n = len(self.handler.seen)
        tq.stats(self.url, self.key, ttl=0)
        time.sleep(0.05)
        self.assertEqual(len(self.handler.seen), n)

    def test_non_numeric_queued_fails_open(self):
        self.handler.body["queued"] = "busy"
        self.warm()
        self.assertTrue(tq.may_dispatch(self.url, self.key))


class QueueConfigTests(unittest.TestCase):
    def test_routing_rules_json_carries_the_data_driven_thresholds(self):
        cfg = json.loads(tq.ROUTING_RULES.read_text(encoding="utf-8"))["tyumgu_queue"]
        self.assertEqual(tq.config(), {"max_queued": cfg["max_queued"], "max_parallel": cfg["max_parallel"],
                                        "stats_ttl_seconds": cfg["stats_ttl_seconds"]})

    def test_an_unreadable_routing_rules_file_falls_back_to_the_builtin_defaults(self):
        missing = Path(tempfile.gettempdir()) / "definitely-missing-tyumgu-queue-config.json"
        with mock.patch.object(tq, "ROUTING_RULES", missing):
            self.assertFalse(missing.exists())
            self.assertEqual(tq.config(), dict(tq._DEFAULTS))


if __name__ == "__main__":
    unittest.main()
