"""Offline unit and short real-FFmpeg verification tests for autoslide."""
import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).with_name("autoslide.py")
spec = importlib.util.spec_from_file_location("autoslide", MODULE)
av = importlib.util.module_from_spec(spec)
spec.loader.exec_module(av)


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.movie = self.root / "camera.mp4"
        self.movie.write_bytes(b"placeholder")
        for n in (1, 2):
            (self.root / ("s" + str(n) + ".png")).write_bytes(b"image" + bytes([n]))
        self.segments = [
            {"start": 0.0, "end": 1.3, "text": "Мы начинаем с того зачем появился этот курс"},
            {"start": 1.3, "end": 2.1, "text": "и какие задачи ставила Ульяна"},
            {"start": 2.1, "end": 3.1, "text": "Теперь посмотрим как устроен образовательный эксперимент"},
            {"start": 3.1, "end": 4.2, "text": "здесь меняется деятельность и организация обучения"},
        ]
        self._json("transcript.json", {"segments": self.segments})
    def _json(self, name, obj):
        path = self.root / name
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return path
    def test_explicit_timeline(self):
        manifest = self._json("manifest.json", {"source_video": "camera.mp4",
            "slides": [{"id": "one", "file": "s1.png", "start": 0.0},
                       {"id": "two", "file": "s2.png", "start": 2.5}]})
        with patch.object(av, "probe", return_value={"duration": 5.0}):
            timeline = av.align(manifest, self.root / "transcript.json")
        self.assertEqual(timeline["review_state"], "AUTO_READY")
        self.assertEqual(timeline["slides"][0]["end"], 2.5)
        self.assertEqual(timeline["slides"][1]["end"], 5.0)
        self.assertEqual(av.validate_timeline(timeline)[1][1]["id"], "two")
    def test_anchor_alignment(self):
        manifest = self._json("manifest.json", {"source_video": "camera.mp4",
            "slides": [{"file": "s1.png", "anchors": ["Мы начинаем с того зачем появился этот курс"]},
                       {"file": "s2.png", "anchors": ["Теперь посмотрим как устроен образовательный эксперимент"]}]})
        with patch.object(av, "probe", return_value={"duration": 5.0}):
            timeline = av.align(manifest, self.root / "transcript.json")
        self.assertEqual([e["start"] for e in timeline["slides"]], [0.0, 2.1])
        self.assertEqual(timeline["review_state"], "AUTO_READY")
    def test_unmatched_phrase_fails(self):
        manifest = self._json("manifest.json", {"source_video": "camera.mp4",
            "slides": [{"file": "s1.png", "anchors": ["Здесь обсуждается квантовая механика"]}]})
        with patch.object(av, "probe", return_value={"duration": 5.0}):
            with self.assertRaisesRegex(ValueError, "no credible anchor"):
                av.align(manifest, self.root / "transcript.json")
    def test_changed_slide_fails_closed(self):
        manifest = self._json("manifest.json", {"source_video": "camera.mp4",
            "slides": [{"file": "s1.png", "start": 0.0}]})
        with patch.object(av, "probe", return_value={"duration": 5.0}):
            data = av.align(manifest, self.root / "transcript.json")
        (self.root / "s1.png").write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "Slide image changed"):
            av.validate_timeline(data)
    def test_cannot_overwrite_original_video(self):
        manifest = self._json("manifest.json", {"source_video": "camera.mp4",
            "slides": [{"file": "s1.png", "start": 0.0}]})
        with patch.object(av, "probe", return_value={"duration": 5.0}):
            data = av.align(manifest, self.root / "transcript.json")
        timeline = self._json("timeline.json", data)
        with self.assertRaisesRegex(ValueError, "must not overwrite"):
            av.render(timeline, self.movie, "presenter", (.26, .05, .48, .90),
                      "ffmpeg", "ffprobe", False, True)

    def test_filter_mentions_interval_and_speaker(self):
        slides = [{"start": 0.0, "end": 1.5}, {"start": 1.5, "end": 3.0}]
        graph = av.compile_filter(slides, "presenter", (.26, .05, .48, .90))
        self.assertIn("[vout]", graph)
        self.assertIn("crop=iw*0.48000:ih*0.90000:iw*0.26000:ih*0.05000", graph)
        self.assertIn("between(t,1.500,3.000)", graph)
        self.assertIn("overlay=30:125", graph)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "ffmpeg and ffprobe required for media E2E")
class RenderSmoke(unittest.TestCase):
    def test_real_h264_mp4_with_audio_and_two_slides(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            movie = root / "source.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "lavfi", "-i", "color=c=darkblue:s=640x360:r=30:d=3",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p",
                            "-c:a", "aac", "-shortest", str(movie)], check=True)
            for color, n in (("white", 1), ("red", 2)):
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                "-f", "lavfi", "-i", "color=c=" + color + ":s=640x360",
                                "-frames:v", "1", "-update", "1", str(root / ("s" + str(n) + ".png"))],
                               check=True)
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"source_video": "source.mp4",
                "slides": [{"id": "s1", "file": "s1.png", "start": 0.0},
                           {"id": "s2", "file": "s2.png", "start": 1.5}]}), encoding="utf-8")
            transcript = root / "asr.json"
            transcript.write_text(json.dumps({"segments": [
                {"start": 0, "end": 1.5, "text": "hello slide one"},
                {"start": 1.5, "end": 3, "text": "hello slide two"}]}), encoding="utf-8")
            data = av.align(manifest, transcript)
            timeline = root / "timeline.json"
            av.write_json(timeline, data)
            output = root / "video.mp4"
            receipt = av.render(timeline, output, "presenter",
                                (.26, .05, .48, .90), "ffmpeg", "ffprobe", False, False)
            self.assertEqual(receipt["status"], "ENCODED_PROBED")
            self.assertTrue(receipt["has_audio"])
            self.assertTrue((root / "video.receipt.json").exists())
            self.assertLess(abs(receipt["actual_duration"] - 3), .25)
            self.assertGreater(output.stat().st_size, 10000)


if __name__ == "__main__":
    unittest.main()
