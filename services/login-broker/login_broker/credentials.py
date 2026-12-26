"""Windows Credential Manager access for the universal login broker.

The plaintext of a stored secret lives in this module only long enough to be
typed into a form or into an Authorization header. It is never returned from a
public function, printed, logged, written to disk, or placed on a command line.

Naming rule (see README):

    Proteus/secret/web/<host>.<user>    password in the blob
    Proteus/secret/web/<host>           blob is "user\\npassword"
    secret://web/<host>.<user>          same, addressed as a URI

Other existing entries (``git:https://github.com``, ``gh:github.com:<user>``) are
accepted only when their name contains exactly this host, or its parent domain, as
a whole name. An entry is never chosen because its user name matches: the page
controls the pre-filled user name, so that would hand one site's password to another.
"""

from __future__ import annotations

import ctypes
import re
import sys
from ctypes import wintypes
from dataclasses import dataclass, field
from urllib.parse import urlsplit

CRED_TYPE_GENERIC = 1
SECRET_PREFIX = "Proteus/secret/"


class CredentialStoreError(RuntimeError):
    pass


@dataclass
class StoredSecret:
    """One resolved credential. ``password`` never appears in repr/logs."""

    target: str
    username: str | None = None
    password: str = field(default="", repr=False)

    def public(self) -> dict:
        return {"target": self.target, "username": self.username, "password_present": bool(self.password)}

    def __repr__(self) -> str:  # pragma: no cover - defensive
        return f"StoredSecret(target={self.target!r}, username={self.username!r}, password=<redacted>)"


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _CREDENTIAL_ATTRIBUTE(ctypes.Structure):
    _fields_ = [
        ("Keyword", wintypes.LPWSTR),
        ("Flags", wintypes.DWORD),
        ("ValueSize", wintypes.DWORD),
        ("Value", ctypes.POINTER(ctypes.c_byte)),
    ]


class _CREDENTIAL(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.POINTER(_CREDENTIAL_ATTRIBUTE)),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_PCREDENTIAL = ctypes.POINTER(_CREDENTIAL)


def _advapi():
    if sys.platform != "win32":
        raise CredentialStoreError("Windows Credential Manager is only available on win32")
    dll = ctypes.WinDLL("advapi32", use_last_error=True)
    dll.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_PCREDENTIAL)]
    dll.CredReadW.restype = wintypes.BOOL
    dll.CredFree.argtypes = [ctypes.c_void_p]
    dll.CredFree.restype = None
    dll.CredEnumerateW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.POINTER(_PCREDENTIAL)),
    ]
    dll.CredEnumerateW.restype = wintypes.BOOL
    return dll


def _decode_blob(raw: bytes) -> str:
    """CredWrite stores UTF-16LE; a few tools store UTF-8. Guess from bytes."""
    if not raw:
        return ""
    if b"\x00" in raw:
        return raw.decode("utf-16-le", "ignore").rstrip("\x00")
    for encoding in ("utf-8", "utf-16-le", "latin-1"):
        try:
            return raw.decode(encoding).rstrip("\x00")
        except UnicodeDecodeError:
            continue
    return ""


def _credential_of(ptr: _PCREDENTIAL) -> tuple[str, str | None, str]:
    cred = ptr.contents
    size = int(cred.CredentialBlobSize)
    blob = ctypes.string_at(cred.CredentialBlob, size) if size else b""
    target = cred.TargetName or ""
    username = cred.UserName or None
    return target, username, _decode_blob(blob)


def read(target: str) -> tuple[str, str | None, str] | None:
    """Return (target, userName field, blob text) or None when absent."""
    dll = _advapi()
    out = _PCREDENTIAL()
    if not dll.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(out)):
        return None
    try:
        return _credential_of(out)
    finally:
        dll.CredFree(ctypes.cast(out, ctypes.c_void_p))


def _write_dll():
    dll = _advapi()
    dll.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIAL), wintypes.DWORD]
    dll.CredWriteW.restype = wintypes.BOOL
    dll.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    dll.CredDeleteW.restype = wintypes.BOOL
    return dll


def exists(target: str) -> bool:
    return read(target) is not None


def write(target: str, password: str, user: str = "proteus") -> None:
    """Store a generic credential (blob = password, UTF-16LE, the same shape as `cmdkey /generic`). Never logs or returns the password."""
    if not target or not password:
        raise CredentialStoreError("target and password are required")
    dll = _write_dll()
    raw = password.encode("utf-16-le")
    buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    cred = _CREDENTIAL()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.UserName = user
    cred.CredentialBlobSize = len(raw)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))
    cred.Persist = 2        # CRED_PERSIST_LOCAL_MACHINE
    ok = dll.CredWriteW(ctypes.byref(cred), 0)
    err = ctypes.get_last_error()
    ctypes.memset(buf, 0, len(raw))
    if not ok:
        raise CredentialStoreError(f"CredWrite failed (code {err})")


def delete(target: str) -> bool:
    return bool(_write_dll().CredDeleteW(target, CRED_TYPE_GENERIC, 0))


def enumerate_targets() -> list[str]:
    """Every generic credential target on this account. Names only, no blobs."""
    dll = _advapi()
    count = wintypes.DWORD(0)
    array = ctypes.POINTER(_PCREDENTIAL)()
    if not dll.CredEnumerateW(None, 0, ctypes.byref(count), ctypes.byref(array)):
        return []
    try:
        return [array[i].contents.TargetName or "" for i in range(count.value)]
    finally:
        dll.CredFree(ctypes.cast(array, ctypes.c_void_p))


def host_of(url: str) -> str:
    parts = urlsplit(url if "://" in url else f"https://{url}")
    return (parts.hostname or "").lower()


