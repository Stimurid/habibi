"""Drive sources for agents that cannot load MCP servers (bug-01MAA1DCAXFH, 2026-12-20).

A job for `mai` (or any agent outside drive_tools.WIRED_AGENTS) that names a Google Doc/Sheet got NO Drive tools: the model
said it had not read the link and invented the contents. The hub now reads the named files itself before the launch
(services/drive-fetch/drive_fetch.py) and puts them into the prompt. A link that cannot be read fails the job with
SOURCE_UNAVAILABLE before inference (unless allow_missing_sources), never an ungrounded answer.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import drive_tools

FETCH = Path(__file__).resolve().parents[1] / "drive-fetch" / "drive_fetch.py"
MAX_FILES = 6
MAX_CHARS_EACH = 60000
MAX_CHARS_TOTAL = 150000
_ID = re.compile(r"(?:/d/|[?&]id=|(?<![\w/-])drive:)([A-Za-z0-9_-]{20,})")


def ids_in(*texts: str) -> list[str]:
    out: list[str] = []
    for t in texts:
        for m in _ID.finditer(t or ""):
            if m.group(1) not in out:
                out.append(m.group(1))
    return out[:MAX_FILES]


def needed(spec: dict[str, Any], prompt_text: str) -> list[str]:
    """Drive ids to prefetch for this job; empty when the agent has Drive tools of its own or Drive is switched off."""
    if spec.get("drive_tools") is False or spec.get("kind") == "organ":
        return []
    if spec.get("agent") in drive_tools.WIRED_AGENTS:
        return []
    texts = [prompt_text, str(spec.get("goal_doc") or ""), *[str(r) for r in (spec.get("goal_refs") or [])]]
    return ids_in(*texts)


def _run_fetch(file_id: str, timeout: float = 90.0) -> tuple[bool, str]:
    try:
        p = subprocess.run([sys.executable, "-I", str(FETCH), "--id", file_id, "--mime", "md"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"
    if p.returncode != 0 or not p.stdout.strip():
        return False, (p.stderr or p.stdout or f"exit {p.returncode}").strip()[:300]
    return True, p.stdout


def block(ids: list[str], fetch: Callable[[str], tuple[bool, str]] = _run_fetch) -> tuple[str, list[dict[str, Any]]]:
    """(prompt prefix, per-file report). A file that could not be read has ok=False and is named in the prefix."""
    parts: list[str] = []
    report: list[dict[str, Any]] = []
    budget = MAX_CHARS_TOTAL
    for fid in ids:
        ok, text = fetch(fid)
        if not ok:
            report.append({"id": fid, "ok": False, "error": text[:300]})
            parts.append(f"--- drive:{fid}: NOT READ ({text[:200]}) ---")
            continue
        take = text[:min(MAX_CHARS_EACH, budget)]
        budget -= len(take)
        cut = len(text) > len(take)
        report.append({"id": fid, "ok": True, "chars": len(take), "truncated": cut})
        parts.append(f"--- drive:{fid} ({len(take)} chars{', TRUNCATED' if cut else ''}) ---\n{take}")
    head = ("=== GOOGLE DRIVE SOURCES (read by the hub; you have no Drive tools) ===\n"
            "These are the linked files' contents. Answer from them; a file marked NOT READ was not read: say so, never guess it.\n")
    return head + "\n\n".join(parts) + "\n=== END GOOGLE DRIVE SOURCES ===\n\n", report
