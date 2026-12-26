"""Unit tests for mai_endpoint: where the MAI base URL comes from.

The order is fixed in the module: env AIYE_MAI_BASE_URL, then one line in
<root>/state/mai_base_url.txt, then the direct URL. The file is the RU-exit
proxy switch, so every step of that order is pinned here - offline, with a
temporary root and no network.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import mai_endpoint

PROXY = "https://mai-proxy.example.net/v1"


def _server_root(url: str) -> str:
    """The server root without the OpenAI-compatible /v1.

    mai_endpoint never strips /v1 - the URL it returns is the URL the caller
    configured. A caller that does not want the /v1 (the server root, as
    tyumgu_endpoint.origin() does it for the university host) strips it here.
    """
    return url[: -len("/v1")] if url.endswith("/v1") else url


class MaiEndpointBaseUrl(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"AIYE_EXECUTOR_ROOT": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_state(self, text: str) -> None:
        state = self.root / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "mai_base_url.txt").write_text(text, encoding="utf-8")

    def test_missing_state_file_falls_back_to_the_direct_url(self):
        self.assertFalse((self.root / "state" / "mai_base_url.txt").exists())
        self.assertEqual(mai_endpoint.base_url(), mai_endpoint.DIRECT)
        self.assertEqual(mai_endpoint.DIRECT, "https://api-ai.mai.ru/v1")

    def test_empty_state_file_falls_back_to_the_direct_url(self):
        self._write_state("\n  \n")
        self.assertEqual(mai_endpoint.base_url(), mai_endpoint.DIRECT)

    def test_state_file_first_line_must_be_a_url(self):
        self._write_state("not a url\nhttps://mai-proxy.example.net/v1\n")
        self.assertEqual(mai_endpoint.base_url(), mai_endpoint.DIRECT)

    def test_file_value_is_used_when_the_env_is_unset(self):
        self.assertNotIn("AIYE_MAI_BASE_URL", os.environ)
        self._write_state(PROXY + "\n")
        self.assertEqual(mai_endpoint.base_url(), PROXY)

    def test_file_value_loses_a_trailing_slash(self):
        self._write_state(PROXY + "/\n")
        self.assertEqual(mai_endpoint.base_url(), PROXY)

    def test_env_value_is_preferred_over_the_file(self):
        self._write_state("https://file.example/v1\n")
        with mock.patch.dict(os.environ, {"AIYE_MAI_BASE_URL": "https://env.example/v1"}):
            self.assertEqual(mai_endpoint.base_url(), "https://env.example/v1")

    def test_env_value_is_used_as_given(self):
        """The env branch hands the URL back as it is; only the file branch drops a trailing slash."""
        with mock.patch.dict(os.environ, {"AIYE_MAI_BASE_URL": "  https://env.example/v1  "}):
            self.assertEqual(mai_endpoint.base_url(), "https://env.example/v1")

    def test_the_v1_suffix_survives_and_the_caller_strips_it(self):
        self._write_state(PROXY + "\n")
        url = mai_endpoint.base_url()
        self.assertEqual(url, PROXY)
        self.assertTrue(url.endswith("/v1"))
        self.assertEqual(_server_root(url), "https://mai-proxy.example.net")
        self.assertEqual(_server_root(mai_endpoint.DIRECT), "https://api-ai.mai.ru")

    def test_a_url_without_v1_is_returned_unchanged(self):
        self._write_state("https://mai-proxy.example.net\n")
        url = mai_endpoint.base_url()
        self.assertEqual(url, "https://mai-proxy.example.net")
        self.assertEqual(_server_root(url), "https://mai-proxy.example.net")


if __name__ == "__main__":
    unittest.main()
