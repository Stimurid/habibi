"""aorus_llm — governance shell over LiteLLM.

Public API:
    from aorus_llm import run, RunRequest, RunResult, PolicyViolation
"""

from .contract import RunRequest, RunResult, RunRecord
from .policy import PolicyViolation, check as policy_check

__all__ = [
    "RunRequest",
    "RunResult",
    "RunRecord",
    "PolicyViolation",
    "policy_check",
]
__version__ = "0.1.0"


def run(request):
    """Thin re-export; see aorus_llm.core.run."""
    from .core import run as _run
    return _run(request)
