"""doc_write: create / replace / append a Google Doc from text or Markdown, with retry, read-back verification and duplicate protection
(owner 2026-12-02: the ChatGPT Google Drive connector keeps failing mid-write, "the write was interrupted, the old version stays").

The hub does the write itself with its own OAuth token, so a failure is caught HERE and returned as a typed result:
  ok / error_code / next_action, the Drive file id and link, and `verification` (the doc is read back and compared with what was meant to be written).

  create   files.create with HTML conversion (headings, lists, tables, bold, links survive) into an optional folder; idempotent by a content key
           stored in appProperties: the same call again returns the same doc instead of a second one.
  replace  files.update with HTML conversion: same id, same link, new body; the previous revision id is returned (Docs version history is the undo).
  append   Docs API insertText (+ paragraph/character styles for Markdown) in chunks; before a retry the tail of the doc is checked, so a write that
           actually landed is never written twice.
Comments and suggestions anchored in replaced text are lost on `replace` (use append, or executor_doc_suggest, to keep them).
Pure functions + service objects passed in, so tests use fakes. No dependency outside the stdlib and googleapiclient.
"""
from __future__ import annotations

import hashlib
import html
import io
import re
import time
from collections import Counter
from typing import Any, Callable

MAX_CHARS = 1_000_000            # a Google Doc holds about 1.02 million characters
CHUNK_CHARS = 30_000             # one Docs batchUpdate per chunk when appending
DOC_MIME = "application/vnd.google-apps.document"
RETRY_STATUS = (429, 500, 502, 503, 504)
SLEEP: Callable[[float], None] = time.sleep


class DocWriteError(Exception):
    def __init__(self, code: str, detail: str = "", next_action: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.next_action = code, detail, next_action


# ------------------------------------------------------------------ Markdown -> HTML

_INLINE = [
    (re.compile(r"`([^`]+)`"), r"<code>\1</code>"),
    (re.compile(r"\*\*(.+?)\*\*|__(.+?)__"), lambda m: f"<b>{m.group(1) or m.group(2)}</b>"),
    (re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])|(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])"), lambda m: f"<i>{m.group(1) or m.group(2)}</i>"),
    (re.compile(r"~~(.+?)~~"), r"<s>\1</s>"),
    (re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)"), r'<a href="\2">\1</a>'),
]


def inline_html(text: str) -> str:
    out = html.escape(text, quote=False)
    for rx, repl in _INLINE:
        out = rx.sub(repl, out)
    return out


def md_to_html(md: str) -> str:
    lines = md.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    para: list[str] = []

    def flush() -> None:
        if para:
            out.append("<p>" + "<br>".join(inline_html(p) for p in para) + "</p>")
            para.clear()

    while i < n:
        line = lines[i]
        s = line.strip()
        if s.startswith("```"):
            flush()
            block = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                block.append(lines[i])
                i += 1
            out.append("<pre>" + html.escape("\n".join(block), quote=False) + "</pre>")
            i += 1
            continue
        if not s:
            flush()
            i += 1
            continue
        m = re.match(r"(#{1,6})\s+(.*)", s)
        if m:
            flush()
            out.append(f"<h{len(m.group(1))}>{inline_html(m.group(2))}</h{len(m.group(1))}>")
            i += 1
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", s):
            flush()
            out.append("<hr>")
            i += 1
            continue
        if s.startswith(">"):
            flush()
            quote = []
            while i < n and lines[i].strip().startswith(">"):
                quote.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append("<blockquote>" + "<br>".join(inline_html(q) for q in quote) + "</blockquote>")
            continue
        if "|" in s and i + 1 < n and re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", lines[i + 1].strip()):
            flush()
            rows = [s]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(lines[i].strip())
                i += 1
            cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
            head, body = cells[0], cells[1:]
            out.append("<table border=\"1\"><tr>" + "".join(f"<th>{inline_html(c)}</th>" for c in head) + "</tr>"
                       + "".join("<tr>" + "".join(f"<td>{inline_html(c)}</td>" for c in r) + "</tr>" for r in body) + "</table>")
            continue
        lm = re.match(r"(\s*)([-*+]|\d+[.)])\s+(.*)", line)
        if lm:
            flush()
            ordered = lm.group(2)[0].isdigit()
            items = []
            while i < n:
                lm2 = re.match(r"(\s*)([-*+]|\d+[.)])\s+(.*)", lines[i])
                if not lm2 or lm2.group(2)[0].isdigit() != ordered:
                    break
                items.append(f"<li>{inline_html(lm2.group(3))}</li>")
                i += 1
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
            continue
        para.append(s)
        i += 1
    flush()
    return "<html><head><meta charset=\"utf-8\"></head><body>" + "\n".join(out) + "</body></html>"


