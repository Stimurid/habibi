import test_support  # noqa: F401  (hermetic env first)
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tyumgu_endpoint as te


class TyumguEndpointTests(unittest.TestCase):
    def test_default_is_direct(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"AIYE_EXECUTOR_ROOT": d}, clear=False):
            os.environ.pop("AIYE_TYUMGU_BASE_URL", None)
            self.assertEqual(te.base_url(), te.DIRECT)
            self.assertEqual(te.origin(), "http://192.0.2.50:8088")

    def test_state_file_switches_to_the_ru_exit_proxy(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"AIYE_EXECUTOR_ROOT": d}, clear=False):
            os.environ.pop("AIYE_TYUMGU_BASE_URL", None)
            (Path(d) / "state").mkdir()
            (Path(d) / "state" / "tyumgu_base_url.txt").write_text("https://tyumgu-proxy.example.net/v1\n", encoding="utf-8")
            self.assertEqual(te.base_url(), "https://tyumgu-proxy.example.net/v1")
            self.assertEqual(te.origin() + "/queue/stats", "https://tyumgu-proxy.example.net/queue/stats")

    def test_env_wins_over_file(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"AIYE_EXECUTOR_ROOT": d, "AIYE_TYUMGU_BASE_URL": "http://x.test/v1/"}, clear=False):
            self.assertEqual(te.base_url(), "http://x.test/v1")

    def test_garbage_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"AIYE_EXECUTOR_ROOT": d}, clear=False):
            os.environ.pop("AIYE_TYUMGU_BASE_URL", None)
            (Path(d) / "state").mkdir()
            (Path(d) / "state" / "tyumgu_base_url.txt").write_text("not a url", encoding="utf-8")
            self.assertEqual(te.base_url(), te.DIRECT)


if __name__ == "__main__":
    unittest.main()
