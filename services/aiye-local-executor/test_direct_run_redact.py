"""direct_run.post() must not echo request-header secrets from upstream errors (ported from merge/mai-gate-20261024 a1713ccb, bf600ff0)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import direct_run

KEY = "mai-SECRET-0123456789abcdef"


class _Echo(BaseHTTPRequestHandler):
    body = b""

    def log_message(self, *_):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        payload = type(self).body or f"rejected auth={self.headers.get('Authorization')}".encode()
        self.send_response(401)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class RedactTests(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), _Echo)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1/chat/completions"

    def tearDown(self):
        _Echo.body = b""
        self.srv.shutdown()
        self.srv.server_close()

    def test_http_error_hides_bearer_key(self):
        with self.assertRaises(SystemExit) as cm:
            direct_run.post(self.url, {"Authorization": f"Bearer {KEY}"}, {"x": 1}, timeout=10)
        self.assertNotIn(KEY, str(cm.exception))
        self.assertIn("[REDACTED]", str(cm.exception))

    def test_key_straddling_the_cut_is_not_leaked(self):
        _Echo.body = ("x" * 590 + KEY).encode()
        with self.assertRaises(SystemExit) as cm:
            direct_run.post(self.url, {"x-api-key": KEY}, {"x": 1}, timeout=10)
        self.assertNotIn(KEY[:9], str(cm.exception))

    def test_redact_ignores_non_secret_headers(self):
        self.assertEqual(direct_run._redact("anthropic-version 2023-06-01", {"anthropic-version": "2023-06-01"}),
                         "anthropic-version 2023-06-01")


if __name__ == "__main__":
    unittest.main()