def html_to_text(doc_html: str) -> str:
    body = re.sub(r"(?is)<(script|style).*?</\1>", "", doc_html)
    body = re.sub(r"(?i)<br\s*/?>|</(p|h[1-6]|li|tr|blockquote|pre|div)>", "\n", body)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    return html.unescape(body)


def to_html(content: str, fmt: str) -> str:
    fmt = (fmt or "markdown").lower()
    if fmt == "html":
        return content if "<html" in content.lower() else f"<html><head><meta charset=\"utf-8\"></head><body>{content}</body></html>"
    if fmt in ("text", "plain", "txt"):
        return "<html><head><meta charset=\"utf-8\"></head><body>" + "".join(
            f"<p>{html.escape(p, quote=False)}</p>" for p in re.split(r"\n\s*\n", content.replace("\r\n", "\n"))) + "</body></html>"
    if fmt in ("markdown", "md"):
        return md_to_html(content)
    raise DocWriteError("BAD_FORMAT", f"format must be markdown | html | text, got {fmt!r}", "use one of the three")


def plain_expected(content: str, fmt: str) -> str:
    """The text a correct write must contain, derived from the SAME html that is uploaded."""
    return html_to_text(to_html(content, fmt))


# ------------------------------------------------------------------ verification

def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def compare(expected: str, actual: str) -> dict[str, Any]:
    """How much of the expected text is in the doc: multiset containment of word tokens (list numbering and bullets add a few extra tokens)."""
    exp, act = Counter(_tokens(expected)), Counter(_tokens(actual))
    total = sum(exp.values())
    hit = sum(min(c, act.get(t, 0)) for t, c in exp.items())
    matched = 1.0 if total == 0 else hit / total
    extra = max(0, sum(act.values()) - total)
    return {"expected_tokens": total, "read_tokens": sum(act.values()), "matched": round(matched, 4), "extra_tokens": extra,
            "verified": matched >= 0.98 and extra <= max(50, int(total * 0.05))}


def read_back(drive: Any, file_id: str) -> str:
    data = retry(lambda: drive.files().export(fileId=file_id, mimeType="text/plain").execute())
    return data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data)


# ------------------------------------------------------------------ retry

def _status(exc: BaseException) -> int | None:
    return getattr(getattr(exc, "resp", None), "status", None)


def retry(fn: Callable[[], Any], tries: int = 4) -> Any:
    delay = 1.0
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - classified below
            transient = _status(exc) in RETRY_STATUS or isinstance(exc, (ConnectionError, TimeoutError, OSError))
            if not transient or attempt == tries:
                raise
            SLEEP(delay)
            delay *= 2
    return None


def _check_size(content: str) -> None:
    if len(content) > MAX_CHARS:
        raise DocWriteError("DOC_TOO_LARGE", f"{len(content)} characters; a Google Doc holds about {MAX_CHARS}", "split the text into several documents")


def _media(doc_html: str):
    from googleapiclient.http import MediaIoBaseUpload
    data = doc_html.encode("utf-8")
    return MediaIoBaseUpload(io.BytesIO(data), mimetype="text/html", resumable=len(data) > 5 * 1024 * 1024)


def content_key(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:40]


# ------------------------------------------------------------------ create

FOLDER_MIME = "application/vnd.google-apps.folder"


def _parents_of(drive: Any, file_id: str) -> list[str]:
    m = retry(lambda: drive.files().get(fileId=file_id, fields="id,parents", supportsAllDrives=True).execute())
    return list(m.get("parents") or [])


