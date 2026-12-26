"""Hub route "Code search": find a function or operation by meaning in any of the owner's git repositories.

Read-only over the index in D:\\AI\\code-search (built by services/code-search, refreshed by the AIYE-CodeSearch-Sync task).
Reached through the existing hub_catalog/hub_call facade as executor_code_search / executor_code_get / executor_code_status.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_PKG = Path(__file__).resolve().parents[1] / "code-search"
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

MAX_HITS = 20
MAX_CHARS = 12000


def _core():
    from code_search import core  # lazy: a missing index must not break the whole hub catalog
    return core


def code_search(query: str, repo: str = "", limit: int = 8, mode: str = "hybrid",
                also: list[str] | None = None) -> dict[str, Any]:
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        return {"ok": False, "error": "query must be a non-empty string of at most 500 characters"}
    if mode not in ("exact", "semantic", "hybrid"):
        mode = "hybrid"
    try:
        return {"ok": True, **_core().search(query, repo, max(1, min(int(limit), MAX_HITS)), mode,
                                     also=[str(a)[:500] for a in (also or [])])}
    except Exception as e:  # noqa: BLE001 - e.g. the index is not built yet
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def code_get(chunk_id: int, context: int = 0, max_chars: int = MAX_CHARS) -> dict[str, Any]:
    try:
        return _core().get(int(chunk_id), max(0, min(int(context), 400)), min(int(max_chars), MAX_CHARS))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def code_status() -> dict[str, Any]:
    try:
        return {"ok": True, **_core().status()}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
