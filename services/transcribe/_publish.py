"""Google Drive publication — skeleton.

v1 behaviour: detect google-api-python-client + google-auth; if missing,
raise PublishNotConfigured with an operator-facing message. The CLI then
puts the job into state 'awaiting_publish' rather than failing, so the
transcript is preserved and can be published manually (via MCP tool from
a Claude session, gdrive CLI, or Google Drive for Desktop).

v2 (TODO): first-run OAuth (client_secret.json + browser consent), token
cache under C:\\AI\\transcribe\\.gdrive\\, files.create with
mimeType=application/vnd.google-apps.document, verify via files.get.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


class PublishNotConfigured(RuntimeError):
    pass


def _try_import() -> bool:
    try:
        import googleapiclient.discovery  # noqa: F401
        import google.oauth2.credentials  # noqa: F401
        return True
    except Exception:
        return False


def publish(txt_path: Path, destination_folder_id: str, title: str) -> dict[str, Any]:
    if not _try_import():
        raise PublishNotConfigured(
            "Google Drive publish is not configured on this machine.\n"
            "  TXT:    " + str(txt_path) + "\n"
            "  Folder: " + destination_folder_id + "\n"
            "  Title:  " + title + "\n"
            "Options:\n"
            "  1) From a Claude session with the Drive MCP connector, "
            "import this TXT as a native Google Doc into the folder.\n"
            "  2) Configure OAuth locally: install google-api-python-client + "
            "google-auth-oauthlib, place client_secret.json under "
            "C:\\AI\\transcribe\\.gdrive\\, then rerun (v2 flow — not yet implemented in CLI)."
        )
    raise PublishNotConfigured(
        "Drive publish v2 (real upload) is not implemented in the CLI yet. "
        "Publish this TXT manually or via the Drive MCP connector."
    )