def create_doc(drive: Any, title: str, content: str, fmt: str = "markdown", folder_id: str = "", idempotency_key: str = "") -> dict[str, Any]:
    _check_size(content)
    title = (title or "").strip()
    if not title:
        raise DocWriteError("NO_TITLE", "title is empty", "give the document a title")
    key = idempotency_key.strip() or content_key(folder_id, title, fmt, content)
    q = f"appProperties has {{ key='aiye_doc_key' and value='{key}' }} and trashed=false"
    found = retry(lambda: drive.files().list(q=q, pageSize=1, fields="files(id,name,webViewLink,modifiedTime,parents)", supportsAllDrives=True,
                                             includeItemsFromAllDrives=True).execute()).get("files") or []
    if found:
        parents = list(found[0].get("parents") or [])
        verified = (folder_id in parents) if folder_id else None
        return {"ok": verified is not False, "document_id": found[0]["id"], "title": found[0].get("name"), "url": found[0].get("webViewLink"),
                "duplicate_reused": True, "idempotency_key": key, "verification": None, "parents": parents, "folder_verified": verified,
                **({"error_code": "FOLDER_MISMATCH", "detail": f"the reused document is in {parents}, not in the requested folder {folder_id}",
                    "next_action": "executor_doc_move(file, folder) moves it; or repeat with another idempotency_key to create a new one"}
                   if verified is False else {})}
    body: dict[str, Any] = {"name": title, "mimeType": DOC_MIME, "appProperties": {"aiye_doc_key": key}}
    if folder_id:
        body["parents"] = [folder_id]
    doc_html = to_html(content, fmt)
    try:
        made = retry(lambda: drive.files().create(body=body, media_body=_media(doc_html), supportsAllDrives=True,
                                                  fields="id,name,webViewLink,modifiedTime,parents").execute())
    except Exception as exc:  # noqa: BLE001
        if folder_id and _status(exc) == 404:
            raise DocWriteError("FOLDER_NOT_FOUND", f"folder {folder_id} was not found or is not accessible", "check the folder id/link; nothing was created") from exc
        raise
    ver = compare(plain_expected(content, fmt), read_back(drive, made["id"]))
    parents = _parents_of(drive, made["id"])
    folder_ok = (folder_id in parents) if folder_id else None
    res: dict[str, Any] = {"ok": bool(ver["verified"]) and folder_ok is not False, "document_id": made["id"], "title": made.get("name"),
                           "url": made.get("webViewLink"), "duplicate_reused": False, "idempotency_key": key, "verification": ver,
                           "parents": parents, "folder_verified": folder_ok}
    if folder_ok is False:
        res.update(error_code="FOLDER_MISMATCH", detail=f"the document is in {parents}, not in the requested folder {folder_id}",
                   next_action="executor_doc_move(file, folder) moves it to the requested folder")
    elif not ver["verified"]:
        res.update(error_code="READBACK_MISMATCH",
                   next_action="the document exists but its text differs from what was sent: read it, or repeat with replace")
    return res


# ------------------------------------------------------------------ info / move (metadata only: no content, no sharing changes)

def _folder_name(drive: Any, fid: str) -> dict[str, Any]:
    try:
        m = retry(lambda: drive.files().get(fileId=fid, fields="id,name", supportsAllDrives=True).execute())
        return {"id": fid, "name": m.get("name")}
    except Exception:  # noqa: BLE001 - the name is a convenience; the id is the fact
        return {"id": fid, "name": None}


def _access_summary(drive: Any, file_id: str) -> dict[str, Any]:
    try:
        perms = retry(lambda: drive.permissions().list(fileId=file_id, supportsAllDrives=True, pageSize=100,
                                                       fields="permissions(type,role,domain,allowFileDiscovery)").execute()).get("permissions") or []
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "detail": f"permissions not readable ({type(exc).__name__}); only people who can share see them"}
    out: dict[str, Any] = {"available": True, "anyone_with_link": False, "anyone_role": None, "anyone_discoverable": None,
                           "domains": [], "users": {}, "groups": {}}
    for p in perms:
        t, role = p.get("type"), p.get("role")
        if t == "anyone":
            out.update(anyone_with_link=True, anyone_role=role, anyone_discoverable=bool(p.get("allowFileDiscovery")))
        elif t == "domain":
            out["domains"].append({"domain": p.get("domain"), "role": role})
        elif t in ("user", "group"):
            bucket = out["users" if t == "user" else "groups"]
            bucket[role] = bucket.get(role, 0) + 1
    return out


