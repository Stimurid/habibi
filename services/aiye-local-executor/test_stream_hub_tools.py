"""Unit tests for live transcription hub tools (no GPU, no server: session dirs are faked)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "transcribe"))

import stream_hub_tools as st  # noqa: E402
import stream_session as ss  # noqa: E402


class StreamHubToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.streams = Path(self.tmp.name)
        self.patch = mock.patch.object(st, "STREAMS", self.streams)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _session(self, sid="20261118T120000-abcdef", status="streaming", segs=3, partial="идёт"):
        d = self.streams / sid
        d.mkdir()
        (d / "state.json").write_text(json.dumps({"status": status, "pid": os.getpid(), "partial": partial,
                                                  "audio_seconds": 7.5, "segments": segs}), encoding="utf-8")
        with open(d / "segments.jsonl", "w", encoding="utf-8") as fh:
            for i in range(segs):
                fh.write(json.dumps({"i": i, "start": i, "end": i + 1, "text": f"фраза {i}"}, ensure_ascii=False) + "\n")
            fh.write('{"i": 99, "half')  # half-written line must not break reading
        return sid, d

    def test_source_rules(self):
        self.assertEqual(st._check_source("url:https://radio.example/live.m3u8"), ("https://radio.example/live.m3u8", None))
        self.assertEqual(st._check_source("rtsp://cam/stream")[1], None)
        self.assertEqual(st._check_source("mic:Микрофон (Realtek(R) Audio)")[1], None)
        self.assertEqual(st._check_source('mic:a" -i evil')[1], "invalid_mic_name")
        self.assertEqual(st._check_source(r"C:\Windows\win.ini")[1], "source_not_allowed")
        self.assertEqual(st._check_source("")[1], "invalid_source")
        self.assertEqual(st._check_source("file:///C:/x")[1], "source_not_allowed")

    def test_start_validates_before_launch(self):
        self.assertEqual(st.start("C:/Windows/win.ini")["error"], "source_not_allowed")
        self.assertEqual(st.start("url:https://x/y", language="Russian")["error"], "invalid_language")
        self.assertEqual(st.start("url:https://x/y", max_seconds="lots")["error"], "invalid_max_seconds")

    def test_start_refuses_without_vram(self):
        with mock.patch.object(st, "_ffmpeg", return_value="ffmpeg"), \
             mock.patch.object(st, "_server_health", return_value=None), \
             mock.patch.object(st, "_vram", return_value={"free_mib": 1000}), \
             mock.patch.object(st.subprocess, "Popen") as popen:
            r = st.start("url:https://x/y")
        self.assertEqual(r["error"], "not_enough_free_vram")
        popen.assert_not_called()

    def test_read_cursor_partial(self):
        sid, _ = self._session()
        r = st.read(sid)
        self.assertTrue(r["ok"])
        self.assertEqual([s["i"] for s in r["segments"]], [0, 1, 2])
        self.assertEqual(r["next_cursor"], 3)
        self.assertEqual(r["partial"], "идёт")
        self.assertFalse(r["finished"])
        r2 = st.read(sid, cursor=2, limit=5)
        self.assertEqual([s["i"] for s in r2["segments"]], [2])
        self.assertEqual(r2["text"], "фраза 2")

    def test_read_marks_dead_worker(self):
        sid, d = self._session()
        state = json.loads((d / "state.json").read_text(encoding="utf-8"))
        state["pid"] = 999999
        (d / "state.json").write_text(json.dumps(state), encoding="utf-8")
        with mock.patch.object(st, "_alive", return_value=False):
            r = st.read(sid)
        self.assertEqual(r["status"], "dead")
        self.assertTrue(r["finished"])

    def test_ids_and_stop_flag(self):
        self.assertEqual(st.read("../etc")["error"], "invalid_session_id")
        self.assertEqual(st.stop("20261118T120000-000000")["error"], "unknown_session")
        sid, d = self._session()
        self.assertTrue(st.stop(sid)["ok"])
        self.assertTrue((d / "stop").exists())

    def test_active_and_idle_stop(self):
        sid, _ = self._session()
        self._session("20261118T120001-abcdef", status="done")
        self.assertEqual(st._active_sessions(), [sid])
        with mock.patch.object(st, "ON_DEMAND", self.streams / ".server_on_demand"):
            (self.streams / ".server_on_demand").write_text("x")
            self.assertTrue(st.idle_stop()["skipped"])  # a session is still streaming
            self.assertEqual(st.server_stop()["error"], "sessions_active")

    def test_alive_self(self):
        self.assertTrue(st._alive(os.getpid()))
        self.assertFalse(st._alive(0))


class StreamWorkerTest(unittest.TestCase):
    def test_ffmpeg_args(self):
        a = ss.ffmpeg_args("ff", "mic:Mic 1", True)
        self.assertEqual(a[a.index("-f"):a.index("-f") + 4], ["-f", "dshow", "-i", "audio=Mic 1"])
        self.assertNotIn("-re", a)
        self.assertIn("-re", ss.ffmpeg_args("ff", "C:/a.wav", True))
        self.assertNotIn("-re", ss.ffmpeg_args("ff", "C:/a.wav", False))
        self.assertEqual(ss.ffmpeg_args("ff", "C:/a.wav", False)[-5:], ["-ar", "16000", "-f", "s16le", "pipe:1"])

    def test_commit_dedup_and_partial(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "meta.json").write_text(json.dumps({"source": "x", "language": "ru"}), encoding="utf-8")
            s = ss.Session(root, "ff")
            msg = {"segments": [{"start": 0.0, "end": 2.0, "text": "раз", "completed": True},
                                {"start": 2.0, "end": 3.0, "text": "два", "completed": False}]}
            s.on_message(None, json.dumps(msg))
            s.on_message(None, json.dumps(msg))  # WhisperLive resends the last N segments
            lines = (root / "segments.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            state = json.loads((root / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["partial"], "два")
            self.assertEqual(state["segments"], 1)
            s.on_message(None, json.dumps({"uid": "x", "status": "WAIT", "message": 3}))
            self.assertTrue(s.closed.is_set())


if __name__ == "__main__":
    unittest.main()
