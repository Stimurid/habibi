"""Hub routes over Thoth's text search: executor_chat_search / get / status and executor_related_passages.

The code is Thoth's (``thoth.chat_memory``, ``thoth.related_passages``); see ``thoth_code.py`` for which copy runs.
Read-only. Imports are lazy: a missing Thoth must not break the whole hub catalog.
"""
from __future__ import annotations

from typing import Any

import thoth_code

# Load on the main thread at hub start, as before the move: the first numpy import inside a tool's worker thread
# of the stdio dispatcher stalls the call past the client's budget.
try:
    thoth_code.use()
    import numpy  # noqa: F401
    from thoth import related_passages as _preload  # noqa: F401
except ImportError:
    pass


def _service():
    thoth_code.use()
    from thoth.chat_memory import service
    return service


def _call(name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        function = getattr(_service(), name)
    except ImportError as e:
        return {"ok": False, "error": f"THOTH_CODE_UNAVAILABLE: {e} (looked in {thoth_code.src()})"}
    return function(*args, **kwargs)


def chat_search(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call("chat_search", *args, **kwargs)


def chat_get(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call("chat_get", *args, **kwargs)


def chat_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call("chat_status", *args, **kwargs)


def related_passages(text: str, exclude_line: str = "", limit: int = 10) -> dict[str, Any]:
    try:
        thoth_code.use()
        from thoth import related_passages as module
    except ImportError as e:
        return {"ok": False, "error": f"THOTH_CODE_UNAVAILABLE: {e}", "results": []}
    return module.related_passages(text, exclude_line, limit)