def doc_info(drive: Any, file_id: str) -> dict[str, Any]:
    """Read-only metadata: id, name, mime, parents (ids + names), owners, times, trashed, link, access summary."""
    m = retry(lambda: drive.files().get(fileId=file_id, supportsAllDrives=True,
                                        fields="id,name,mimeType,parents,owners(displayName,emailAddress),modifiedTime,createdTime,trashed,webViewLink,driveId").execute())
    parents = [_folder_name(drive, p) for p in (m.get("parents") or [])]
    return {"ok": True, "id": m.get("id"), "name": m.get("name"), "mimeType": m.get("mimeType"), "parents": parents,
            "parent_ids": [p["id"] for p in parents], "owners": [{"name": o.get("displayName"), "email": o.get("emailAddress")} for o in m.get("owners") or []],
            "modifiedTime": m.get("modifiedTime"), "createdTime": m.get("createdTime"), "trashed": bool(m.get("trashed")),
            "webViewLink": m.get("webViewLink"), "shared_drive_id": m.get("driveId"), "access": _access_summary(drive, file_id)}


def move_doc(drive: Any, file_id: str, folder_id: str, idempotency_key: str = "") -> dict[str, Any]:
    """Move one file into a folder (addParents/removeParents), then read it back. Never copies, shares, trashes or deletes."""
    if not folder_id:
        raise DocWriteError("NO_FOLDER", "folder is empty", "give a Drive folder id or link")
    try:
        folder = retry(lambda: drive.files().get(fileId=folder_id, fields="id,name,mimeType,trashed", supportsAllDrives=True).execute())
    except Exception as exc:  # noqa: BLE001
        if _status(exc) in (403, 404):
            raise DocWriteError("FOLDER_NOT_FOUND", f"folder {folder_id} was not found or is not accessible", "check the folder id/link; nothing was moved") from exc
        raise
    if folder.get("mimeType") != FOLDER_MIME:
        raise DocWriteError("NOT_A_FOLDER", f"{folder.get('name')!r} is {folder.get('mimeType')}, not a folder", "give a Drive folder id or link")
    if folder.get("trashed"):
        raise DocWriteError("FOLDER_TRASHED", f"folder {folder.get('name')!r} is in the trash", "restore it or pick another folder")
    try:
        cur = retry(lambda: drive.files().get(fileId=file_id, fields="id,name,parents,trashed,webViewLink", supportsAllDrives=True).execute())
    except Exception as exc:  # noqa: BLE001
        if _status(exc) in (403, 404):
            raise DocWriteError("FILE_NOT_FOUND", f"file {file_id} was not found or is not accessible", "check the document id/link") from exc
        raise
    before = list(cur.get("parents") or [])
    base = {"document_id": file_id, "title": cur.get("name"), "url": cur.get("webViewLink"), "folder": {"id": folder_id, "name": folder.get("name")},
            "parents_before": before, "idempotency_key": idempotency_key or None}
    if cur.get("trashed"):
        raise DocWriteError("FILE_TRASHED", f"{cur.get('name')!r} is in the trash", "restore it first; nothing was moved")
    if before == [folder_id]:
        return {"ok": True, "already_there": True, "moved": False, "parents": before, "verification": {"verified": True, "parents": before}, **base}
    remove = ",".join(p for p in before if p != folder_id)
    kw: dict[str, Any] = {"fileId": file_id, "addParents": folder_id, "supportsAllDrives": True, "fields": "id,parents"}
    if remove:
        kw["removeParents"] = remove
    retry(lambda: drive.files().update(**kw).execute())
    after = _parents_of(drive, file_id)
    ok = after == [folder_id]
    res = {"ok": ok, "already_there": False, "moved": True, "parents": after, "verification": {"verified": ok, "parents": after}, **base}
    if not ok:
        res.update(error_code="READBACK_MISMATCH", detail=f"after the move the document is in {after}, expected [{folder_id}]",
                   next_action="read executor_doc_info; repeat executor_doc_move once, it is safe to repeat")
    return res


# ------------------------------------------------------------------ replace

