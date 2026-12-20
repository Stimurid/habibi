"""Shared names (A.4): providers, roles, limit windows. Loaded from the bundled vocabulary.yaml."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

VOCABULARY_YAML = Path(__file__).parent / "vocabulary.yaml"


@lru_cache(maxsize=1)
def load() -> dict[str, Any]:
    return yaml.safe_load(VOCABULARY_YAML.read_text(encoding="utf-8"))


def canonical(provider: str) -> str:
    """Provider id with panel/historic aliases resolved (qwen_mai -> mai)."""
    return load().get("aliases", {}).get(provider, provider)


def provider_title(provider: str) -> str:
    entry = load()["providers"].get(canonical(provider))
    return entry["title"] if entry else provider


def window_title(minutes: int) -> str:
    entry = load()["windows"].get(int(minutes))
    return entry["title"] if entry else f"{int(minutes)} мин"
