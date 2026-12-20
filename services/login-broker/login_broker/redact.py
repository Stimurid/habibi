"""Keep credential material out of every string that leaves the broker."""

from __future__ import annotations

import re

REDACTED = "<REDACTED>"

_PATTERNS = (
    re.compile(
        r"""(?i)["']?\b(password|passwd|pwd|secret|token|api[_-]?key|authorization)\b["']?\s*[:=]\s*["']?[^\s"'&,;}]+"""
    ),
    re.compile(r"(?i)Authorization:\s*\S+(\s+\S+)?"),
    re.compile(r"(?i)https?://[^\s/@:]+:[^\s/@]+@"),
)


def _replace_value(text: str, secret: str) -> str:
    """Replace the stored value. Short values match only as whole tokens.

    A one- or two-character password must not survive anywhere, but a plain
    substring replace of such a value would also shred ordinary prose, so the
    boundary form is used instead: `password=z`, `"z"`, `z&` are still caught.
    """
    if len(secret) >= 3:
        return text.replace(secret, REDACTED)
    pattern = re.compile(r"(?<![\w])" + re.escape(secret) + r"(?![\w])")
    return pattern.sub(REDACTED, text)


class Redactor:
    """Replaces every known secret value and every password-shaped fragment."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        self._secrets = [s for s in (secrets or []) if s]

    def __call__(self, text: str) -> str:
        if not isinstance(text, str):
            text = str(text)
        out = text
        for secret in self._secrets:
            out = _replace_value(out, secret)
        for pattern in _PATTERNS:
            out = pattern.sub(lambda m: REDACTED if m.group(0).startswith("<") else _mask(m), out)
        return out

    def deep(self, value):
        if isinstance(value, str):
            return self(value)
        if isinstance(value, list):
            return [self.deep(item) for item in value]
        if isinstance(value, dict):
            return {key: self.deep(item) for key, item in value.items()}
        return value


def _mask(match: re.Match) -> str:
    text = match.group(0)
    if "://" in text:
        return REDACTED
    head, sep, _ = text.partition("=")
    if not sep:
        head, sep, _ = text.partition(":")
    return f"{head}{sep}{REDACTED}"


def clean_error(exc: BaseException, redactor: Redactor) -> dict:
    """Exception text can carry URLs, headers or bodies; keep only the type and a redacted message."""
    message = redactor(str(exc)).strip().replace("\n", " ")
    return {"type": type(exc).__name__, "message": message[:300]}