def replace_doc(drive: Any, file_id: str, content: str, fmt: str = "markdown") -> dict[str, Any]:
    _check_size(content)
    meta = retry(lambda: drive.files().get(fileId=file_id, fields="id,name,mimeType,webViewLink,trashed", supportsAllDrives=True).execute())
    if meta.get("mimeType") != DOC_MIME:
        raise DocWriteError("NOT_A_DOC", f"{meta.get('name')!r} is {meta.get('mimeType')}, not a Google Doc", "replace works on Google Docs only")
    previous = None
    try:
        revs = retry(lambda: drive.revisions().list(fileId=file_id, fields="revisions(id,modifiedTime)").execute()).get("revisions") or []
        previous = revs[-1]["id"] if revs else None
    except Exception:  # noqa: BLE001 - the undo hint is best effort
        previous = None
    doc_html = to_html(content, fmt)
    retry(lambda: drive.files().update(fileId=file_id, media_body=_media(doc_html), supportsAllDrives=True, fields="id,modifiedTime").execute())
    ver = compare(plain_expected(content, fmt), read_back(drive, file_id))
    return {"ok": bool(ver["verified"]), "document_id": file_id, "title": meta.get("name"), "url": meta.get("webViewLink"),
            "previous_revision_id": previous, "verification": ver,
            "undo": "Google Docs version history (File > Version history) holds the text before this replace",
            **({} if ver["verified"] else {"error_code": "READBACK_MISMATCH",
                                           "next_action": "the write may be partial: read the document; the previous version is in its history"})}


# ------------------------------------------------------------------ append

def u16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def md_lite(md: str) -> list[dict[str, Any]]:
    """Markdown -> paragraphs: {kind: p|h1..h6|ul|ol, runs: [(text, {bold, italic, code, link})]}. Lists are flat, tables become text lines."""
    paras: list[dict[str, Any]] = []
    in_code = False
    for raw in md.replace("\r\n", "\n").split("\n"):
        s = raw.rstrip()
        if s.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            paras.append({"kind": "p", "runs": [(raw, {"code": True})]})
            continue
        if not s.strip():
            continue
        m = re.match(r"(#{1,6})\s+(.*)", s.strip())
        if m:
            paras.append({"kind": f"h{len(m.group(1))}", "runs": _runs(m.group(2))})
            continue
        lm = re.match(r"\s*([-*+]|\d+[.)])\s+(.*)", s)
        if lm:
            paras.append({"kind": "ol" if lm.group(1)[0].isdigit() else "ul", "runs": _runs(lm.group(2))})
            continue
        if re.fullmatch(r"\s*\|?[\s:|-]+\|?\s*", s) and "-" in s:
            continue
        paras.append({"kind": "p", "runs": _runs(s.strip().lstrip(">").strip())})
    return paras


_TOKEN = re.compile(r"(\*\*.+?\*\*|__.+?__|`[^`]+`|\[[^\]]+\]\(https?://[^)\s]+\)|(?<![\w*])\*(?!\s).+?(?<!\s)\*(?![\w*]))")


def _runs(text: str) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for part in _TOKEN.split(text):
        if not part:
            continue
        if part.startswith(("**", "__")) and len(part) > 4:
            out.append((part[2:-2], {"bold": True}))
        elif part.startswith("`"):
            out.append((part[1:-1], {"code": True}))
        elif part.startswith("["):
            m = re.match(r"\[([^\]]+)\]\((.+)\)", part)
            out.append((m.group(1), {"link": m.group(2)}) if m else (part, {}))
        elif part.startswith("*") and len(part) > 2:
            out.append((part[1:-1], {"italic": True}))
        else:
            out.append((part, {}))
    return out


