"""Timestamped access log for the remote MCP facade (replaces uvicorn's timeless `INFO: ip - "POST /mcp" 200`).

One line per HTTP request: `2026-12-21T01:46:35.123+0300 POST /mcp 200 3021ms 203.0.113.7`. Only method, path (no query string), status, duration and
the peer address are written: never headers, tokens or the body. A ConnectionReset in server.err.log can now be matched by time to a chat stop.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from typing import Any, Callable


def format_line(now: float, method: str, path: str, status: int | str, ms: float, peer: str) -> str:
    stamp = datetime.fromtimestamp(now).astimezone().strftime("%Y-%m-%dT%H:%M:%S.%f")
    millis, tz = stamp[:-3], datetime.fromtimestamp(now).astimezone().strftime("%z")
    return f"{millis}{tz} {method} {path} {status} {ms:.0f}ms {peer}"


class AccessLog:
    """ASGI middleware: logs each http request when its response ends (or the client disconnects: status 0)."""

    def __init__(self, app: Callable, write: Callable[[str], Any] | None = None):
        self.app = app
        self.write = write or (lambda line: print(line, file=sys.stdout, flush=True))

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        t0, status = time.time(), 0

        async def send_wrapper(message):
            nonlocal status
            if message.get("type") == "http.response.start":
                status = message.get("status", 0)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            client = scope.get("client")
            self.write(format_line(t0, scope.get("method", "?"), scope.get("path", "?"), status, (time.time() - t0) * 1000,
                                   client[0] if client else "-"))
