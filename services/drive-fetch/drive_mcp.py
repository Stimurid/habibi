"""drive_mcp.py - Google Drive tools for hub job agents (stdio MCP, stdlib JSON-RPC + google-api-python-client).

Owner 2026-11-26: agents of hub jobs (claude -p, codex, cursor-agent, opencode) have no Drive connector, so jobs that
link to Drive failed SOURCE_UNAVAILABLE. The hub now attaches THIS server to the agent at launch; the agent reads Drive
on demand: search, read a Doc/Sheet/Slides/text file as text, list a folder, and download a binary / zip into its
working directory only when it really needs the file.

Read tools use the drive-fetch token (token.json, scope drive.readonly). Edit tools (replace text in a Doc, append to a
Doc, write Sheet values, upload a file / a new version of a file) use a SEPARATE token, token-write.json (scope drive),
which only the owner can create, once:  python drive_mcp.py --consent-write
Without it the edit tools answer WRITE_TOKEN_MISSING. Edit tools are not listed when DRIVE_MCP_READONLY=1 (audit jobs).

No dependency on the `mcp` package (not installed for the hub's Python). Tokens never appear in any output.

  python drive_mcp.py                 # stdio MCP server
  python drive_mcp.py --selftest      # exit 0 "OK" when the read token works (the hub's health check)
  python drive_mcp.py --consent-write # OWNER ONLY: browser sign-in, writes token-write.json
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
CLIENT_SECRET = HERE / "client-secret.json"
TOKEN_FILE = HERE / "token.json"
WRITE_TOKEN_FILE = HERE / "token-write.json"
READ_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
# Owner 2026-11-30: Google Docs only. Owner 2026-12-02 widened it: documents (Docs API: append, comments, suggestions) + drive (create / replace Docs in any
# folder, upload, Sheets values). The tools never delete or trash anything; the hub's doc_write tools return a read-back check with every write.
WRITE_SCOPES = ["https://www.googleapis.com/auth/documents", "https://www.googleapis.com/auth/drive"]
CACHE_DIR = Path(os.environ.get("DRIVE_MCP_CACHE", r"C:\AI\llm\aiye-executor\drive-cache"))
CACHE_MAX_BYTES = int(os.environ.get("DRIVE_MCP_CACHE_MAX_BYTES", str(12 * 1024 ** 3)))
MAX_UNZIP_BYTES = 2 * 1024 ** 3
READ_MAX_CHARS = 60000
PROTOCOL = "2025-06-18"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
FIELDS = "id,name,mimeType,modifiedTime,size,md5Checksum,parents,webViewLink,shortcutDetails"

TEXT_EXPORT = {
    "application/vnd.google-apps.document": "text/markdown",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
    "application/vnd.google-apps.script": "application/vnd.google-apps.script+json",
}
FILE_EXPORT = {   # google-native -> (mime, extension) for drive_download
    "application/vnd.google-apps.document": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf"),
}
TEXTLIKE = re.compile(r"^(text/|application/(json|xml|x-yaml|yaml|javascript|x-python|x-sh|sql|toml)|.*\+json$|.*\+xml$)")
_ID = r"([A-Za-z0-9_-]{20,})"
_ID_PATTERNS = [
    re.compile(r"/folders/" + _ID), re.compile(r"/d/" + _ID), re.compile(r"[?&]id=" + _ID),
    re.compile(r"^drive:" + _ID + "$"), re.compile(r"^" + _ID + "$"),
]


class ToolError(Exception):
    """A tool failure shown to the agent as an error result (never contains a token)."""


def drive_id(ref: str) -> str:
    """Drive id from an id, a drive:ID handle or any drive/docs URL."""
    ref = (ref or "").strip()
    for pattern in _ID_PATTERNS:
        m = pattern.search(ref)
        if m:
            return m.group(1)
    raise ToolError(f"not a Google Drive id or link: {ref[:120]!r}")


def describe_error(exc: BaseException) -> str:
    status = getattr(getattr(exc, "resp", None), "status", None)
    msg = ""
    with contextlib.suppress(Exception):
        content = getattr(exc, "content", b"")
        data = json.loads(content.decode("utf-8", "replace")) if content else {}
        msg = str((data.get("error") or {}).get("message") or "")
    msg = msg or str(exc)
    msg = re.sub(r"(?i)(access_token|refresh_token|client_secret|bearer|ya29\.)\S*", "[redacted]", msg)
    msg = re.sub(r"\s+", " ", msg).strip()[:400]
    return f"{type(exc).__name__}{' HTTP ' + str(status) if status else ''}: {msg}"


# ------------------------------------------------------------------ Google client (one seam, replaced in tests)

def _credentials(token_file: Path, scopes: list[str]):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    if not token_file.exists():
        raise ToolError(f"token missing: {token_file.name}")
    creds = Credentials.from_authorized_user_file(str(token_file), scopes)
    if not creds.valid:
        if not (creds.expired and creds.refresh_token):
            raise ToolError(f"token invalid: {token_file.name}; the owner must sign in again")
        creds.refresh(Request())
        with contextlib.suppress(OSError):
            token_file.write_text(creds.to_json(), encoding="utf-8")
    return creds


class Google:
    """Lazily built API clients. read() uses drive.readonly; write() needs token-write.json."""

    def __init__(self) -> None:
        self._read = None
        self._write: dict[str, Any] = {}
        self._lock = threading.Lock()

    def drive(self):
        with self._lock:
            if self._read is None:
                from googleapiclient.discovery import build
                self._read = build("drive", "v3", credentials=_credentials(TOKEN_FILE, READ_SCOPES), cache_discovery=False)
            return self._read

    def writer(self, api: str, version: str):
        with self._lock:
            if api not in self._write:
                if not WRITE_TOKEN_FILE.exists():
                    raise ToolError("WRITE_TOKEN_MISSING: editing Google Drive needs a write token that only the owner can create "
                                    "(once, on AORUS: python C:\\projects\\aorus-ecosystem-live\\services\\drive-fetch\\drive_mcp.py --consent-write). "
                                    "Reading works; say in your answer what you could not change.")
                from googleapiclient.discovery import build
                self._write[api] = build(api, version, credentials=_credentials(WRITE_TOKEN_FILE, WRITE_SCOPES), cache_discovery=False)
            return self._write[api]

    # --- primitives the tools use (tests replace them)
    def meta(self, file_id: str) -> dict[str, Any]:
        m = self.drive().files().get(fileId=file_id, fields=FIELDS, supportsAllDrives=True).execute()
        if m.get("mimeType") == SHORTCUT_MIME and (m.get("shortcutDetails") or {}).get("targetId"):
            m = self.drive().files().get(fileId=m["shortcutDetails"]["targetId"], fields=FIELDS, supportsAllDrives=True).execute()
        return m

    def list(self, q: str, limit: int, order: str | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token = None
        while len(out) < limit:
            resp = self.drive().files().list(q=q, pageSize=min(1000, limit - len(out)), pageToken=token, orderBy=order,
                                             supportsAllDrives=True, includeItemsFromAllDrives=True, corpora="allDrives",
                                             fields=f"nextPageToken,files({FIELDS})").execute()
            out.extend(resp.get("files") or [])
            token = resp.get("nextPageToken")
            if not token:
                break
        return out[:limit]

    def download_to(self, file_id: str, export_mime: str | None, fh) -> None:
        from googleapiclient.http import MediaIoBaseDownload
        files = self.drive().files()
        req = files.export_media(fileId=file_id, mimeType=export_mime) if export_mime else files.get_media(fileId=file_id, supportsAllDrives=True)
        dl = MediaIoBaseDownload(fh, req, chunksize=16 * 1024 * 1024)
        done = False
        while not done:
            _s, done = dl.next_chunk()


GOOGLE: Any = None


def google() -> Any:
    global GOOGLE
    if GOOGLE is None:
        GOOGLE = Google()
    return GOOGLE


# ------------------------------------------------------------------ download cache (one copy per revision, hard links out)

_cache_lock = threading.Lock()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _chmod_rw(p: Path | str) -> None:
    with contextlib.suppress(OSError):
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)


def _rmtree(path: Path) -> None:
    def onexc(func: Callable[..., Any], p: str, _e: Any) -> None:
        _chmod_rw(p)
        with contextlib.suppress(OSError):
            func(p)
    shutil.rmtree(path, onexc=onexc)


def _cache_index() -> dict[str, Any]:
    try:
        return json.loads((CACHE_DIR / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _cache_save(idx: dict[str, Any]) -> None:
    tmp = CACHE_DIR / f"index.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, CACHE_DIR / "index.json")


def _cache_trim(idx: dict[str, Any]) -> None:
    total = sum(int(e.get("size") or 0) + int(e.get("unz_size") or 0) for e in idx.values())
    for key, ent in sorted(idx.items(), key=lambda kv: kv[1].get("used", 0)):
        if total <= CACHE_MAX_BYTES:
            break
        p = CACHE_DIR / ent["file"]
        _chmod_rw(p)
        with contextlib.suppress(OSError):
            p.unlink()
        if (CACHE_DIR / (key + ".unz")).exists():
            _rmtree(CACHE_DIR / (key + ".unz"))
        total -= int(ent.get("size") or 0) + int(ent.get("unz_size") or 0)
        idx.pop(key, None)


def cached_body(meta: dict[str, Any], export_mime: str | None) -> tuple[Path, dict[str, Any]]:
    """(path in cache, entry). Downloads only when this id+revision+format is not cached yet."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{meta['id']}|{meta.get('modifiedTime', '')}|{export_mime or 'raw'}".encode()).hexdigest()[:24]
    with _cache_lock:
        idx = _cache_index()
        ent = idx.get(key)
        if ent and meta.get("modifiedTime"):
            p = CACHE_DIR / ent["file"]
            if p.exists() and p.stat().st_size == ent["size"]:
                ent["used"] = time.time()
                _cache_save(idx)
                return p, {**ent, "key": key, "cache": "hit"}
    tmp = CACHE_DIR / f"{key}.part{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "wb") as fh:
            google().download_to(meta["id"], export_mime, fh)
        sha, size = _sha256(tmp), tmp.stat().st_size
        target = CACHE_DIR / (key + ".bin")
        with _cache_lock:
            _chmod_rw(target)
            with contextlib.suppress(OSError):
                target.unlink()
            os.replace(tmp, target)
            with contextlib.suppress(OSError):
                os.chmod(target, stat.S_IREAD)       # read-only: a hard-linked copy edited by an agent must not change the cache
            idx = _cache_index()
            idx[key] = {"file": target.name, "size": size, "sha256": sha, "used": time.time(), "id": meta["id"],
                        "name": meta.get("name"), "modifiedTime": meta.get("modifiedTime"), "export": export_mime}
            _cache_trim(idx)
            _cache_save(idx)
            ent = idx.get(key) or {"file": target.name, "size": size, "sha256": sha}
        return target, {**ent, "key": key, "cache": "miss"}
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def link_or_copy(src: Path, dest: Path) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        _chmod_rw(dest)
        dest.unlink()
    try:
        os.link(src, dest)
        return "hardlink"
    except OSError:
        shutil.copyfile(src, dest)
        return "copy"


