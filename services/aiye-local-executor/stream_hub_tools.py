"""Hub-native LIVE (streaming) transcription on the local RTX 4080: start -> read parts -> stop.

Engine: WhisperLive (C:\\AI\\whisper-stream, WS 127.0.0.1:9090 + REST :9091, faster-whisper large-v3-turbo). Its
scheduled tasks (LocalWhisperStream/Watchdog) stay DISABLED: the server is started on demand by the first session and,
unless keep_server=true, stopped again when the last session ends (one-heavy-GPU-process rule; the batch service
:8787 keeps running next to it, ~2 GB each).

The facade has a 110 s call limit and every call is a fresh process, so a session is a detached worker
(services/transcribe/stream_session.py) that writes into C:\\AI\\transcribe\\streams\\<session_id>; `read` returns the
committed segments after a cursor plus the current partial line, `stop` drops a flag file.
Sources: a file under C:\\AI\\transcribe or C:\\AI\\whisper-stt\\testdata (paced in real time by default),
url:http(s)/rtsp/rtmp/srt live streams, mic:<DirectShow device name> (see health -> microphones).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(r"C:\AI\whisper-stream")
STREAMS = Path(os.environ.get("STREAM_SESSIONS_DIR", r"C:\AI\transcribe\streams"))
WORKER = Path(__file__).resolve().parents[1] / "transcribe" / "stream_session.py"
VENV_PY = ROOT / "venv" / "Scripts" / "python.exe"
HUB_PY = Path(sys.executable)
HEALTH_URL = "http://127.0.0.1:9091/health"
PID_FILE = ROOT / "run" / "server.pid"
ON_DEMAND = STREAMS / ".server_on_demand"
FILE_ROOTS = (Path(r"C:\AI\transcribe"), Path(r"C:\AI\whisper-stt\testdata"))
URL_SCHEMES = ("http://", "https://", "rtsp://", "rtmp://", "srt://")
SID = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{6}$")
ACTIVE = ("waiting_server", "streaming", "finishing")
MIN_FREE_VRAM_MIB = 4500
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACH = NOFLASH | getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
WINGET_FFMPEG = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"


def _ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for p in WINGET_FFMPEG.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"):
        return str(p)
    return None


def _server_health() -> dict | None:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=3) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - down
        return None


def _vram() -> dict:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.free,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15, creationflags=NOFLASH).stdout
        used, free, total = (int(x) for x in out.strip().splitlines()[0].split(","))
        return {"used_mib": used, "free_mib": free, "total_mib": total}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _alive(pid: int) -> bool:
    """WinAPI check (tasklist returns no stdout when called from a detached worker without a console)."""
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def _state(sdir: Path) -> dict:
    try:
        return json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _active_sessions() -> list[str]:
    out = []
    if STREAMS.exists():
        for d in STREAMS.iterdir():
            if d.is_dir() and SID.match(d.name):
                st = _state(d)
                if st.get("status") in ACTIVE and _alive(int(st.get("pid") or 0)):
                    out.append(d.name)
    return sorted(out)


def microphones() -> list[str]:
    ff = _ffmpeg()
    if not ff:
        return []
    try:
        p = subprocess.run([ff, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                           creationflags=NOFLASH)
    except (OSError, subprocess.SubprocessError):
        return []
    return re.findall(r'"([^"]+)"\s*\(audio\)', p.stderr)


def health() -> dict:
    h = _server_health()
    return {"ok": True, "server": "up" if h else "down", "server_health": h, "vram": _vram(),
            "ffmpeg": _ffmpeg(), "worker_python": str(VENV_PY), "worker_python_present": VENV_PY.exists(),
            "active_sessions": _active_sessions(), "microphones": microphones(),
            "note": "server starts on demand with the first session (~10-80 s) and stops after the last one unless keep_server"}


def _ensure_server() -> dict:
    if _server_health():
        return {"server": "up"}
    vram = _vram()
    if vram.get("free_mib", 0) < MIN_FREE_VRAM_MIB:
        return {"error": "not_enough_free_vram", "vram": vram, "need_mib": MIN_FREE_VRAM_MIB}
    STREAMS.mkdir(parents=True, exist_ok=True)
    ON_DEMAND.write_text(time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="utf-8")
    # powershell with DETACHED_PROCESS (no console at all) exits silently without running the script: no-window only.
    subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "start.ps1")],
                     cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=NOFLASH | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return {"server": "starting"}


def _check_source(source: str) -> tuple[str | None, str | None]:
    s = (source or "").strip()
    if not s or len(s) > 600:
        return None, "invalid_source"
    if s.startswith("mic:"):
        return (s, None) if len(s) > 4 and '"' not in s else (None, "invalid_mic_name")
    if s.startswith("url:"):
        s = s[4:]
    if s.lower().startswith(URL_SCHEMES):
        return s, None
    try:
        p = Path(s).resolve()
        if any(p.is_relative_to(r.resolve()) for r in FILE_ROOTS) and p.is_file():
            return str(p), None
    except (OSError, ValueError):
        pass
    return None, "source_not_allowed"


def start(source: str, language: str = "ru", realtime: bool = True, max_seconds: int = 3600,
          keep_server: bool = False) -> dict:
    src, err = _check_source(source)
    if err:
        return {"ok": False, "error": err, "allowed": ["file under " + " or ".join(map(str, FILE_ROOTS)),
                                                      "url:http(s)/rtsp/rtmp/srt://...", "mic:<device from health>"]}
    if not re.fullmatch(r"[a-z]{2,3}|auto", language or ""):
        return {"ok": False, "error": "invalid_language"}
    try:
        max_seconds = max(5, min(int(max_seconds), 7200))
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid_max_seconds"}
    ff = _ffmpeg()
    if not ff or not VENV_PY.exists():
        return {"ok": False, "error": "runtime_missing", "ffmpeg": ff, "worker_python": str(VENV_PY)}
    srv = _ensure_server()
    if srv.get("error"):
        return {"ok": False, **srv}
    sid = time.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(3)
    sdir = STREAMS / sid
    sdir.mkdir(parents=True)
    meta = {"session_id": sid, "source": src, "language": language, "realtime": bool(realtime),
            "max_seconds": max_seconds, "keep_server": bool(keep_server), "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    if not keep_server:
        meta["on_exit"] = [str(HUB_PY), str(Path(__file__).resolve()), "idle-stop"]
    (sdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PATH": str(ROOT / "venv" / "Scripts") + os.pathsep + os.environ.get("PATH", "")}
    env.pop("PYTHONPATH", None)
    with open(sdir / "worker.out.log", "ab") as fh:
        child = subprocess.Popen([str(VENV_PY), str(WORKER), str(sdir), "--ffmpeg", ff], cwd=str(WORKER.parent),
                                 stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=DETACH, env=env)
    return {"ok": True, "session_id": sid, "pid": child.pid, "server": srv["server"], "source": src,
            "next": "executor_stream_read(session_id, cursor) every 3-10 s; executor_stream_stop to end early"}


def read(session_id: str, cursor: int = 0, limit: int = 200) -> dict:
    if not (isinstance(session_id, str) and SID.match(session_id)):
        return {"ok": False, "error": "invalid_session_id"}
    sdir = STREAMS / session_id
    if not sdir.is_dir():
        return {"ok": False, "error": "unknown_session"}
    cursor = max(0, int(cursor or 0))
    limit = max(1, min(int(limit or 200), 1000))
    segs = []
    try:
        with open(sdir / "segments.jsonl", encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i < cursor:
                    continue
                if len(segs) >= limit:
                    break
                try:
                    segs.append(json.loads(line))
                except ValueError:
                    break  # half-written last line: read it next time
    except FileNotFoundError:
        pass
    st = _state(sdir)
    status = st.get("status", "starting")
    if status in ACTIVE and st.get("pid") and not _alive(int(st["pid"])):
        status = "dead"
    done = status not in ACTIVE and status != "starting"
    return {"ok": True, "session_id": session_id, "status": status, "segments": segs, "next_cursor": cursor + len(segs),
            "partial": st.get("partial", ""), "audio_seconds": st.get("audio_seconds", 0.0),
            "total_segments": st.get("segments", 0), "error": st.get("error"), "end_reason": st.get("end_reason"),
            "finished": done, "text": " ".join(s["text"] for s in segs)}


def stop(session_id: str) -> dict:
    if not (isinstance(session_id, str) and SID.match(session_id)):
        return {"ok": False, "error": "invalid_session_id"}
    sdir = STREAMS / session_id
    if not sdir.is_dir():
        return {"ok": False, "error": "unknown_session"}
    (sdir / "stop").write_text("1", encoding="utf-8")
    return {"ok": True, "session_id": session_id, "status": _state(sdir).get("status"),
            "next": "executor_stream_read until finished=true to get the tail (a few seconds)"}


def listing(limit: int = 20) -> dict:
    rows = []
    if STREAMS.exists():
        for d in sorted((d for d in STREAMS.iterdir() if d.is_dir() and SID.match(d.name)), key=lambda d: d.name)[-max(1, min(int(limit), 200)):]:
            st = _state(d)
            try:
                meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            rows.append({"session_id": d.name, "status": st.get("status"), "source": meta.get("source"),
                         "audio_seconds": st.get("audio_seconds"), "segments": st.get("segments"), "ended_at": st.get("ended_at")})
    return {"ok": True, "sessions": rows, "active": _active_sessions()}


def server_stop(force: bool = False) -> dict:
    """Stop the WhisperLive server (frees ~2 GB VRAM). Refuses while sessions are active unless force."""
    active = _active_sessions()
    if active and not force:
        return {"ok": False, "error": "sessions_active", "active": active}
    try:
        pid = int(PID_FILE.read_text().strip())
    except (OSError, ValueError):
        pid = 0
    killed = False
    if pid and _alive(pid):
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NOFLASH, timeout=30)
        killed = True
    for f in (PID_FILE, ROOT / "run" / "server.ready", ON_DEMAND):
        try:
            f.unlink()
        except OSError:
            pass
    return {"ok": True, "killed_pid": pid if killed else None, "server": "up" if _server_health() else "down"}


def idle_stop() -> dict:
    """Called by a finishing worker: stop the server only if this hub started it and nothing else streams."""
    if not ON_DEMAND.exists() or _active_sessions():
        return {"ok": True, "skipped": True}
    return server_stop()


if __name__ == "__main__":
    if sys.argv[1:] == ["idle-stop"]:
        print(json.dumps(idle_stop()))
