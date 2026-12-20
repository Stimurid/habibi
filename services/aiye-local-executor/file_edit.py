"""Small, replay-safe file edits on AORUS for chats whose tool session dies (owner 2026-12-08).

Why: ChatGPT's host loses its "Code Mode continuation" (public reports: openai/codex#53297, Blummer92/agent-os#2827) - most
often on WRITE turns, where the chat generates a whole file as a PowerShell here-string inside executor_host_exec. The call
either never leaves ChatGPT or its reply is lost after the write persisted; the chat then stops and reports "not done".
This tool makes a write small and repeatable:
  * the chat sends DATA: path + a few {old, new} replacements (not a script, not a whole file);
  * idempotency_key: the same key again returns the stored receipt (REPLAYED) and changes nothing - safe to retry blindly;
  * edits already present in the file (every `new` there, every `old` gone) -> ALREADY_APPLIED, nothing written;
  * expect_sha256 (optional) refuses to edit a file that changed since the chat read it.
Receipts: <hub>/state/file-edits/<key>.json. Bigger changes belong in executor_order (the hub's agent edits, tests, commits).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

ROOTS = [Path(p) for p in os.environ.get(
    "AIYE_FILE_EDIT_ROOTS", r"C:\projects;D:\projects;C:\AI\llm\aiye-executor\worktrees").split(";") if p]
MAX_FILE = 5_000_000
MAX_EDITS = 50
SECRETISH = re.compile(r"(^|[\\/])(\.env(\..*)?|.*\.(pem|key|pfx|p12)|id_(rsa|ed25519)[^\\/]*|.*token.*\.json|"
                       r"credentials?\.json|OWNER_PASSPHRASE\.txt)$", re.I)


def state_dir() -> Path:
    env = os.environ.get("AIYE_FILE_EDIT_STATE")
    return Path(env) if env else Path(r"C:\AI\llm\aiye-executor\state\file-edits")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _allowed(p: Path) -> str | None:
    try:
        rp = p.resolve()
    except OSError as exc:
        return f"bad path: {exc}"
    if SECRETISH.search(str(rp)):
        return "secret-like file name refused"
    for r in ROOTS:
        try:
            rel = rp.relative_to(r.resolve())
        except (ValueError, OSError):
            continue
        if not rel.parts:
            return "path is a root folder"
        if len(rel.parts) == 1:
            return "a file directly in a projects root is refused; edit inside a project folder"
        if not (r.resolve() / rel.parts[0]).is_dir():
            return f"no project folder {rel.parts[0]!r} under {r} (owner rule: one project, one folder; no new project folders)"
        return None
    return "path must be inside " + " | ".join(str(r) for r in ROOTS)


def _key_ok(key: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", key or ""))


def _receipt_path(key: str) -> Path:
    return state_dir() / (re.sub(r"[^A-Za-z0-9._-]", "_", key) + ".json")


def _save(key: str, rec: dict[str, Any]) -> None:
    if not key:
        return
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = _receipt_path(key).with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _receipt_path(key))


def file_edit(path: str, edits: list[dict[str, Any]] | None = None, idempotency_key: str = "", expect_sha256: str = "",
              create_content: str | None = None) -> dict[str, Any]:
    key = (idempotency_key or "").strip()
    if key and not _key_ok(key):
        return {"ok": False, "error": "idempotency_key: 1-120 chars of A-Z a-z 0-9 . _ : -"}
    if key and _receipt_path(key).is_file():
        try:
            rec = json.loads(_receipt_path(key).read_text(encoding="utf-8"))
            rec["status_now"] = "REPLAYED"
            rec["note"] = "this key was already used: nothing was changed now; the receipt above is the original result"
            return rec
        except (OSError, ValueError):
            pass
    p = Path(str(path or ""))
    err = _allowed(p)
    if err:
        return {"ok": False, "error": err, "path": str(p)}
    t0 = time.time()

    if create_content is not None:
        if p.exists():
            return {"ok": False, "error": "create_content given but the file exists; use edits", "path": str(p)}
        if not p.parent.is_dir():
            return {"ok": False, "error": "parent folder does not exist (create_content never makes folders)", "path": str(p)}
        data = create_content.encode("utf-8")
        if len(data) > MAX_FILE:
            return {"ok": False, "error": "content too large"}
        p.write_bytes(data)
        rec = {"ok": True, "status": "CREATED", "path": str(p), "sha256_before": None, "sha256_after": _sha(data),
               "bytes_after": len(data), "idempotency_key": key or None, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        _save(key, rec)
        return rec

    if not isinstance(edits, list) or not edits:
        return {"ok": False, "error": "edits: a non-empty list of {old, new[, replace_all]}"}
    if len(edits) > MAX_EDITS:
        return {"ok": False, "error": f"at most {MAX_EDITS} edits per call; for more use executor_order"}
    if not p.is_file():
        return {"ok": False, "error": "file not found (to make a new file pass create_content)", "path": str(p)}
    raw = p.read_bytes()
    if len(raw) > MAX_FILE:
        return {"ok": False, "error": "file too large for this tool; use executor_order"}
    before = _sha(raw)
    if expect_sha256 and expect_sha256.lower() != before:
        return {"ok": False, "error": "file changed since you read it (sha256 differs); read it again", "sha256_now": before,
                "path": str(p)}
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw[3:].decode("utf-8") if bom else raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "error": "file is not UTF-8 text"}
    crlf = "\r\n" in text
    norm = text.replace("\r\n", "\n")

    def n(s: Any) -> str:
        return str(s if s is not None else "").replace("\r\n", "\n")

    clean = []
    for i, e in enumerate(edits):
        if not isinstance(e, dict) or "old" not in e or "new" not in e:
            return {"ok": False, "error": f"edit {i}: needs old and new"}
        if not n(e["old"]):
            return {"ok": False, "error": f"edit {i}: old is empty"}
        clean.append((n(e["old"]), n(e["new"]), bool(e.get("replace_all"))))

    if all(old not in norm and new in norm for old, new, _ in clean):
        rec = {"ok": True, "status": "ALREADY_APPLIED", "path": str(p), "sha256_before": before, "sha256_after": before,
               "note": "every new text is present and every old text is gone: nothing written",
               "idempotency_key": key or None, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        _save(key, rec)
        return rec

    out, applied = norm, []
    for i, (old, new, many) in enumerate(clean):
        c = out.count(old)
        if c == 0:
            if new in out:
                applied.append({"edit": i, "result": "already_present"})
                continue
            return {"ok": False, "error": f"edit {i}: old text not found; nothing was written", "path": str(p),
                    "sha256_now": before}
        if c > 1 and not many:
            return {"ok": False, "error": f"edit {i}: old text occurs {c} times; add context or replace_all=true; nothing written",
                    "path": str(p)}
        out = out.replace(old, new) if many else out.replace(old, new, 1)
        applied.append({"edit": i, "result": "replaced", "count": c if many else 1})
    final = out.replace("\n", "\r\n") if crlf else out
    data = (b"\xef\xbb\xbf" if bom else b"") + final.encode("utf-8")
    tmp = p.with_name(p.name + ".aiye-edit.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)
    rec = {"ok": True, "status": "APPLIED", "path": str(p), "sha256_before": before, "sha256_after": _sha(data),
           "bytes_after": len(data), "edits": applied, "line_endings": "CRLF" if crlf else "LF",
           "seconds": round(time.time() - t0, 3), "idempotency_key": key or None,
           "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "next": "nothing is committed: commit with executor_host_exec (git -C <repo> commit ...) or let an executor_order do it"}
    _save(key, rec)
    return rec
