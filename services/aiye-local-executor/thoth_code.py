"""Where the hub takes Thoth's code from: the text search and related passages live in the Thoth repository.

Order: ``THOTH_SRC`` (tests, a checkout under review) -> the installed Thoth release (``current.json``, the same
code Thoth's MCP and scheduled tasks run) -> the canonical checkout. A long-lived hub process keeps the release it
started with: after a Thoth release switch restart the hub (``executor.py restart``).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

CHECKOUT = Path(r"D:\projects\thoth\repo\src")


def src() -> Path:
    explicit = os.environ.get("THOTH_SRC")
    if explicit:
        return Path(explicit)
    root = Path(os.environ.get("THOTH_INSTALL_ROOT") or r"C:\AI\llm\thoth-runtime-t6")
    try:
        release = json.loads((root / "current.json").read_text(encoding="utf-8"))["release"]
    except (OSError, ValueError, KeyError):
        return CHECKOUT
    return root / "releases" / release / "src"


def use() -> Path:
    path = src()
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    return path
