"""Yandex.Disk REST client — private + public download (stdlib only).

Token lookup order:
  1. env `YADISK_TOKEN` (highest priority)
  2. `%USERPROFILE%\\.secrets\\yadisk\\token.json` (canonical, see .secrets\\INDEX.md)
  3. `%USERPROFILE%\\.yadisk\\token.json` (legacy fallback, will be removed later)

Public access needs no token — uses public URL as public_key.

API docs: https://yandex.ru/dev/disk/api/reference/
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API = "https://cloud-api.yandex.net/v1/disk"
_HOME = Path(os.environ.get("USERPROFILE", str(Path.home())))
TOKEN_FILES = (
    _HOME / ".secrets" / "yadisk" / "token.json",
    _HOME / ".yadisk" / "token.json",
)


class YaDiskError(RuntimeError):
    pass


def load_token() -> str | None:
    env = os.environ.get("YADISK_TOKEN")
    if env:
        return env.strip()
    for path in TOKEN_FILES:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                tok = data.get("access_token")
                if tok:
                    return tok.strip()
            except Exception:
                continue
    return None


def _request(url: str, method: str = "GET", token: str | None = None,
             timeout: float = 30.0, data: bytes | None = None,
             extra_headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"OAuth {token}"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers, method=method, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        body = e.read()
        return e.code, body


def _get_json(url: str, token: str | None = None, timeout: float = 30.0) -> dict[str, Any]:
    status, body = _request(url, "GET", token=token, timeout=timeout)
    if status >= 400:
        raise YaDiskError(f"HTTP {status} at {url}: {body.decode('utf-8', errors='replace')}")
    return json.loads(body.decode("utf-8"))


def _download_href(href: str, dst: Path, timeout: float = 3600.0) -> None:
    req = urllib.request.Request(href, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r, dst.open("wb") as f:
        shutil.copyfileobj(r, f, length=1024 * 1024)


def _download_href_ranged(href: str, dst: Path, total_size: int,
                          num_threads: int = 16, retries: int = 4,
                          timeout: float = 1800.0,
                          progress: bool = True) -> None:
    """Parallel Range-based download. Writes N .partI files, then concatenates.
    Falls back to single-stream if server rejects Range on first attempt.
    """
    chunk_size = (total_size + num_threads - 1) // num_threads
    ranges: list[tuple[int, int]] = []
    for i in range(num_threads):
        start = i * chunk_size
        end = min(start + chunk_size - 1, total_size - 1)
        if start > end:
            break
        ranges.append((start, end))

    dst.parent.mkdir(parents=True, exist_ok=True)
    parts_dir = dst.parent

    def _part_path(idx: int) -> Path:
        return parts_dir / f"{dst.name}.part{idx}"

    def _fetch_part(idx: int, start: int, end: int) -> Path:
        part = _part_path(idx)
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(
                    href, headers={"Range": f"bytes={start}-{end}"},
                )
                with urllib.request.urlopen(req, timeout=timeout) as r, part.open("wb") as f:
                    status = getattr(r, "status", r.getcode())
                    if status not in (200, 206):
                        raise YaDiskError(f"range HTTP {status} for part {idx}")
                    shutil.copyfileobj(r, f, length=1024 * 1024)
                expected = end - start + 1
                actual = part.stat().st_size
                if actual != expected:
                    raise YaDiskError(f"part {idx} short {actual}/{expected}")
                return part
            except Exception as e:
                last_err = e
                if attempt < retries - 1:
                    time.sleep(min(30.0, 2.0 ** attempt))
        raise YaDiskError(f"part {idx} range {start}-{end} failed after {retries} attempts: {last_err}") from last_err

    # Try one part first to check that Range is supported before spinning up all threads
    try:
        _fetch_part(0, ranges[0][0], ranges[0][1])
    except YaDiskError as e:
        # Cleanup and fall back
        for i in range(len(ranges)):
            _part_path(i).unlink(missing_ok=True)
        raise YaDiskError(f"range download unsupported by CDN: {e}") from e

    import sys as _sys
    if progress:
        _sys.stderr.write(
            f"[yadisk] range: total {total_size/1024/1024:.0f} MB in {len(ranges)} parts, "
            f"part 0 already fetched; starting {len(ranges)-1} more\n"
        )
        _sys.stderr.flush()

    if len(ranges) > 1:
        started_at = time.monotonic()
        completed = 1  # part 0 already done
        with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as ex:
            futs = [ex.submit(_fetch_part, i, s, e) for i, (s, e) in enumerate(ranges) if i != 0]
            for fu in concurrent.futures.as_completed(futs):
                fu.result()
                completed += 1
                if progress:
                    elapsed = time.monotonic() - started_at
                    done_bytes = (completed / len(ranges)) * total_size
                    mbps = (done_bytes / 1024 / 1024) / elapsed if elapsed > 0 else 0
                    _sys.stderr.write(
                        f"[yadisk] {completed}/{len(ranges)} parts done, "
                        f"~{mbps:.1f} MB/s\n"
                    )
                    _sys.stderr.flush()

    # Merge sequentially
    with dst.open("wb") as out:
        for i in range(len(ranges)):
            part = _part_path(i)
            with part.open("rb") as pf:
                shutil.copyfileobj(pf, out, length=1024 * 1024)
            part.unlink(missing_ok=True)

    actual_total = dst.stat().st_size
    if actual_total != total_size:
        raise YaDiskError(f"merged size mismatch: expected {total_size}, got {actual_total}")


def list_folder_private(path: str, token: str | None = None,
                        recursive: bool = True) -> list[dict[str, Any]]:
    """Return list of {path, name, type, size, media_type} for a Yandex.Disk folder.
    If recursive=True, walks subfolders too. Files only in the result (dirs are traversed, not returned).
    """
    tok = token or load_token()
    if not tok:
        raise YaDiskError("Yandex.Disk OAuth token not found")
    files: list[dict[str, Any]] = []
    stack: list[str] = [_clean_path(path)]
    while stack:
        current = stack.pop()
        offset = 0
        while True:
            q = urllib.parse.urlencode({
                "path": current, "limit": 200, "offset": offset,
            })
            meta = _get_json(f"{API}/resources?{q}", token=tok)
            emb = meta.get("_embedded", {})
            items = emb.get("items") or []
            for it in items:
                if it.get("type") == "dir":
                    if recursive:
                        stack.append(_clean_path(it["path"]))
                else:
                    files.append({
                        "path": _clean_path(it["path"]),
                        "name": it["name"],
                        "size": int(it.get("size") or 0),
                        "media_type": it.get("media_type"),
                    })
            total = int(emb.get("total") or 0)
            offset += len(items)
            if not items or offset >= total:
                break
    return files


def create_folder(path: str, token: str | None = None) -> str:
    """Create folder at path (idempotent: 200/201=created, 409=exists both OK). Returns 'created' or 'exists'."""
    tok = token or load_token()
    if not tok:
        raise YaDiskError("Yandex.Disk OAuth token not found")
    p = _clean_path(path)
    q = urllib.parse.urlencode({"path": p})
    status, body = _request(f"{API}/resources?{q}", method="PUT", token=tok)
    if status in (200, 201):
        return "created"
    if status == 409:
        return "exists"
    raise YaDiskError(f"create_folder HTTP {status}: {body.decode('utf-8', errors='replace')}")


def upload_file(local: Path, remote_path: str, token: str | None = None,
                overwrite: bool = True, ensure_parent: bool = True,
                timeout: float = 600.0) -> dict[str, Any]:
    """Upload a local file to Yandex.Disk at remote_path (e.g. '/foo/bar.txt').
    Auto-creates parent folders along remote_path if ensure_parent=True.
    """
    tok = token or load_token()
    if not tok:
        raise YaDiskError("Yandex.Disk OAuth token not found")
    if not local.exists():
        raise YaDiskError(f"local file not found: {local}")

    remote = _clean_path(remote_path)
    if ensure_parent:
        parts = [p for p in remote.split("/") if p]
        for i in range(1, len(parts)):
            create_folder("/" + "/".join(parts[:i]), token=tok)

    q = urllib.parse.urlencode({"path": remote, "overwrite": "true" if overwrite else "false"})
    meta = _get_json(f"{API}/resources/upload?{q}", token=tok)
    href = meta.get("href")
    if not href:
        raise YaDiskError(f"no upload href for {remote}: {meta}")

    data = local.read_bytes()
    req = urllib.request.Request(
        href, method="PUT", data=data,
        headers={"Content-Type": "application/octet-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        raise YaDiskError(f"upload HTTP {e.code}: {e.read().decode('utf-8', errors='replace')}") from e
    return {"status": code, "remote_path": remote, "bytes": len(data)}


def _clean_path(path: str) -> str:
    if path.startswith("disk:/"):
        path = path[len("disk:"):]
    if not path.startswith("/"):
        path = "/" + path
    return path


def download_private(path: str, out_dir: Path, token: str | None = None,
                     num_threads: int = 16,
                     ranged_threshold_bytes: int = 10 * 1024 * 1024) -> Path:
    """Download file at `path` (e.g. '/Music/foo.mp3') to out_dir.
    Uses parallel Range-download for files > `ranged_threshold_bytes`;
    falls back to single stream if Range is unsupported.
    """
    tok = token or load_token()
    if not tok:
        raise YaDiskError(
            "Yandex.Disk OAuth token not found. Set env YADISK_TOKEN or place "
            f"access_token in {TOKEN_FILES[0]}"
        )
    p = _clean_path(path)

    # Fetch size (best-effort — needed for range planning)
    q_meta = urllib.parse.urlencode({"path": p})
    meta_res = _get_json(f"{API}/resources?{q_meta}", token=tok)
    if meta_res.get("type") == "dir":
        raise YaDiskError(f"path is a folder, not a file: {p}")
    size = int(meta_res.get("size") or 0)

    # Fetch download href
    q_dl = urllib.parse.urlencode({"path": p})
    dl = _get_json(f"{API}/resources/download?{q_dl}", token=tok)
    href = dl.get("href")
    if not href:
        raise YaDiskError(f"no download href for {p}: {dl}")

    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / Path(p).name

    used_ranged = False
    if size >= ranged_threshold_bytes:
        try:
            _download_href_ranged(href, dst, size, num_threads=num_threads)
            used_ranged = True
        except YaDiskError:
            # Fall back to single stream (fetch fresh href — the previous one may be spent)
            dl2 = _get_json(f"{API}/resources/download?{q_dl}", token=tok)
            href2 = dl2.get("href") or href
            _download_href(href2, dst)
    else:
        _download_href(href, dst)

    actual = dst.stat().st_size
    if actual < 1024:
        raise YaDiskError(f"private download too small ({actual} bytes) for {p}")
    if size > 0 and actual != size:
        raise YaDiskError(f"size mismatch for {p}: expected {size}, got {actual} (ranged={used_ranged})")
    return dst


def download_public(public_url: str, out_dir: Path) -> Path:
    """Download a publicly-shared Yandex.Disk resource by its share URL.
    Accepts https://disk.yandex.ru/d/... or https://yadi.sk/d/... .
    """
    # Resolve filename via metadata endpoint
    q = urllib.parse.urlencode({"public_key": public_url, "fields": "name,size,type"})
    meta = _get_json(f"{API}/public/resources?{q}")
    if meta.get("type") == "dir":
        raise YaDiskError(
            f"public link points to a folder, not a file: {public_url}. "
            "Batch folder downloads aren't supported in v1."
        )
    name = meta.get("name") or "yadisk_public.bin"

    q2 = urllib.parse.urlencode({"public_key": public_url})
    dl = _get_json(f"{API}/public/resources/download?{q2}")
    href = dl.get("href")
    if not href:
        raise YaDiskError(f"no download href for public {public_url}: {dl}")
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / name
    _download_href(href, dst)
    if dst.stat().st_size < 1024:
        raise YaDiskError(f"public download too small ({dst.stat().st_size} bytes)")
    return dst
