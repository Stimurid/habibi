"""Local adapter between the opencode agent and the university's queue API (TyumGU Qwen).

Found 2026-10-13: the queue API answers `streaming is not supported through queue-api yet`, and opencode always streams. This 127.0.0.1-only proxy accepts the
streaming request, sends it upstream WITHOUT streaming, and replays the complete answer as a normal OpenAI server-sent-events stream (text, tool calls with
indexes, finish reason, usage, [DONE]). Side effects that are the point of putting it here:
  - the bearer token lives only in this process (read from the Proteus broker per request, never put into an agent's environment or configuration);
  - every request checks the owner's gate: closed gate = HTTP 503, nothing leaves the machine;
  - the job's agent talks to http://127.0.0.1:PORT/v1 with a dummy key.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

PORT = int(os.environ.get("AIYE_TYUMGU_PROXY_PORT", "8791"))
CONTEXT = 32768           # the university's Qwen answers HTTP 400 when input + max output tokens exceed this
MAX_OUTPUT = 4096         # opencode asks for 32000 output tokens by default: that alone breaks the limit; its own prompt is already ~24k tokens
MARGIN = 256              # the server counts the input as 'at least N' and the real count can be a little higher
import tyumgu_endpoint  # noqa: E402  (direct URL or the RU-exit proxy on the VM, see tyumgu_endpoint.py)
UPSTREAM = tyumgu_endpoint.base_url()
TIMEOUT = 900
MAX_PARALLEL = 1          # overridden by start_default() from routing_rules.json tyumgu_queue.max_parallel (AIYE_TYUMGU_QUEUE=off keeps this at 1)


def sse_events(answer: dict[str, Any], include_usage: bool) -> list[bytes]:
    """The complete (non-streamed) chat completion as OpenAI stream chunks."""
    choice = (answer.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    base = {"id": answer.get("id") or "chatcmpl-" + uuid.uuid4().hex[:12], "object": "chat.completion.chunk",
            "created": answer.get("created") or int(time.time()), "model": answer.get("model") or ""}

    def chunk(delta: dict[str, Any], finish: Any = None, usage: Any = None, choices: bool = True) -> bytes:
        body = {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}] if choices else []}
        if usage is not None:
            body["usage"] = usage
        return b"data: " + json.dumps(body, ensure_ascii=False).encode("utf-8") + b"\n\n"

    out = [chunk({"role": "assistant", "content": ""})]
    for key in ("reasoning_content", "reasoning"):
        if msg.get(key):
            out.append(chunk({key: msg[key]}))
    if msg.get("content"):
        out.append(chunk({"content": msg["content"]}))
    for i, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        out.append(chunk({"tool_calls": [{"index": i, "id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                                          "function": {"name": fn.get("name", ""), "arguments": fn.get("arguments") or "{}"}}]}))
    out.append(chunk({}, finish=choice.get("finish_reason") or ("tool_calls" if msg.get("tool_calls") else "stop")))
    if include_usage and answer.get("usage"):
        out.append(chunk({}, usage=answer["usage"], choices=False))
    out.append(b"data: [DONE]\n\n")
    return out


def make_handler(get_key: Callable[[], str], gate_open: Callable[[], bool], upstream: str = UPSTREAM, max_parallel: int = MAX_PARALLEL):
    sem = threading.Semaphore(max(1, max_parallel))   # bounds concurrent upstream calls regardless of how many callers hold a connection open

    class H(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            pass

        def _send(self, code: int, body: bytes, kind: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _forward(self, path: str, data: bytes | None) -> tuple[int, bytes]:
            try:
                token = get_key()
            except Exception as e:
                return 503, json.dumps({"error": {"message": f"token unavailable: {type(e).__name__}"}}).encode()
            req = urllib.request.Request(upstream + path, data, {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                                         method="POST" if data is not None else "GET")
            with sem:
                try:
                    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                        return r.status, r.read()
                except urllib.error.HTTPError as e:
                    return e.code, e.read()
                except Exception as e:  # noqa: BLE001
                    return 502, json.dumps({"error": {"message": f"upstream unreachable: {type(e).__name__}: {str(e)[:150]}"}}).encode()

        def _gate(self) -> bool:
            if not gate_open():
                self._send(503, json.dumps({"error": {"message": "the owner's TyumGU gate is closed"}}).encode())
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path.endswith("/models") and self._gate():
                code, body = self._forward("/models", None)
                self._send(code, body)
            elif not path.endswith("/models"):
                self._send(404, b"{}")

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                self._send(400, b'{"error":{"message":"bad content-length"}}')
                return
            raw = self.rfile.read(min(max(length, 0), 8_000_000))
            if not self.path.split("?")[0].endswith("/chat/completions"):
                self._send(404, b"{}")
                return
            if not self._gate():
                return
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                self._send(400, b'{"error":{"message":"bad json"}}')
                return
            stream = bool(body.pop("stream", False))
            include_usage = bool((body.pop("stream_options", None) or {}).get("include_usage"))
            body["stream"] = False
            for key in ("max_tokens", "max_completion_tokens"):
                if isinstance(body.get(key), int):
                    body[key] = min(body[key], MAX_OUTPUT)
            if "max_tokens" not in body and "max_completion_tokens" not in body:
                body["max_tokens"] = MAX_OUTPUT
            code, answer = self._forward("/chat/completions", json.dumps(body).encode("utf-8"))
            for _attempt in range(3):         # the queue API wraps upstream errors (an upstream 400 may arrive as 502): on a context overflow shrink the output budget
                if code < 400:
                    break
                m = re.search(r"input_tokens, value=(\d+)", answer.decode("utf-8", "replace"))
                room = CONTEXT - int(m.group(1)) - MARGIN * (_attempt + 1) if m else 0
                if room < 64:
                    break
                body["max_tokens"] = min(body.get("max_tokens", MAX_OUTPUT), room)
                body.pop("max_completion_tokens", None)
                code, answer = self._forward("/chat/completions", json.dumps(body).encode("utf-8"))
            if code != 200 or not stream:
                self._send(code, answer)
                return
            try:
                events = sse_events(json.loads(answer), include_usage)
            except ValueError:
                self._send(502, b'{"error":{"message":"upstream answer is not json"}}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            for e in events:
                self.wfile.write(e)
            self.wfile.flush()
            self.close_connection = True
    return H


def serve(get_key: Callable[[], str], gate_open: Callable[[], bool], port: int = PORT, upstream: str = UPSTREAM,
          max_parallel: int = MAX_PARALLEL) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(get_key, gate_open, upstream, max_parallel))
    threading.Thread(target=server.serve_forever, name="tyumgu-proxy", daemon=True).start()
    return server


def start_default(port: int = PORT) -> ThreadingHTTPServer | None:
    """Started by the supervisor: key from the Proteus broker (cached for a minute), gate from aorus_llm.gates.
    max_parallel comes from routing_rules.json tyumgu_queue (AIYE_TYUMGU_QUEUE=off keeps it at 1, today's behaviour)."""
    from aorus_llm import gates, secrets
    import tyumgu_queue
    cache: dict[str, Any] = {"at": 0.0, "key": ""}

    def key() -> str:
        if time.time() - cache["at"] > 60 or not cache["key"]:
            cache.update(at=time.time(), key=secrets.resolve("secret://llm/tyumgu/queue-token"))
        return cache["key"]
    max_parallel = max(1, tyumgu_queue.config()["max_parallel"]) if tyumgu_queue.enabled() else 1
    try:
        return serve(key, lambda: gates.is_open("tyumgu"), port, max_parallel=max_parallel)
    except OSError:
        return None                       # the port is taken (another supervisor): the existing proxy keeps serving