def registrable_domain(host: str) -> str:
    labels = [part for part in host.split(".") if part]
    if len(labels) <= 2 or all(label.isdigit() for label in labels):
        return host
    return ".".join(labels[-2:])


def entry_is_for_host(target: str, host: str) -> bool:
    """True when the entry name is bound to exactly this host.

    ``web/<host>`` and ``web/<host>.<user>`` match by prefix. Entries written by other
    tools match only if the host stands alone in the name: ``hub.com`` is not in
    ``git:https://github.com`` and ``192.168.1.1`` is not in ``192.168.1.14``.
    """
    low, host = target.lower(), host.lower()
    if not host:
        return False
    own = f"{SECRET_PREFIX}web/".lower()
    if low.startswith(own):
        rest = low[len(own):]
        return rest == host or rest.startswith(host + ".")
    return re.search(r"(?<![\w.-])" + re.escape(host) + r"(?![\w-]|\.\w)", low) is not None


def _split_target(target: str) -> tuple[str, str]:
    """'Proteus/secret/web/router.example.root' -> ('...', 'root')."""
    body = target[len(SECRET_PREFIX):] if target.startswith(SECRET_PREFIX) else target
    for separator in (".", "/", ":"):
        if separator in body:
            head, _, tail = body.rpartition(separator)
            return head, tail
    return body, ""


def candidate_targets(host: str, username: str | None, *, credential: str | None = None, hint_credential: str | None = None) -> list[str]:
    """Store entry names to try, most specific first."""
    wanted: list[str] = []

    def add(value: str | None) -> None:
        """Add a secret URI or a relative path, expanded to the store prefix."""
        if not value:
            return
        name = value[len("secret://"):] if value.startswith("secret://") else value
        name = name if name.startswith(SECRET_PREFIX) else SECRET_PREFIX + name.lstrip("/")
        if name not in wanted:
            wanted.append(name)

    def add_raw(name: str | None) -> None:
        """Add an existing store entry verbatim (e.g. "git:https://github.com")."""
        if name and name not in wanted:
            wanted.append(name)

    add(credential)
    add(hint_credential)
    if wanted:
        # An explicit entry (argument or hint) is a decision, not a preference:
        # do not fall through to other accounts when it is refused.
        return wanted

    domain = registrable_domain(host)
    hosts = [host] + ([domain] if domain != host else [])
    for name in hosts:
        if username:
            add(f"web/{name}.{username}")
        add(f"web/{name}")

    try:
        existing = [t for t in enumerate_targets() if t]
    except CredentialStoreError:
        existing = []

    lowered = sorted({(t.lower(), t) for t in existing})
    for needle in hosts:
        for low, original in lowered:
            if entry_is_for_host(original, needle):
                add_raw(original)
    return wanted


def _derive_username(entry_username: str | None, target: str, requested: str | None, blob_user: str | None, host: str = "") -> str | None:
    if requested:
        return requested
    if blob_user:
        return blob_user
    if entry_username and entry_username.lower() not in {"proteus"}:
        return entry_username
    for name in (host, registrable_domain(host)) if host else ():
        prefix = f"{SECRET_PREFIX}web/{name}."
        if target.lower().startswith(prefix.lower()) and len(target) > len(prefix):
            return target[len(prefix):]      # web/<host>.<login>: the login itself may contain dots (an e-mail)
    _, tail = _split_target(target)
    if tail and re.fullmatch(r"[A-Za-z][A-Za-z0-9._@-]{1,31}", tail) and not tail.isdigit():
        return tail
    return None


def resolve_all(
    url_or_host: str,
    username: str | None = None,
    *,
    credential: str | None = None,
    hint_credential: str | None = None,
    hint_username: str | None = None,
    limit: int = 3,
) -> list[StoredSecret]:
    """Every plausible entry for this target, most specific first (bounded)."""
    host = host_of(url_or_host)
    requested = username or hint_username
    found: list[StoredSecret] = []
    seen: set[str] = set()
    for target in candidate_targets(host, requested, credential=credential, hint_credential=hint_credential):
        entry = read(target)
        if not entry:
            continue
        name, entry_user, blob = entry
        blob_user = None
        secret = blob
        if "\n" in blob:
            first, _, rest = blob.partition("\n")
            if first and rest:
                blob_user, secret = first.strip(), rest.strip("\r\n")
        if not secret or name in seen:
            continue
        seen.add(name)
        found.append(
            StoredSecret(
                target=name,
                username=_derive_username(entry_user, name, requested, blob_user, host),
                password=secret,
            )
        )
        if len(found) >= limit:
            break
    return found


def resolve(
    url_or_host: str,
    username: str | None = None,
    *,
    credential: str | None = None,
    hint_credential: str | None = None,
    hint_username: str | None = None,
) -> StoredSecret | None:
    """Load the first matching entry. Password stays inside the returned object."""
    found = resolve_all(
        url_or_host,
        username,
        credential=credential,
        hint_credential=hint_credential,
        hint_username=hint_username,
        limit=1,
    )
    return found[0] if found else None


def explain(url_or_host: str, username: str | None = None, *, credential: str | None = None, hint_credential: str | None = None) -> dict:
    """Which entry would be used, without reading its value."""
    host = host_of(url_or_host)
    requested = username
    targets = candidate_targets(host, requested, credential=credential, hint_credential=hint_credential)
    existing = set(enumerate_targets())
    chosen = next((t for t in targets if t in existing), None)
    return {
        "host": host,
        "credential": chosen,
        "username": requested,
        "candidates_tried": targets[:8],
        "available": chosen is not None,
    }
