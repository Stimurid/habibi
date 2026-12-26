"""Fetch stage: local | drive:ID[.ext] | url:https | youtube:URL | yadisk:...

drive:  reuses existing C:\\AI\\whisper-stt\\drive_range_download.py.
youtube: requires yt-dlp on PATH; skeleton (audio-only, no subtitle preference yet).
yadisk: private (Disk path) uses OAuth token from ~/.yadisk/token.json or env
        YADISK_TOKEN; public (https://disk.yandex.ru/d/... share URL) needs no token.
"""
from __future__ import annotations

import shutil
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import _yadisk

DRIVE_DL = Path(r"C:\AI\whisper-stt\drive_range_download.py")
DRIVE_DL_PY = Path(r"C:\AI\whisper-stt\.venv\Scripts\python.exe")


class FetchError(RuntimeError):
    pass


def fetch(source: dict[str, Any], raw_dir: Path) -> Path:
    """Return path to the raw source file inside raw_dir."""
    kind = source["type"]
    value = source["value"]
    raw_dir.mkdir(parents=True, exist_ok=True)

    if kind == "local":
        src = Path(value)
        if not src.exists():
            raise FetchError(f"local file not found: {src}")
        dst = raw_dir / src.name
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dst)
        return dst

    if kind == "drive":
        if not DRIVE_DL.exists() or not DRIVE_DL_PY.exists():
            raise FetchError(
                f"drive downloader missing: {DRIVE_DL} or venv python {DRIVE_DL_PY}"
            )
        ext = source.get("ext", "bin")
        dst = raw_dir / f"drive_{value}.{ext}"
        rc = subprocess.run(
            [str(DRIVE_DL_PY), "-u", str(DRIVE_DL), value, str(dst), "16"],
        ).returncode
        if rc != 0 or not dst.exists() or dst.stat().st_size < 1024:
            raise FetchError(f"drive download failed for {value} (rc={rc})")
        return dst

    if kind == "url":
        parsed = urllib.parse.urlparse(value)
        name = Path(parsed.path).name or "download.bin"
        dst = raw_dir / name
        with urllib.request.urlopen(value, timeout=1800) as r, dst.open("wb") as f:
            shutil.copyfileobj(r, f, length=1024 * 1024)
        if dst.stat().st_size < 1024:
            raise FetchError(f"url download too small ({dst.stat().st_size} bytes)")
        return dst

    if kind == "yadisk":
        try:
            if value.startswith("http://") or value.startswith("https://"):
                return _yadisk.download_public(value, raw_dir)
            return _yadisk.download_private(value, raw_dir)
        except _yadisk.YaDiskError as e:
            raise FetchError(str(e)) from e

    if kind == "youtube":
        existing = [p for p in sorted(raw_dir.glob("yt_*.flac")) if p.stat().st_size >= 1024]
        if existing:
            return existing[-1]
        ytdlp = shutil.which("yt-dlp")
        if not ytdlp:
            raise FetchError(
                "yt-dlp not installed. Install: `pip install --user yt-dlp` "
                "or `winget install yt-dlp.yt-dlp`, then rerun."
            )
        dst_template = str(raw_dir / "yt_%(id)s.%(ext)s")
        proc = subprocess.run(
            [
                ytdlp,
                "--no-playlist",
                "--retries", "3",
                "--fragment-retries", "3",
                "-x",
                "--audio-format", "flac",
                "-o", dst_template,
                value,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise FetchError(f"yt-dlp failed rc={proc.returncode}: {err_tail}")
        candidates = [p for p in sorted(raw_dir.glob("yt_*.flac")) if p.stat().st_size >= 1024]
        if not candidates:
            raise FetchError("yt-dlp produced no flac output")
        return candidates[-1]

    raise FetchError(f"unknown source type: {kind}")