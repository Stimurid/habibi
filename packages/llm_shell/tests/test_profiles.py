"""Profile + tier resolution tests."""

from __future__ import annotations

import pytest

from aorus_llm.profiles import (
    ProfileResolutionError,
    load_profiles,
    load_tiers,
    resolve_profile,
    resolve_tier,
)


def test_profiles_json_loads():
    data = load_profiles()
    assert "profiles" in data
    assert "general" in data["profiles"]
    assert "code" in data["profiles"]


def test_tiers_yaml_loads():
    data = load_tiers()
    assert "tiers" in data
    for tid in ("T0", "T1", "T2", "T3", "T4", "T5"):
        assert tid in data["tiers"]


class TestResolveProfile:
    def test_general_llamacpp(self):
        # 2026-11-26: qwen3.5:9b left Ollama; general runs on Qwen3.6-35B-A3B in llama-server.
        rc = resolve_profile("general")
        assert rc.provider_family == "llamacpp"
        assert rc.litellm_model == "openai/qwen4-35b-a3b"
        assert rc.base_url == "http://127.0.0.1:8089/v1"
        assert rc.api_key_secret_uri == "local-noauth"
        assert rc.think is False

    def test_control_still_ollama(self):
        rc = resolve_profile("control")
        assert rc.provider_family == "ollama"
        assert rc.litellm_model == "ollama_chat/phi4-mini:3.8b"
        assert rc.api_key_secret_uri is None

    def test_reasoning_has_think(self):
        rc = resolve_profile("reasoning")
        assert rc.think is True

    def test_code_profile_is_paused_until_ram_upgrade(self):
        # Owner 2026-10-11: the 14B coder hangs the machine; it must not be resolvable.
        with pytest.raises(ProfileResolutionError, match="paused_until_ram_upgrade"):
            resolve_profile("code")

    def test_unknown_profile_raises(self):
        with pytest.raises(ProfileResolutionError, match="not in profiles.json"):
            resolve_profile("nonexistent_profile")


class TestResolveTier:
    def test_T0_local_scan(self):
        rt = resolve_tier("T0")
        # T0 primary is `control` profile (phi4-mini)
        assert rt.primary_call.provider_family == "ollama"
        assert "phi4-mini" in rt.primary_call.litellm_model

    def test_T1_simple_code_falls_back_to_general_in_phase1(self):
        rt = resolve_tier("T1")
        # T1 primary is `general` profile; openclaw/minimax/codex fallbacks
        # are not wired in Phase 1 so they drop out.
        assert rt.primary_call.provider_family == "llamacpp"
        assert "qwen4-35b-a3b" in rt.primary_call.litellm_model
        # non-local fallbacks are not wired and drop out
        for fb in rt.fallback_calls:
            assert fb.provider_family in ("ollama", "llamacpp")

    def test_T5_force_local(self):
        rt = resolve_tier("T5")
        assert rt.force_local is True
        assert rt.primary_call.provider_family in ("ollama", "llamacpp")
        assert rt.primary_call.base_url.startswith("http://127.0.0.1:")

    def test_T4_operator_only(self):
        # T4 primary provider is `operator_claude_code` not wired in Phase 1.
        # Should raise because there's also no profile fallback.
        with pytest.raises(ProfileResolutionError, match="no resolvable entry"):
            resolve_tier("T4")

    def test_T2_has_no_local_fallback_while_the_coder_is_paused(self):
        # T2 = codex_cli / cursor_agent (cloud CLIs live in the executor, not in this HTTP shell)
        # then the code profile, which is paused: nothing resolvable here.
        with pytest.raises(ProfileResolutionError, match="no resolvable entry"):
            resolve_tier("T2")

    def test_T3_falls_back_to_reasoning_profile(self):
        rt = resolve_tier("T3")
        # T3 primary cursor_agent (not wired), fallback tyumgu (not wired Phase 1),
        # fallback reasoning profile → should land there
        assert rt.primary_call.provider_family == "llamacpp"
        assert rt.primary_call.think is True

    def test_T3_includes_tyumgu_only_while_gate_open(self, isolated_gates):
        closed = resolve_tier("T3")
        assert "tyumgu" not in [c.provider_family for c in [closed.primary_call, *closed.fallback_calls]]
        isolated_gates.open_gate("tyumgu", 1, "test", "pytest")
        opened = resolve_tier("T3")
        chain = [opened.primary_call, *opened.fallback_calls]
        tyumgu = next(c for c in chain if c.provider_family == "tyumgu")
        assert tyumgu.base_url == "http://195.19.195.23:8088/v1"
        assert tyumgu.api_key_secret_uri == "secret://llm/tyumgu/queue-token"

    def test_resolve_remote_providers(self):
        from aorus_llm.profiles import resolve_provider
        g = resolve_provider("gigachat")
        assert g.litellm_model == "gigachat/GigaChat-2-Max"
        assert g.base_url == "https://api.giga.chat/v1"
        assert g.ca_bundle and g.ca_bundle.endswith("aorus-llm-gigachat-ca-bundle.pem")
        assert resolve_provider("tyumgu").ca_bundle is None
        from aorus_llm.profiles import RUSSIAN_TRUSTED_CA_BUNDLE
        assert g.ca_bundle == RUSSIAN_TRUSTED_CA_BUNDLE
        u = resolve_provider("gigachat_ultra")
        assert u.litellm_model == "gigachat/GigaChat-3-Ultra"
        assert u.api_key_secret_uri == g.api_key_secret_uri
        assert g.api_key_secret_uri == "secret://llm/gigachat/auth-key"
        with pytest.raises(ProfileResolutionError, match="remote provider"):
            resolve_provider("openai")

    def test_resolve_mai_uses_the_shared_russian_ca_bundle(self):
        from aorus_llm.profiles import RUSSIAN_TRUSTED_CA_BUNDLE, resolve_provider
        data = {"remote_providers": {
            "mai": {"litellm_model": "openai/qwen3.8-27b", "base_url": "https://api-ai.mai.ru/v1",
                    "api_key": "secret://llm/mai/api-key", "ca_bundle": RUSSIAN_TRUSTED_CA_BUNDLE}}}
        m = resolve_provider("mai", profiles_data=data)
        assert m.base_url == "https://api-ai.mai.ru/v1"
        assert m.api_key_secret_uri == "secret://llm/mai/api-key"
        assert m.ca_bundle == RUSSIAN_TRUSTED_CA_BUNDLE
        assert not m.budget_key or m.budget_key == "mai"

    def test_unknown_tier_raises(self):
        with pytest.raises(ProfileResolutionError, match="not in routing_tiers"):
            resolve_tier("T99")
