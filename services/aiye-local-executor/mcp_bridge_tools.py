"""Bridge from the remote facade to the stdio MCP servers registered in OpenClaw (owner 2026-11-14: expose what already exists on AORUS).

Only a fixed allow-list of servers and tools is reachable; the server command comes from ~/.openclaw/openclaw.json, never from the caller.
Each call starts the server, runs one tool, stops it (the facade already runs every call in a fresh process).
Left out on purpose: tools that write to Drive/Proteus/Archivarius, hestia-cua (computer use), hestia-ops, indago-port; plaud is disabled in OpenClaw.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

CONFIG = Path.home() / ".openclaw" / "openclaw.json"
TIMEOUT = 95

_PAPER_SEARCH = ["search_papers", "search_arxiv", "search_pubmed", "search_biorxiv", "search_medrxiv", "search_google_scholar", "search_iacr",
                 "search_semantic", "search_crossref", "get_crossref_paper_by_doi", "search_openalex", "search_pmc", "search_core",
                 "search_europepmc", "search_dblp", "search_doaj", "search_base", "search_zenodo", "search_hal", "search_ssrn",
                 "search_citeseerx", "search_openaire", "search_unpaywall",
                 "read_arxiv_paper", "read_pubmed_paper", "read_biorxiv_paper", "read_medrxiv_paper", "read_iacr_paper", "read_semantic_paper"]

ALLOWED: dict[str, list[str]] = {
    "drive-fetch": ["drive_fetch_meta", "drive_fetch_body"],
    "proteus": ["proteus_resolve", "proteus_mount", "proteus_route", "proteus_list_candidates"],
    "archivarius": ["archivarius_graph_tool", "archivarius_claims_current_tool"],
    "hestia-corpus": ["corpus_list_sources", "corpus_search", "corpus_get", "chats_list", "chats_search", "chats_get", "chats_summary"],
    "hestia-formation-resolver": ["list_known_formations", "get_authority_source", "resolve_formation"],
    "paper-search": _PAPER_SEARCH,
    "scihub": ["search_scihub_by_doi", "search_scihub_by_title", "search_scihub_by_keyword", "download_scihub_pdf", "get_paper_metadata"],
}


def _attr(obj: Any, *names: str) -> Any:
    for n in names:
        if getattr(obj, n, None) is not None:
            return getattr(obj, n)
    return None


def _server(name: str) -> dict[str, Any]:
    return json.loads(CONFIG.read_text(encoding="utf-8-sig"))["mcp"]["servers"][name]


async def _run(server: str, tool: str | None, arguments: dict[str, Any]) -> dict[str, Any]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    c = _server(server)
    params = StdioServerParameters(command=c["command"], args=[str(a) for a in c.get("args", [])],
                                   env={**os.environ, **(c.get("env") or {}), "PYTHONUTF8": "1"})
    async with asyncio.timeout(TIMEOUT):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                if tool is None:
                    listed = await session.list_tools()
                    allowed = set(ALLOWED[server])
                    return {"ok": True, "server": server,
                            "tools": [{"name": t.name, "description": (t.description or "")[:300], "input_schema": _attr(t, "input_schema", "inputSchema")}
                                      for t in listed.tools if t.name in allowed]}
                res = await session.call_tool(tool, arguments)
                text = "\n".join(getattr(p, "text", "") for p in res.content if getattr(p, "text", None))
                out: dict[str, Any] = {"ok": not _attr(res, "is_error", "isError"), "server": server, "tool": tool}
                structured = _attr(res, "structured_content", "structuredContent")
                if structured:
                    out["result"] = structured
                else:
                    try:
                        out["result"] = json.loads(text)
                    except ValueError:
                        out["result"] = text
                return out


def servers() -> dict[str, Any]:
    return {"ok": True, "servers": {k: v for k, v in ALLOWED.items()},
            "hint": "executor_mcp_tools(server) shows each tool's parameters; executor_mcp_call(server, tool, arguments) runs one"}


def tools(server: str) -> dict[str, Any]:
    if server not in ALLOWED:
        return {"ok": False, "error": "server_not_allowed", "allowed": list(ALLOWED)}
    return _guard(server, None, {})


def call(server: str, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if server not in ALLOWED:
        return {"ok": False, "error": "server_not_allowed", "allowed": list(ALLOWED)}
    if tool not in ALLOWED[server]:
        return {"ok": False, "error": "tool_not_allowed", "allowed": ALLOWED[server]}
    if arguments is not None and not isinstance(arguments, dict):
        return {"ok": False, "error": "arguments_must_be_object"}
    return _guard(server, tool, arguments or {})


def _guard(server: str, tool: str | None, arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        return asyncio.run(_run(server, tool, arguments))
    except TimeoutError:
        return {"ok": False, "error": f"mcp_call_timeout_{TIMEOUT}s", "server": server, "tool": tool}
    except BaseException as exc:  # noqa: BLE001 - ExceptionGroup from the stdio client carries the real cause
        cause = exc
        while getattr(cause, "exceptions", None):
            cause = cause.exceptions[0]
        return {"ok": False, "error": f"{type(cause).__name__}: {str(cause)[:300]}", "server": server, "tool": tool}
