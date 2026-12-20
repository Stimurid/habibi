"""Optional per-target hints.

Hints are data, not a second implementation: they can name the credential
entry, the user name, CSS selectors for an unusual form, or a success marker.
Everything else is detected by the generic engine.

File: login-hints.json next to the package (or LOGIN_BROKER_HINTS).
Shape:

    {
      "hosts": {
        "example.lan": {
          "credential": "secret://web/example.lan.admin",
          "username": "admin",
          "login_url": "http://example.lan/login",
          "user_selector": "#u",
          "password_selector": "#p",
          "submit_selector": "button.go",
          "success_text": "Sign out",
          "auth": "basic" | "bearer" | "token" | "header:AUTHORIZATION"
        }
      }
    }
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "login-hints.json"


def _path() -> Path:
    env = os.environ.get("LOGIN_BROKER_HINTS")
    return Path(env) if env else DEFAULT_PATH


def load() -> dict[str, Any]:
    path = _path()
    if not path.is_file():
        return {"hosts": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"hosts": {}}
    if not isinstance(data, dict):
        return {"hosts": {}}
    data.setdefault("hosts", {})
    return data


def for_url(url: str) -> dict[str, Any]:
    from .credentials import host_of

    hosts = load().get("hosts") or {}
    host = host_of(url)
    hint = hosts.get(host)
    if isinstance(hint, dict):
        return hint
    # allow "*.lan" style wildcards
    for key, value in hosts.items():
        if key.startswith("*.") and host.endswith(key[1:]) and isinstance(value, dict):
            return value
    return {}
