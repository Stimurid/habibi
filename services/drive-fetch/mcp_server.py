"""mcp_server.py — Read-only Google Drive MCP server for OpenClaw and other callers.

Exposes two tools over MCP stdio transport:
  - drive_fetch_meta(provider_id): metadata only
  - drive_fetch_body(provider_id, mime, out_path): body + sha256 + metadata

Uses the same OAuth2 Desktop credentials as drive_fetch.py (shared token.json).
Scope: drive.readonly (read-only, no write).

Transport: stdio (OpenClaw mcp add --command <python> --arg mcp_server.py).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

HERE = Path(__file__).parent
CLIENT_SECRET = HERE / "client-secret.json"
TOKEN_FILE = HERE / "token.json"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

GDOC_EXPORT_MAP = {
    "md": "text/markdown",
    "txt": "text/plain",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "html": "text/html",
}

mcp = MCPServer("drive-fetch")


def _load_credentials():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request

    if not TOKEN_FILE.exists():
        raise RuntimeError(
            f"token.json not found at {TOKEN_FILE}. "
            "Run drive_fetch.py --consent first to obtain credentials."
        )
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        else:
            raise RuntimeError(
                "Credentials invalid and cannot be refreshed. "
                "Run drive_fetch.py --consent to re-authorize."
            )
    return creds


def _get_service():
    from googleapiclient.discovery import build
    creds = _load_credentials()
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _fetch_metadata(service, file_id: str) -> dict:
    return service.files().get(
        fileId=file_id,
        fields="id,name,mimeType,modifiedTime,headRevisionId,size,md5Checksum",
    ).execute()


def _fetch_body(service, file_id: str, mime: str) -> bytes:
    from googleapiclient.http import MediaIoBaseDownload
    meta = _fetch_metadata(service, file_id)
    is_gdoc = meta["mimeType"].startswith("application/vnd.google-apps.")
    buf = io.BytesIO()
    if is_gdoc:
        if mime == "raw":
            raise ValueError(
                f"{file_id} is a Google Doc ({meta['mimeType']}); --mime raw not supported. "
                "Use md/pdf/docx/txt/html."
            )
        export_mime = GDOC_EXPORT_MAP.get(mime)
        if not export_mime:
            raise ValueError(f"unknown mime {mime}; choices: md, txt, pdf, docx, html, raw")
        request = service.files().export_media(fileId=file_id, mimeType=export_mime)
    else:
        request = service.files().get_media(fileId=file_id)
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue()


@mcp.tool()
def drive_fetch_meta(provider_id: str) -> dict[str, Any]:
    """Fetch metadata for a Google Drive file by stable provider ID.

    Returns id, name, mimeType, modifiedTime, headRevisionId, size, md5Checksum.
    Does NOT fetch body. Read-only.

    Args:
        provider_id: Stable Drive file ID (e.g., "1ExampleDocIdExampleDocIdExampleDocId0000000").
    """
    service = _get_service()
    meta = _fetch_metadata(service, provider_id)
    meta["snapshot_kind_hint"] = (
        "NATIVE_EXPORT_RENDERING"
        if meta["mimeType"].startswith("application/vnd.google-apps.")
        else "RAW_PROVIDER_BYTES"
    )
    return meta


@mcp.tool()
def drive_fetch_body(
    provider_id: str,
    mime: str = "md",
    out_path: str | None = None,
    return_body_inline: bool = False,
) -> dict[str, Any]:
    """Fetch body of a Google Drive file by stable provider ID.

    For Google Docs/Sheets/Slides: exports via mime (md|txt|pdf|docx|html).
    For non-Workspace files: fetches raw bytes (mime=raw ignored, actual mime from provider).

    Args:
        provider_id: Stable Drive file ID.
        mime: Export mime for Google Docs. Choices: md, txt, pdf, docx, html, raw.
        out_path: Optional local path to write the body to. Parent dir will be created.
        return_body_inline: If True AND no out_path, return body as base64-encoded 'body_base64' field.
            If False and no out_path, return without body (only metadata + bytes/sha).

    Returns:
        Receipt dict with provider_id, name, mimeType, modifiedTime, headRevisionId,
        exported_mime, bytes, sha256, local_path (if out_path), snapshot_kind,
        and optionally body_base64 (if return_body_inline=True and no out_path).

    Per Archivarius v05 §2 snapshot taxonomy: sha256 identifies this retrieved snapshot,
    NOT the native Google Doc. Two authorized exports can produce different bytes.
    """
    service = _get_service()
    meta = _fetch_metadata(service, provider_id)
    body = _fetch_body(service, provider_id, mime)
    sha = hashlib.sha256(body).hexdigest()
    is_gdoc = meta["mimeType"].startswith("application/vnd.google-apps.")
    snapshot_kind = "NATIVE_EXPORT_RENDERING" if is_gdoc else "RAW_PROVIDER_BYTES"

    result: dict[str, Any] = {
        "provider_id": provider_id,
        "name": meta.get("name"),
        "provider_native_mime": meta.get("mimeType"),
        "headRevisionId": meta.get("headRevisionId"),
        "modifiedTime": meta.get("modifiedTime"),
        "exported_mime": mime,
        "bytes": len(body),
        "sha256": sha,
        "snapshot_kind": snapshot_kind,
        "snapshot_disclosure": (
            "sha256 identifies this exported rendering; NOT provider byte identity (v05 §3)"
            if is_gdoc
            else "sha256 identifies retrieved stored bytes; may be provider-byte claim per v05 §2 RAW_PROVIDER_BYTES"
        ),
    }

    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
        result["local_path"] = str(p.resolve())
    elif return_body_inline:
        result["body_base64"] = base64.b64encode(body).decode("ascii")

    return result


if __name__ == "__main__":
    mcp.run()
