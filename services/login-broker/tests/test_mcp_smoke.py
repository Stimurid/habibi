"""Smoke test: connect to the MCP server exactly as Claude Code does and call a tool."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parent.parent / "mcp_server.py"
PYTHON = sys.executable


async def main() -> int:
    params = StdioServerParameters(
        command=PYTHON,
        args=["-X", "utf8", str(SERVER)],
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            names = [tool.name for tool in listed.tools]
            print(json.dumps({"tools": names}, ensure_ascii=False))

            entries = await session.call_tool("login_credentials", {})
            text = entries.content[0].text
            print(json.dumps({"login_credentials_ok": "login_entries" in text}, ensure_ascii=False))

            result = await session.call_tool("login_open", {"url": "http://192.168.1.1/", "action": "read", "max_chars": 220})
            payload = json.loads(result.content[0].text)
            print(json.dumps({
                "login_open_status": payload.get("status"),
                "method": payload.get("method"),
                "verified": payload.get("verified"),
                "credential": (payload.get("credential") or {}).get("target"),
                "title": (payload.get("page") or {}).get("title"),
                "text_head": ((payload.get("result") or {}).get("text") or "")[:120],
            }, ensure_ascii=False))

            second = await session.call_tool("login_open", {"url": "https://api.github.com/user", "action": "json", "max_chars": 200})
            payload = json.loads(second.content[0].text)
            print(json.dumps({
                "second_target_status": payload.get("status"),
                "method": payload.get("method"),
                "verified": payload.get("verified"),
                "credential": (payload.get("credential") or {}).get("target"),
                "login": ((payload.get("result") or {}).get("json") or {}).get("login"),
            }, ensure_ascii=False))

            for target in ("http://192.168.1.1/", "https://api.github.com/user"):
                plan = json.loads((await session.call_tool("login_explain", {"url": target})).content[0].text)
                print(json.dumps({
                    "explain": target,
                    "available": plan.get("available"),
                    "credential": plan.get("credential"),
                    "username": plan.get("username"),
                    "username_source": plan.get("username_source"),
                }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
