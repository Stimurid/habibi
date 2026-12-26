"""Short-lived public image assets for Google Docs insertInlineImage.

Google fetches an image URL once during batchUpdate and stores its own copy.  A
random, expiring URL lets the owner use a local/private Drive image without
making the source file public or embedding credentials in the request.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

MAX_IMAGE_BYTES = 50 * 1024 * 1024
DEFAULT_TTL_SECONDS = 15 * 60
ASSET_DIR = Path(os.environ.get("AIYE_REMOTE_STATE", r"C:\AI\llm\aiye-executor\remote")) / "doc-image-assets"


class ImageAssetError(ValueError):
    pass


def detect_image(data: bytes, name: str = "") -> tuple[str, str]:
    """Return (mime, extension) after validating a Docs-supported raster signature."""
    if not data:
        raise ImageAssetError("IMAGE_EMPTY")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageAssetError(f"IMAGE_TOO_LARGE: {len(data)} bytes; maximum {MAX_IMAGE_BYTES}")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    raise ImageAssetError(f"IMAGE_FORMAT_UNSUPPORTED: {name or 'bytes'}; use PNG, JPEG, or GIF")


def _cleanup(now: float | None = None) -> None:
    now = now or time.time()
    try:
        records = list(ASSET_DIR.glob("*.json"))
    except OSError:
        return
    for record in records:
        try:
            meta = json.loads(record.read_text(encoding="utf-8"))
            expired = float(meta.get("expires_at") or 0) < now
        except (OSError, ValueError, TypeError):
            expired = True
            meta = {}
        if not expired:
            continue
        try:
            (ASSET_DIR / str(meta.get("file") or "")).unlink(missing_ok=True)
            record.unlink(missing_ok=True)
        except OSError:
            pass


def stage_bytes(data: bytes, name: str, public_url: str,
                ttl_seconds: int = DEFAULT_TTL_SECONDS) -> dict[str, Any]:
    """Stage validated image bytes and return an unguessable HTTPS fetch URL."""
    if not str(public_url).startswith("https://"):
        raise ImageAssetError("PUBLIC_HTTPS_REQUIRED: AIYE_REMOTE_PUBLIC_URL must be https://")
    mime, extension = detect_image(data, name)
    ttl = max(60, min(int(ttl_seconds), 3600))
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup()
    token = secrets.token_urlsafe(32)
    filename = f"{token}{extension}"
    image_path = ASSET_DIR / filename
    record_path = ASSET_DIR / f"{token}.json"
    image_path.write_bytes(data)
    meta = {
        "token": token,
        "file": filename,
        "mime_type": mime,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "created_at": time.time(),
        "expires_at": time.time() + ttl,
    }
    record_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {**meta, "uri": f"{str(public_url).rstrip('/')}/doc-image/{token}"}


def read_asset(token: str, now: float | None = None) -> tuple[dict[str, Any], bytes]:
    """Read one live staged asset. The token is the only public capability."""
    if not token or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in token):
        raise ImageAssetError("IMAGE_ASSET_NOT_FOUND")
    now = now or time.time()
    record = ASSET_DIR / f"{token}.json"
    try:
        meta = json.loads(record.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise ImageAssetError("IMAGE_ASSET_NOT_FOUND") from exc
    if meta.get("token") != token or float(meta.get("expires_at") or 0) < now:
        release(token)
        raise ImageAssetError("IMAGE_ASSET_EXPIRED")
    image_path = ASSET_DIR / str(meta.get("file") or "")
    try:
        image_path.resolve().relative_to(ASSET_DIR.resolve())
        data = image_path.read_bytes()
    except (OSError, ValueError) as exc:
        raise ImageAssetError("IMAGE_ASSET_NOT_FOUND") from exc
    mime, _ = detect_image(data, image_path.name)
    if mime != meta.get("mime_type") or hashlib.sha256(data).hexdigest() != meta.get("sha256"):
        raise ImageAssetError("IMAGE_ASSET_INTEGRITY_FAILED")
    return meta, data


def release(token: str) -> None:
    """Remove a staged asset after Google has copied it."""
    try:
        record = ASSET_DIR / f"{token}.json"
        meta = json.loads(record.read_text(encoding="utf-8"))
        (ASSET_DIR / str(meta.get("file") or "")).unlink(missing_ok=True)
        record.unlink(missing_ok=True)
    except (FileNotFoundError, OSError, ValueError):
        pass
