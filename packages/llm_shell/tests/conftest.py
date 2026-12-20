import sys
import types

import pytest

# The policy and profile tests import core, but do not make model calls. Keep
# them collectable on hosts without the optional LiteLLM runtime dependency.
# A real LiteLLM installation always takes precedence over this test stub.
try:
    import litellm  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "litellm":
        raise
    stub = types.ModuleType("litellm")
    stub.ssl_verify = True

    def _no_completion(**_kwargs):
        raise RuntimeError("LiteLLM is unavailable; stub completion in the individual test")

    stub.completion = _no_completion
    sys.modules["litellm"] = stub

from aorus_llm import gates


@pytest.fixture(autouse=True)
def isolated_gates(tmp_path, monkeypatch):
    """Every test starts with all owner gates closed and never touches the real state file."""
    monkeypatch.setattr(gates, "GATES_FILE", tmp_path / "provider-gates.json")
    return gates