def _unzip_cached(key: str, zip_path: Path) -> tuple[Path, int, int]:
    target = CACHE_DIR / (key + ".unz")
    if (target / ".complete").exists():
        files = [p for p in target.rglob("*") if p.is_file() and p.name != ".complete"]
        return target, len(files), sum(p.stat().st_size for p in files)
    if target.exists():
        _rmtree(target)
    target.mkdir(parents=True)
    total = count = 0
    root = target.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            total += info.file_size
            if total > MAX_UNZIP_BYTES:
                raise ToolError(f"zip unpacks to more than {MAX_UNZIP_BYTES // 1024 ** 2} MB; read members selectively")
            out = (target / info.filename).resolve()
            if root not in out.parents:
                raise ToolError(f"unsafe path in zip: {info.filename[:80]}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            with contextlib.suppress(OSError):
                os.chmod(out, stat.S_IREAD)
            count += 1
    (target / ".complete").write_text("ok", encoding="utf-8")
    with _cache_lock:
        idx = _cache_index()
        if key in idx:
            idx[key]["unz_size"] = total
            _cache_save(idx)
    return target, count, total


# ------------------------------------------------------------------ tools

def _brief(m: dict[str, Any]) -> dict[str, Any]:
    return {k: m.get(k) for k in ("id", "name", "mimeType", "modifiedTime", "size", "webViewLink") if m.get(k) is not None}


def _safe_name(name: str, fallback: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "").strip()).strip(". ")
    return (name or fallback)[:120]


