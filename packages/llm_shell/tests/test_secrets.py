"""Secrets wrapper tests. Live roundtrip is a @live test (writes to Windows
Credential Manager via Proteus). Pure-unit tests use mocks."""

from __future__ import annotations

import pytest

from aorus_llm import secrets


class TestResolveSignature:
    def test_none_in_none_out(self):
        assert secrets.resolve(None) is None

    def test_non_secret_uri_refused(self):
        with pytest.raises(secrets.SecretUnavailableError, match="secret:// URI"):
            secrets.resolve("just-a-string")

    def test_http_url_refused(self):
        with pytest.raises(secrets.SecretUnavailableError):
            secrets.resolve("http://example.com/token")


class TestResolveViaMockedBroker:
    def test_happy_path(self, monkeypatch):
        # Fake proteus module
        class FakeBroker:
            class SecretNotFoundError(LookupError):
                pass

            @staticmethod
            def get_secret(uri):
                return "test-plaintext-value"

        import sys
        import types
        fake_mod = types.ModuleType("proteus.secrets")
        fake_mod.broker = FakeBroker  # type: ignore[attr-defined]
        proteus_pkg = types.ModuleType("proteus")
        proteus_pkg.secrets = fake_mod  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "proteus", proteus_pkg)
        monkeypatch.setitem(sys.modules, "proteus.secrets", fake_mod)
        monkeypatch.setitem(sys.modules, "proteus.secrets.broker", FakeBroker)

        got = secrets.resolve("secret://TEST_KEY")
        assert got == "test-plaintext-value"

    def test_not_found_raises(self, monkeypatch):
        class FakeBroker:
            class SecretNotFoundError(LookupError):
                pass

            @staticmethod
            def get_secret(uri):
                raise FakeBroker.SecretNotFoundError(f"not found: {uri}")

        import sys
        import types
        fake_mod = types.ModuleType("proteus.secrets")
        fake_mod.broker = FakeBroker  # type: ignore[attr-defined]
        proteus_pkg = types.ModuleType("proteus")
        proteus_pkg.secrets = fake_mod  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "proteus", proteus_pkg)
        monkeypatch.setitem(sys.modules, "proteus.secrets", fake_mod)
        monkeypatch.setitem(sys.modules, "proteus.secrets.broker", FakeBroker)

        with pytest.raises(secrets.SecretUnavailableError, match="not stored"):
            secrets.resolve("secret://MISSING_KEY")


@pytest.mark.live
class TestResolveLive:
    """Writes to real Windows Credential Manager via Proteus broker.
    Only run with `-m live`. Cleans up after itself."""

    URI = "secret://AORUS_LLM_TEST_SELFHEAL"
    PLAINTEXT = "self-heal-test-value-" + "x" * 10

    def test_roundtrip(self):
        try:
            secrets.put(self.URI, self.PLAINTEXT, label="aorus_llm test (safe to delete)")
            got = secrets.resolve(self.URI)
            assert got == self.PLAINTEXT
            # Metadata should not include plaintext
            meta = secrets.describe(self.URI)
            assert meta.get("plaintext") is None
        finally:
            try:
                secrets.delete(self.URI)
            except Exception:
                pass
