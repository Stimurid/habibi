"""Cursor plan usage via Cursor's own dashboard Connect-RPC (api2.cursor.sh), as in md2it/ai-limits (MIT).

Reads the desktop app's local access token (state.vscdb) in-process and sends it ONLY to api2.cursor.sh;
the token is never printed or logged. Read-only Get* methods.
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request

PREFIX = "https://api2.cursor.sh/aiserver.v1.DashboardService/"
DB = os.path.expandvars(r"%APPDATA%\Cursor\User\globalStorage\state.vscdb")


AUTH_JSON = os.path.join(os.environ.get("APPDATA", ""), "Cursor", "auth.json")

AUTH_DPAPI = os.path.join(os.environ.get("APPDATA", ""), "Cursor", "auth.dpapi")  # cursor-agent >= 2026.12 (storedIn=os-secret-store)


def _dpapi_unprotect(blob: bytes) -> bytes:
    """CryptUnprotectData, CurrentUser scope (what cursor-agent's ProtectedData.Protect wrote)."""
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(blob, len(blob))
    src = BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dst = BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(dst.pbData)


def _dpapi_token() -> str:
    """The cursor-agent login since 2026-12-03: auth.json only says storedIn=os-secret-store, the credential sits DPAPI-encrypted
    in auth.dpapi ({"version":1,"dpapi":<base64>}). Without this every collection fell back to the expired IDE token (401)."""
    try:
        import base64
        with open(AUTH_DPAPI, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("version") != 1 or not d.get("dpapi"):
            return ""
        cred = json.loads(_dpapi_unprotect(base64.b64decode(d["dpapi"])).decode("utf-8"))
        return str(cred.get("accessToken") or "").strip()
    except Exception:
        return ""
  # written by `cursor-agent login`: the hub's account


def _cli_token() -> str:
    """The cursor-agent (hub) login. The IDE's state.vscdb can hold another account or an expired session (401, 2026-11-21)."""
    try:
        with open(AUTH_JSON, encoding="utf-8") as f:
            return str(json.load(f).get("accessToken") or "").strip()
    except (OSError, ValueError):
        return ""


COPY_MAX_BYTES = 256 * 1024 * 1024    # the old way (copy the whole state DB to Temp) is only allowed for a small DB
TOKEN_TTL_S = 300
_token_cache: tuple[float, str] = (0.0, "")


def _query_token(path: str) -> str | None:
    import pathlib
    uri = pathlib.Path(path).as_uri() + "?mode=ro"          # read-only, in place: no copy, WAL-aware, the running app keeps its own handle
    con = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        row = con.execute("select value from ItemTable where key='cursorAuth/accessToken'").fetchone()
    finally:
        con.close()
    return str(row[0]).strip('"') if row and row[0] else None


def _token() -> str:
    """The IDE's access token. Read IN PLACE (read-only SQLite): until 2026-12-03 this COPIED state.vscdb (5.8 GB) into Temp on every call, and with
    the cursor-agent login gone (auth.json empty) every limits/token-totals call took that path: 5-14 GB written per collection, the hub's
    'disk_write' alarm (owner 2026-12-03). The token is cached for TOKEN_TTL_S, so one collection reads it once."""
    global _token_cache
    now = time.time()
    if _token_cache[1] and now - _token_cache[0] < TOKEN_TTL_S:
        return _token_cache[1]
    token = None
    try:
        token = _query_token(DB)
    except sqlite3.Error:
        token = None
    if token is None and os.path.exists(DB) and os.path.getsize(DB) <= COPY_MAX_BYTES:
        tmp = tempfile.mktemp(suffix=".db")
        shutil.copy(DB, tmp)  # a locked small DB: read a copy
        for ext in ("-wal", "-shm"):
            if os.path.exists(DB + ext):
                try:
                    shutil.copy(DB + ext, tmp + ext)
                except OSError:
                    pass
        try:
            token = _query_token(tmp)
        finally:
            for ext in ("", "-wal", "-shm"):
                try:
                    os.remove(tmp + ext)
                except OSError:
                    pass
    if not token:
        raise RuntimeError("no Cursor access token (sign in to the Cursor app; the state DB is read in place, never copied)")
    _token_cache = (now, token)
    return token


def _post(method: str, body: dict | None, token: str) -> dict:
    req = urllib.request.Request(PREFIX + method, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + token,
                                          "Content-Type": "application/json", "Connect-Protocol-Version": "1"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def call(method: str, body: dict | None = None) -> dict:
    """cursor-agent login first (that is the account the hub spends): DPAPI store, then legacy auth.json; IDE token as the last fallback."""
    for tok in (_dpapi_token(), _cli_token()):
        if not tok:
            continue
        try:
            return _post(method, body, tok)
        except urllib.error.HTTPError as exc:
            if exc.code not in (401, 403):
                raise
    return _post(method, body, _token())


if __name__ == "__main__":
    drop = {"email", "name", "authId", "userId", "teamId", "id"}
    def scrub(o):
        if isinstance(o, dict):
            return {k: scrub(v) for k, v in o.items() if k not in drop}
        if isinstance(o, list):
            return [scrub(v) for v in o]
        return o
    for m in sys.argv[1:] or ["GetPlanInfo", "GetCurrentPeriodUsage"]:
        try:
            print("==", m); print(json.dumps(scrub(call(m)), indent=1)[:2500])
        except Exception as e:  # noqa: BLE001
            print("ERR", type(e).__name__, str(e)[:200])
