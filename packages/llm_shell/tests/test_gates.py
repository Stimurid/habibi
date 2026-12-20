"""Owner gates: standing default or a timed open; a manual close wins until the default is set again."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from aorus_llm import gates


def test_closed_without_a_defaults_file():
    """An empty isolated gates file is closed for every known provider. Production defaults
    live in the machine file and are not assumed here (owner 2026-10-24: TyumGU and MAI are
    default_open on AORUS; read `aorus-llm gate status`)."""
    assert not gates.is_open("tyumgu")
    assert not gates.is_open("gigachat")
    assert not gates.is_open("mai")
    closed = {"open": False, "expires_at": None, "reason": None, "default_open": False}
    assert gates.status() == {"tyumgu": closed, "gigachat": closed, "ollama": closed,
                              "anthropic_api": closed, "mai": closed}


def test_open_requires_reason_and_bounded_hours():
    with pytest.raises(gates.GateError, match="reason"):
        gates.open_gate("tyumgu", 1, "  ", "test")
    with pytest.raises(gates.GateError, match="hours"):
        gates.open_gate("tyumgu", 0, "r", "test")
    with pytest.raises(gates.GateError, match="hours"):
        gates.open_gate("tyumgu", gates.MAX_HOURS + 1, "r", "test")
    with pytest.raises(gates.GateError, match="unknown"):
        gates.open_gate("openai", 1, "r", "test")


def test_open_then_close_is_logged():
    gates.open_gate("gigachat", 1.5, "owner asked in chat", "test")
    assert gates.is_open("gigachat")
    assert not gates.is_open("tyumgu")
    gates.close_gate("gigachat", "test")
    assert not gates.is_open("gigachat")
    events = [json.loads(line)["event"] for line in
              gates.GATES_FILE.with_suffix(".log").read_text(encoding="utf-8").splitlines()]
    assert events == ["open", "close"]


def test_gate_expires_on_its_own():
    gates.open_gate("tyumgu", 1, "r", "test")
    state = json.loads(gates.GATES_FILE.read_text(encoding="utf-8"))
    state["tyumgu"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    gates.GATES_FILE.write_text(json.dumps(state), encoding="utf-8")
    assert not gates.is_open("tyumgu")


def test_provider_detection_by_host_and_model():
    assert gates.provider_for_host("195.19.195.23") == "tyumgu"
    assert gates.provider_for_host("NGW.devices.sberbank.ru") == "gigachat"
    assert gates.provider_for_host("api.giga.chat") == "gigachat"
    assert gates.provider_for_host("api.minimaxi.chat") is None
    assert gates.provider_for_model("gigachat/GigaChat-Max") == "gigachat"
    assert gates.provider_for_model("openai/qwen3.8-27b-w4a16-awq") is None
    assert gates.gate_for("gigachat/GigaChat-3-Ultra", "https://api.giga.chat/v1") == "gigachat"
    assert gates.gate_for("openai/qwen3.8-27b-w4a16-awq", "http://195.19.195.23:8088/v1") == "tyumgu"
    assert gates.gate_for("anthropic/claude-sonnet-5-5", "https://api.anthropic.com") == "anthropic_api"
    assert gates.gate_for("ollama_chat/qwen3.5:9b", "http://127.0.0.1:11434") == "ollama"   # local Ollama is owner-gated since 2026-10-13
    assert gates.provider_for_host("127.0.0.1") is None                                   # a host match would catch unrelated local services
    assert gates.provider_for_host("api-ai.mai.ru") == "mai"
    assert gates.provider_for_host("API.AI.MAI.RU") == "mai"
    assert gates.provider_for_model("mai/qwen3.8-27b") == "mai"
    assert gates.gate_for("mai/Qwen3.5-122B-A10B", "https://api-ai.mai.ru/v1") == "mai"
    assert gates.gate_for("openai/qwen3.8-27b", "https://api.ai.mai.ru/v1") == "mai"


def test_default_open_needs_a_reason_and_has_no_expiry():
    with pytest.raises(gates.GateError, match="reason"):
        gates.set_default("tyumgu", True, " ", "test")
    gates.set_default("tyumgu", True, "owner: TyumGU is open by default", "test")
    assert gates.is_open("tyumgu") and not gates.is_open("gigachat")
    st = gates.status()["tyumgu"]
    assert (st["open"], st["default_open"], st["expires_at"]) == (True, True, None)


def test_a_manual_close_beats_the_default_until_the_default_is_set_again():
    gates.set_default("tyumgu", True, "r", "test")
    gates.close_gate("tyumgu", "test")
    assert not gates.is_open("tyumgu")
    gates.set_default("tyumgu", True, "r", "test")
    assert gates.is_open("tyumgu")


def test_an_expired_timed_open_falls_back_to_the_default():
    gates.set_default("tyumgu", True, "r", "test")
    gates.open_gate("tyumgu", 1, "r", "test")
    state = json.loads(gates.GATES_FILE.read_text(encoding="utf-8"))
    state["tyumgu"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    gates.GATES_FILE.write_text(json.dumps(state), encoding="utf-8")
    assert gates.is_open("tyumgu")                                  # the default, not the expired open
    gates.set_default("tyumgu", False, "", "test")
    assert not gates.is_open("tyumgu")


def test_default_changes_are_logged():
    gates.set_default("tyumgu", True, "r", "test")
    gates.set_default("tyumgu", False, "", "test")
    events = [json.loads(line)["event"] for line in gates.GATES_FILE.with_suffix(".log").read_text(encoding="utf-8").splitlines()]
    assert events == ["default_open", "default_closed"]
