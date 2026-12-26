"""mcp_server.py — OpenClaw MCP surface over C:\\AI\\transcribe CLI.

Thin wrapper: no ffmpeg / whisper / fetch / QA logic here. Every tool shells
out to transcribe.py (Python 3.14 stdlib) and returns parsed JSON.

Transport: stdio. Register:
  openclaw mcp add transcribe \\
    --command C:/AI/llm/.venv/Scripts/python.exe \\
    --arg C:/projects/aorus-ecosystem-live/services/transcribe/mcp_server.py \\
    --timeout 3600

Tools:
  transcribe_health / transcribe_submit / transcribe_run /
  transcribe_status / transcribe_list / transcribe_preview
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

HERE = Path(__file__).resolve().parent
CLI = HERE / "transcribe.py"
PY314 = Path(
    os.environ.get(
        "TRANSCRIBE_PYTHON",
        r"C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe",
    )
)
LOCK = HERE / ".run.lock"
PREVIEW_CHARS_DEFAULT = 200

mcp = MCPServer("transcribe")


def _cli(args: list[str], *, timeout: float | None = 120) -> tuple[int, str, str]:
    """Run transcribe.py; return (exit_code, stdout, stderr)."""
    cmd = [str(PY314), str(CLI), *args]
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(HERE),
            timeout=timeout,
        )
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = (e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return 124, out.strip(), (err.strip() + f"\nTIMEOUT after {timeout}s").strip()
    except FileNotFoundError as e:
        return 127, "", f"python/cli not found: {e}"


def _parse_json(text: str) -> Any:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # list prints one JSON object per line
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                return {"raw": text}
        return rows


def _fail(msg: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": msg, **extra}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # type: ignore[attr-defined]
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
            return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _acquire_run_lock(job_id: str) -> dict[str, Any] | None:
    """Exclusive O_EXCL lock for transcribe_run. Returns error dict if busy."""
    payload = json.dumps(
        {"job_id": job_id, "pid": os.getpid()}, ensure_ascii=False
    ).encode("utf-8")
    while True:
        try:
            fd = os.open(str(LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            return None
        except FileExistsError:
            try:
                holder = json.loads(LOCK.read_text(encoding="utf-8"))
            except Exception:
                holder = {"raw": LOCK.read_text(encoding="utf-8", errors="replace")}
            holder_pid = int(holder.get("pid") or 0) if isinstance(holder, dict) else 0
            if holder_pid and not _pid_alive(holder_pid):
                try:
                    LOCK.unlink()
                    continue
                except OSError:
                    pass
            return _fail(
                "another transcribe_run is in progress (or stale lock)",
                lock=holder,
                hint="Wait for the other job, or delete C:\\AI\\transcribe\\.run.lock if stale",
            )


def _release_run_lock() -> None:
    try:
        LOCK.unlink(missing_ok=True)
    except OSError:
        pass


@mcp.tool()
def transcribe_health() -> dict[str, Any]:
    """Preflight: Whisper /health + free VRAM ≥ 5000 MiB (one-heavy-process rule).

    Call this before submit/run. If ok=false, do NOT start a run — usually Ollama
    or another CUDA job is holding VRAM. Tell the user to stop the competitor
    or wait; never try to kill processes yourself.
    """
    code, out, err = _cli(["health"], timeout=60)
    data = _parse_json(out)
    if not isinstance(data, dict):
        return _fail("health returned non-JSON", exit_code=code, stdout=out, stderr=err)
    data["ok"] = bool(data.get("ok")) and code == 0
    if err:
        data["stderr"] = err
    return data


@mcp.tool()
def transcribe_submit(
    source: str,
    language: str = "ru",
    publish_to: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Create a transcription job and return job_id. Does NOT run the pipeline.

    Source forms:
      - local path: C:\\path\\audio.wav or video
      - drive:ID[.ext] — public Google Drive file
      - yadisk:/disk/path — private Yandex Disk (OAuth)
      - yadisk:https://disk.yandex.ru/d/... — public Yandex share
      - url:https://... — direct HTTPS download
      - youtube:URL — yt-dlp audio-only

    Args:
        source: Source spec (see forms above).
        language: ISO 639-1 or 'auto'. Default 'ru'.
        publish_to: Optional Google Drive folder ID (v1 stops at awaiting_publish).
        title: Optional title for published Doc.
    """
    args = ["submit", source, "--language", language]
    if publish_to:
        args += ["--publish-to", publish_to]
    if title:
        args += ["--title", title]
    code, out, err = _cli(args, timeout=30)
    if code != 0 or not out:
        return _fail("submit failed", exit_code=code, stdout=out, stderr=err)
    job_id = out.splitlines()[-1].strip()
    return {"ok": True, "job_id": job_id, "source": source, "language": language}