def t_get(file: str) -> dict[str, Any]:
    return _brief(google().meta(drive_id(file)))


def t_search(query: str, max_results: int = 25) -> dict[str, Any]:
    q = (query or "").strip()
    if not q:
        raise ToolError("query is empty")
    if not re.search(r"\b(contains|in parents|mimeType|modifiedTime|trashed)\b|=", q):
        esc = q.replace("\\", "\\\\").replace("'", "\\'")
        q = f"(name contains '{esc}' or fullText contains '{esc}') and trashed=false"
    files = google().list(q, max(1, min(int(max_results or 25), 100)))
    return {"query": q, "files": [_brief(f) for f in files]}


def t_list_folder(folder: str, recursive: bool = False, max_items: int = 500) -> dict[str, Any]:
    fid = drive_id(folder)
    limit = max(1, min(int(max_items or 500), 5000))
    out: list[dict[str, Any]] = []

    def walk(pid: str, prefix: str, depth: int) -> None:
        for f in sorted(google().list(f"'{pid}' in parents and trashed=false", limit - len(out) + 1), key=lambda x: x.get("name", "")):
            if len(out) >= limit:
                return
            out.append({**_brief(f), "path": prefix + f.get("name", "")})
            if recursive and f.get("mimeType") == FOLDER_MIME and depth < 8:
                walk(f["id"], prefix + f.get("name", "") + "/", depth + 1)

    walk(fid, "", 0)
    return {"folder_id": fid, "items": out, "truncated": len(out) >= limit}


def t_read(file: str, offset: int = 0, max_chars: int = 40000) -> dict[str, Any]:
    meta = google().meta(drive_id(file))
    mime = meta.get("mimeType", "")
    if mime == FOLDER_MIME:
        raise ToolError("this is a folder: use drive_list_folder")
    export = TEXT_EXPORT.get(mime)
    if mime.startswith("application/vnd.google-apps.") and not export:
        raise ToolError(f"{mime} has no text form: use drive_download")
    if not export and not TEXTLIKE.match(mime):
        if mime == "application/pdf":
            text = _pdf_text(meta)
            return _slice(meta, text, offset, max_chars, note="text extracted from the PDF")
        raise ToolError(f"binary file ({mime}, {meta.get('size')} bytes): use drive_download to get it into your working directory")
    if not export and int(meta.get("size") or 0) > 50 * 1024 ** 2:
        raise ToolError("text file larger than 50 MB: use drive_download")
    path, _ent = cached_body(meta, export)
    text = path.read_bytes().decode("utf-8", errors="replace")
    note = {"text/csv": "Google Sheet as CSV: FIRST SHEET ONLY; drive_download gives the whole workbook (.xlsx)"}.get(export or "", "")
    return _slice(meta, text, offset, max_chars, note=note)


def _pdf_text(meta: dict[str, Any]) -> str:
    try:
        import pypdf  # type: ignore
    except ImportError as exc:
        raise ToolError("PDF text extraction is not available here: use drive_download and read the file") from exc
    path, _ = cached_body(meta, None)
    return "\n\n".join((page.extract_text() or "") for page in pypdf.PdfReader(str(path)).pages)


def _slice(meta: dict[str, Any], text: str, offset: int, max_chars: int, note: str = "") -> dict[str, Any]:
    offset = max(0, int(offset or 0))
    size = max(1, min(int(max_chars or 40000), READ_MAX_CHARS))
    chunk = text[offset:offset + size]
    end = offset + len(chunk)
    res = {**_brief(meta), "total_chars": len(text), "offset": offset, "returned_chars": len(chunk),
           "next_offset": end if end < len(text) else None, "text": chunk}
    if note:
        res["note"] = note
    return res


def t_download(file: str, dest_dir: str = "_drive", unzip: bool = True, export_format: str = "") -> dict[str, Any]:
    meta = google().meta(drive_id(file))
    mime = meta.get("mimeType", "")
    if mime == FOLDER_MIME:
        raise ToolError("this is a folder: list it with drive_list_folder and download the files you need")
    export, ext = (None, "")
    if mime.startswith("application/vnd.google-apps."):
        fmt = (export_format or "").lower().lstrip(".")
        alt = {"md": ("text/markdown", ".md"), "txt": ("text/plain", ".txt"), "csv": ("text/csv", ".csv"), "pdf": ("application/pdf", ".pdf"),
               "docx": FILE_EXPORT["application/vnd.google-apps.document"], "xlsx": FILE_EXPORT["application/vnd.google-apps.spreadsheet"],
               "pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx")}
        export, ext = alt.get(fmt) or FILE_EXPORT.get(mime) or (None, "")
        if not export:
            raise ToolError(f"{mime} cannot be exported")
    base = Path(dest_dir or "_drive")
    if not base.is_absolute():
        base = Path.cwd() / base
    name = _safe_name(meta.get("name", ""), meta["id"])
    if ext and not name.lower().endswith(ext):
        name += ext
    cached, ent = cached_body(meta, export)
    dest = base / name
    how = link_or_copy(cached, dest)
    res = {**_brief(meta), "local_path": str(dest), "bytes": ent.get("size"), "sha256": ent.get("sha256"), "cache": ent.get("cache"), "placed_as": how}
    if unzip and not export and (name.lower().endswith(".zip") or mime in ("application/zip", "application/x-zip-compressed")):
        unz, count, total = _unzip_cached(ent["key"], cached)
        udir = dest.with_name(dest.name + "_unzipped")
        for p in unz.rglob("*"):
            if p.is_file() and p.name != ".complete":
                link_or_copy(p, udir / p.relative_to(unz))
        res["unzipped"] = {"dir": str(udir), "files": count, "bytes": total}
    return res


