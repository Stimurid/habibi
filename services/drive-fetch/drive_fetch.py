"""drive_fetch.py — narrow read-only Google Drive fetcher for local carriers.

Purpose:
  Give OpenClaw / Codex CLI / Claude Code / any local runtime a way to obtain
  the authoritative body of a Google Drive object by stable provider ID,
  headless, without paid LLM API usage.

Auth model:
  OAuth2 Desktop client, refresh token cached locally.
  Scope: drive.readonly (read-only, no write, no metadata modification).

Owner action required ONCE:
  1. Create Google Cloud project + OAuth 2.0 Client ID (Desktop app).
  2. Download client secrets JSON.
  3. Place at C:\\AI\\llm\\drive-fetch\\client-secret.json
  4. Run:  python drive_fetch.py --consent
     Browser opens, click through Google consent screen.
  5. Refresh token stored in token.json in this folder (0600, gitignored).

Usage after consent:
  python drive_fetch.py --id <stable-drive-id> --mime md
                                                    pdf
                                                    docx
                                                    raw          (binary/text non-gdoc)
  python drive_fetch.py --id <id> --mime md --out path/to/save.md
  python drive_fetch.py --id <id> --meta-only       (revision, modifiedTime, size, mimeType)
  python drive_fetch.py --id <id> --tabs-json       (Google Doc tabs with text and stable tab IDs)

Exit codes:
  0  success
  1  missing/invalid client secret or token
  2  arg error
  3  API error (rate limit, permission, not found)
  4  local write error
"""

from __future__ import annotations
import argparse
import io
import json
import os
import sys
from pathlib import Path
from typing import Optional

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
HERE = Path(__file__).parent
CLIENT_SECRET = Path(os.environ.get("DRIVE_FETCH_CLIENT_SECRET", HERE / "client-secret.json"))
TOKEN_FILE = Path(os.environ.get("DRIVE_FETCH_TOKEN", HERE / "token.json"))

# Google Doc mime -> export mime
GDOC_EXPORT_MAP = {
    "md": "text/markdown",
    "txt": "text/plain",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "html": "text/html",
}


