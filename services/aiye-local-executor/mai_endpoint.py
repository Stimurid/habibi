"""MAI endpoint: base URL and CA choice in one place.

Order: env AIYE_MAI_BASE_URL, then one line in <root>/state/mai_base_url.txt, then the direct URL.
The file is the RU-exit proxy switch (2026-12-18): delete it and the hub goes direct again.
"""
from __future__ import annotations

import os
from pathlib import Path

DIRECT = "https://api-ai.mai.ru/v1"


def base_url() -> str:
    env = (os.environ.get("AIYE_MAI_BASE_URL") or "").strip()
    if env:
        return env
    root = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
    try:
        line = (root / "state" / "mai_base_url.txt").read_text(encoding="utf-8").strip().splitlines()
        if line and line[0].strip().startswith("http"):
            return line[0].strip().rstrip("/")
    except OSError:
        pass
    return DIRECT


def cafile(url: str) -> str | None:
    """Russian Trusted CA bundle only for the MAI host itself; a proxy in front uses the system store."""
    if not url.lower().startswith("https://") or "mai.ru" not in url.lower():
        return None
    from aorus_llm.profiles import RUSSIAN_TRUSTED_CA_BUNDLE
    return RUSSIAN_TRUSTED_CA_BUNDLE
