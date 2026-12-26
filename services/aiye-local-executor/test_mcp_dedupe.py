"""Bridge to the mcp-dedupe guard tests that live in scripts/test_mcp_dedupe.py.

The owner-ordered guard for scripts/mcp-dedupe.ps1 (order LIMITS-HUB-002, item
[H2,K11], 2026-12-22) is written once, next to the script it exercises, in
scripts/test_mcp_dedupe.py. This module re-exports it so that the project's main
suite (services/aiye-local-executor, the one the hub pipeline runs) also covers it.

One source of truth: no test logic is duplicated here, only loaded. On a host
without PowerShell the underlying tests skip themselves.
"""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import importlib.util
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SOURCE = _HERE.parents[1] / "scripts" / "test_mcp_dedupe.py"


def _load_source_module():
    """Load scripts/test_mcp_dedupe.py as a module, or None when it is absent."""
    if not _SOURCE.is_file():
        return None
    spec = importlib.util.spec_from_file_location("scripts_test_mcp_dedupe", _SOURCE)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SOURCE_MODULE = _load_source_module()

if _SOURCE_MODULE is not None:
    McpDedupeSelectionTests = _SOURCE_MODULE.McpDedupeSelectionTests
else:
    class McpDedupeSelectionTests(unittest.TestCase):  # pragma: no cover
        @unittest.skip("scripts/test_mcp_dedupe.py is missing")
        def test_the_scripts_side_test_module_exists(self):
            self.fail(f"missing {_SOURCE}")


if __name__ == "__main__":
    unittest.main()
