"""A.4: the shared vocabulary agrees with the budget windows and the hub's roles."""
from __future__ import annotations

import json
from pathlib import Path

from aorus_llm import budget, vocabulary

MODELS = Path(__file__).resolve().parents[3] / "services" / "aiye-local-executor" / "models.json"


def test_every_budget_provider_and_window_is_named():
    v = vocabulary.load()
    assert set(budget.WINDOWS) <= set(v["providers"])
    for spec in budget.WINDOWS.values():
        for w in spec["windows"]:
            assert w in v["windows"], w


def test_roles_match_the_hub_models_file():
    roles = set(json.loads(MODELS.read_text(encoding="utf-8"))["roles"])
    assert roles == set(vocabulary.load()["roles"])


def test_aliases_resolve_to_known_providers_and_titles():
    v = vocabulary.load()
    assert all(target in v["providers"] for target in v["aliases"].values())
    assert vocabulary.canonical("qwen_mai") == "mai"
    assert vocabulary.provider_title("claude") == "Claude (Team)"
    assert vocabulary.provider_title("unknown_x") == "unknown_x"
    assert vocabulary.window_title(300) == "5 часов"
    assert vocabulary.window_title(7) == "7 мин"
