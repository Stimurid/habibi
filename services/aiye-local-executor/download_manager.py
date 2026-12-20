"""Safe, resumable downloads for the Hub without arbitrary shell commands.

The API is artifact-agnostic: callers provide an HTTPS URL, destination,
expected byte count and SHA-256.  Downloads are resumable and idempotent, but
bounded to configured roots.  Remote identity (ETag/Last-Modified) is retained
so a changed source is never appended to an older partial file.
"""
from __future__ import annotations

import ctypes
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


EXECUTOR_ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
STATE_DIR = Path(os.environ.get("AIYE_DOWNLOAD_STATE", str(EXECUTOR_ROOT / "downloads")))
DEFAULT_ROOTS = (
    Path(r"D:\AI\llm\models"),
    Path(r"D:\downloads"),
    Path(r"D:\library\downloads"),
)
ALLOWED_ROOTS = tuple(
    Path(item.strip()) for item in os.environ.get(
        "AIYE_DOWNLOAD_ROOTS", ";".join(str(item) for item in DEFAULT_ROOTS)
    ).split(";") if item.strip()
)
SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.I)
CHUNK = 8 * 1024 * 1024
MAX_LABEL = 120


class DownloadError(RuntimeError):
    pass


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}


def _state_path(download_id: str) -> Path:
    if not re.fullmatch(r"dl-[0-9a-f]{16}", download_id or ""):
        raise ValueError("invalid download_id")
    return STATE_DIR / f"{download_id}.json"


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path.resolve(strict=False))))


def _inside(path: Path, root: Path) -> bool:
    target, base = _norm(path), _norm(root)
    try:
        return os.path.commonpath([target, base]) == base
    except ValueError:
        return False


def validate_destination(destination: str) -> Path:
    if not destination or "\x00" in destination:
        raise ValueError("destination is required")
    path = Path(os.path.expandvars(destination)).expanduser().resolve(strict=False)
    if not path.is_absolute() or not any(_inside(path, root) for root in ALLOWED_ROOTS):
        roots = ", ".join(str(root) for root in ALLOWED_ROOTS)
        raise ValueError(f"destination must be inside an allowed download root: {roots}")
    if path.exists() and path.is_dir():
        raise ValueError("destination is a directory")
    return path


