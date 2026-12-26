"""The facade access log carries time (seconds+ms), method, path, status, duration and peer, and nothing from headers or the query string."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import asyncio
import re
import unittest

from access_log import AccessLog

LINE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d{4} POST /mcp 200 \d+ms 1\.2\.3\.4$")


class AccessLogFormat(unittest.TestCase):
    def _run(self, app, scope):
        lines: list[str] = []
        sent: list = []

        async def send(m):
            sent.append(m)

        async def go():
            await AccessLog(app, lines.append)(scope, None, send)
        return lines, go

    def test_line_format_without_secrets(self):
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})
        scope = {"type": "http", "method": "POST", "path": "/mcp", "query_string": b"token=SECRET", "client": ("1.2.3.4", 5),
                 "headers": [(b"authorization", b"Bearer SECRET")]}
        lines, go = self._run(app, scope)
        asyncio.run(go())
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], LINE)
        self.assertNotIn("SECRET", lines[0])

    def test_failed_request_still_logged_with_status_zero(self):
        async def app(scope, receive, send):
            raise ConnectionResetError()
        lines, go = self._run(app, {"type": "http", "method": "POST", "path": "/mcp", "client": ("1.2.3.4", 5)})
        with self.assertRaises(ConnectionResetError):
            asyncio.run(go())
        self.assertIn(" POST /mcp 0 ", lines[0])


if __name__ == "__main__":
    unittest.main()