# --- edit tools (write token)

def t_doc_replace_text(file: str, find: str, replace: str, match_case: bool = True) -> dict[str, Any]:
    if not find:
        raise ToolError("find is empty")
    docs = google().writer("docs", "v1")
    resp = docs.documents().batchUpdate(documentId=drive_id(file), body={"requests": [
        {"replaceAllText": {"containsText": {"text": find, "matchCase": bool(match_case)}, "replaceText": replace or ""}}]}).execute()
    n = ((resp.get("replies") or [{}])[0].get("replaceAllText") or {}).get("occurrencesChanged", 0)
    return {"document_id": drive_id(file), "occurrences_changed": n}


def t_doc_append_text(file: str, text: str) -> dict[str, Any]:
    docs = google().writer("docs", "v1")
    did = drive_id(file)
    doc = docs.documents().get(documentId=did, fields="body(content(endIndex))").execute()
    end = max(1, int((doc.get("body", {}).get("content") or [{}])[-1].get("endIndex", 1)) - 1)
    docs.documents().batchUpdate(documentId=did, body={"requests": [{"insertText": {"location": {"index": end}, "text": text}}]}).execute()
    return {"document_id": did, "appended_chars": len(text)}


def _doc_write(fn, *args: Any) -> dict[str, Any]:
    """The doc_write tools return a typed result (ok / error_code / next_action) instead of raising, so a chat sees what happened."""
    import doc_write
    try:
        return fn(*args)
    except doc_write.DocWriteError as e:
        return {"ok": False, "error_code": e.code, "detail": e.detail, "next_action": e.next_action}


def t_doc_create(title: str, content: str, format: str = "markdown", folder: str = "", idempotency_key: str = "") -> dict[str, Any]:  # noqa: A002
    import doc_write
    return _doc_write(doc_write.create_doc, google().writer("drive", "v3"), title, content, format, drive_id(folder) if folder else "", idempotency_key)


def t_doc_info(file: str) -> dict[str, Any]:
    """Read-only metadata of a Drive file: parents (ids + names), owners, trashed, link, access summary. Works with the read token."""
    import doc_write
    return _doc_write(doc_write.doc_info, google().drive(), drive_id(file))


def t_doc_move(file: str, folder: str, idempotency_key: str = "") -> dict[str, Any]:
    """Move a document into a folder (no copy, no sharing change, no trash) and confirm parents by reading it back."""
    import doc_write
    return _doc_write(doc_write.move_doc, google().writer("drive", "v3"), drive_id(file), drive_id(folder) if folder else "", idempotency_key)


def t_doc_replace(file: str, content: str, format: str = "markdown") -> dict[str, Any]:  # noqa: A002
    import doc_write
    return _doc_write(doc_write.replace_doc, google().writer("drive", "v3"), drive_id(file), content, format)


def t_doc_append(file: str, content: str, format: str = "markdown") -> dict[str, Any]:  # noqa: A002
    import doc_write
    return _doc_write(doc_write.append_doc, google().writer("drive", "v3"), google().writer("docs", "v1"), drive_id(file), content, format)


def t_doc_insert(file: str, quote: str, content: str, occurrence: int = 1, where: str = "before",
                 format: str = "markdown", tab_id: str = "", required_revision_id: str = "") -> dict[str, Any]:  # noqa: A002
    import doc_write
    return _doc_write(doc_write.insert_doc, google().writer("docs", "v1"), drive_id(file), quote, content,
                      occurrence, where, format, tab_id, required_revision_id)


def t_doc_patch_text(file: str, replacements: list[dict[str, Any]], tab_id: str = "",
                     required_revision_id: str = "") -> dict[str, Any]:
    import doc_review
    return _review(doc_review.patch_text, drive_id(file), replacements, tab_id, required_revision_id)


def _review(fn, *args: Any, **kw: Any) -> dict[str, Any]:
    import doc_review
    try:
        return fn(google().writer("docs", "v1"), *args, **kw)
    except doc_review.DocReviewError as e:
        raise ToolError(str(e)) from e


def t_doc_comment(file: str, op: str, content: str = "", quote: str = "", occurrence: int = 1, comment_id: str = "", post_id: str = "",
                  action: str = "", assignee: str = "", start_index: int = 0, end_index: int = 0, tab_id: str = "",
                  required_revision_id: str = "") -> dict[str, Any]:
    """Comments in a Google Doc through the Docs API: op add | reply | edit | delete | list."""
    import doc_review as r
    did = drive_id(file)
    if op == "add":
        return _review(r.insert_comment, did, content, quote, occurrence, start_index or None, end_index or None, assignee, tab_id,
                       required_revision_id)
    if op == "reply":
        return _review(r.reply_comment, did, comment_id, content, action, required_revision_id)
    if op == "edit":
        return _review(r.edit_comment, did, comment_id, post_id, content, required_revision_id)
    if op == "delete":
        return _review(r.delete_comment, did, comment_id, post_id, required_revision_id)
    if op == "list":
        return _review(r.list_review, did)
    raise ToolError("BAD_OP: add | reply | edit | delete | list")


def t_doc_review_state(file: str, comment_ids: list[str] | None = None,
                       include_content: bool = False) -> dict[str, Any]:
    """Read bounded comments/suggestions state without fetching the document body through another connector."""
    import doc_review as r
    return _review(r.review_state, drive_id(file), comment_ids or [], include_content)


def t_doc_review_projection(file: str, tab_id: str = "", mode: str = "accepted",
                            offset: int = 0, max_chars: int = 40000) -> dict[str, Any]:
    """Read a bounded tab projection as if suggestions were accepted/rejected, without changing them."""
    import doc_review as r
    return _review(r.read_projection, drive_id(file), tab_id, mode, offset, max_chars)


