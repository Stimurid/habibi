"""Streamable HTTP gateway on 127.0.0.1: POST /mcp/<server> (one JSON-RPC message per request).

Auth: Authorization: Bearer <token>; Host/Origin must be loopback (DNS-rebinding guard).
Replies are plain JSON, or an SSE stream when progress notifications precede the response.
GET /mcp/<server> -> 405 (no server-initiated stream); DELETE ends the session; GET /health -> state.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import uuid
from urllib.parse import urlsplit

from .mux import Client, ServerRuntime

LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


class HttpSession(Client):
    def __init__(self, server: str):
        self.id = uuid.uuid4().hex
        self.server = server
        self.queues: dict[object, asyncio.Queue] = {}   # JSON-RPC request id -> queue of messages for that POST
        self.progress: dict[object, object] = {}        # progress token (client's) -> request id

    async def send(self, msg: dict) -> None:
        if "id" in msg and "method" not in msg:
            q = self.queues.get(msg["id"])
        else:
            q = self.queues.get(self.progress.get((msg.get("params") or {}).get("progressToken")))
        if q:
            q.put_nowait(msg)  # other notifications (log, list_changed) are dropped: no GET stream offered


class Gateway:
    def __init__(self, hub, token: str, host: str = "127.0.0.1", port: int = 0):
        self.hub, self.token, self.host, self.port = hub, token, host, port
        self.sessions: dict[str, HttpSession] = {}
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._conn, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def close(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    # ---- http plumbing ---------------------------------------------------------------------------------
    async def _conn(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 30)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            h = {k.strip().lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
            body = await r.readexactly(int(h.get("content-length", 0))) if h.get("content-length") else b""
            await self._route(method, urlsplit(target).path, h, body, w)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, ValueError):
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass

    @staticmethod
    async def _reply(w, status: int, body: bytes = b"", ctype: str = "application/json", extra: dict | None = None):
        reason = {200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
                  404: "Not Found", 405: "Method Not Allowed"}.get(status, "")
        hdr = {"Content-Type": ctype, "Content-Length": str(len(body)), "Connection": "close", **(extra or {})}
        w.write(f"HTTP/1.1 {status} {reason}\r\n".encode() + "".join(f"{k}: {v}\r\n" for k, v in hdr.items()).encode()
                + b"\r\n" + body)
        await w.drain()

    def _authorized(self, h: dict) -> int:
        host = h.get("host", "").rsplit(":", 1)[0] if not h.get("host", "").endswith("]") else h["host"]
        if host not in LOCAL_HOSTS:
            return 403
        origin = h.get("origin")
        if origin and (urlsplit(origin).hostname or "") not in {"127.0.0.1", "localhost", "::1"}:
            return 403
        got = h.get("authorization", "")
        if not hmac.compare_digest(got.encode(), f"Bearer {self.token}".encode()):
            return 401
        return 0

    async def _route(self, method: str, path: str, h: dict, body: bytes, w) -> None:
        bad = self._authorized(h)
        if bad:
            return await self._reply(w, bad)
        if path == "/health" and method == "GET":
            return await self._reply(w, 200, json.dumps(self.hub.status()).encode())
        parts = path.strip("/").split("/")
        if len(parts) != 2 or parts[0] != "mcp" or parts[1] not in self.hub.runtimes:
            return await self._reply(w, 404)
        name = parts[1]
        sid = h.get("mcp-session-id")
        if method == "GET":
            return await self._reply(w, 405)
        if method == "DELETE":
            sess = self.sessions.get(sid or "")
            if not sess:
                return await self._reply(w, 404)
            await self.hub.end_session(sess)
            self.sessions.pop(sess.id, None)
            return await self._reply(w, 200)
        if method != "POST":
            return await self._reply(w, 405)
        try:
            msg = json.loads(body)
            assert isinstance(msg, dict) and msg.get("jsonrpc") == "2.0"
        except (ValueError, AssertionError):
            return await self._reply(w, 400)
        await self._post(name, sid, h, msg, w)

    async def _post(self, name: str, sid: str | None, h: dict, msg: dict, w) -> None:
        extra: dict = {}
        if msg.get("method") == "initialize":
            if sid and sid in self.sessions:
                await self.hub.end_session(self.sessions.pop(sid))
            sess = HttpSession(name)
            self.sessions[sess.id] = sess
            pid = h.get("x-mcp-owner-pid")
            ct = h.get("x-mcp-owner-ctime")
            self.hub.start_session(sess, int(pid) if pid and pid.isdigit() else None,
                                   int(ct) if ct and ct.isdigit() else None)
            extra["Mcp-Session-Id"] = sess.id
        else:
            if not sid:
                return await self._reply(w, 400)
            sess = self.sessions.get(sid)
            if not sess or sess.server != name or not self.hub.leases.heartbeat(sess.id):
                return await self._reply(w, 404)  # spec: client must re-initialize
        mid, method = msg.get("id"), msg.get("method")
        if method == "notifications/cancelled":
            q = sess.queues.get((msg.get("params") or {}).get("requestId"))
            if q:
                q.put_nowait(None)  # cancelled request gets no response: just end its HTTP exchange
        if method is None or mid is None:
            await self.hub.runtimes[name].handle(sess, msg)
            return await self._reply(w, 202, extra=extra)
        if method == "ping":
            self.hub.leases.heartbeat(sess.id)
            return await self._reply(w, 200, json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}).encode(),
                                     extra=extra)
        q: asyncio.Queue = asyncio.Queue()
        sess.queues[mid] = q
        tok = ((msg.get("params") or {}).get("_meta") or {}).get("progressToken")
        if tok is not None:
            sess.progress[tok] = mid
        try:
            await self.hub.runtimes[name].handle(sess, msg)
            first = await q.get()
            if first is None:
                return
            if "id" in first and "method" not in first:
                return await self._reply(w, 200, json.dumps(first).encode(), extra=extra)
            hdr = {"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "Connection": "close", **extra}
            w.write(b"HTTP/1.1 200 OK\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdr.items()).encode() + b"\r\n")
            m = first
            while True:
                w.write(b"event: message\ndata: " + json.dumps(m).encode() + b"\n\n")
                await w.drain()
                if "id" in m and "method" not in m:
                    break
                m = await q.get()
                if m is None:
                    break
        finally:
            sess.queues.pop(mid, None)
            if tok is not None:
                sess.progress.pop(tok, None)
