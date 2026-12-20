"""MCP entry point for the universal login broker.

Run over stdio:

    C:\\Users\\<user>\\AppData\\Local\\Programs\\Python\\Python314\\python.exe -X utf8 \
        C:\\projects\\aorus-ecosystem-live\\services\\login-broker\\mcp_server.py

Nothing is printed to stdout except the MCP protocol: logs go to stderr and to
%LOCALAPPDATA%\\login-broker\\logs\\broker.jsonl. Credential values never leave
the process; tools return entry names and results only.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from login_broker import credentials
from login_broker.engine import LoginBroker

server = MCPServer(
    "login_broker",
    instructions=(
        "Universal login broker. Passwords live in Windows Credential Manager; this server logs in "
        "for the agent and returns the authorised page or the requested read. Never ask the owner "
        "for a password and never paste one into the conversation."
    ),
)

_LOGIN_DOC = """Log in to any web target and return the authorised result.

Use it whenever a page, panel or web UI asks for a password and the owner said
"залогинься", "войди", "log in", "зайди в панель" or simply expects the task to
continue behind a login. Works for the same generic code with a router panel, a
TV web interface, a self-hosted app or a public site: the form, the HTTP auth
challenge and the token header are detected automatically.

The password is read from Windows Credential Manager inside this process. It is
never returned, never logged, and must never be requested from the owner.

Returns status:
  ok                   - logged in, verified, `result` holds the requested read
  human_step_required  - the site wants a one-time code or a captcha; `message`
                         says exactly what the owner must do. Stop and ask.
  no_credentials       - no stored entry for this host; `message` contains the
                         exact cmdkey line the owner runs once
  login_rejected       - stored entry exists but the server refused it
  login_not_confirmed  - form submitted, login not proven
"""


@server.tool(
    description=_LOGIN_DOC,
    annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True),
)
async def login_open(
    url: str,
    action: str = "read",
    action_url: str = "",
    username: str = "",
    credential: str = "",
    max_chars: int = 6000,
    profile: str = "",
) -> dict:
    """Log in to `url` and return the authorised page.

    Args:
        url: page or panel address, e.g. "http://192.168.1.1/" or "https://example.test/admin".
        action: "read" for readable text, "json" for a JSON endpoint, "none" to only log in.
        action_url: page to read after login (defaults to `url`).
        username: only when the owner named the account; otherwise the broker derives it.
        credential: optional "secret://web/<host>.<user>" to force one stored entry.
        max_chars: cap for returned text.
        profile: name of a persistent browser profile (e.g. "google", "facebook"). The session
            stays in it between calls, so a later call is already logged in and needs no
            password (status ok, method "session"). Leave empty for a throw-away browser.
    """
    broker = LoginBroker(headless=True)
    return await asyncio.to_thread(
        broker.open_authenticated,
        url,
        action=action or "read",
        action_url=action_url or None,
        username=username or None,
        credential=credential or None,
        max_chars=max(500, min(int(max_chars or 6000), 40000)),
        profile=profile or None,
    )


@server.tool(
    description=(
        "List the login entries available in Windows Credential Manager by name only "
        "(no values). Use it when you need to know whether a target can be logged into at all, "
        "or which entry name the owner should create."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
async def login_credentials() -> dict:
    """Names of stored credential entries and the hosts they cover."""
    names = await asyncio.to_thread(credentials.enumerate_targets)
    login_like = [n for n in names if n.lower().startswith(("proteus/secret/", "git:", "gh:"))]
    return {
        "count": len(names),
        "login_entries": sorted(login_like),
        "note": "Values are not exposed. Naming rule: Proteus/secret/web/<host>.<user>",
    }


@server.tool(
    description=(
        "Explain which stored entry the broker would use for a URL and which login shape it expects, "
        "without performing a login and without exposing the secret. It resolves the account the same "
        "way login_open does (including the user name the login page pre-fills). Use it to diagnose "
        "'no_credentials' answers."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
)
async def login_explain(url: str, username: str = "") -> dict:
    """Which entry matches `url`, plus the naming rule reminder."""
    plan = await asyncio.to_thread(lambda: LoginBroker().explain_target(url, username or None))
    plan["naming_rule"] = (
        "cmdkey /generic:\"Proteus/secret/web/<host>.<user>\" /user:proteus /pass:<password>"
    )
    return plan


if __name__ == "__main__":
    server.run()
