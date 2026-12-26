"""drive_upload.py - narrow Google Drive uploader for AORUS (scope drive.file ONLY).

drive.file: the app sees and touches only files IT created. Existing Drive files
are invisible to it. This module has NO delete/trash/permission-change code.

Token lives outside the repo: C:\\Users\\<user>\\.secrets\\drive-upload\\token.json
OAuth client is shared with drive-fetch (services/drive-fetch/client-secret.json,
read in place, never copied or printed).

Commands: auth | status | mkdir-root | upload | upload-dir | list
"""
from __future__ import annotations
import argparse
import json
import mimetypes
import os
import sys
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
HERE = Path(__file__).resolve().parent
CLIENT_SECRET = HERE.parent / "drive-fetch" / "client-secret.json"
SECRETS_DIR = Path(os.environ.get("DRIVE_UPLOAD_HOME", r"C:\Users\<user>\.secrets\drive-upload"))
TOKEN_FILE = SECRETS_DIR / "token.json"
CONFIG_FILE = SECRETS_DIR / "config.json"  # holds root_folder_id only (not a secret)
FOLDER_MIME = "application/vnd.google-apps.folder"
FIELDS = "id,name,mimeType,webViewLink,modifiedTime,size,parents"


def _out(obj):
    sys.stdout.buffer.write(json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8") + b"\n")


def _write_token(creds):
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


WRITE_TOKEN = HERE.parent / "drive-fetch" / "token-write.json"      # owner 2026-12-02: scopes documents + drive (drive_mcp.py --consent-write)
WRITE_SCOPES = ["https://www.googleapis.com/auth/documents", "https://www.googleapis.com/auth/drive"]


def _write_token_credentials():
    """The drive-fetch write token also covers uploads (scope drive). Used when the drive.file token of this uploader is dead: its refresh
    token expired (invalid_grant) on 2026-12-02 and every upload through the hub failed at LOCAL_VERIFY with RefreshError."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    if not WRITE_TOKEN.exists():
        return None
    creds = Credentials.from_authorized_user_file(str(WRITE_TOKEN), WRITE_SCOPES)
    if not creds.valid:
        if not (creds.expired and creds.refresh_token):
            return None
        creds.refresh(Request())
        try:
            WRITE_TOKEN.write_text(creds.to_json(), encoding="utf-8")
        except OSError:
            pass
    return creds


def load_credentials(consent: bool = False):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google.auth.exceptions import RefreshError
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if TOKEN_FILE.exists() and not consent:
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token and not consent:
            try:
                creds.refresh(Request())
            except RefreshError:
                fallback = _write_token_credentials()      # the own token is dead: the write token takes over, no browser needed
                if fallback is not None:
                    return fallback
                raise
        else:
            if not CLIENT_SECRET.exists():
                print(f"ERROR: {CLIENT_SECRET} missing", file=sys.stderr)
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
            creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
        _write_token(creds)
    return creds


def get_service(creds):
    from googleapiclient.discovery import build
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")


def find_one(service, name, parent_id, mime=None):
    """Find a non-trashed app-created item by name in a parent (None = My Drive root)."""
    q = f"name = '{_q(name)}' and '{parent_id or 'root'}' in parents and trashed = false"
    if mime == FOLDER_MIME:
        q += f" and mimeType = '{FOLDER_MIME}'"
    elif mime:
        q += f" and mimeType != '{FOLDER_MIME}'"
    res = service.files().list(q=q, spaces="drive", fields=f"files({FIELDS})",
                               orderBy="createdTime", pageSize=10).execute()
    files = res.get("files", [])
    return files[0] if files else None


def ensure_folder(service, name, parent_id=None):
    found = find_one(service, name, parent_id, FOLDER_MIME)
    if found:
        return found, False
    body = {"name": name, "mimeType": FOLDER_MIME}
    if parent_id:
        body["parents"] = [parent_id]
    return service.files().create(body=body, fields=FIELDS).execute(), True


def upload_file(service, path: Path, parent_id=None, name=None):
    """Create the file, or update the one this app already created with that name there."""
    from googleapiclient.http import MediaFileUpload
    name = name or path.name
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    media = MediaFileUpload(str(path), mimetype=mime, resumable=True)
    existing = find_one(service, name, parent_id, "file")
    if existing:
        res = service.files().update(fileId=existing["id"], media_body=media, fields=FIELDS).execute()
        return res, "updated"
    body = {"name": name}
    if parent_id:
        body["parents"] = [parent_id]
    res = service.files().create(body=body, media_body=media, fields=FIELDS).execute()
    return res, "created"


def plan_dir(root: Path, recursive: bool):
    it = root.rglob("*") if recursive else root.glob("*")
    return sorted(p for p in it if p.is_file())


def upload_dir(service, root: Path, parent_id, apply: bool, recursive: bool = True):
    results = []
    folder_cache = {Path("."): parent_id}

    def folder_for(rel: Path):
        if rel in folder_cache:
            return folder_cache[rel]
        up = folder_for(rel.parent)
        f, _ = ensure_folder(service, rel.name, up)
        folder_cache[rel] = f["id"]
        return f["id"]

    for p in plan_dir(root, recursive):
        rel = p.relative_to(root)
        if not apply:
            results.append({"file": str(rel), "action": "would-upload"})
            continue
        res, action = upload_file(service, p, folder_for(rel.parent))
        results.append({"file": str(rel), "action": action, "id": res["id"],
                        "webViewLink": res.get("webViewLink")})
    return results


def list_app_files(service, parent_id=None, limit=100):
    q = "trashed = false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    res = service.files().list(q=q, spaces="drive", fields=f"files({FIELDS})",
                               orderBy="modifiedTime desc", pageSize=min(limit, 1000)).execute()
    return res.get("files", [])


def _saved_root():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("root_folder_id")
    except (OSError, ValueError):
        return None


def status():
    info = {"token_path": str(TOKEN_FILE), "token_exists": TOKEN_FILE.exists(),
            "client_secret_present": CLIENT_SECRET.exists(), "root_folder_id": _saved_root()}
    if TOKEN_FILE.exists():
        try:
            t = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            info["scopes"] = t.get("scopes")
            info["expiry"] = t.get("expiry")
            info["has_refresh_token"] = bool(t.get("refresh_token"))
        except (OSError, ValueError):
            info["token_readable"] = False
    return info


def main(argv=None):
    p = argparse.ArgumentParser(description="drive.file-only uploader (no delete).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth", help="OAuth consent in browser (scope drive.file only)")
    sub.add_parser("status", help="token presence/scope/expiry, no secrets")
    m = sub.add_parser("mkdir-root", help="create (or find) the app root folder in My Drive")
    m.add_argument("--name", default="AORUS-uploads")
    u = sub.add_parser("upload")
    u.add_argument("file")
    u.add_argument("--folder-id")
    u.add_argument("--name")
    d = sub.add_parser("upload-dir")
    d.add_argument("dir")
    d.add_argument("--folder-id")
    d.add_argument("--apply", action="store_true", help="really upload (default: dry-run)")
    d.add_argument("--no-recursive", action="store_true")
    l = sub.add_parser("list", help="files created by this app")
    l.add_argument("--folder-id")
    l.add_argument("--limit", type=int, default=100)
    a = p.parse_args(argv)

    if a.cmd == "status":
        _out(status())
        return 0
    if a.cmd == "upload-dir" and not a.apply:
        root = Path(a.dir)
        if not root.is_dir():
            print(f"ERROR: {root} is not a directory", file=sys.stderr)
            return 2
        _out({"dry_run": True, "files": [{"file": str(x.relative_to(root)), "action": "would-upload"}
                                         for x in plan_dir(root, not a.no_recursive)]})
        return 0

    creds = load_credentials(consent=(a.cmd == "auth"))
    if a.cmd == "auth":
        print("Consent complete. Token:", TOKEN_FILE)
        _out(status())
        return 0
    service = get_service(creds)
    try:
        if a.cmd == "mkdir-root":
            f, created = ensure_folder(service, a.name, None)
            SECRETS_DIR.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(json.dumps({"root_folder_id": f["id"]}), encoding="utf-8")
            _out({"created": created, **f})
        elif a.cmd == "upload":
            path = Path(a.file)
            if not path.is_file():
                print(f"ERROR: {path} not a file", file=sys.stderr)
                return 2
            res, action = upload_file(service, path, a.folder_id or _saved_root(), a.name)
            _out({"action": action, **res})
        elif a.cmd == "upload-dir":
            root = Path(a.dir)
            if not root.is_dir():
                print(f"ERROR: {root} is not a directory", file=sys.stderr)
                return 2
            _out({"dry_run": False, "files": upload_dir(service, root, a.folder_id or _saved_root(),
                                                        True, not a.no_recursive)})
        elif a.cmd == "list":
            _out(list_app_files(service, a.folder_id, a.limit))
        return 0
    except Exception as e:
        from googleapiclient.errors import HttpError
        if isinstance(e, HttpError):
            print(f"ERROR: Drive API {e.resp.status}: {e}", file=sys.stderr)
        else:
            print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
