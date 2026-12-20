"""Provider-qualified browser chat identity. Browser accounts stay in the browser."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
IDS = {"chatgpt": UUID, "gemini": r"[0-9a-f]{8,128}", "claude": UUID}


def target(ref: str) -> tuple[str, str] | None:
    value = str(ref or "").strip()
    if "://" in value:
        try:
            url = urlsplit(value)
            if url.scheme != "https" or url.username or url.password or url.port not in (None, 443):
                return None
        except ValueError:
            return None
        host, path = (url.hostname or "").lower(), url.path.rstrip("/")
        if host in ("chatgpt.com", "chat.openai.com"):
            provider, pattern = "chatgpt", rf"/(?:g/[^/]+/)?c/({UUID})"
        elif host == "gemini.google.com":
            provider, pattern = "gemini", rf"/(?:u/[0-9]+/)?app/({IDS['gemini']})"
        elif host == "claude.ai":
            provider, pattern = "claude", rf"/chat/({UUID})"
        else:
            return None
        match = re.fullmatch(pattern, path, re.I)
        return (provider, match[1].lower()) if match else None
    provider, sep, ident = value.lower().partition(":")
    if not sep:
        provider, ident = "chatgpt", provider
    if provider not in IDS or not re.fullmatch(IDS[provider], ident):
        return None
    return provider, ident


def address(ref: str) -> str | None:
    parsed = target(ref)
    return f"{parsed[0]}:{parsed[1]}" if parsed else None


def legacy_key(ref: str) -> str | None:
    """Keep bare ChatGPT UUID callers compatible; all other providers stay qualified."""
    parsed = target(ref)
    if not parsed:
        return None
    return parsed[1] if parsed[0] == "chatgpt" else f"{parsed[0]}:{parsed[1]}"


def wire(ref: str) -> dict[str, str]:
    parsed = target(ref)
    if not parsed:
        raise ValueError("INVALID_BROWSER_CHAT")
    provider, ident = parsed
    return {"conversationId": ident, **({"provider": provider} if provider != "chatgpt" else {})}