def t_doc_suggest(file: str, quote: str = "", replacement: str = "", occurrence: int = 1, mode: str = "replace",
                  suggestion_id: str = "", action: str = "", tab_id: str = "", required_revision_id: str = "") -> dict[str, Any]:
    """A suggestion (tracked change) in a Google Doc: mode replace | delete | insert_after on a quote; or accept/reject/delete an existing suggestion_id."""
    import doc_review as r
    did = drive_id(file)
    if suggestion_id:
        return _review(r.manage_suggestion, did, suggestion_id, action, required_revision_id)
    return _review(r.suggest_edit, did, quote, replacement, occurrence, mode, tab_id, required_revision_id)


def _review_batch_write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _review_batch_state_path(idempotency_key: str) -> tuple[str, Path]:
    key = str(idempotency_key or "").strip()
    if len(key) < 4 or len(key) > 200:
        raise ToolError("BAD_IDEMPOTENCY_KEY: give a stable 4-200 character key")
    stem = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return key, CACHE_DIR / "doc-review-batches" / f"{stem}.json"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _read_local_review_image(source: str) -> tuple[bytes, str]:
    path = Path(os.path.expandvars(source)).expanduser().resolve(strict=False)
    roots = [
        HERE.parents[1].resolve(),
        CACHE_DIR.resolve(),
        Path(tempfile.gettempdir()).resolve(),
        (Path.home() / ".codex" / "attachments").resolve(),
    ]
    if not path.is_absolute() or not any(_inside(path, root) for root in roots):
        raise ToolError("IMAGE_LOCAL_PATH_REFUSED: use a project, Hub cache, temp, or Codex attachment path")
    if not path.is_file():
        raise ToolError(f"IMAGE_LOCAL_FILE_NOT_FOUND: {path}")
    return path.read_bytes(), path.name


