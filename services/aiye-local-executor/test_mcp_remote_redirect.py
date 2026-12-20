"""Offline unit test: OAuth redirect-host allowlist of mcp_remote (no network, temp state dir, live state untouched)."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
mcp_remote = RegistrationError = OAuthClientInformationFull = None


def _load_facade():
    """Import mcp_remote with a temp AIYE_REMOTE_STATE: STATE_DIR is read at import, and the live state dir must stay untouched.
    The env change lives only for the import (hermetic rule: no environment writes at module import time)."""
    if importlib.util.find_spec("mcp") is None:  # the hub's own python has no `mcp`; the facade venv (C:/AI/llm/.venv) has
        raise unittest.SkipTest("mcp package not installed in this interpreter")
    with mock.patch.dict(os.environ, {"AIYE_REMOTE_STATE": tempfile.mkdtemp(prefix="mcp_remote_test_")}):
        import mcp_remote as module
    return module

def _client(uri: str, cid: str) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(client_id=cid, redirect_uris=[uri], token_endpoint_auth_method="none",
                                      grant_types=["authorization_code", "refresh_token"], client_name="t")


class RedirectHostAllowlist(unittest.TestCase):
    def setUp(self):  # the import is per test, not setUpModule: the hermetic wrapper must cover it
        global mcp_remote, RegistrationError, OAuthClientInformationFull
        if mcp_remote is None:
            mcp_remote = _load_facade()
            from mcp.server.auth.provider import RegistrationError
            from mcp.shared.auth import OAuthClientInformationFull
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.extra = self.dir / "allowed_redirect_hosts.txt"
        self._old = mcp_remote.EXTRA_REDIRECT_HOSTS_FILE
        mcp_remote.EXTRA_REDIRECT_HOSTS_FILE = self.extra
        self.provider = mcp_remote.Provider(mcp_remote.Store(self.dir))

    def tearDown(self):
        mcp_remote.EXTRA_REDIRECT_HOSTS_FILE = self._old
        self.tmp.cleanup()

    def _register(self, uri: str, cid: str):
        return asyncio.run(self.provider.register_client(_client(uri, cid)))

    def test_builtin_openai_host_accepted_without_file(self):
        self._register("https://chatgpt.com/connector_platform_oauth_redirect", "gpt")
        self.assertIn("gpt", self.provider.store.data["clients"])

    def test_extra_host_refused_until_listed_then_accepted_without_restart(self):
        uri = "https://www.cursor.com/agents/mcp/oauth/callback"
        with self.assertRaises(RegistrationError):
            self._register(uri, "g1")
        self.extra.write_text("# Grok Bot\nWWW.cursor.com  # callback\n\n", encoding="utf-8")
        self._register(uri, "g2")  # read per registration: no restart needed
        self.assertIn("g2", self.provider.store.data["clients"])

    def test_lookalike_and_foreign_hosts_refused(self):
        self.extra.write_text("www.cursor.com\n", encoding="utf-8")
        for uri in ("https://evil.example/cb", "https://www.cursor.com.evil.example/cb", "https://cursor.com/cb"):
            with self.assertRaises(RegistrationError):
                self._register(uri, "bad")
        self.assertNotIn("bad", self.provider.store.data["clients"])


if __name__ == "__main__":
    unittest.main()