def validate_url(url: str, resolve_host: bool = False) -> str:
    if len(url or "") > 4000:
        raise ValueError("url is too long")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("only public HTTPS URLs are allowed")
    if parsed.username or parsed.password:
        raise ValueError("credentials in URLs are forbidden")
    host = parsed.hostname.rstrip(".")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        raise ValueError("private, loopback, link-local and reserved addresses are forbidden")
    if resolve_host:
        try:
            addresses = {row[4][0] for row in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)}
        except OSError as exc:
            raise DownloadError(f"DNS_FAILED: {host}: {exc}") from exc
        if not addresses:
            raise DownloadError(f"DNS_EMPTY: {host}")
        for address in addresses:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if not ip.is_global:
                raise DownloadError(f"NON_PUBLIC_DNS_RESULT: {host} -> {address}")
    return urllib.parse.urlunsplit(parsed)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        validate_url(newurl, resolve_host=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener():
    return urllib.request.build_opener(_SafeRedirect())


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _download_id(url: str, destination: Path, expected_size: int, sha256: str) -> str:
    raw = f"{url}\n{_norm(destination)}\n{expected_size}\n{sha256.lower()}".encode("utf-8")
    return "dl-" + hashlib.sha256(raw).hexdigest()[:16]


def _public_state(state: dict[str, Any]) -> dict[str, Any]:
    result = {k: v for k, v in state.items() if k not in {"url"}}
    result["url"] = urllib.parse.urlunsplit(urllib.parse.urlsplit(state.get("url", ""))._replace(query="", fragment=""))
    pid = int(state.get("pid") or 0)
    result["running"] = _pid_alive(pid)
    part = Path(state.get("part_path") or state.get("destination") or "")
    result["downloaded_bytes"] = part.stat().st_size if part.is_file() else 0
    result["remaining_bytes"] = max(0, int(state.get("expected_size") or 0) - result["downloaded_bytes"])
    return result


def _save(state: dict[str, Any]) -> None:
    state["updated_at"] = time.time()
    _atomic_json(_state_path(state["download_id"]), state)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _response_identity(response) -> tuple[str, str]:  # noqa: ANN001
    return (str(response.headers.get("ETag") or "").strip(),
            str(response.headers.get("Last-Modified") or "").strip())


def _transfer_once(state: dict[str, Any], opener=None) -> None:
    destination = validate_destination(state["destination"])
    part = Path(state["part_path"])
    if not _inside(part, destination.parent):
        raise DownloadError("PART_PATH_ESCAPES_DESTINATION")
    part.parent.mkdir(parents=True, exist_ok=True)
    offset = part.stat().st_size if part.is_file() else 0
    expected_size = int(state["expected_size"])
    if offset > expected_size:
        raise DownloadError(f"LOCAL_OVERSIZE: {offset} > {expected_size}")
    if offset == expected_size:
        return

    url = validate_url(state["url"], resolve_host=True)
    headers = {"User-Agent": "AIYE-Hub-Resumable-Downloader/1.0", "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
        if state.get("remote_etag"):
            headers["If-Range"] = state["remote_etag"]
        elif state.get("remote_last_modified"):
            headers["If-Range"] = state["remote_last_modified"]
    request = urllib.request.Request(url, headers=headers, method="GET")
    active_opener = opener or _opener()
    with active_opener.open(request, timeout=60) as response:
        validate_url(response.geturl(), resolve_host=True)
        status_code = int(getattr(response, "status", response.getcode()))
        etag, last_modified = _response_identity(response)
        if state.get("remote_etag") and etag and state["remote_etag"] != etag:
            raise DownloadError("REMOTE_CHANGED_ETAG")
        if state.get("remote_last_modified") and last_modified and state["remote_last_modified"] != last_modified:
            raise DownloadError("REMOTE_CHANGED_LAST_MODIFIED")
        if offset:
            if status_code != 206:
                raise DownloadError(f"RESUME_REFUSED_HTTP_{status_code}")
            match = CONTENT_RANGE_RE.match(str(response.headers.get("Content-Range") or ""))
            if not match or int(match.group(1)) != offset or int(match.group(3)) != expected_size:
                raise DownloadError("CONTENT_RANGE_MISMATCH")
        else:
            length = int(response.headers.get("Content-Length") or 0)
            if status_code not in (200, 206):
                raise DownloadError(f"HTTP_{status_code}")
            if length and status_code == 200 and length != expected_size:
                raise DownloadError(f"REMOTE_SIZE_MISMATCH: {length} != {expected_size}")
        state.setdefault("remote_etag", etag)
        state.setdefault("remote_last_modified", last_modified)
        state["effective_url"] = urllib.parse.urlunsplit(
            urllib.parse.urlsplit(response.geturl())._replace(query="", fragment=""))
        state["state"] = "RUNNING"
        _save(state)
        mode = "ab" if offset else "wb"
        last_saved = time.monotonic()
        with part.open(mode) as output:
            while True:
                block = response.read(CHUNK)
                if not block:
                    break
                output.write(block)
                offset += len(block)
                if offset > expected_size:
                    raise DownloadError("REMOTE_SENT_TOO_MANY_BYTES")
                if time.monotonic() - last_saved >= 5:
                    state["downloaded_bytes"] = offset
                    _save(state)
                    last_saved = time.monotonic()


def _finish(state: dict[str, Any]) -> None:
    part = Path(state["part_path"])
    destination = Path(state["destination"])
    size = part.stat().st_size if part.is_file() else 0
    if size != int(state["expected_size"]):
        raise DownloadError(f"SIZE_MISMATCH: {size} != {state['expected_size']}")
    digest = _sha256(part)
    if digest.lower() != state["sha256"].lower():
        raise DownloadError(f"SHA256_MISMATCH: {digest}")
    if part != destination:
        if destination.exists():
            raise DownloadError("DESTINATION_APPEARED_DURING_DOWNLOAD")
        part.replace(destination)
    state.update(state="COMPLETE", finished_at=time.time(), downloaded_bytes=size, actual_sha256=digest,
                 part_path=str(destination), pid=None)
    _save(state)


def worker(download_id: str) -> int:
    state = _read_json(_state_path(download_id))
    if not state:
        return 2
    state.update(state="RUNNING", pid=os.getpid(), started_at=state.get("started_at") or time.time(), error="")
    _save(state)
    try:
        for attempt in range(1, 21):
            try:
                _transfer_once(state)
                break
            except DownloadError:
                raise
            except (OSError, TimeoutError, urllib.error.URLError) as exc:
                state.update(state="RETRYING", retries=attempt, error=f"{type(exc).__name__}: {exc}")
                _save(state)
                if attempt == 20:
                    raise DownloadError(f"RETRIES_EXHAUSTED: {exc}") from exc
                time.sleep(min(30, attempt * 2))
        _finish(state)
        return 0
    except Exception as exc:
        state.update(state="FAILED", pid=None, finished_at=time.time(), error=str(exc))
        _save(state)
        return 1


def start(url: str, destination: str, expected_size: int, sha256: str, label: str = "") -> dict[str, Any]:
    try:
        clean_url = validate_url(url)
        path = validate_destination(destination)
        size = int(expected_size)
        if size <= 0:
            raise ValueError("expected_size must be positive")
        if not SHA_RE.fullmatch(sha256 or ""):
            raise ValueError("sha256 must be exactly 64 hexadecimal characters")
        if len(label) > MAX_LABEL or "\x00" in label:
            raise ValueError(f"label must be at most {MAX_LABEL} characters")
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    download_id = _download_id(clean_url, path, size, sha256)
    state_path = _state_path(download_id)
    state = _read_json(state_path)
    if state:
        if _pid_alive(int(state.get("pid") or 0)):
            return {"ok": True, "status": "ALREADY_RUNNING", **_public_state(state)}
        if state.get("state") == "COMPLETE" and path.is_file():
            return {"ok": True, "status": "COMPLETE", **_public_state(state)}
    else:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        for other in STATE_DIR.glob("dl-*.json"):
            existing = _read_json(other)
            if existing and _norm(Path(existing.get("destination", "."))) == _norm(path):
                return {"ok": False, "error": "DESTINATION_OWNED_BY_OTHER_DOWNLOAD",
                        "download_id": existing.get("download_id"), "state": existing.get("state")}
        adopted = path.is_file() and path.stat().st_size < size
        part = path if adopted or path.is_file() else path.with_name(path.name + ".part")
        state = {
            "download_id": download_id, "state": "CREATED", "label": label,
            "url": clean_url, "destination": str(path), "part_path": str(part),
            "expected_size": size, "sha256": sha256.lower(), "adopted_existing_partial": adopted,
            "created_at": time.time(), "pid": None,
        }
        _save(state)

    state.update(state="STARTING", started_at=time.time(), error="")
    _save(state)
    log_path = STATE_DIR / f"{download_id}.log"
    log = log_path.open("a", encoding="utf-8")
    flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS if os.name == "nt" else 0
    try:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "_worker", download_id],
            cwd=str(STATE_DIR), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            close_fds=True, creationflags=flags,
        )
    except OSError as exc:
        log.close()
        state.update(state="FAILED", error=f"START_FAILED: {exc}", pid=None)
        _save(state)
        return {"ok": False, "error": state["error"], **_public_state(state)}
    log.close()
    for _ in range(20):
        current = _read_json(state_path)
        if int(current.get("pid") or 0) != 0:
            state = current
            break
        time.sleep(0.05)
    return {"ok": True, "status": "STARTED", "worker_pid": process.pid,
            "log": str(log_path), **_public_state(state)}


def status(download_id: str) -> dict[str, Any]:
    try:
        state = _read_json(_state_path(download_id))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not state:
        return {"ok": False, "error": "DOWNLOAD_NOT_FOUND", "download_id": download_id}
    return {"ok": True, **_public_state(state)}


def list_downloads(limit: int = 20) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    rows = []
    if STATE_DIR.is_dir():
        for path in sorted(STATE_DIR.glob("dl-*.json"), key=lambda item: item.stat().st_mtime, reverse=True)[:limit]:
            state = _read_json(path)
            if state:
                rows.append(_public_state(state))
    return {"ok": True, "downloads": rows}


def main(argv: list[str] | None = None) -> int:
    args = argv or sys.argv[1:]
    if len(args) == 2 and args[0] == "_worker":
        return worker(args[1])
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
