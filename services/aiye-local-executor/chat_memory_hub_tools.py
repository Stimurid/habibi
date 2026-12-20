"""Hub route "Chat memory": read-only exact search over the ChatGPT (Nisaba) and local-agent (Thoth) chat archives.

The index lives in D:\\AI\\chat-memory (SQLite FTS5, built by services/chat-memory). These functions only read it; they never
touch the archives and never start the indexer. Reached through the existing hub_catalog/hub_call facade as
executor_chat_search / executor_chat_get / executor_chat_status, so no facade signature changes.
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FTimeout
from pathlib import Path
from typing import Any

_PKG = Path(__file__).resolve().parents[1] / "chat-memory"
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

MAX_HITS = 25
MAX_CHARS = 20000

# Hybrid-mode (FTS5 + semantic embeddings) occasionally takes 30+ s on a large index, which is longer than the ChatGPT MCP
# tool_use timeout and causes You stopped (bug-01MA7AVX5QZX2Y3RWJ37P4MGPV, 2026-12-19). Return a bounded answer instead:
# either the real search result, or SLOW_INDEX with a shorter-mode retry hint, both inside the client's budget.
SEARCH_BUDGET_S = 14
_SEARCH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="chatmem-search")


def _search_mod():
    from chat_memory import search as S  # imported lazily: a missing index must not break the whole hub catalog
    return S


def chat_search(query: str, source: str = "", project: str = "", date_from: str = "", date_to: str = "",
                limit: int = 10, role: str = "", include_alt: bool = False, order: str = "rank",
                mode: str = "hybrid", data_dir: str | None = None) -> dict[str, Any]:
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        return {"ok": False, "error": "query must be a non-empty string of at most 500 characters"}
    safe_mode = mode if mode in ("exact", "semantic", "hybrid") else "hybrid"
    args = (query, source or None, project or None, date_from or None, date_to or None,
            min(int(limit), MAX_HITS), role or None, bool(include_alt),
            "date" if order == "date" else "rank", data_dir, safe_mode)
    try:
        fut = _SEARCH_POOL.submit(lambda: _search_mod().search(*args))
        res = fut.result(timeout=SEARCH_BUDGET_S)
    except _FTimeout:
        hint = ("executor_chat_search(mode='exact', ...) обычно отвечает за секунды и ищет по FTS5-индексу; "
                "если нужен семантический поиск, повтори через паузу — индекс мог быть перегружен."
                if safe_mode != "exact" else
                "индекс занят; повтори через 10-30 с или укажи более узкий query/project/date_from.")
        return {"ok": False, "status": "SLOW_INDEX", "mode": safe_mode, "budget_s": SEARCH_BUDGET_S,
                "error": f"chat search did not answer within {SEARCH_BUDGET_S}s", "retry_hint": hint}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001 - e.g. the index is not built yet
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True, **res}


def chat_get(chat_id: str, source: str = "", from_msg: int = 0, to_msg: int | None = None, branch: str = "0",
             max_chars: int = MAX_CHARS, data_dir: str | None = None) -> dict[str, Any]:
    try:
        return _search_mod().get_chat(chat_id, source or None, int(from_msg), None if to_msg is None else int(to_msg),
                                      branch, min(int(max_chars), MAX_CHARS), data_dir)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def chat_status(data_dir: str | None = None) -> dict[str, Any]:
    try:
        s = _search_mod().status(data_dir)
        s["recent_runs"] = s["recent_runs"][:3]
        return {"ok": True, **s}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
