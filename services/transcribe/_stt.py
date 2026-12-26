"""POST audio to local Whisper as multipart/form-data (stdlib only)."""
from __future__ import annotations

import json
import mimetypes
import secrets
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

WHISPER_URL = "http://127.0.0.1:8787/v1/audio/transcriptions"
API_KEY = "local"


def _multipart(fields: dict[str, str], file_field: str, file_path: Path) -> tuple[bytes, str]:
    boundary = "----transcribe" + secrets.token_hex(16)
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'.encode()
    )
    chunks.append(f"Content-Type: {ctype}\r\n\r\n".encode())
    chunks.append(file_path.read_bytes())
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def transcribe(
    audio: Path,
    language: str | None = "ru",
    model: str = "whisper-1",
    timeout: float = 7200.0,
) -> dict[str, Any]:
    fields = {"model": model, "response_format": "verbose_json"}
    if language:
        fields["language"] = language
    body, ctype = _multipart(fields, "file", audio)
    req = urllib.request.Request(
        WHISPER_URL, data=body, method="POST",
        headers={"Content-Type": ctype, "Authorization": f"Bearer {API_KEY}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body_text = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"whisper HTTP {e.code}: {body_text}") from e
    return json.loads(raw)