def _prepare_review_images(operations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Resolve private image sources to short-lived HTTPS assets after idempotency is locked."""
    import doc_image_assets as assets
    import doc_review as r

    prepared: list[dict[str, Any]] = []
    tokens: list[str] = []
    evidence: list[dict[str, Any]] = []
    drive = None
    public_url = os.environ.get("AIYE_REMOTE_PUBLIC_URL", "").rstrip("/")
    try:
        for index, raw in enumerate(operations):
            item = dict(raw)
            if str(item.get("kind") or "").strip().lower() != "suggest_image":
                prepared.append(item)
                continue
            sources = [key for key in ("uri", "local_path", "drive_file") if str(item.get(key) or "").strip()]
            if len(sources) != 1:
                raise r.DocReviewError(
                    f"IMAGE_SOURCE_REQUIRED: operation {index}; give exactly one of uri, local_path, drive_file")
            source_kind = sources[0]
            if source_kind == "uri":
                uri = str(item["uri"]).strip()
                if not uri.startswith("https://") or len(uri) > 2048:
                    raise r.DocReviewError(f"IMAGE_URI_INVALID: operation {index}; use a public https URL <= 2048 chars")
                item["image_source_kind"] = "public_uri"
                item["image_source_sha256"] = hashlib.sha256(uri.encode("utf-8")).hexdigest()
                prepared.append(item)
                evidence.append({"operation_index": index, "source_kind": "public_uri",
                                 "source_sha256": item["image_source_sha256"]})
                continue
            if source_kind == "local_path":
                try:
                    data, name = _read_local_review_image(str(item["local_path"]))
                except (OSError, ToolError) as exc:
                    raise r.DocReviewError(str(exc)) from exc
            else:
                if drive is None:
                    drive = google().writer("drive", "v3")
                file_id = drive_id(str(item["drive_file"]))
                meta = drive.files().get(fileId=file_id, supportsAllDrives=True,
                                         fields="id,name,mimeType,size").execute()
                data = drive.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
                name = str(meta.get("name") or file_id)
            try:
                staged = assets.stage_bytes(data, name, public_url)
            except assets.ImageAssetError as exc:
                raise r.DocReviewError(str(exc)) from exc
            tokens.append(staged["token"])
            item.pop("local_path", None)
            item.pop("drive_file", None)
            item["uri"] = staged["uri"]
            item["image_source_kind"] = source_kind
            item["image_source_sha256"] = staged["sha256"]
            item["image_source_bytes"] = staged["size"]
            item["image_mime_type"] = staged["mime_type"]
            prepared.append(item)
            evidence.append({
                "operation_index": index,
                "source_kind": source_kind,
                "source_sha256": staged["sha256"],
                "source_bytes": staged["size"],
                "mime_type": staged["mime_type"],
            })
    except Exception:
        for token in tokens:
            assets.release(token)
        raise
    return prepared, tokens, evidence


def t_doc_review_batch_status(idempotency_key: str) -> dict[str, Any]:
    """Read a durable review-batch receipt by key without repeating or inspecting the document."""
    key, state_path = _review_batch_state_path(idempotency_key)
    try:
        saved = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"ok": False, "error_code": "RECEIPT_NOT_FOUND", "idempotency_key": key,
                "receipt_status": "NOT_FOUND",
                "next_action": "the batch did not reach this Hub, or used another idempotency key"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error_code": "RECEIPT_UNREADABLE", "idempotency_key": key,
                "receipt_status": "UNKNOWN", "detail": str(exc)[:300]}
    result = dict(saved.get("result") or {})
    result.update({"idempotency_key": key, "receipt_status": saved.get("status"),
                   "receipt_schema": saved.get("schema"),
                   "request_fingerprint": saved.get("fingerprint"),
                   "started_at": saved.get("started_at"), "finished_at": saved.get("finished_at"),
                   "duplicate_reused": True})
    return result


def t_doc_review_batch(file: str, operations: list[dict[str, Any]], idempotency_key: str,
                       required_revision_id: str = "") -> dict[str, Any]:
    """One idempotent editorial transaction: additive comments plus tracked suggestions, followed by readback."""
    import doc_review as r
    did = drive_id(file)
    key, state_path = _review_batch_state_path(idempotency_key)
    canonical = json.dumps({"document_id": did, "operations": operations,
                            "required_revision_id": required_revision_id}, ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
    if len(canonical.encode("utf-8")) > 1024 * 1024:
        raise ToolError("BATCH_TOO_LARGE: maximum encoded request is 1 MiB; split it into editorial passes")
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    folder = state_path.parent
    stem = state_path.stem
    lock_path = folder / f"{stem}.lock"

    def previous() -> dict[str, Any] | None:
        try:
            saved = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if saved.get("fingerprint") != fingerprint:
            raise ToolError("IDEMPOTENCY_KEY_CONFLICT: this key already names a different review batch")
        result = dict(saved.get("result") or {})
        result.update({"idempotency_key": key, "duplicate_reused": True,
                       "receipt_status": saved.get("status"), "receipt_schema": saved.get("schema"),
                       "request_fingerprint": saved.get("fingerprint")})
        return result

    old = previous()
    if old is not None:
        return old
    folder.mkdir(parents=True, exist_ok=True)
    try:
        handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(handle)
    except FileExistsError:
        old = previous()
        return old or {"ok": False, "status": "RUNNING", "error_code": "BATCH_IN_PROGRESS",
                       "idempotency_key": key, "duplicate_reused": True,
                       "next_action": "repeat the same call and key; do not create another batch"}

    started = time.time()
    _review_batch_write(state_path, {"schema": "AIYE_DOC_REVIEW_BATCH_v2", "status": "RUNNING",
                                     "fingerprint": fingerprint, "started_at": started, "result": {
                                         "ok": False, "status": "RUNNING", "operation_count": len(operations)}})
    staged_tokens: list[str] = []
    try:
        try:
            prepared_operations, staged_tokens, image_evidence = _prepare_review_images(operations)
            result = r.apply_review_batch(google().writer("docs", "v1"), did, prepared_operations, required_revision_id)
            if image_evidence:
                result["image_assets"] = image_evidence
            status = ("COMPLETE" if result.get("ok") else
                      "PARTIAL" if result.get("partial_write_confirmed") else "FAILED")
        except r.DocReviewError as exc:
            detail = str(exc)
            result = {"ok": False, "document_id": did, "operation_count": len(operations),
                      "error_code": detail.split(":", 1)[0], "detail": detail[:400],
                      "next_action": "fix the batch arguments and use a new idempotency key"}
            status = "FAILED"
        except r.ReviewBatchStageError as exc:
            cause = exc.cause
            http_status = getattr(getattr(cause, "resp", None), "status", None)
            result = dict(exc.partial_result)
            result["failed_stage"] = exc.stage
            result["detail"] = describe_error(cause)
            if exc.stage == "comments" and http_status == 400:
                result.update({
                    "error_code": "GOOGLE_COMMENT_VALIDATION_FAILED",
                    "comments_write_confirmed": False,
                    "next_action": "fix the invalid batch; this comment batch wrote nothing; use a new idempotency key",
                })
                status = "FAILED"
            elif exc.stage == "suggestions" and http_status == 400:
                result.update({
                    "error_code": "GOOGLE_SUGGESTION_VALIDATION_FAILED_AFTER_COMMENTS",
                    "suggestions_write_confirmed": False,
                    "next_action": ("confirmed comments remain; fix and submit only the suggestion operations under a new "
                                    "idempotency key"),
                })
                status = "PARTIAL" if result.get("partial_write_confirmed") else "FAILED"
            else:
                result.update({
                    "error_code": "UNKNOWN_WRITE_OUTCOME",
                    "next_action": "read the document and this receipt before deciding which operations remain",
                })
                status = "UNKNOWN"
        except Exception as exc:  # the write outcome may be unknown; never retry it under another key blindly
            http_status = getattr(getattr(exc, "resp", None), "status", None)
            if http_status == 400:
                # Docs batchUpdate validates every subrequest before applying any of them. A 400 validation
                # response therefore proves that this atomic batch wrote nothing; it is not an unknown outcome.
                result = {"ok": False, "document_id": did, "operation_count": len(operations),
                          "error_code": "GOOGLE_VALIDATION_FAILED", "detail": describe_error(exc),
                          "next_action": "fix the invalid batch and use a new idempotency key"}
                status = "FAILED"
            else:
                result = {"ok": False, "document_id": did, "operation_count": len(operations),
                          "error_code": "UNKNOWN_WRITE_OUTCOME", "detail": describe_error(exc),
                          "next_action": "read the document and this receipt before deciding which operations remain"}
                status = "UNKNOWN"
        result.update({"idempotency_key": key, "duplicate_reused": False, "receipt_status": status,
                       "receipt_schema": "AIYE_DOC_REVIEW_BATCH_v2", "request_fingerprint": fingerprint})
        _review_batch_write(state_path, {"schema": "AIYE_DOC_REVIEW_BATCH_v2", "status": status,
                                         "fingerprint": fingerprint, "started_at": started,
                                         "finished_at": time.time(), "result": result})
        return result
    finally:
        if staged_tokens:
            import doc_image_assets as assets
            for token in staged_tokens:
                assets.release(token)
        with contextlib.suppress(OSError):
            lock_path.unlink()


def t_sheet_update_values(file: str, range: str, values: list[list[Any]]) -> dict[str, Any]:  # noqa: A002 - A1 range is the API's word
    sheets = google().writer("sheets", "v4")
    resp = sheets.spreadsheets().values().update(spreadsheetId=drive_id(file), range=range, valueInputOption="USER_ENTERED",
                                                 body={"values": values}).execute()
    return {k: resp.get(k) for k in ("updatedRange", "updatedRows", "updatedColumns", "updatedCells")}


def t_upload_file(local_path: str, parent_folder: str = "", replace_file: str = "", name: str = "") -> dict[str, Any]:
    from googleapiclient.http import MediaFileUpload
    p = Path(local_path)
    if not p.is_absolute():
        p = Path.cwd() / p
    if not p.is_file():
        raise ToolError(f"no such local file: {p}")
    drive = google().writer("drive", "v3")
    media = MediaFileUpload(str(p), resumable=p.stat().st_size > 5 * 1024 ** 2)
    if replace_file:
        f = drive.files().update(fileId=drive_id(replace_file), media_body=media, supportsAllDrives=True, fields=FIELDS).execute()
    else:
        body: dict[str, Any] = {"name": name or p.name}
        if parent_folder:
            body["parents"] = [drive_id(parent_folder)]
        f = drive.files().create(body=body, media_body=media, supportsAllDrives=True, fields=FIELDS).execute()
    return _brief(f)


S = {"type": "string"}
FILE = {"type": "string", "description": "Drive file id, drive:ID, or any drive.google.com / docs.google.com link"}
TOOLS: list[dict[str, Any]] = [
    {"name": "drive_search", "fn": t_search, "write": False,
     "description": "Search Google Drive by words (name or full text), or pass a raw Drive query (e.g. \"'<folderId>' in parents\"). Returns id, name, mimeType, modifiedTime, size, link.",
     "inputSchema": {"type": "object", "properties": {"query": S, "max_results": {"type": "integer", "default": 25}}, "required": ["query"]}},
    {"name": "drive_get", "fn": t_get, "write": False,
     "description": "Metadata of one Drive file or folder (name, type, modifiedTime, size).",
     "inputSchema": {"type": "object", "properties": {"file": FILE}, "required": ["file"]}},
    {"name": "drive_list_folder", "fn": t_list_folder, "write": False,
     "description": "List a Drive folder (optionally recursive) with paths, ids, types and sizes.",
     "inputSchema": {"type": "object", "properties": {"folder": FILE, "recursive": {"type": "boolean", "default": False},
                                                      "max_items": {"type": "integer", "default": 500}}, "required": ["folder"]}},
    {"name": "drive_read", "fn": t_read, "write": False,
     "description": "Read a Google Doc (as Markdown), Sheet (first sheet as CSV), Slides (text), a text/JSON/CSV/MD file or a PDF as text. "
                    "Long texts come in pages: call again with offset=next_offset.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "offset": {"type": "integer", "default": 0},
                                                      "max_chars": {"type": "integer", "default": 40000}}, "required": ["file"]}},
    {"name": "drive_download", "fn": t_download, "write": False,
     "description": "Download a file into your working directory (default folder _drive/) when you need the file itself: binaries, archives "
                    "(a .zip is also unpacked next to it into <name>_unzipped/), whole workbooks. Google files are exported "
                    "(Doc .docx, Sheet .xlsx, Slides .pdf; export_format md|txt|csv|pdf|docx|xlsx|pptx overrides). Returns local_path and sha256.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "dest_dir": {"type": "string", "default": "_drive"},
                                                      "unzip": {"type": "boolean", "default": True}, "export_format": S}, "required": ["file"]}},
    {"name": "drive_doc_replace_text", "fn": t_doc_replace_text, "write": True,
     "description": "EDIT: replace every occurrence of a text in a Google Doc.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "find": S, "replace": S, "match_case": {"type": "boolean", "default": True}},
                     "required": ["file", "find", "replace"]}},
    {"name": "drive_doc_create", "fn": t_doc_create, "write": True,
     "description": "EDIT: create a NEW Google Doc from Markdown (or html / text) in an optional folder. Headings, lists, tables, bold, links survive. Idempotent: the same "
                    "call again returns the same document (duplicate_reused). The result has the link and a read-back check (verification).",
     "inputSchema": {"type": "object", "properties": {"title": S, "content": S, "format": {"type": "string", "default": "markdown"}, "folder": FILE,
                                                      "idempotency_key": S}, "required": ["title", "content"]}},
    {"name": "drive_doc_info", "fn": t_doc_info, "write": False,
     "description": "Metadata of a Drive file: id, name, mimeType, parents (ids and names), owners, modifiedTime, trashed, link, access summary (anyone-with-link, domains, counts by role).",
     "inputSchema": {"type": "object", "properties": {"file": FILE}, "required": ["file"]}},
    {"name": "drive_doc_move", "fn": t_doc_move, "write": True,
     "description": "EDIT: move a document into a folder (addParents/removeParents). Idempotent (already_there), no copy, no sharing change, no trash; parents are read back (verification).",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "folder": FILE, "idempotency_key": S}, "required": ["file", "folder"]}},
    {"name": "drive_doc_replace", "fn": t_doc_replace, "write": True,
     "description": "EDIT: replace the WHOLE body of an existing Google Doc with Markdown (or html / text); same id and link, the old text stays in the version history "
                    "(previous_revision_id). Comments anchored in the old text are lost. The result has a read-back check.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "content": S, "format": {"type": "string", "default": "markdown"}}, "required": ["file", "content"]}},
    {"name": "drive_doc_append", "fn": t_doc_append, "write": True,
     "description": "EDIT: append Markdown (or text) at the end of a Google Doc, in chunks, with styles; a retry never writes the same text twice. Read-back check in the result.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "content": S, "format": {"type": "string", "default": "markdown"}}, "required": ["file", "content"]}},
    {"name": "drive_doc_append_text", "fn": t_doc_append_text, "write": True,
     "description": "EDIT: append text at the end of a Google Doc.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "text": S}, "required": ["file", "text"]}},
    {"name": "drive_doc_comment", "fn": t_doc_comment, "write": True,
     "description": "COMMENT in a Google Doc (Docs API): op=add (quote + occurrence, or start_index/end_index), reply (comment_id, content, or action RESOLVE|REOPEN), "
                    "edit (comment_id, post_id, content), delete (comment_id [, post_id]), list.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "op": S, "content": S, "quote": S, "occurrence": {"type": "integer", "default": 1},
                                                      "comment_id": S, "post_id": S, "action": S, "assignee": S,
                                                      "start_index": {"type": "integer"}, "end_index": {"type": "integer"}, "tab_id": S,
                                                      "required_revision_id": S}, "required": ["file", "op"]}},
    {"name": "drive_doc_suggest", "fn": t_doc_suggest, "write": True,
     "description": "SUGGEST a tracked change in a Google Doc (the text is not changed until accepted): quote + replacement, mode replace|delete|insert_after; "
                    "or give suggestion_id + action accept|reject|delete.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "quote": S, "replacement": S, "occurrence": {"type": "integer", "default": 1},
                                                      "mode": S, "suggestion_id": S, "action": S, "tab_id": S,
                                                      "required_revision_id": S}, "required": ["file"]}},
    {"name": "drive_doc_review_batch", "fn": t_doc_review_batch, "write": True,
     "description": "Apply one idempotent editorial pass to a Google Doc: up to 50 additive comments/replies, tracked text suggestions, and suggested inline images in one call, then read back comments and suggestion ids. Never accepts/rejects suggestions or deletes comments.",
     "inputSchema": {"type": "object", "properties": {"file": FILE,
                                                      "operations": {"type": "array", "items": {"type": "object"}, "maxItems": 50},
                                                      "idempotency_key": S, "required_revision_id": S},
                     "required": ["file", "operations", "idempotency_key"]}},
    {"name": "drive_doc_review_batch_status", "fn": t_doc_review_batch_status, "write": False,
     "description": "Read the durable receipt of an idempotent editorial batch by idempotency_key. Does not repeat the write.",
     "inputSchema": {"type": "object", "properties": {"idempotency_key": S}, "required": ["idempotency_key"]}},
    {"name": "drive_doc_review_state", "fn": t_doc_review_state, "write": False,
     "description": "Read bounded Google Docs review state (revision, comment/reply counts and suggestion ids) without document body text. Optionally filter comments and include their post content.",
     "inputSchema": {"type": "object", "properties": {"file": FILE,
                                                      "comment_ids": {"type": "array", "items": S},
                                                      "include_content": {"type": "boolean", "default": False}},
                     "required": ["file"]}},
    {"name": "drive_doc_review_projection", "fn": t_doc_review_projection, "write": False,
     "description": "Read a bounded Google Docs tab as if all suggestions were accepted or rejected, or inline. This never accepts/rejects or changes suggestions.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "tab_id": S,
                                                      "mode": {"type": "string", "enum": ["accepted", "rejected", "inline"], "default": "accepted"},
                                                      "offset": {"type": "integer", "minimum": 0, "default": 0},
                                                      "max_chars": {"type": "integer", "minimum": 1, "maximum": 100000, "default": 40000}},
                     "required": ["file"]}},
    {"name": "drive_sheet_update_values", "fn": t_sheet_update_values, "write": True,
     "description": "EDIT: write values into a Google Sheet range (A1 notation, e.g. 'Sheet1!A1:C3'); values is a list of rows.",
     "inputSchema": {"type": "object", "properties": {"file": FILE, "range": S, "values": {"type": "array", "items": {"type": "array"}}},
                     "required": ["file", "range", "values"]}},
    {"name": "drive_upload_file", "fn": t_upload_file, "write": True,
     "description": "EDIT: upload a local file as a new Drive file (into parent_folder) or as a new version of replace_file.",
     "inputSchema": {"type": "object", "properties": {"local_path": S, "parent_folder": S, "replace_file": S, "name": S}, "required": ["local_path"]}},
]


def readonly() -> bool:
    return os.environ.get("DRIVE_MCP_READONLY", "") not in ("", "0", "false")


def visible_tools() -> list[dict[str, Any]]:
    return [t for t in TOOLS if not (t["write"] and readonly())]


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    tool = next((t for t in visible_tools() if t["name"] == name), None)
    if not tool:
        return {"isError": True, "content": [{"type": "text", "text": f"unknown tool {name}"}]}
    try:
        result = tool["fn"](**(args or {}))
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}]}
    except ToolError as exc:
        return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    except TypeError as exc:
        return {"isError": True, "content": [{"type": "text", "text": f"bad arguments: {exc}"}]}
    except Exception as exc:  # noqa: BLE001 - Drive/HTTP errors go back to the model as text
        return {"isError": True, "content": [{"type": "text", "text": describe_error(exc)}]}


def handle(msg: dict[str, Any]) -> dict[str, Any] | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None                       # notification (initialized, cancelled...)
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        result: Any = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "drive", "version": "1.0"},
                       "instructions": "Google Drive of the AORUS hub: read with drive_read, find with drive_search / drive_list_folder, "
                                       "drive_download only for files you need locally."}
    elif method == "tools/list":
        result = {"tools": [{k: t[k] for k in ("name", "description", "inputSchema")} for t in visible_tools()]}
    elif method == "tools/call":
        p = msg.get("params") or {}
        result = call_tool(p.get("name", ""), p.get("arguments") or {})
    elif method == "ping":
        result = {}
    elif method in ("resources/list", "prompts/list"):
        result = {method.split("/")[0]: []}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    stdout = stdout or io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    out_lock = threading.Lock()

    def reply(resp: dict[str, Any] | None) -> None:
        if resp is not None:
            with out_lock:
                stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                stdout.flush()

    def work(msg: dict[str, Any]) -> None:
        try:
            reply(handle(msg))
        except Exception as exc:  # noqa: BLE001
            reply({"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": describe_error(exc)}})

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        # one call at a time: the Google client (httplib2) is not thread-safe (parallel calls failed with SSLError)
        for m in (msg if isinstance(msg, list) else [msg]):
            work(m)


def selftest() -> int:
    try:
        google().drive().about().get(fields="kind").execute()
        print("OK")
        return 0
    except Exception as exc:  # noqa: BLE001
        print("DRIVE_UNAVAILABLE: " + (str(exc) if isinstance(exc, ToolError) else describe_error(exc)))
        return 3


def consent_write() -> int:
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), WRITE_SCOPES)
    creds = flow.run_local_server(port=0)
    tmp = WRITE_TOKEN_FILE.with_suffix(".json.new")        # the old token is replaced only now, after a successful consent, atomically
    tmp.write_text(creds.to_json(), encoding="utf-8")
    os.replace(tmp, WRITE_TOKEN_FILE)
    print(f"write token saved to {WRITE_TOKEN_FILE.name} (scopes: documents, drive)")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--consent-write" in sys.argv:
        sys.exit(consent_write())
    serve()
