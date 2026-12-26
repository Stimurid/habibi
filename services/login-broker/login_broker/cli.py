"""Command line entry point.

    python -m login_broker open --url http://192.168.1.1/
    python -m login_broker open --url https://example.test/ --action json --action-url https://example.test/api/me
    python -m login_broker explain --url http://192.168.1.1/
    python -m login_broker store --url https://example.test/ --username admin
    python -m login_broker targets
    python -m login_broker serve          # MCP server over stdio

There is deliberately no --password option: `store` asks the
owner for the value once at a prompt, everything else reads it from Windows Credential Manager inside the process.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys

from . import credentials
from .engine import DEFAULT_MAX_CHARS, LoginBroker


def _print(payload: dict) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="login_broker", description="Universal login broker")
    sub = parser.add_subparsers(dest="command", required=True)

    open_cmd = sub.add_parser("open", help="log in and return the authorised page")
    open_cmd.add_argument("--url", required=True)
    open_cmd.add_argument("--action", default="read", choices=["read", "json", "none"])
    open_cmd.add_argument("--action-url", default=None)
    open_cmd.add_argument("--username", default=None)
    open_cmd.add_argument("--credential", default=None, help="secret:// URI of an explicit entry")
    open_cmd.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    open_cmd.add_argument("--session-out", default=None)
    open_cmd.add_argument("--profile", default=None, help="named persistent browser profile (keeps the session between calls)")
    open_cmd.add_argument("--headless", action="store_true", default=True)
    open_cmd.add_argument("--headed", dest="headless", action="store_false")

    explain_cmd = sub.add_parser("explain", help="which stored entry would be used (no secrets)")
    explain_cmd.add_argument("--url", required=True)
    explain_cmd.add_argument("--username", default=None)

    store_cmd = sub.add_parser("store", help="save a password; the owner types it once at the prompt")
    store_cmd.add_argument("--url", required=True)
    store_cmd.add_argument("--username", required=True)
    store_cmd.add_argument("--replace", action="store_true")
    store_cmd.add_argument("--hidden", action="store_true", help="do not show the password while typing")

    sub.add_parser("targets", help="list stored entry names")
    sub.add_parser("serve", help="run the MCP server over stdio")

    args = parser.parse_args(argv)

    if args.command == "open":
        report = LoginBroker(headless=args.headless).open_authenticated(
            args.url,
            action=args.action,
            action_url=args.action_url,
            username=args.username,
            credential=args.credential,
            max_chars=args.max_chars,
            session_out=args.session_out,
            profile=args.profile,
        )
        _print(report)
        return 0 if report.get("status") == "ok" else 2

    if args.command == "explain":
        _print(LoginBroker().explain_target(args.url, args.username))
        return 0

    if args.command == "store":
        host, user = credentials.host_of(args.url), args.username.strip()
        if not host or not user:
            parser.error("host and username are required")
        target = f"{credentials.SECRET_PREFIX}web/{host}.{user}"
        if credentials.exists(target) and not args.replace:
            _print({"status": "exists", "target": target, "message": "use --replace to overwrite"})
            return 2
        ask = getpass.getpass if args.hidden else input
        credentials.write(target, ask(f"Password for {user} at {host}: "), user=user)
        _print({"status": "ok", "target": target})
        return 0

    if args.command == "targets":
        names = sorted(credentials.enumerate_targets())
        _print({"count": len(names), "targets": names})
        return 0

    if args.command == "serve":
        from mcp_server import server

        server.run()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
