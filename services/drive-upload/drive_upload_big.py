"""drive_upload_big.py - upload_local_source: one local file -> a Drive folder, resumable, idempotent, verified by read-back.

Own drive.file token first; a folder it cannot see (made by hand) is verified and written with the hub write token (scope drive). Never delete, never change sharing. Chunked (4 MB) with retries, so
large files do not die on the slow channel. Stages in the result: LOCAL_VERIFY / UPLOAD / DRIVE_READBACK.

  python drive_upload_big.py <local_path> <folder_id|ROOT> [--name NAME] [--sha256 EXPECTED] [--mime TYPE] [--no-readback]

Idempotent: a file with the same name in that folder, created by this app, with identical size and md5 is reused (no duplicate);
a same-name file with other content is NOT overwritten, the upload stops with error_code NAME_EXISTS_DIFFERENT.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _hashes(path: Path) -> tuple[str, str, int]:
    s, m, n = hashlib.sha256(), hashlib.md5(), 0
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            s.update(b); m.update(b); n += len(b)
    return s.hexdigest(), m.hexdigest(), n


def _service():
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build
    import drive_upload
    inner = httplib2.Http(timeout=600)
    inner.redirect_codes = inner.redirect_codes - {308}      # 308 = "Resume Incomplete", not a redirect
    creds = drive_upload.load_credentials()
    svc = build("drive", "v3", http=google_auth_httplib2.AuthorizedHttp(creds, http=inner), cache_discovery=False)
    # load_credentials() falls back to the write token when the own one is dead: report the real scope
    svc._aiye_scope = "drive" if "https://www.googleapis.com/auth/drive" in (creds.scopes or []) else "drive.file"
    return svc


def _wide_service():
    """Client on the hub write token (scope drive): sees folders the owner created by hand. Same build as _service()."""
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build
    import drive_upload
    creds = drive_upload._write_token_credentials()
    if creds is None:
        raise RuntimeError("WRITE_TOKEN_UNAVAILABLE: services/drive-fetch/token-write.json missing or not refreshable")
    inner = httplib2.Http(timeout=600)
    inner.redirect_codes = inner.redirect_codes - {308}
    return build("drive", "v3", http=google_auth_httplib2.AuthorizedHttp(creds, http=inner), cache_discovery=False)


def _folder_meta(svc, folder_id: str) -> dict[str, Any] | None:
    """The folder if this client can see it, is a folder and not trashed; else None."""
    try:
        m = svc.files().get(fileId=folder_id, fields="id,name,mimeType,trashed", supportsAllDrives=True).execute()
    except Exception:  # noqa: BLE001 - 404 for a drive.file token on a foreign folder is the expected case
        return None
    return m if m.get("mimeType") == "application/vnd.google-apps.folder" and not m.get("trashed") else None


def upload_local_source(path: str, folder_id: str, name: str = "", expected_sha256: str = "", mime: str = "",
                        readback: bool = True, svc=None, wide_svc=None) -> dict[str, Any]:
    p = Path(path)
    out: dict[str, Any] = {"status": "FAILED", "stage": "LOCAL_VERIFY", "source_path": str(p)}
    if not p.is_file():
        return {**out, "error_code": "NO_SOURCE", "next_action": "check the path"}
    sha, md5, size = _hashes(p)
    out.update(source_size=size, source_sha256=sha)
    if expected_sha256 and expected_sha256.lower() != sha:
        return {**out, "error_code": "SHA256_MISMATCH", "next_action": "the local file is not the expected one; do not upload"}
    name = name or p.name
    mime = mime or mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    try:
        parent = folder_id if folder_id != "ROOT" else None
        try:
            svc = svc or _service()
        except Exception:  # noqa: BLE001 - own token dead and no fallback: the wide client below may still work
            svc = None
        if parent:
            fm = _folder_meta(svc, parent) if svc else None
            out["token_scope"] = getattr(svc, "_aiye_scope", "drive.file")
            if fm is None:                       # not created by this app: a hand-made folder needs the write token (scope drive)
                svc = wide_svc or _wide_service()
                fm = _folder_meta(svc, parent)
                out["token_scope"] = "drive"
            if fm is None:
                return {**out, "folder_verified": False, "error_code": "FOLDER_NOT_FOUND",
                        "next_action": "the id is not an existing, non-trashed Drive folder visible to the hub tokens"}
            out.update(folder_verified=True, folder_name=fm.get("name"))
        elif svc is None:
            svc = wide_svc or _wide_service()
        q = f"name = '{name.replace(chr(39), chr(92) + chr(39))}' and trashed = false" + (f" and '{parent}' in parents" if parent else "")
        same = svc.files().list(q=q, fields="files(id,name,size,md5Checksum,parents,webViewLink)", pageSize=20).execute().get("files", [])
        out["stage"] = "UPLOAD"
        hit = next((f for f in same if f.get("md5Checksum") == md5 and int(f.get("size", -1)) == size), None)
        if hit:
            meta, reused = hit, True
        elif same:
            return {**out, "error_code": "NAME_EXISTS_DIFFERENT", "existing": [f["id"] for f in same],
                    "next_action": "a different file with this name is already there; pick another --name, nothing was overwritten"}
        else:
            from googleapiclient.http import MediaFileUpload
            req = svc.files().create(body={"name": name, **({"parents": [parent]} if parent else {})},
                                     media_body=MediaFileUpload(str(p), mimetype=mime, resumable=True, chunksize=4 << 20),
                                     fields="id,name,size,md5Checksum,parents,webViewLink")
            resp = None
            while resp is None:
                _, resp = req.next_chunk(num_retries=5)
            meta, reused = resp, False
        out.update(file_id=meta["id"], actual_parent_id=(meta.get("parents") or [None])[0], parents=meta.get("parents") or [], web_view_link=meta.get("webViewLink"),
                   drive_size=int(meta.get("size", -1)), duplicate_reused=reused)
        if readback:
            out["stage"] = "DRIVE_READBACK"
            import io
            from googleapiclient.http import MediaIoBaseDownload
            h, buf, n = hashlib.sha256(), io.BytesIO(), 0
            dl = MediaIoBaseDownload(buf, svc.files().get_media(fileId=meta["id"]), chunksize=8 << 20)
            done = False
            while not done:
                _, done = dl.next_chunk(num_retries=5)
                data = buf.getvalue(); h.update(data); n += len(data); buf.seek(0); buf.truncate()
            out.update(readback_size=n, readback_sha256=h.hexdigest())
            if h.hexdigest() != sha:
                return {**out, "error_code": "READBACK_MISMATCH", "next_action": "bytes on Drive differ from the source; do not use the Drive copy"}
        out.update(status="OK", error_code=None, next_action=None)
        return out
    except Exception as e:  # noqa: BLE001 - typed result, never a bare traceback
        return {**out, "error_code": type(e).__name__, "detail": str(e)[:300], "next_action": "retry; the call is idempotent"}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path"); ap.add_argument("folder")
    ap.add_argument("--name", default=""); ap.add_argument("--sha256", default=""); ap.add_argument("--mime", default="")
    ap.add_argument("--no-readback", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    r = upload_local_source(a.path, a.folder, a.name, a.sha256, a.mime, not a.no_readback)
    r["seconds"] = round(time.time() - t0, 1)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    sys.exit(0 if r["status"] == "OK" else 1)
