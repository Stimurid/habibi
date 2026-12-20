"""Thin client for the Ozon MCP service (streamable HTTP).

The hub cannot speak MCP to Ozon in-process: the service lives in its own stack
(C:\\Users\\<user>\\ozon-mcp-stack) and the `mcp` package it needs is installed in that
stack's venv only. So this script IS the client. The hub runs it as a short-lived
subprocess with the stack's python - one fresh session per call - and reads a single
JSON document from stdout:

    python ozon_mcp_client.py --tool session_status
    python ozon_mcp_client.py --tool search --arguments '{"query": "coffee"}'

stdout (one ASCII-safe JSON document):
    {"ok": true,  "tool": "...", "data": <parsed JSON or null>, "texts": [...]}
    {"ok": false, "error": "ozon_service_down|ozon_service_timeout|ozon_tool_error|ozon_client_error",
     "message": "..."}

Exit code is 0 when ok and 2 otherwise. The client never starts or restarts the
service: a refused connection is reported as ozon_service_down and nothing else.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

DEFAULT_URL = "http://127.0.0.1:8084/mcp"
DEFAULT_TIMEOUT = 60.0


def _emit(payload: dict) -> None:
    """One JSON document on stdout, ASCII-safe (Windows consoles may be cp1251)."""
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, default=str))
    sys.stdout.flush()


def _parse(text: str):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _leaf(exc: BaseException) -> BaseException:
    """The most specific exception inside a (possibly nested) exception group."""
    current = exc
    while True:
        children = getattr(current, "exceptions", None)
        if not children:
            return current
        current = children[-1]


def _classify(exc: BaseException) -> str:
    """Name the failure the way the hub reports it."""
    leaf = _leaf(exc)
    name = type(leaf).__name__.lower()
    text = str(leaf).lower()
    if "timeout" in name or isinstance(leaf, (asyncio.TimeoutError, TimeoutError)):
        return "ozon_service_timeout"
    if "connect" in name or "connection refused" in text or "all connection attempts failed" in text:
        return "ozon_service_down"
    return "ozon_client_error"


async def _call(url: str, tool: str, arguments: dict) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async with streamablehttp_client(url) as (read, write, _session_id):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)
    texts = [getattr(block, "text", "") for block in (result.content or [])
             if getattr(block, "type", "") == "text"]
    data = None
    for text in texts:
        parsed = _parse(text)
        if parsed is not None:
            data = parsed
            break
    payload = {"ok": not result.isError, "tool": tool, "data": data, "texts": texts}
    if result.isError:
        payload["error"] = "ozon_tool_error"
        payload["message"] = "\n".join(texts)[:500] or "the Ozon tool reported an error"
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="one MCP tool call against the Ozon service")
    parser.add_argument("--tool", required=True)
    parser.add_argument("--arguments", default="{}")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(argv)

    try:
        arguments = json.loads(args.arguments or "{}")
        if not isinstance(arguments, dict):
            raise ValueError("arguments must be a JSON object")
    except ValueError as exc:
        _emit({"ok": False, "error": "ozon_client_error", "message": str(exc)})
        return 2

    try:
        payload = asyncio.run(asyncio.wait_for(_call(args.url, args.tool, arguments),
                                               timeout=args.timeout))
    except Exception as exc:  # noqa: BLE001 - the client reports, it never crashes the hub
        leaf = _leaf(exc)
        _emit({"ok": False, "error": _classify(exc),
               "message": f"{type(leaf).__name__}: {leaf}"[:500]})
        return 2
    _emit(payload)
    return 0 if payload.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
