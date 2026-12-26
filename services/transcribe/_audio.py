"""ffmpeg extract + ffprobe duration."""
from __future__ import annotations

import subprocess
from pathlib import Path

AUDIO_EXTS = {".wav", ".flac", ".mp3", ".m4a", ".ogg", ".opus", ".aac"}


class AudioError(RuntimeError):
    pass


def is_audio(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTS


def ensure_audio(src: Path, out_dir: Path) -> Path:
    """If src is already audio, return it. Otherwise transcode to mono 16k FLAC."""
    if is_audio(src):
        return src
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / (src.stem + ".flac")
    if dst.exists() and dst.stat().st_size > 0:
        return dst
    rc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
         "-i", str(src),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "flac",
         str(dst)],
        stdin=subprocess.DEVNULL,
    ).returncode
    if rc != 0 or not dst.exists():
        raise AudioError(f"ffmpeg extract failed rc={rc} for {src}")
    return dst


def duration_sec(path: Path) -> float:
    p = subprocess.run(
        ["ffprobe", "-v", "error",
         "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1",
         str(path)],
        capture_output=True, text=True,
    )
    if p.returncode != 0 or not p.stdout.strip():
        return 0.0
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0.0