def build_append(paras: list[dict[str, Any]], at: int, lead_newline: bool = False,
                 reset_following: bool = True) -> tuple[str, list[dict[str, Any]]]:
    """The Docs API requests that insert `paras` at index `at`: one insertText, then explicit styles (inserted text inherits the style of the
    paragraph it lands in, so every paragraph and run is styled explicitly). lead_newline: the document's last paragraph has text, so the new text
    must START a new paragraph (inserting at end-1 would glue the first line onto it: found on a live document 2026-12-02); the paragraph left
    over after the inserted text is reset too, so a bullet list at the end of the document does not spill into the appended text."""
    text = ("\n" if lead_newline else "") + "".join("".join(r[0] for r in p["runs"]) + "\n" for p in paras)
    if not text:
        return "", []
    reqs: list[dict[str, Any]] = [{"insertText": {"location": {"index": at}, "text": text}},
                                  {"updateTextStyle": {"range": {"startIndex": at, "endIndex": at + u16(text)},
                                                       "textStyle": {"bold": False, "italic": False},
                                                       "fields": "bold,italic"}}]
    pos = at + (1 if lead_newline else 0)
    bullets: list[tuple[int, int, str]] = []
    for p in paras:
        start = pos
        for run_text, style in p["runs"]:
            end = pos + u16(run_text)
            ts: dict[str, Any] = {}
            if style.get("bold"):
                ts["bold"] = True
            if style.get("italic"):
                ts["italic"] = True
            if style.get("code"):
                ts["weightedFontFamily"] = {"fontFamily": "Courier New"}
            if style.get("link"):
                ts["link"] = {"url": style["link"]}
            if ts and end > pos:
                reqs.append({"updateTextStyle": {"range": {"startIndex": pos, "endIndex": end}, "textStyle": ts, "fields": ",".join(ts)}})
            pos = end
        end_para = pos + 1
        kind = p["kind"]
        named = "NORMAL_TEXT" if kind in ("p", "ul", "ol") else f"HEADING_{kind[1]}"
        reqs.append({"updateParagraphStyle": {"range": {"startIndex": start, "endIndex": end_para}, "paragraphStyle": {"namedStyleType": named},
                                              "fields": "namedStyleType"}})
        if kind in ("ul", "ol"):
            bullets.append((start, end_para, kind))
        else:
            reqs.append({"deleteParagraphBullets": {"range": {"startIndex": start, "endIndex": end_para}}})
        pos = end_para
    # At the document end the empty paragraph left after the inserted text must be reset. For an
    # insertion before an existing paragraph, that paragraph already has intentional styling.
    if reset_following:
        reqs.append({"updateParagraphStyle": {"range": {"startIndex": pos, "endIndex": pos + 1}, "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                                              "fields": "namedStyleType"}})
        reqs.append({"deleteParagraphBullets": {"range": {"startIndex": pos, "endIndex": pos + 1}}})
    for start, end_para, kind in bullets:
        reqs.append({"createParagraphBullets": {"range": {"startIndex": start, "endIndex": end_para},
                                                "bulletPreset": "BULLET_DISC_CIRCLE_SQUARE" if kind == "ul" else "NUMBERED_DECIMAL_ALPHA_ROMAN"}})
    return text, reqs


def _tab_requests(reqs: list[dict[str, Any]], tab_id: str) -> list[dict[str, Any]]:
    """Attach tabId to every Docs API Location/Range in a request list."""
    if not tab_id:
        return reqs
    for req in reqs:
        payload = next(iter(req.values()))
        if isinstance(payload, dict):
            if isinstance(payload.get("location"), dict):
                payload["location"]["tabId"] = tab_id
            if isinstance(payload.get("range"), dict):
                payload["range"]["tabId"] = tab_id
    return reqs


def _tab_text(doc: dict[str, Any], tab_id: str) -> str:
    import doc_review
    return "".join(s for _, s in doc_review._segments(doc_review._tab_body(doc, tab_id).get("content") or []))


def insert_doc(docs: Any, file_id: str, quote: str, content: str, occurrence: int = 1,
               where: str = "before", fmt: str = "markdown", tab_id: str = "",
               required_revision_id: str = "") -> dict[str, Any]:
    """Insert a formatted block before/after an exact quote in one Docs tab, with revision guard and readback."""
    import doc_review
    _check_size(content)
    where = (where or "before").lower()
    if where not in ("before", "after"):
        raise DocWriteError("BAD_WHERE", "where must be before or after", "use before or after")
    fmt = (fmt or "markdown").lower()
    if fmt not in ("markdown", "md", "text", "plain", "txt"):
        raise DocWriteError("BAD_FORMAT", "insert takes markdown or text", "send markdown or text")
    paras = md_lite(content) if fmt in ("markdown", "md") else [
        {"kind": "p", "runs": [(line, {})]} for line in content.replace("\r\n", "\n").split("\n") if line.strip()
    ]
    if not paras:
        raise DocWriteError("EMPTY", "nothing to insert", "send some text")
    doc = doc_review._get(docs, file_id)
    revision = str(doc.get("revisionId") or "")
    if required_revision_id and revision and required_revision_id != revision:
        raise DocWriteError("REVISION_MISMATCH", f"required {required_revision_id}, current {revision}", "read the document again")
    expected = "\n".join("".join(run[0] for run in p["runs"]) for p in paras)
    before_text = _tab_text(doc, tab_id)
    if re.sub(r"\s+", " ", expected).strip() in re.sub(r"\s+", " ", before_text):
        return {"ok": True, "document_id": file_id, "tab_id": tab_id or None, "duplicate_reused": True,
                "inserted_chars": 0, "revision_id": revision, "verification": {"verified": True}}
    start, end = doc_review.locate(doc, quote, occurrence, tab_id)
    at = start if where == "before" else end
    text, reqs = build_append(paras, at, lead_newline=(where == "after"), reset_following=False)
    reqs = _tab_requests(reqs, tab_id)
    body = {"requests": reqs, "writeControl": {"writeMode": "EDIT", "requiredRevisionId": required_revision_id or revision}}
    retry(lambda: docs.documents().batchUpdate(documentId=file_id, body=body).execute())
    after = doc_review._get(docs, file_id)
    actual = _tab_text(after, tab_id)
    verified = re.sub(r"\s+", " ", expected).strip() in re.sub(r"\s+", " ", actual)
    return {"ok": verified, "document_id": file_id, "tab_id": tab_id or None, "duplicate_reused": False,
            "inserted_chars": len(text), "revision_id": after.get("revisionId"), "verification": {"verified": verified},
            **({} if verified else {"error_code": "READBACK_MISMATCH", "next_action": "read the target tab; the insertion may be incomplete"})}


def _end_info(docs: Any, doc_id: str) -> tuple[int, str]:
    """(index to insert at, text of the last paragraph)."""
    doc = retry(lambda: docs.documents().get(documentId=doc_id, fields="body(content(endIndex,paragraph(elements(textRun(content)))))").execute())
    last = (doc.get("body", {}).get("content") or [{}])[-1]
    text = "".join(e.get("textRun", {}).get("content", "") for e in (last.get("paragraph", {}).get("elements") or []))
    return max(1, int(last.get("endIndex", 1)) - 1), text


def _tail_has(docs: Any, doc_id: str, text: str) -> bool:
    """Did a write that raised actually land? Compare the end of the document with the end of what was sent."""
    try:
        doc = retry(lambda: docs.documents().get(documentId=doc_id).execute())
    except Exception:  # noqa: BLE001
        return False
    flat = "".join(e.get("textRun", {}).get("content", "") for c in (doc.get("body", {}).get("content") or [])
                   for e in (c.get("paragraph", {}).get("elements") or []))
    probe = re.sub(r"\s+", " ", text).strip()[-200:]
    return bool(probe) and probe in re.sub(r"\s+", " ", flat)


def _chunks(paras: list[dict[str, Any]], limit: int = CHUNK_CHARS) -> list[list[dict[str, Any]]]:
    out, cur, size = [], [], 0
    for p in paras:
        n = sum(len(r[0]) for r in p["runs"]) + 1
        if cur and size + n > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(p)
        size += n
    if cur:
        out.append(cur)
    return out


def append_doc(drive: Any, docs: Any, file_id: str, content: str, fmt: str = "markdown") -> dict[str, Any]:
    _check_size(content)
    fmt = (fmt or "markdown").lower()
    if fmt in ("html",):
        raise DocWriteError("BAD_FORMAT", "append takes markdown or text (html is for create/replace)", "send markdown or text")
    paras = md_lite(content) if fmt in ("markdown", "md") else [{"kind": "p", "runs": [(line, {})]} for line in content.replace("\r\n", "\n").split("\n") if line.strip()]
    if not paras:
        raise DocWriteError("EMPTY", "nothing to append", "send some text")
    written = 0
    for chunk in _chunks(paras):
        at, last_text = _end_info(docs, file_id)
        text, reqs = build_append(chunk, at, lead_newline=bool(last_text.strip()))
        try:
            retry(lambda: docs.documents().batchUpdate(documentId=file_id, body={"requests": reqs}).execute())
        except Exception:  # noqa: BLE001 - did it land anyway?
            if not _tail_has(docs, file_id, text):
                raise
        written += len(text)
    ver = compare(" ".join("".join(r[0] for r in p["runs"]) for p in paras), read_back(drive, file_id))
    # the doc has older text too, so only containment of the appended words is checked
    ok = ver["matched"] >= 0.98
    return {"ok": ok, "document_id": file_id, "appended_chars": written, "chunks": len(_chunks(paras)),
            "verification": {"matched": ver["matched"], "expected_tokens": ver["expected_tokens"], "verified": ok},
            **({} if ok else {"error_code": "READBACK_MISMATCH", "next_action": "read the document: the end may be incomplete"})}
