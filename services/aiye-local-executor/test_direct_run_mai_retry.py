"""bug-01MAAS1F4E3JX1QRDYCZJMFKV4: a single upstream timeout on MAI is retried once on the SAME model; other errors are final."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import direct_run

_OK = ("answer", {"input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "finish": None})


def _fake_llm_shell():
    secrets = types.SimpleNamespace(resolve=lambda uri: "k")
    profiles = types.SimpleNamespace(RUSSIAN_TRUSTED_CA_BUNDLE="")
    pkg = types.ModuleType("aorus_llm")
    pkg.secrets, pkg.profiles = secrets, profiles
    return {"aorus_llm": pkg, "aorus_llm.secrets": secrets, "aorus_llm.profiles": profiles}


class MaiRetry(unittest.TestCase):
    def _call(self, side_effect):
        with patch.dict(sys.modules, _fake_llm_shell()), \
             patch.object(direct_run.mai_endpoint, "cafile", return_value=None), \
             patch.object(direct_run, "openai_compatible", side_effect=side_effect) as m:
            try:
                return m, direct_run.mai("qwen3.8-27b", "p")
            except SystemExit as e:
                return m, e

    def test_timeout_then_ok_retries_once_same_model(self):
        m, res = self._call([SystemExit("upstream timeout after 120.0s: TimeoutError"), _OK])
        self.assertEqual(res, _OK)
        self.assertEqual(m.call_count, 2)
        self.assertEqual([c.args[2] for c in m.call_args_list], ["qwen3.8-27b"] * 2)

    def test_two_timeouts_fail(self):
        m, res = self._call([SystemExit("upstream timeout after 120.0s: TimeoutError")] * 2)
        self.assertIsInstance(res, SystemExit)
        self.assertEqual(m.call_count, 2)

    def test_http_error_not_retried(self):
        m, res = self._call([SystemExit("HTTP 400 from x: bad")])
        self.assertIsInstance(res, SystemExit)
        self.assertEqual(m.call_count, 1)


if __name__ == "__main__":
    unittest.main()
