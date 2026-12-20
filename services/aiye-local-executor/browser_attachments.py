"""Bounded text-file payloads for browser upload, kept out of delivery traces."""
from __future__ import annotations

import hashlib
import json
import re

MAX_FILES = 4
MAX_BYTES = 64 * 1024


def prepare(raw: list[dict] | None) -> tuple[list[dict], str]:
    if raw is None or raw == []:
        return [], ""
    if not isinstance(raw, list) or len(raw) > MAX_FILES:
        raise ValueError("ATTACHMENTS_LIMIT")
    result = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("ATTACHMENT_INVALID")
        name, content = item.get("name"), item.get("content")
        if not isinstance(name, str) or not re.fullmatch(r"[^/\\\x00-\x1f\x7f]{1,120}", name) or name in (".", ".."):
            raise ValueError("ATTACHMENT_NAME_INVALID")
        if not isinstance(content, str) or not content:
            raise ValueError("ATTACHMENT_CONTENT_INVALID")
        result.append({"name": name, "content": content, "type": "text/plain;charset=utf-8"})
    # Bound actual JSON bytes, not character count; no file path or external URL is accepted.
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise ValueError("ATTACHMENTS_TOO_LARGE")
    return result, hashlib.sha256(encoded).hexdigest()