@mcp.tool()
def transcribe_run(
    job_id: str,
    force: bool = False,
    cleanup_raw: bool = False,
) -> dict[str, Any]:
    """Execute the transcription pipeline synchronously for job_id.

    May take minutes (or 15+ on long media). Idempotent: skips if transcript
    already exists unless force=true. Holds an exclusive .run.lock so two runs
    cannot start in parallel.

    On success returns status JSON (state=done|awaiting_publish|failed).
    On preflight failure: state=failed reason=preflight — GPU busy.
    """
    busy = _acquire_run_lock(job_id)
    if busy:
        return busy
    try:
        args = ["run", job_id]
        if force:
            args.append("--force")
        if cleanup_raw:
            args.append("--cleanup-raw")
        # Hour-scale media; OpenClaw mcp --timeout should be ≥ this for long jobs.
        code, out, err = _cli(args, timeout=3600)
        data = _parse_json(out)
        if isinstance(data, dict):
            data["ok"] = data.get("state") in ("done", "awaiting_publish") and code == 0
            data["exit_code"] = code
            if err:
                data["stderr"] = err
            # Enrich done/awaiting_publish with a short preview for the agent.
            if data.get("state") in ("done", "awaiting_publish"):
                preview = _preview_txt(job_id, PREVIEW_CHARS_DEFAULT)
                data.update(preview)
            return data
        return _fail("run returned non-JSON", exit_code=code, stdout=out, stderr=err)
    finally:
        _release_run_lock()


@mcp.tool()
def transcribe_status(job_id: str) -> dict[str, Any]:
    """Return current status.json for a job_id (state, paths, qa, errors)."""
    code, out, err = _cli(["status", job_id], timeout=30)
    data = _parse_json(out)
    if isinstance(data, dict):
        data["ok"] = code == 0
        if err:
            data["stderr"] = err
        return data
    return _fail("status returned non-JSON", exit_code=code, stdout=out, stderr=err)


@mcp.tool()
def transcribe_list(limit: int = 50) -> dict[str, Any]:
    """List recent transcription jobs (newest last in CLI; we return last N).

    Args:
        limit: Max jobs to return (default 50). Use 0 for all.
    """
    code, out, err = _cli(["list"], timeout=60)
    rows = [r for r in (_parse_json(line) for line in out.splitlines()) if isinstance(r, dict)]
    if not isinstance(rows, list):
        # empty list prints nothing
        if code == 0 and not out:
            rows = []
        else:
            return _fail("list returned non-JSON", exit_code=code, stdout=out, stderr=err)
    if limit and limit > 0:
        rows = rows[-limit:]
    return {"ok": True, "count": len(rows), "jobs": rows}


@mcp.tool()
def transcribe_preview(job_id: str, chars: int = 200) -> dict[str, Any]:
    """Return first N characters of transcript.txt plus full path.

    Use after state=done / awaiting_publish to show the user a snip without
    dumping a 100KB file into the chat.
    """
    return _preview_txt(job_id, chars)


def _preview_txt(job_id: str, chars: int) -> dict[str, Any]:
    txt = Path(r"C:\AI\transcribe") / "jobs" / job_id / "transcript.txt"
    if not txt.exists():
        return _fail("transcript.txt not found", job_id=job_id, path=str(txt))
    try:
        text = txt.read_text(encoding="utf-8")
    except OSError as e:
        return _fail(f"cannot read transcript: {e}", job_id=job_id, path=str(txt))
    snip = text[: max(0, chars)]
    return {
        "ok": True,
        "job_id": job_id,
        "path": str(txt),
        "chars_total": len(text),
        "preview": snip,
        "truncated": len(text) > len(snip),
    }


if __name__ == "__main__":
    # Ensure unbuffered stdout for stdio MCP framing on Windows.
    sys.stdout.reconfigure(encoding="utf-8") if hasattr(sys.stdout, "reconfigure") else None
    mcp.run()
