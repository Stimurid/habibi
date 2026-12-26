"""One live (streaming) transcription session against the local WhisperLive server (WS 127.0.0.1:9090, RTX 4080).

Runs detached, started by the hub (services/aiye-local-executor/stream_hub_tools.py), under the whisper-stream venv
(needs websocket-client + numpy). ffmpeg decodes the source (file, http/rtsp stream, dshow microphone) to 16 kHz mono
int16 and the PCM goes to WhisperLive in ~0.25 s frames. Everything is written to the session directory, so any later
process can read it:

  meta.json       what was asked (source, language, limits)
  state.json      status (waiting_server|streaming|finishing|done|stopped|failed), partial text, counters, heartbeat
  segments.jsonl  committed segments, in order: {"i","start","end","text"}
  stop            flag file: the hub writes it, the worker ends the stream cleanly
  worker.log      diagnostics

Usage: python stream_session.py <session_dir> --ffmpeg <path>
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

WS_URL = os.environ.get("WHISPER_STREAM_WS", "ws://127.0.0.1:9090")
HEALTH_URL = os.environ.get("WHISPER_STREAM_HEALTH", "http://127.0.0.1:9091/health")
FRAME_BYTES = 8192  # 4096 int16 samples = 0.256 s at 16 kHz
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def ffmpeg_args(ffmpeg: str, source: str, realtime: bool) -> list[str]:
    base = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if source.startswith("mic:"):
        inp = ["-f", "dshow", "-i", f"audio={source[4:]}"]
    else:
        path = source[5:] if source.startswith("file:") else source
        inp = (["-re"] if realtime else []) + ["-i", path]
    return base + inp + ["-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]


class Session:
    def __init__(self, root: Path, ffmpeg: str):
        self.root = root
        self.ffmpeg = ffmpeg
        self.meta = json.loads((root / "meta.json").read_text(encoding="utf-8"))
        self.lock = threading.Lock()
        self.committed: dict[str, dict] = {}
        self.partial = ""
        self.state = {"status": "waiting_server", "started_at": now(), "pid": os.getpid(), "audio_seconds": 0.0,
                      "segments": 0, "partial": "", "error": None}
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.ws = None
        self.last_msg = time.time()

    # -- persistence -------------------------------------------------------
    def log(self, msg: str) -> None:
        with open(self.root / "worker.log", "a", encoding="utf-8") as fh:
            fh.write(f"{now()} {msg}\n")

    def save(self, **kw) -> None:
        with self.lock:
            self.state.update(kw)
            self.state["partial"] = self.partial
            self.state["segments"] = len(self.committed)
            self.state["heartbeat"] = now()
            tmp = self.root / "state.json.tmp"
            tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.root / "state.json")

    def commit(self, seg: dict) -> None:
        text = (seg.get("text") or "").strip()
        key = f"{float(seg.get('start', 0)):.3f}"
        with self.lock:
            if not text or key in self.committed:
                return
            rec = {"i": len(self.committed), "start": round(float(seg.get("start", 0)), 3),
                   "end": round(float(seg.get("end", 0)), 3), "text": text}
            self.committed[key] = rec
            with open(self.root / "segments.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # -- websocket ---------------------------------------------------------
    def on_message(self, _ws, message) -> None:
        self.last_msg = time.time()
        try:
            data = json.loads(message)
        except (TypeError, ValueError):
            return
        if data.get("status") == "WAIT":
            self.save(status="failed", error=f"server_full_wait_minutes={data.get('message')}")
            self.closed.set()
            return
        if data.get("message") == "SERVER_READY":
            self.ready.set()
            return
        if data.get("message") == "DISCONNECT":
            self.closed.set()
            return
        segs = data.get("segments")
        if isinstance(segs, list):
            partial = ""
            for seg in segs:
                if seg.get("completed"):
                    self.commit(seg)
                else:
                    partial = (seg.get("text") or "").strip()
            self.partial = partial
            self.save()

    def on_close(self, *_a) -> None:
        self.closed.set()

    def on_error(self, _ws, err) -> None:
        self.log(f"ws error: {err!r}")

    def wait_server(self, timeout: float = 240) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if (self.root / "stop").exists():
                return False
            try:
                with urllib.request.urlopen(HEALTH_URL, timeout=3) as r:
                    if json.loads(r.read().decode()).get("status") == "ok":
                        return True
            except Exception:  # noqa: BLE001 - server still starting
                pass
            self.save()
            time.sleep(2)
        return False

    def run(self) -> int:
        import websocket  # whisper-stream venv

        m = self.meta
        if not self.wait_server():
            final = "stopped" if (self.root / "stop").exists() else "failed"
            self.save(status=final, error=None if final == "stopped" else "whisper_stream_server_not_ready",
                      ended_at=now())
            return 0 if final == "stopped" else 2
        self.ws = websocket.WebSocketApp(WS_URL, on_message=self.on_message, on_close=self.on_close,
                                         on_error=self.on_error,
                                         on_open=lambda ws: ws.send(json.dumps({
                                             "uid": self.root.name, "language": None if m["language"] == "auto" else m["language"],
                                             "task": "transcribe", "model": "large-v3-turbo", "use_vad": True,
                                             "audio_format": "int16", "send_last_n_segments": 10})))
        threading.Thread(target=self.ws.run_forever, daemon=True).start()
        if not self.ready.wait(60):
            self.save(status="failed", error="no_SERVER_READY_within_60s", ended_at=now())
            return 3
        proc = subprocess.Popen(ffmpeg_args(self.ffmpeg, m["source"], m.get("realtime", True)),
                                stdout=subprocess.PIPE, stderr=open(self.root / "ffmpeg.log", "ab"),
                                stdin=subprocess.DEVNULL, creationflags=NOFLASH)
        self.save(status="streaming", ffmpeg_pid=proc.pid)
        sent = 0
        reason = "eof"
        last_save = time.time()
        try:
            while True:
                if (self.root / "stop").exists():
                    reason = "stopped"
                    break
                if self.closed.is_set():
                    reason = "server_closed"
                    break
                if sent / 32000 >= m.get("max_seconds", 3600):
                    reason = "max_seconds"
                    break
                buf = proc.stdout.read(FRAME_BYTES)
                if not buf:
                    break
                self.ws.send(buf, opcode=websocket.ABNF.OPCODE_BINARY)
                sent += len(buf)
                if time.time() - last_save > 1:
                    self.save(audio_seconds=round(sent / 32000, 2))
                    last_save = time.time()
        except Exception as exc:  # noqa: BLE001
            reason = f"error:{type(exc).__name__}: {exc}"
            self.log(reason)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.save(status="finishing", audio_seconds=round(sent / 32000, 2), end_reason=reason)
        try:
            self.ws.send(b"END_OF_AUDIO", opcode=websocket.ABNF.OPCODE_BINARY)
        except Exception:  # noqa: BLE001
            pass
        # let the server flush the tail: until it disconnects or stays quiet for 6 s (max 45 s)
        t0 = time.time()
        while time.time() - t0 < 45 and not self.closed.is_set() and time.time() - self.last_msg < 6:
            time.sleep(0.3)
        if self.partial:
            last_end = max((s["end"] for s in self.committed.values()), default=0.0)
            self.commit({"start": last_end + 0.0005, "end": round(sent / 32000, 3), "text": self.partial})
            self.partial = ""
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass
        if sent == 0 and not reason.startswith("stop"):
            err = (self.root / "ffmpeg.log").read_text(encoding="utf-8", errors="replace")[-500:]
            self.save(status="failed", error=f"no_audio_from_source: {err}".strip(), ended_at=now())
            return 4
        if reason == "stopped":
            final = "stopped"
        elif reason.startswith("error") or (reason == "server_closed" and not self.committed):
            final = "failed"
        else:
            final = "done"
        self.save(status=final, ended_at=now())
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("session_dir")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ns = ap.parse_args()
    s = Session(Path(ns.session_dir), ns.ffmpeg)
    try:
        return s.run()
    except Exception as exc:  # noqa: BLE001
        s.log(f"fatal {type(exc).__name__}: {exc}")
        s.save(status="failed", error=f"{type(exc).__name__}: {exc}", ended_at=now())
        return 1
    finally:
        cb = s.meta.get("on_exit")
        if cb:
            try:
                r = subprocess.run(cb, timeout=60, creationflags=NOFLASH, capture_output=True, stdin=subprocess.DEVNULL,
                                   text=True, encoding="utf-8", errors="replace")
                s.log(f"on_exit rc={r.returncode} out={r.stdout.strip()[-300:]} err={r.stderr.strip()[-300:]}")
            except Exception as exc:  # noqa: BLE001
                s.log(f"on_exit failed {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    sys.exit(main())
