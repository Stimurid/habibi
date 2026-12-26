"""Start the MCP server the way Claude Code does, list the tools, optionally log in to URLs.

    python -X utf8 tests/test_mcp_smoke.py [url ...]
"""

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parent.parent / "mcp_server.py"


async def main(urls: list[str]) -> int:
    params = StdioServerParameters(command=sys.executable, args=["-X", "utf8", str(SERVER)], env=dict(os.environ))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        names = sorted(tool.name for tool in (await session.list_tools()).tools)
        print(json.dumps({"tools": names}))
        for url in urls:
            reply = json.loads((await session.call_tool("login_open", {"url": url, "max_chars": 500})).content[0].text)
            print(json.dumps({key: reply.get(key) for key in ("status", "method", "verified", "message")}, ensure_ascii=False))
    return 0 if names == ["login_credentials", "login_explain", "login_open"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
