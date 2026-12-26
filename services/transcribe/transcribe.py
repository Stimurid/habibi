"""Universal local transcription organ (AORUS).

Contract:
  submit(source, options) -> job_id
  run(job_id)              -> executes pipeline, updates status.json
  status(job_id)           -> current state
  list                     -> all jobs
  health                   -> preflight

Source spec:
  <path>            local file (audio or video)
  drive:ID[.ext]    Google Drive public file id (ext hints extension)
  url:https://...   direct http(s) download
  youtube:URL       yt-dlp audio-only extraction (requires yt-dlp on PATH)

See README.md for full usage and boundaries.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

import _audio
import _fetch
import _health
import _jobs
import _publish
import _qa
import _stt


def _parse_source(spec: str) -> dict:
    if spec.startswith("drive:"):
        rest = spec[len("drive:"):]
        if "." in rest:
            drive_id, ext = rest.rsplit(".", 1)
        else:
            drive_id, ext = rest, "bin"
        return {"type": "drive", "value": drive_id, "ext": ext}
    if spec.startswith("url:"):
        return {"type": "url", "value": spec[len("url:"):]}
    if spec.startswith("youtube:"):
        return {"type": "youtube", "value": spec[len("youtube:"):]}
    if spec.startswith("yadisk:"):
        return {"type": "yadisk", "value": spec[len("yadisk:"):]}
    return {"type": "local", "value": spec}


def _default_title(manifest: dict) -> str:
    src = manifest.get("source", {})
    value = str(src.get("value", "unknown"))
    stem = Path(value).stem or value
    return f"{stem} — AORUS turbo"


def cmd_submit(args) -> None:
    source = _parse_source(args.source)
    # --multi-lang forces auto-detect per segment (overrides --language if set).
    if getattr(args, "multi_lang", False):
        language = None
    else:
        language = None if args.language in (None, "auto") else args.language
    options = {
        "language": language,
        "destination_folder_id": args.publish_to,
        "title": args.title,
    }
    job_id = _jobs.create(source, options)
    print(job_id)


def cmd_run(args) -> None:
    job_id = args.job_id
    manifest = _jobs.load_manifest(job_id)
    d = _jobs.job_dir(job_id)
    raw_dir = d / "raw"
    txt_path = d / "transcript.txt"
    json_path = d / "transcript.json"

    if not args.force and txt_path.exists() and json_path.exists() \
            and txt_path.stat().st_size > 1000:
        _jobs.set_status(job_id, "done", {"skipped": True, "reason": "already_done"})
        _jobs.log(job_id, "skip_done", {})
        print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))
        return

    # 1. Preflight
    pf = _health.preflight()
    _jobs.log(job_id, "preflight", pf)
    if not pf["ok"]:
        _jobs.set_status(job_id, "failed", {"reason": "preflight", "detail": pf["reasons"]})
        print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))
        sys.exit(1)

    # 2. Fetch
    _jobs.set_status(job_id, "fetching", {})
    try:
        raw = _fetch.fetch(manifest["source"], raw_dir)
        _jobs.log(job_id, "fetched", {"path": str(raw), "bytes": raw.stat().st_size})
    except Exception as e:
        _jobs.set_status(job_id, "failed", {"reason": "fetch", "detail": str(e)})
        _jobs.log(job_id, "failed_fetch", {"error": str(e)})
        print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))
        sys.exit(2)

    # 3. Extract audio
    _jobs.set_status(job_id, "extracting", {})
    try:
        audio = _audio.ensure_audio(raw, raw_dir)
        dur = _audio.duration_sec(audio)
        _jobs.log(job_id, "audio_ready", {"path": str(audio), "duration_sec": dur})
    except Exception as e:
        _jobs.set_status(job_id, "failed", {"reason": "audio", "detail": str(e)})
        _jobs.log(job_id, "failed_audio", {"error": str(e)})
        print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))
        sys.exit(3)

    # 4. Transcribe
    _jobs.set_status(job_id, "transcribing", {"duration_sec": dur})
    t0 = time.perf_counter()
    try:
        result = _stt.transcribe(audio, language=manifest["options"].get("language"))
    except Exception as e:
        elapsed = time.perf_counter() - t0
        _jobs.set_status(job_id, "failed",
                         {"reason": "stt", "detail": str(e), "elapsed_sec": elapsed})
        _jobs.log(job_id, "failed_stt", {"error": str(e), "elapsed": elapsed})
        print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))
        sys.exit(4)
    elapsed = time.perf_counter() - t0
    _jobs.log(job_id, "transcribed",
              {"elapsed_sec": elapsed, "rtf": (elapsed / dur if dur else None)})

    # 5. QA
    _jobs.set_status(job_id, "qa", {})
    ok, qa = _qa.validate(dur, result)
    (d / "qa.json").write_text(
        json.dumps(qa, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _jobs.log(job_id, "qa", {"ok": ok, **qa})
    if not ok:
        (d / "failed_result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _jobs.set_status(job_id, "failed", {"reason": "qa", "qa": qa})
        print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))
        sys.exit(5)

    # 6. Persist outputs
    txt_path.write_text((result.get("text") or "").strip() + "\n", encoding="utf-8")
    json_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 7. Optional publish
    dest = manifest["options"].get("destination_folder_id")
    title = manifest["options"].get("title") or _default_title(manifest)
    if dest:
        _jobs.set_status(job_id, "publishing", {})
        try:
            info = _publish.publish(txt_path, dest, title)
            _jobs.log(job_id, "published", info)
        except _publish.PublishNotConfigured as e:
            _jobs.set_status(job_id, "awaiting_publish", {
                "reason": "publish_not_configured",
                "detail": str(e),
                "txt": str(txt_path),
                "destination_folder_id": dest,
                "title": title,
                "qa": qa,
                "elapsed_sec": elapsed,
                "duration_sec": dur,
            })
            _jobs.log(job_id, "awaiting_publish", {"reason": str(e)})
            print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))
            return

    # 8. Optional cleanup
    if args.cleanup_raw:
        try:
            shutil.rmtree(raw_dir)
        except OSError:
            pass

    _jobs.set_status(job_id, "done", {
        "elapsed_sec": elapsed,
        "duration_sec": dur,
        "rtf": (elapsed / dur if dur else None),
        "qa": qa,
        "txt": str(txt_path),
        "json": str(json_path),
    })
    _jobs.log(job_id, "done", {})
    print(json.dumps(_jobs.status(job_id), ensure_ascii=False, indent=2))


def cmd_status(args) -> None:
    print(json.dumps(_jobs.status(args.job_id), ensure_ascii=False, indent=2))


def cmd_list(args) -> None:
    for row in _jobs.list_jobs():
        print(json.dumps(row, ensure_ascii=False))


def cmd_health(args) -> None:
    r = _health.preflight()
    print(json.dumps(r, ensure_ascii=False, indent=2))
    sys.exit(0 if r["ok"] else 1)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(
        prog="transcribe",
        description="Universal local transcription organ (AORUS, Whisper large-v3-turbo).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("submit", help="Create a job manifest and print job_id.")
    ps.add_argument("source",
                    help="local path | drive:ID[.ext] | url:https://... | youtube:URL")
    ps.add_argument("--language", default="ru",
                    help="ISO 639-1 code or 'auto'. Default: ru")
    ps.add_argument("--multi-lang", action="store_true",
                    help="Shortcut for --language auto; use when audio mixes languages "
                         "(e.g. Russian talk with foreign guest inserts).")
    ps.add_argument("--publish-to", default=None,
                    help="Google Drive folder ID for TXT publication (optional)")
    ps.add_argument("--title", default=None,
                    help="Explicit title for the published Doc (optional)")
    ps.set_defaults(func=cmd_submit)

    pr = sub.add_parser("run", help="Execute pipeline for a job_id.")
    pr.add_argument("job_id")
    pr.add_argument("--force", action="store_true",
                    help="Re-run even if outputs already exist")
    pr.add_argument("--cleanup-raw", action="store_true",
                    help="Remove raw/ after successful QA")
    pr.set_defaults(func=cmd_run)

    pst = sub.add_parser("status", help="Print job status.")
    pst.add_argument("job_id")
    pst.set_defaults(func=cmd_status)

    pl = sub.add_parser("list", help="List all jobs.")
    pl.set_defaults(func=cmd_list)

    ph = sub.add_parser("health",
                        help="Preflight: Whisper /health + GPU headroom + one-heavy-process rule.")
    ph.set_defaults(func=cmd_health)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
