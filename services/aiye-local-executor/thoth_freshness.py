"""Panel feed: how current the Thoth catalog is against each Nisaba archive.

Thoth's follower (task ThothChatGPTFollow, ``thoth.chatgpt_follow``) rewrites
``<library>/_status/chatgpt_freshness.json`` every minute.  The panel only
reads that file; it never touches Thoth, the archives or any token.
Read-only, never raises: a missing/garbled file is state NEVER_RAN / UNREADABLE.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LIBRARY = Path(os.environ.get("THOTH_LIBRARY") or r"D:\Archive\Thoth\library")
FILE = "_status/chatgpt_freshness.json"
STALE_AFTER_S = 600  # the follower runs every minute; ten silent minutes is a fault
ACCOUNTS = {"gpt-primary": "primary", "gpt-second": "secondary"}  # Thoth id -> panel id


def _epoch(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def status(library: Path | None = None, now: float | None = None) -> dict[str, Any]:
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    path = Path(library or LIBRARY) / FILE
    out: dict[str, Any] = {"at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                           "state": "NEVER_RAN", "accounts": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return out
    except (OSError, ValueError):
        out["state"] = "UNREADABLE"
        return out
    checked = _epoch(doc.get("checked_utc"))
    stale = checked is None or now - checked > STALE_AFTER_S
    out["checked_utc"] = doc.get("checked_utc")
    out["last_error"] = doc.get("last_error")
    behind_any = False
    for acc in doc.get("accounts") or []:
        panel_id = ACCOUNTS.get(str(acc.get("account_id")))
        if not panel_id:
            continue
        behind = int(acc.get("lag_conversations") or 0)
        behind_any = behind_any or behind > 0
        state = "STALE" if stale else ("BEHIND" if behind else "CURRENT")
        if not acc.get("archive_present", True):
            state = "NO_ARCHIVE"
        out["accounts"][panel_id] = {
            "state": state,
            "lag_conversations": behind,
            "lag_seconds": int(acc.get("lag_seconds") or 0),
            "listed": acc.get("listed"),
            "indexed": acc.get("indexed"),
            "catalog_synced_utc": acc.get("catalog_synced_utc"),
            "source_snapshot_utc": acc.get("source_snapshot_utc"),
            "checked_utc": doc.get("checked_utc"),
        }
    out["state"] = "STALE" if stale else ("BEHIND" if behind_any else "CURRENT")
    return out