def load_credentials(consent: bool = False):
    """Load cached refresh token; if missing or --consent, run installed-app flow."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if TOKEN_FILE.exists() and not consent:
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token and not consent:
            creds.refresh(Request())
        else:
            if not CLIENT_SECRET.exists():
                print(f"ERROR: {CLIENT_SECRET} missing. See README.md §1.", file=sys.stderr)
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except OSError:
            pass
    return creds


def get_service(creds):
    from googleapiclient.discovery import build
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def get_docs_service(creds):
    from googleapiclient.discovery import build
    return build("docs", "v1", credentials=creds, cache_discovery=False)


def _structural_text(content: list[dict]) -> str:
    parts: list[str] = []
    for item in content or []:
        paragraph = item.get("paragraph")
        if paragraph:
            for element in paragraph.get("elements", []):
                parts.append(element.get("textRun", {}).get("content", ""))
        table = item.get("table")
        if table:
            for row in table.get("tableRows", []):
                for cell in row.get("tableCells", []):
                    parts.append(_structural_text(cell.get("content", [])))
        toc = item.get("tableOfContents")
        if toc:
            parts.append(_structural_text(toc.get("content", [])))
    return "".join(parts)


def fetch_doc_tabs(creds, file_id: str) -> list[dict]:
    """Return every Google Doc tab, including nested tabs, in display order."""
    doc = get_docs_service(creds).documents().get(
        documentId=file_id, includeTabsContent=True
    ).execute()
    result: list[dict] = []

    def visit(tabs: list[dict], depth: int = 0) -> None:
        for position, tab in enumerate(tabs or []):
            props = tab.get("tabProperties", {})
            result.append({
                "tab_id": props.get("tabId", ""),
                "title": props.get("title", ""),
                "index": props.get("index", position),
                "depth": depth,
                "text": _structural_text(tab.get("documentTab", {}).get("body", {}).get("content", [])),
            })
            visit(tab.get("childTabs", []), depth + 1)

    visit(doc.get("tabs", []))
    # Old single-tab documents may omit tabs even with includeTabsContent.
    if not result and doc.get("body"):
        result.append({"tab_id": "", "title": doc.get("title", ""), "index": 0,
                       "depth": 0, "text": _structural_text(doc["body"].get("content", []))})
    return result


def fetch_metadata(service, file_id: str) -> dict:
    return service.files().get(
        fileId=file_id,
        fields="id,name,mimeType,modifiedTime,headRevisionId,size,md5Checksum",
    ).execute()


DOC_MIME = "application/vnd.google-apps.document"
FOLDER_MIME = "application/vnd.google-apps.folder"


def _quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _list(service, q: str, limit: int, **extra) -> list[dict]:
    """Metadata only, following result pages until ``limit`` items are collected."""
    items: list[dict] = []
    token = None
    while len(items) < limit:
        response = service.files().list(
            q=q, pageSize=min(100, limit - len(items)), pageToken=token,
            fields="nextPageToken,files(id,name,mimeType,modifiedTime,webViewLink)", **extra,
        ).execute()
        items += response.get("files", [])
        token = response.get("nextPageToken")
        if not token:
            break
    return items[:limit]


def search_files(service, query: str, limit: int = 10, docs_only: bool = False) -> list[dict]:
    """Search readable Drive files by full text and return metadata only."""
    q = f"trashed=false and fullText contains '{_quoted(query)}'"
    if docs_only:
        q += f" and mimeType='{DOC_MIME}'"
    return _list(service, q, max(1, min(int(limit), 200)), orderBy="modifiedTime desc")


def folder_files(service, name: str, limit: int = 40, docs_only: bool = False) -> list[dict]:
    """Files under folders whose name has this word prefix, subfolders included."""
    limit = max(1, min(int(limit), 200))
    pending = [item["id"] for item in _list(
        service, f"trashed=false and mimeType='{FOLDER_MIME}' and name contains '{_quoted(name)}'", 10)]
    seen: set[str] = set()
    out: list[dict] = []
    while pending and len(out) < limit and len(seen) < 100:
        folder = pending.pop(0)
        if folder in seen:
            continue
        seen.add(folder)
        for item in _list(service, f"trashed=false and '{folder}' in parents", 500):
            if item["mimeType"] == FOLDER_MIME:
                pending.append(item["id"])
            elif not docs_only or item["mimeType"] == DOC_MIME:
                out.append(item)
    return out[:limit]


def fetch_body(service, file_id: str, mime: str) -> bytes:
    from googleapiclient.http import MediaIoBaseDownload
    meta = fetch_metadata(service, file_id)
    is_gdoc = meta["mimeType"].startswith("application/vnd.google-apps.")

    buf = io.BytesIO()
    if is_gdoc:
        if mime == "raw":
            print(f"ERROR: {file_id} is a Google Doc ({meta['mimeType']}); "
                  f"--mime raw not supported. Use md/pdf/docx/txt/html.",
                  file=sys.stderr)
            sys.exit(2)
        export_mime = GDOC_EXPORT_MAP.get(mime)
        if not export_mime:
            print(f"ERROR: unknown --mime {mime}. Choices: md, txt, pdf, docx, html, raw.",
                  file=sys.stderr)
            sys.exit(2)
        request = service.files().export_media(fileId=file_id, mimeType=export_mime)
    else:
        if mime not in ("raw", "md", "txt"):
            print(f"WARN: {file_id} is non-gdoc ({meta['mimeType']}); "
                  f"--mime {mime} ignored, fetching raw.", file=sys.stderr)
        request = service.files().get_media(fileId=file_id)

    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue()


def main():
    p = argparse.ArgumentParser(description="Read-only Google Drive body fetcher for local carriers.")
    p.add_argument("--consent", action="store_true",
                   help="Force OAuth consent flow (opens browser). Run once for setup.")
    p.add_argument("--id", help="Drive file stable provider ID.")
    p.add_argument("--mime", default="md",
                   help="Export mime for Google Docs: md|txt|pdf|docx|html. For non-gdoc: raw.")
    p.add_argument("--out", help="Write body to this local path instead of stdout.")
    p.add_argument("--meta-only", action="store_true",
                   help="Print metadata JSON only (no body fetch).")
    p.add_argument("--tabs-json", action="store_true",
                   help="Print Google Doc tabs as JSON with stable tab IDs and plain text.")
    p.add_argument("--search", help="Read-only full-text Drive search; returns metadata JSON.")
    p.add_argument("--folder", help="List files under Drive folders whose name contains these words; returns metadata JSON.")
    p.add_argument("--docs-only", action="store_true", help="With --search/--folder: Google Docs only.")
    p.add_argument("--limit", type=int, default=10, help="Maximum search results (1..200).")
    args = p.parse_args()

    creds = load_credentials(consent=args.consent)
    if args.consent and not args.id:
        print("Consent flow complete. Token cached at:", TOKEN_FILE)
        return 0

    if not args.id and not args.search and not args.folder:
        p.error("--id required (or --consent for setup).")

    service = get_service(creds)

    try:
        # UTF-8 safe stdout write — Windows default cp1251 cannot encode e.g. →
        def _print_json(obj):
            sys.stdout.buffer.write(json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8"))
            sys.stdout.buffer.write(b"\n")

        if args.search:
            _print_json({"query": args.search, "files": search_files(service, args.search, args.limit, args.docs_only)})
            return 0

        if args.folder:
            _print_json({"folder": args.folder, "files": folder_files(service, args.folder, args.limit, args.docs_only)})
            return 0

        if args.meta_only:
            meta = fetch_metadata(service, args.id)
            _print_json(meta)
            return 0

        if args.tabs_json:
            meta = fetch_metadata(service, args.id)
            if meta.get("mimeType") != "application/vnd.google-apps.document":
                print(f"ERROR: {args.id} is not a Google Doc.", file=sys.stderr)
                return 2
            payload = {"id": args.id, "name": meta.get("name"),
                       "modifiedTime": meta.get("modifiedTime"),
                       "tabs": fetch_doc_tabs(creds, args.id)}
            if args.out:
                out_path = Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                _print_json({"provider_id": args.id, "tabs": len(payload["tabs"]),
                             "local_path": str(out_path.resolve())})
            else:
                _print_json(payload)
            return 0

        body = fetch_body(service, args.id, args.mime)
        meta = fetch_metadata(service, args.id)

        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(body)
            import hashlib
            sha = hashlib.sha256(body).hexdigest()
            receipt = {
                "provider_id": args.id,
                "name": meta.get("name"),
                "mimeType": meta.get("mimeType"),
                "headRevisionId": meta.get("headRevisionId"),
                "modifiedTime": meta.get("modifiedTime"),
                "exported_mime": args.mime,
                "bytes": len(body),
                "sha256": sha,
                "local_path": str(out_path.resolve()),
            }
            _print_json(receipt)
        else:
            sys.stdout.buffer.write(body)
        return 0
    except Exception as e:
        from googleapiclient.errors import HttpError
        if isinstance(e, HttpError):
            print(f"ERROR: Drive API returned {e.resp.status}: {e}", file=sys.stderr)
            return 3
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
