"""Policy gate tests. These are the first line of defense — do not weaken."""

from __future__ import annotations

import pytest

from aorus_llm.policy import (
    PolicyViolation,
    check,
    check_api_key,
    check_base_url,
    is_secret_uri,
)


class TestSecretURI:
    def test_valid_uri(self):
        assert is_secret_uri("secret://TYUMGU_QUEUE_TOKEN")
        assert is_secret_uri("secret://minimax/key.v1")
        assert is_secret_uri("secret://a_b-c.d")

    def test_invalid_uri(self):
        assert not is_secret_uri(None)
        assert not is_secret_uri("")
        assert not is_secret_uri("not-a-uri")
        assert not is_secret_uri("http://example.com")
        assert not is_secret_uri("secret://")  # empty body
        assert not is_secret_uri("secret://has space")


class TestAPIKey:
    def test_none_ok(self):
        check_api_key(None)  # no raise

    def test_secret_uri_ok(self):
        check_api_key("secret://TYUMGU_QUEUE_TOKEN")  # no raise

    def test_local_sentinel_ok(self):
        check_api_key("ollama")  # local Ollama placeholder
        check_api_key("local-noauth")
        check_api_key("none")

    def test_raw_plaintext_refused(self):
        with pytest.raises(PolicyViolation, match="secret://"):
            check_api_key("sk-ant-abc123xyz")

    def test_openai_looking_key_refused(self):
        with pytest.raises(PolicyViolation):
            check_api_key("sk-proj-1234567890abcdef")


class TestBaseURL:
    def test_none_is_local_default(self):
        d = check_base_url(None)
        assert d.allowed
        assert d.is_local

    def test_loopback_allowed(self):
        assert check_base_url("http://127.0.0.1:11434/v1").allowed
        assert check_base_url("http://localhost:18789/v1").allowed
        assert check_base_url("http://[::1]:8080").allowed

    def test_lan_allowed(self):
        assert check_base_url("http://192.168.1.5:8000/v1").allowed
        assert check_base_url("http://10.0.0.42:9000").allowed

    def test_tyumgu_refused_without_an_open_or_default(self):
        d = check_base_url("http://192.0.2.50:8088/v1")
        assert not d.allowed
        assert "owner-gated" in d.reason

    def test_mai_refused_without_an_open_or_default(self):
        for url in ("https://api-ai.mai.ru/v1", "https://api.ai.mai.ru/v1"):
            d = check_base_url(url)
            assert not d.allowed, url
            assert "owner-gated" in d.reason

    def test_mai_allowed_only_while_gate_open(self, isolated_gates):
        isolated_gates.open_gate("mai", 1, "test", "pytest")
        for url in ("https://api-ai.mai.ru/v1", "https://api.ai.mai.ru/v1"):
            d = check_base_url(url)
            assert d.allowed and not d.is_subscription, url
            assert "owner-gate open: mai" in d.reason

    def test_mai_model_prefix_gated_even_without_base_url(self, isolated_gates):
        with pytest.raises(PolicyViolation, match="owner-gated"):
            check("mai/qwen3.8-27b", None, "secret://llm/mai/api-key")
        isolated_gates.open_gate("mai", 1, "test", "pytest")
        assert check("mai/qwen3.8-27b", None, "secret://llm/mai/api-key").allowed

    def test_mai_default_open_allows_the_host(self, isolated_gates):
        isolated_gates.set_default("mai", True, "owner: MAI is open by default", "pytest")
        d = check_base_url("https://api-ai.mai.ru/v1")
        assert d.allowed and not d.is_subscription
        isolated_gates.close_gate("mai", "pytest")
        assert not check_base_url("https://api-ai.mai.ru/v1").allowed

    def test_tyumgu_allowed_only_while_gate_open(self, isolated_gates):
        isolated_gates.open_gate("tyumgu", 1, "test", "pytest")
        d = check_base_url("http://192.0.2.50:8088/v1")
        assert d.allowed and not d.is_subscription
        assert "owner-gate open: tyumgu" in d.reason

    def test_openai_native_refused(self):
        d = check_base_url("https://api.openai.com/v1")
        assert not d.allowed
        assert "forbidden" in d.reason.lower()

    def test_anthropic_api_refused_without_an_open_or_default(self):
        d = check_base_url("https://api.anthropic.com/v1")
        assert not d.allowed
        assert "owner-gated" in d.reason

    def test_anthropic_api_model_gated(self, isolated_gates):
        with pytest.raises(PolicyViolation, match="owner-gated"):
            check("anthropic/claude-sonnet-5-5", "https://api.anthropic.com", "secret://llm/anthropic/api-key")
        isolated_gates.open_gate("anthropic_api", 1, "test", "pytest")
        assert check("anthropic/claude-sonnet-5-5", "https://api.anthropic.com",
                     "secret://llm/anthropic/api-key").allowed

    def test_302ai_refused(self):
        d = check_base_url("https://api.302.ai/v1")
        assert not d.allowed

    def test_minimax_subscription_allowed(self):
        d = check_base_url("https://api.minimax.chat/v1")
        assert d.allowed
        assert d.is_subscription

    def test_gigachat_refused_without_an_open_or_default(self):
        assert not check_base_url("https://gigachat.devices.sberbank.ru/api/v1/chat").allowed
        assert not check_base_url("https://ngw.devices.sberbank.ru:9443/api/v2/oauth").allowed

    def test_gigachat_allowed_while_gate_open(self, isolated_gates):
        isolated_gates.open_gate("gigachat", 1, "test", "pytest")
        d = check_base_url("https://gigachat.devices.sberbank.ru/api/v1/chat")
        assert d.allowed
        assert d.is_subscription

    def test_random_public_ip_refused(self):
        d = check_base_url("http://8.8.8.8:443")
        assert not d.allowed

    def test_random_public_host_refused(self):
        d = check_base_url("https://example.com/v1")
        assert not d.allowed

    def test_malformed_base_url_refused(self):
        d = check_base_url("not-a-url")
        assert not d.allowed


