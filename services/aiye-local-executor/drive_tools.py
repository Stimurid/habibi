"""Google Drive tools for hub job agents (owner 2026-11-26).

Agent CLIs started by the hub have no Drive connector. When a job refers to Google Drive (a drive/docs link, a
drive:ID handle, the words "Google Drive"/"Гугл диск", drive_tools=true or tools=["drive"]), the hub attaches the stdio
MCP server services/drive-fetch/drive_mcp.py to the agent. It is the "drive" entry of the job tool registry
(job_tools.json); job_tools.py wires it into each CLI the same way as the other servers.

Before the launch the hub runs `drive_mcp.py --selftest`; when Drive is unusable (token missing/expired) the job fails
at once with SOURCE_UNAVAILABLE instead of an agent run that cannot read its sources (unless allow_missing_sources).
Audit jobs get the read tools only (DRIVE_MCP_READONLY=1); code jobs also see the edit tools (which answer
WRITE_TOKEN_MISSING until the owner creates the write token). drive_tools=false switches all of it off.
"""

from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

DRIVE_MCP = Path(__file__).resolve().parents[1] / "drive-fetch" / "drive_mcp.py"
SERVER = "drive"
WIRED_AGENTS = ("claude", "codex", "codex2", "cursor", "opencode", "openrouter", "tyumgu", "anthropic", "local")
OPENCODE_FAMILY = ("opencode", "openrouter", "tyumgu", "anthropic", "local")
HEALTH_TTL_OK = 300.0
HEALTH_TTL_FAIL = 30.0

MENTION = re.compile(
    r"(?:drive\.google\.com|docs\.google\.com/(?:document|spreadsheets|presentation|drawings)|(?<![\w/-])drive:[A-Za-z0-9_-]{20,}"
    r"|google[\s-]*(?:drive|docs?|sheets?|диск)|гугл[\s-]*(?:драйв|диск|док)|\bgdrive\b)", re.IGNORECASE)

NOTE = ("=== GOOGLE DRIVE ===\n"
        "You have Google Drive tools from the hub (MCP server \"drive\"): drive_search, drive_get, drive_list_folder, "
        "drive_read (Doc as Markdown, Sheet first sheet as CSV, Slides/text/PDF as text, paged by offset), drive_download "
        "(puts a file into _drive/ of your working directory; a .zip is also unpacked; use it only when you need the file itself)"
        "{edit}. Every tool takes a Drive id, drive:ID or a drive/docs link. Read the linked sources with these tools instead of "
        "saying they are unavailable; if a tool returns an error, quote it in your answer. Do not commit _drive/.\n"
        "=== END GOOGLE DRIVE ===\n\n")
EDIT_NOTE = ("; edit tools: drive_doc_replace_text, drive_doc_append_text, drive_sheet_update_values, drive_upload_file "
             "(they may answer WRITE_TOKEN_MISSING: then say what you could not change)")


def wanted(spec: dict[str, Any], prompt_text: str) -> bool:
    flag = spec.get("drive_tools")
    if flag is not None:
        return bool(flag)
    if spec.get("agent") not in WIRED_AGENTS or spec.get("kind") == "organ":
        return False
    texts = [prompt_text, str(spec.get("goal_doc") or ""), *[str(r) for r in (spec.get("goal_refs") or [])]]
    return any(MENTION.search(t or "") for t in texts)


def supported(agent: str) -> bool:
    return agent in WIRED_AGENTS


class DriveUnavailable(RuntimeError):
    """The job needs Google Drive but the hub's Drive tools cannot work (token missing/expired): the agent is not started."""


_health: dict[str, Any] = {}
_health_lock = threading.Lock()


def health(run: Callable[..., Any] = subprocess.run, timeout: float = 60.0) -> tuple[bool, str]:
    """(ok, message) from `drive_mcp.py --selftest`, cached (5 min when ok, 30 s after a failure)."""
    with _health_lock:
        now = time.time()
        if _health and now - _health["at"] < (HEALTH_TTL_OK if _health["ok"] else HEALTH_TTL_FAIL):
            return _health["ok"], _health["msg"]
        try:
            out = run([sys.executable, str(DRIVE_MCP), "--selftest"], capture_output=True, text=True,
                      encoding="utf-8", errors="replace", timeout=timeout)
            text = ((out.stdout or "") + (out.stderr or "")).strip()
            ok = out.returncode == 0 and text.startswith("OK")
            msg = "OK" if ok else (text.splitlines()[-1] if text else f"selftest exit {out.returncode}")[:300]
        except Exception as exc:  # noqa: BLE001 - timeout / python missing: Drive is unusable for this launch
            ok, msg = False, f"DRIVE_UNAVAILABLE: selftest {type(exc).__name__}"
        _health.update(at=now, ok=ok, msg=msg)
        return ok, msg


def note(mode: str) -> str:
    return NOTE.replace("{edit}", EDIT_NOTE if mode == "code" else "")
