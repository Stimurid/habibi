"""Hub-native transcription for the remote facade: submit -> start (background) -> status -> text.

Wraps the existing CLI (services/transcribe/transcribe.py, data in C:\\AI\\transcribe). `start` never blocks (the facade has a 110 s call limit):
it launches `transcribe.py run` detached and the caller follows with status; the transcript is returned in chunks through `text`.
Sources from outside are limited to drive:/yadisk:/url:/youtube:; plain local paths only under C:\\AI\\transcribe.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

TRANSCRIBE = Path(__file__).resolve().parents[1] / "transcribe"
CLI = TRANSCRIBE / "transcribe.py"
DATA = Path(r"C:\AI\transcribe")
PY = Path(os.environ.get("TRANSCRIBE_PYTHON", r"C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe"))
JOB_ID = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{6}$")
REMOTE_SOURCES = ("drive:", "yadisk:", "url:", "youtube:")
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _cli(args: list[str], timeout: float = 60) -> tuple[int, str, str]:
    try:
        p = subprocess.run([str(PY), str(CLI), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           cwd=str(TRANSCRIBE), timeout=timeout, creationflags=NOFLASH,
                           env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except OSError as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"


def _json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _bad_id(job_id: str) -> dict | None:
    return None if isinstance(job_id, str) and JOB_ID.match(job_id) else {"ok": False, "error": "invalid_job_id"}


def _alive(pid: int) -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
                             creationflags=NOFLASH, timeout=10).stdout
        return str(pid) in out
    except (OSError, subprocess.SubprocessError):
        return False


def health() -> dict:
    code, out, err = _cli(["health"])
    data = _json(out)
    if not isinstance(data, dict):
        return {"ok": False, "error": "health_not_json", "exit_code": code, "stderr": err[-400:]}
    data["ok"] = bool(data.get("ok")) and code == 0
    return data


def submit(source: str, language: str = "ru") -> dict:
    s = (source or "").strip()
    if not s or len(s) > 600:
        return {"ok": False, "error": "invalid_source"}
    if not s.lower().startswith(REMOTE_SOURCES):
        try:
            inside = Path(s).resolve().is_relative_to(DATA.resolve())
        except (OSError, ValueError):
            inside = False
        if not inside:
            return {"ok": False, "error": "source_not_allowed", "allowed": list(REMOTE_SOURCES) + [str(DATA) + "\\..."]}
    if not re.fullmatch(r"[a-z]{2,3}|auto", language or ""):
        return {"ok": False, "error": "invalid_language"}
    code, out, err = _cli(["submit", s, "--language", language], timeout=60)
    if code != 0 or not out:
        return {"ok": False, "error": "submit_failed", "stderr": err[-400:]}
    return {"ok": True, "job_id": out.splitlines()[-1].strip(), "source": s, "language": language}


def start(job_id: str, force: bool = False) -> dict:
    bad = _bad_id(job_id)
    if bad:
        return bad
    lock = TRANSCRIBE / ".run.lock"
    if lock.exists():
        try:
            holder = json.loads(lock.read_text(encoding="utf-8"))
            pid = int(holder.get("pid") or 0)
        except (OSError, ValueError, AttributeError):
            holder, pid = {}, 0
        if pid and _alive(pid):
            return {"ok": False, "error": "another_transcription_running", "holder": holder}
        lock.unlink(missing_ok=True)
    h = health()
    if not h.get("ok"):
        return {"ok": False, "error": "preflight_failed", "health": h}
    log = DATA / "jobs" / job_id / "run.out.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    args = [str(PY), str(CLI), "run", job_id] + (["--force"] if force else [])
    flags = NOFLASH | getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with open(log, "ab") as fh:
        child = subprocess.Popen(args, cwd=str(TRANSCRIBE), stdout=fh, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, creationflags=flags,
                                 env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    return {"ok": True, "job_id": job_id, "pid": child.pid,
            "next": "poll executor_transcribe_status every 30+ s; long media takes minutes"}


def status(job_id: str) -> dict:
    bad = _bad_id(job_id)
    if bad:
        return bad
    code, out, err = _cli(["status", job_id], timeout=30)
    data = _json(out)
    if not isinstance(data, dict):
        return {"ok": False, "error": "status_not_json", "stderr": err[-400:]}
    data["ok"] = code == 0
    txt = DATA / "jobs" / job_id / "transcript.txt"
    if txt.is_file():
        data["transcript_chars"] = len(txt.read_text(encoding="utf-8", errors="replace"))
    return data


def text(job_id: str, offset: int = 0, limit: int = 20000) -> dict:
    bad = _bad_id(job_id)
    if bad:
        return bad
    txt = DATA / "jobs" / job_id / "transcript.txt"
    if not txt.is_file():
        return {"ok": False, "error": "transcript_not_ready"}
    body = txt.read_text(encoding="utf-8", errors="replace")
    offset, limit = max(0, int(offset)), max(1, min(int(limit), 60000))
    chunk = body[offset:offset + limit]
    end = offset + len(chunk)
    return {"ok": True, "job_id": job_id, "offset": offset, "chars_total": len(body), "text": chunk,
            "next_offset": end if end < len(body) else None}


def listing(limit: int = 20) -> dict:
    code, out, err = _cli(["list"], timeout=60)
    rows = [r for r in (_json(line) for line in out.splitlines()) if isinstance(r, dict)]
    if code != 0 and not rows:
        return {"ok": False, "error": "list_failed", "stderr": err[-400:]}
    limit = max(1, min(int(limit), 200))
    return {"ok": True, "count": len(rows), "jobs": rows[-limit:]}