class TestTierEnforcement:
    """T5 force_local and T4 operator_only are rules, not comments."""

    def test_t5_refuses_non_local_target(self, isolated_gates):
        from aorus_llm.core import enforce_tier
        isolated_gates.open_gate("tyumgu", 1, "test", "pytest")
        remote = check("openai/qwen3.8-27b-w4a16-awq", "http://192.0.2.50:8088/v1", "secret://llm/tyumgu/queue-token")
        with pytest.raises(PolicyViolation, match="force_local"):
            enforce_tier("T5", remote)

    def test_t5_allows_local_and_other_tiers_allow_remote(self, isolated_gates):
        from aorus_llm.core import enforce_tier
        isolated_gates.open_gate("ollama", 1, "test", "pytest")      # local Ollama is owner-gated (closed by default) since 2026-10-13
        local = check("ollama_chat/some-local-model", "http://127.0.0.1:11434", None)
        enforce_tier("T5", local)
        isolated_gates.open_gate("tyumgu", 1, "test", "pytest")
        remote = check("openai/qwen3.8-27b-w4a16-awq", "http://192.0.2.50:8088/v1", "secret://llm/tyumgu/queue-token")
        enforce_tier("T3", remote)
        enforce_tier(None, remote)

    def test_t4_is_never_executed_automatically(self, isolated_gates):
        from aorus_llm.core import enforce_tier
        isolated_gates.open_gate("ollama", 1, "test", "pytest")      # local Ollama is owner-gated (closed by default) since 2026-10-13
        local = check("ollama_chat/some-local-model", "http://127.0.0.1:11434", None)
        with pytest.raises(PolicyViolation, match="operator-dispatched"):
            enforce_tier("T4", local)


class TestFullCheck:
    def test_ollama_local(self, isolated_gates):
        isolated_gates.open_gate("ollama", 1, "test", "pytest")      # local Ollama is owner-gated (closed by default) since 2026-10-13
        d = check("ollama/some-local-model", "http://127.0.0.1:11434", "ollama")
        assert d.allowed

    def test_openclaw_gateway(self):
        d = check("openai/some-local-model", "http://127.0.0.1:18789/v1", "local-noauth")
        assert d.allowed

    def test_tyumgu_refused_while_gate_closed(self):
        with pytest.raises(PolicyViolation, match="owner-gated"):
            check("openai/qwen3.8-27b-w4a16-awq", "http://192.0.2.50:8088/v1",
                  "secret://llm/tyumgu/queue-token")

    def test_tyumgu_with_secret_uri_when_open(self, isolated_gates):
        isolated_gates.open_gate("tyumgu", 1, "test", "pytest")
        d = check(
            "openai/qwen3.8-27b-w4a16-awq",
            "http://192.0.2.50:8088/v1",
            "secret://llm/tyumgu/queue-token",
        )
        assert d.allowed

    def test_gigachat_model_gated_even_without_base_url(self, isolated_gates):
        # LiteLLM's gigachat provider uses its own default host; base_url is None.
        with pytest.raises(PolicyViolation, match="owner-gated"):
            check("gigachat/GigaChat", None, "secret://llm/gigachat/auth-key")
        isolated_gates.open_gate("gigachat", 1, "test", "pytest")
        assert check("gigachat/GigaChat", None, "secret://llm/gigachat/auth-key").allowed

    def test_minimax_with_secret_uri(self):
        d = check(
            "openai/MiniMax-M3",
            "https://api.minimax.chat/v1",
            "secret://MINIMAX_API_KEY",
        )
        assert d.allowed
        assert d.is_subscription

    def test_openai_native_refused(self):
        with pytest.raises(PolicyViolation):
            check("openai/gpt-4", "https://api.openai.com/v1", "secret://OPENAI_KEY")

    def test_plaintext_token_refused(self):
        with pytest.raises(PolicyViolation, match="secret://"):
            check("ollama/some-local-model", "http://127.0.0.1:11434", "sk-abc123xyz")

    def test_paid_model_on_local_url_refused(self, isolated_gates):
        """Someone tries to pass model='anthropic/claude-sonnet-4' via local proxy.
        Policy should flag the model-name even though URL would pass."""
        # LAN host is local-class, so we need a non-local, non-subscription URL
        # for the model-name check to kick in. Use TyumGU host (open gate, not subscription).
        # Open the anthropic_api gate too, so the refusal must come from the model-name guard.
        isolated_gates.open_gate("tyumgu", 1, "test", "pytest")
        isolated_gates.open_gate("anthropic_api", 1, "test", "pytest")
        with pytest.raises(PolicyViolation, match="paid-API native model"):
            check(
                "anthropic/claude-sonnet-4",
                "http://192.0.2.50:8088/v1",
                "secret://TYUMGU_QUEUE_TOKEN",
            )
