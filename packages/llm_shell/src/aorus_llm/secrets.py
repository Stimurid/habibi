"""Secret broker wrapper. Resolves `secret://` URIs via Proteus.

Depends on `proteus.secrets.broker` which must be importable. We don't vendor
it — we expect `PYTHONPATH=C:\\projects\\Proteus\\src` or Proteus installed
as a package.

Rules:
- Never log plaintext.
- Never return plaintext from a function that could be stringified into a log.
- Caller gets the string back only to immediately pass to LiteLLM, nowhere else.
"""

from __future__ import annotations

import os
import sys
from typing import Optional


class SecretUnavailableError(RuntimeError):
    """Proteus broker not importable OR secret not stored."""


def _ensure_proteus_on_path() -> None:
    """Add C:\\projects\\Proteus\\src to sys.path if not already there."""
    proteus_src = r"C:\projects\Proteus\src"
    if proteus_src not in sys.path and os.path.isdir(proteus_src):
        sys.path.insert(0, proteus_src)


def resolve(secret_uri: Optional[str]) -> Optional[str]:
    """Resolve a `secret://NAME` URI to plaintext via Proteus broker.

    None in → None out (caller handles missing key themselves).
    """
    if secret_uri is None:
        return None
    if not secret_uri.startswith("secret://"):
        raise SecretUnavailableError(
            f"resolve() expected a secret:// URI, got: {secret_uri[:20]!r}..."
        )
    _ensure_proteus_on_path()
    try:
        from proteus.secrets import broker  # type: ignore[import-not-found]
    except ImportError as e:
        raise SecretUnavailableError(
            f"proteus.secrets.broker not importable (PYTHONPATH?): {e}"
        ) from e
    try:
        return broker.get_secret(secret_uri)
    except broker.SecretNotFoundError as e:
        raise SecretUnavailableError(
            f"secret not stored in Windows Credential Manager: {secret_uri}. "
            f"Use `python -m aorus_llm.cli put-secret {secret_uri}` to store it."
        ) from e


def put(secret_uri: str, plaintext: str, label: Optional[str] = None) -> dict:
    """Store a secret via Proteus broker. Returns metadata dict WITHOUT plaintext."""
    _ensure_proteus_on_path()
    from proteus.secrets import broker  # type: ignore[import-not-found]
    return broker.put_secret(secret_uri, plaintext, label=label)


def describe(secret_uri: str) -> dict:
    """Return metadata about a secret (never plaintext)."""
    _ensure_proteus_on_path()
    from proteus.secrets import broker  # type: ignore[import-not-found]
    return broker.describe_secret(secret_uri)


def delete(secret_uri: str) -> bool:
    _ensure_proteus_on_path()
    from proteus.secrets import broker  # type: ignore[import-not-found]
    return broker.delete_secret(secret_uri)
