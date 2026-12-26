#!/usr/bin/env python3
"""Script-to-timeline + FFmpeg presentation-video compositor (offline, stdlib-only).

No live recording, network, cloud upload, avatar generation, or automatic publication.
The original movie is never modified. The resulting video has the original audio.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from difflib import SequenceMatcher
from pathlib import Path

VERSION = "PRESENTATION_VIDEO_V1"
VIDEO_SIZE = (1920, 1080)
TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
SUPPORTED_IMAGE = {".png", ".jpg", ".jpeg", ".webp"}


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tokens(text: str) -> list[str]:
    return TOKEN_RE.findall(text.casefold().replace("ё", "е"))


def stemmed_words(words: list[str]) -> list[str]:
    # Use short stems to tolerate common inflections in Russian speech.
    return [word[:6] if len(word) >= 8 else word for word in words]


def similarity(anchor: str, candidate: str) -> float:
    a = stemmed_words(tokens(anchor))
    b = stemmed_words(tokens(candidate))
    if not a or not b:
        return 0.0
    sequence = SequenceMatcher(None, a, b, autojunk=False).ratio()
    intersection = sum(min(a.count(k), b.count(k)) for k in set(a))
    recall = intersection / len(a)
    precision = intersection / len(b)
    f1 = 2 * recall * precision / (recall + precision) if recall + precision else 0.0
    return round(0.55 * sequence + 0.45 * f1, 4)


def load_json(path: Path):
    with path.open("r", encoding="utf-8-sig") as fp:
        return json.load(fp)


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def checked_path(path: str | Path, parent: Path | None = None) -> Path:
    obj = Path(path).expanduser()
    if parent and not obj.is_absolute():
        obj = parent / obj
    obj = obj.resolve()
    if not obj.is_file():
        raise ValueError("Required file not found: " + str(obj))
    return obj


def probe(path: Path, ffprobe: str = "ffprobe") -> dict:
    binary = shutil.which(ffprobe)
    if not binary:
        raise RuntimeError("ffprobe executable not found in PATH")
    completed = subprocess.run(
        [binary, "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height",
         "-of", "json", str(path)], capture_output=True, text=True, check=True,
    )
    meta = json.loads(completed.stdout)
    duration = float(meta["format"]["duration"])
    if duration <= 0 or not any(x.get("codec_type") == "video" for x in meta.get("streams", [])):
        raise ValueError("Input has no usable video stream or duration")
    return {"duration": duration,
            "video": next(x for x in meta["streams"] if x.get("codec_type") == "video"),
            "has_audio": any(x.get("codec_type") == "audio" for x in meta["streams"])}


def read_segments(path: Path) -> list[dict]:
    obj = load_json(path)
    if isinstance(obj, dict):
        segments = obj.get("segments") or obj.get("transcript_segments") or obj.get("result", {}).get("segments")
    else:
        segments = obj
    if not isinstance(segments, list) or not segments:
        raise ValueError("Transcript must contain a nonempty segments array")
    result = []
    for i, item in enumerate(segments):
        if not isinstance(item, dict) or any(k not in item for k in ("start", "end", "text")):
            raise ValueError("Transcript segments must have start, end, text (item " + str(i) + ")")
        start, end = float(item["start"]), float(item["end"])
        if not 0 <= start < end or (result and start < result[-1]["start"]):
            raise ValueError("Transcript segments must be sorted nonnegative time intervals")
        result.append({"start": start, "end": end, "text": str(item["text"])})
    return result


def candidate_anchor(segments: list[dict], phrase: str, min_index: int) -> dict:
    count = len(tokens(phrase))
    if count < 3:
        raise ValueError("An anchor needs at least three spoken words: " + phrase)
    best = {"score": 0.0, "segment": -1, "start": -1.0, "phrase": phrase}
    # Search monotone transcription segments. Text may span multiple ASR windows.
    for i in range(min_index, len(segments)):
        collected = []
        for j in range(i, min(len(segments), i + 9)):
            collected.append(segments[j]["text"])
            words = tokens(" ".join(collected))
            if len(words) < max(2, int(count * 0.57)):
                continue
            if len(words) > max(count * 2.25, count + 15):
                break
            candidate = " ".join(collected)
            value = similarity(phrase, candidate)
            if value > best["score"]:
                best = {"score": value, "segment": i,
                        "start": segments[i]["start"], "phrase": phrase,
                        "asr_excerpt": candidate[:280]}
            if len(words) >= count * 1.55:
                break
    return best


def align(manifest_path: Path, transcript_path: Path,
          ffprobe: str = "ffprobe", floor: float = 0.62) -> dict:
    manifest = load_json(manifest_path)
    source = checked_path(manifest["source_video"], manifest_path.parent)
    duration = probe(source, ffprobe)["duration"]
    segments = read_segments(transcript_path)
    entries = manifest.get("slides")
    if not isinstance(entries, list) or not entries or len(entries) > 80:
        raise ValueError("Manifest needs 1–80 slides")
    starts = []
    current_index = 0
    ids = set()
    for i, slide in enumerate(entries):
        slide_id = str(slide.get("id", i + 1))
        if slide_id in ids:
            raise ValueError("Duplicate slide id " + slide_id)
        ids.add(slide_id)
        image = checked_path(slide["file"], manifest_path.parent)
        if image.suffix.lower() not in SUPPORTED_IMAGE:
            raise ValueError("Slide must be PNG, JPEG or WebP: " + str(image))
        explicit = slide.get("start")
        if explicit is not None:
            start = float(explicit)
            match = {"score": 1.0, "source": "EXPLICIT", "start": start}
            while current_index < len(segments) and segments[current_index]["start"] < start:
                current_index += 1
        else:
            anchors = slide.get("anchors") or ([slide["anchor"]] if slide.get("anchor") else [])
            if not anchors:
                raise ValueError("Slide " + slide_id + " needs start or anchors")
            matches = [candidate_anchor(segments, str(a), current_index) for a in anchors]
            match = max(matches, key=lambda x: x["score"])
            if match["score"] < floor:
                raise ValueError("Slide " + slide_id + ": no credible anchor match; best " +
                                 str(match["score"]) + "; add a precise anchor or start")
            start = match["start"]
            current_index = match["segment"] + 1
            match["source"] = "ASR_ANCHOR"
        if start < 0 or start >= duration:
            raise ValueError("Slide " + slide_id + " starts outside video duration")
        if starts and start <= starts[-1]["start"] + 0.05:
            raise ValueError("Slide starts overlap or are not monotone: " + slide_id)
        starts.append({"id": slide_id, "image": str(image),
                       "image_sha256": digest(image), "start": start,
                       "alignment": match})
    for i, s in enumerate(starts):
        s["end"] = starts[i + 1]["start"] if i + 1 < len(starts) else duration
        if s["end"] <= s["start"]:
            raise ValueError("Zero or negative slide interval")
    needs_review = [s["id"] for s in starts
                    if s["alignment"]["source"] == "ASR_ANCHOR"
                    and s["alignment"]["score"] < 0.78]
    return {"schema": VERSION, "source_video": str(source),
            "source_video_sha256": digest(source),
            "transcript": str(transcript_path.resolve()),
            "transcript_sha256": digest(transcript_path),
            "manifest": str(manifest_path.resolve()),
            "manifest_sha256": digest(manifest_path),
            "duration": round(duration, 3), "review_state":
                "REVIEW_REQUIRED" if needs_review else "AUTO_READY",
            "review_ids": needs_review, "slides": starts}


def time_expr(slides: list[dict]) -> str:
    return "+".join("between(t,{:.3f},{:.3f})".format(float(s["start"]), float(s["end"]))
                    for s in slides)


def compile_filter(slides: list[dict], mode: str,
                   crop: tuple[float, float, float, float]) -> str:
    chains = [
        "[0:v]fps=30,scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,split=2[base][speaker]"
    ]
    active = time_expr(slides)
    chains.append("[base]drawbox=x=0:y=0:w=iw:h=ih:color=0x101827:t=fill:"
                  "enable='{}'[matte]".format(active))
    last = "[matte]"
    if mode == "presenter":
        x, y, w, h = crop
        chains.append(("[speaker]crop=iw*{:.5f}:ih*{:.5f}:iw*{:.5f}:ih*{:.5f},"
                       "scale=420:820:force_original_aspect_ratio=decrease,"
                       "pad=420:820:(ow-iw)/2:(oh-ih)/2,setsar=1[pip]").format(w, h, x, y))
        slide_geometry = ("1420", "930", 490, 75)
    else:
        slide_geometry = ("1920", "1080", 0, 0)
    sw, sh, sx, sy = slide_geometry
    for i, s in enumerate(slides, start=1):
        chains.append(("[{}:v]scale={}:{}:force_original_aspect_ratio=decrease,"
                       "pad={}:{}:(ow-iw)/2:(oh-ih)/2,setsar=1[slide{}]").format(
                           i, sw, sh, sw, sh, i))
        out = "[stage{}]".format(i)
        interval = "between(t,{:.3f},{:.3f})".format(float(s["start"]), float(s["end"]))
        chains.append("{}[slide{}]overlay={}:{}:enable='{}'{}".format(
            last, i, sx, sy, interval, out))
        last = out
    if mode == "presenter":
        chains.append("{}[pip]overlay=30:125:enable='{}'[vout]".format(last, active))
    else:
        chains.append("{}format=yuv420p[vout]".format(last))
    return ";".join(chains)


def validate_timeline(data: dict) -> tuple[Path, list[dict], float]:
    if data.get("schema") != VERSION:
        raise ValueError("Unsupported timeline schema")
    source = checked_path(data["source_video"])
    if digest(source) != data.get("source_video_sha256"):
        raise ValueError("Source video changed since alignment")
    slides = data.get("slides")
    if not isinstance(slides, list) or not slides:
        raise ValueError("Timeline contains no slides")
    previous_end = 0.0
    for s in slides:
        image = checked_path(s["image"])
        if digest(image) != s.get("image_sha256"):
            raise ValueError("Slide image changed: " + str(image))
        start, end = float(s["start"]), float(s["end"])
        if start < previous_end - 0.05 or start >= end:
            raise ValueError("Invalid overlapping or unordered slide boundaries")
        previous_end = end
    duration = float(data["duration"])
    if previous_end > duration + 0.05:
        raise ValueError("Slides exceed the source duration")
    return source, slides, duration


def render(timeline_file: Path, output: Path, mode: str, crop,
           ffmpeg: str, ffprobe: str, allow_proposed: bool,
           dry_run: bool) -> dict:
    data = load_json(timeline_file)
    source, slides, duration = validate_timeline(data)
    if output.resolve() == source.resolve():
        raise ValueError("Output path must not overwrite the original recording")
    if data.get("review_state") == "REVIEW_REQUIRED" and not allow_proposed:
        raise ValueError("Timeline contains lower-confidence anchors: review " +
                         str(data.get("review_ids", [])) + " or pass --allow-proposed")
    if mode not in ("full", "presenter"):
        raise ValueError("mode must be full or presenter")
    if len(crop) != 4 or min(crop) < 0 or max(crop) > 1 or crop[0] + crop[2] > 1 or crop[1] + crop[3] > 1:
        raise ValueError("speaker crop must be four normalized x,y,w,h values within the frame")
    ffmpeg_exe = shutil.which(ffmpeg)
    if not ffmpeg_exe:
        raise RuntimeError("ffmpeg executable not found in PATH")
    media = probe(source, ffprobe)
    commands = [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(source)]
    for s in slides:
        commands += ["-loop", "1", "-framerate", "30", "-i", str(s["image"])]
    commands += ["-filter_complex", compile_filter(slides, mode, crop),
                 "-map", "[vout]"]
    if media["has_audio"]:
        commands += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "192k"]
    commands += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                 "-pix_fmt", "yuv420p", "-t", "{:.3f}".format(duration),
                 "-movflags", "+faststart", str(output.resolve())]
    receipt = {"schema": VERSION, "mode": mode, "source": str(source),
               "slides": len(slides), "expected_duration": duration,
               "output": str(output.resolve()), "command": commands}
    if dry_run:
        receipt["status"] = "DRY_RUN_NOT_RENDERED"
        return receipt
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(commands, check=True)
    verified = probe(output, ffprobe)
    if abs(verified["duration"] - duration) > 0.4:
        raise RuntimeError("Encoded output duration does not match input")
    receipt.update({"status": "ENCODED_PROBED", "output_sha256": digest(output),
                    "actual_duration": verified["duration"], "has_audio": verified["has_audio"]})
    write_json(output.with_suffix(".receipt.json"), receipt)
    return receipt


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parts = parser.add_subparsers(dest="cmd", required=True)
    a = parts.add_parser("align", help="Anchors/transcript -> timeline JSON")
    a.add_argument("--manifest", required=True)
    a.add_argument("--transcript", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--floor", type=float, default=0.62)
    a.add_argument("--ffprobe", default="ffprobe")
    b = parts.add_parser("render", help="Timeline JSON -> MP4")
    b.add_argument("--timeline", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--mode", choices=("presenter", "full"), default="presenter")
    b.add_argument("--speaker-crop", default="0.26,0.05,0.48,0.90",
                   help="normalized x,y,w,h; retained waist-up video crop")
    b.add_argument("--ffmpeg", default="ffmpeg")
    b.add_argument("--ffprobe", default="ffprobe")
    b.add_argument("--allow-proposed", action="store_true")
    b.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "align":
            result = align(Path(args.manifest).resolve(), Path(args.transcript).resolve(),
                           args.ffprobe, args.floor)
            write_json(Path(args.out).resolve(), result)
            print(json.dumps({"status": result["review_state"],
                              "slides": len(result["slides"]),
                              "timeline": str(Path(args.out).resolve()),
                              "review_ids": result["review_ids"]}, ensure_ascii=False))
        else:
            crop = tuple(float(x) for x in args.speaker_crop.split(","))
            result = render(Path(args.timeline).resolve(), Path(args.out).resolve(),
                            args.mode, crop, args.ffmpeg, args.ffprobe,
                            args.allow_proposed, args.dry_run)
            print(json.dumps({"status": result["status"],
                              "output": result["output"], "slides": result["slides"],
                              "duration": result["expected_duration"]}, ensure_ascii=False))
        return 0
    except (ValueError, KeyError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
