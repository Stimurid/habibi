"""TyumGU endpoint: base URL in one place.

Order: env AIYE_TYUMGU_BASE_URL, then one line in <root>/state/tyumgu_base_url.txt, then the direct URL.
The file is the RU-exit proxy switch (2026-12-20), same scheme as mai_endpoint: the university host is not
reachable from the Dallas VPN exit, the VM server1-prod-01 (RU) reaches it, so the hub goes through
https://tyumgu-proxy.example.net/v1 (Caddy vhost, allowed only from <VPN_SERVER_IP>). Delete the file and the hub
goes direct again.
"""
from __future__ import annotations

import os
from pathlib import Path

DIRECT = "http://192.0.2.50:8088/v1"


def base_url() -> str:
    env = (os.environ.get("AIYE_TYUMGU_BASE_URL") or "").strip()
    if env:
        return env.rstrip("/")
    root = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
    try:
        line = (root / "state" / "tyumgu_base_url.txt").read_text(encoding="utf-8").strip().splitlines()
        if line and line[0].strip().startswith("http"):
            return line[0].strip().rstrip("/")
    except OSError:
        pass
    return DIRECT


def origin() -> str:
    """The server root (without /v1): queue stats live at <origin>/queue/stats."""
    url = base_url()
    return url[: -len("/v1")] if url.endswith("/v1") else url
