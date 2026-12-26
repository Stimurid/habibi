# Presentation-video compositor · AORUS · v1 · 2026-11-05

**Permanent entry point:** C:\projects\aorus-ecosystem\services\presentation-video\autoslide.py
**Status:** LOCAL RUNNABLE; 7/7 unittest tests PASS, including real 3-second H.264+AAC FFmpeg E2E. NOT a live 22-minute lecture acceptance; camera audio and finalized slide images are not supplied yet.
**Owner repo:** OWNER/aorus-ecosystem (host tooling; NOT a new repository).
**Canonical presentation source:** <GOOGLE_DOC_URL>

## What this adds — and what already existed

The GATI / HeyGen package prepared on 2026-10-25/26 already established footage selection, waist-up / frontal camera shot extraction, PySceneDetect single-scene boundaries, FFmpeg H.264 output, contact-sheet inspection, checksums, and manifests.

Existing asset location:
- video sources: C:\AI\transcribe\staging\video-speaker\
- Drive source guide: <GOOGLE_DRIVE_URL>
- TYUMGU_GESTURE_REFERENCES_MANIFEST.json and POSTNAUKA_FACE_PACKAGE_MANIFEST.json are archival source manifests, not presentation timelines.

This module **does not reimplement source acquisition, scene harvesting, avatar training, the speech recognizer, or the recorder**. It solves only: slide anchor alignment + deterministic FFmpeg overlay rendering. It supports **live speaker half-body cropping** from the freshly recorded video, without altering original footage. The old HeyGen gesture references should not be overlaid as if they were synchronous live video: their lip movements would not match the new lecture audio.

## User workflow

1. Record a single camera+microphone movie to recording.mp4 (or use an existing recording). Do not transcode the original manually.
2. Get **Whisper JSON with segments** in the shape {"segments":[{"start":0.0,"end":2.3,"text":"..."}]}, preserving original absolute seconds. Existing local Whisper service can supply ASR; this compositor does not call a provider.
3. Render twelve slide graphics to slides\01.png ... slides\12.png (or JPG/WebP). They may be authored by an agent after the Google Doc is finalized.
4. Copy the manifest example in examples\tyumgu_12_slides_manifest.json into the recording folder, with the source movie, transcript, and images available under its relative paths. The sample anchors come from the 12-slide speech, and may need adjustment to how the speaker actually talks.
5. Use two commands in that folder:

    python C:\projects\aorus-ecosystem\services\presentation-video\autoslide.py align --manifest manifest.json --transcript transcript.json --out timeline.json
    python C:\projects\aorus-ecosystem\services\presentation-video\autoslide.py render --timeline timeline.json --out final.mp4 --mode presenter

The align command matches **ordered spoken phrases** to ASR chunks. Every slide needs either one or more anchors (minimum three spoken words) or an explicit start in seconds. It rejects missing files, low-quality matches, non-monotone anchors and times outside the video. Below score 0.62 it fails alignment. Score 0.62–0.78 produces REVIEW_REQUIRED, and render refuses it unless an operator or agent explicitly passes --allow-proposed. Strong matches / explicit times produce AUTO_READY. Inspect timeline.json before overriding a warning.

The render command checks SHA-256 of the original movie and every slide image, and refuses stale changed assets. The output source is never overwritten; audio is retained. final.receipt.json holds the run command, hashes, duration, count, and verification result.

## Layout

--mode presenter (default): dark matte, right slide panel, small *live* presenter frame at left, crop can be adjusted by --speaker-crop x,y,w,h. Crop values are fractions of the original video (default 0.26,0.05,0.48,0.90), allowing the same waist-up framing objective as the GATI clips without using old unsynchronized video. Intervals without slides retain the original full-frame camera.

--mode full: full-frame slides and original continuous audio; no speaker inset while slides are displayed.

For a non-rendering inspection use render ... --dry-run. For a flagged timeline use --allow-proposed only after review.

## Safety and limitations

- Nothing is uploaded or published; neither camera nor microphone is activated by the module.
- The module doesn't generate slide images, edit speaker words, split sentences, remove pauses, or do editorial B-roll decisions. Those are separate concerns.
- Anchor alignment is deterministic and monotone, not an LLM; an agent can examine ASR and write corrected anchors or explicit times without ever opening a video editor.
- Source clips, avatars, and consent: keep original GATI rights checks separate from this utility. No HeyGen upload / digital-twin training is included.
- Test was only a **synthetic 3-second 2-slide media run**; full-length real lecture test remains pending actual recording and approved assets.
- No changes are made to live Metaxy / PRAGMA, recording systems, scheduled tasks, production websites, or GPU services.

## Quick verification

    python -m unittest discover -s C:\projects\aorus-ecosystem\services\presentation-video -p test_autoslide.py -v

Expected: 7 tests, including a synthesized 3-second render with AAC and H.264. Needs python, ffmpeg, ffprobe in PATH, already confirmed on AORUS.

## Registration / discovery

Search terms: presentation video, autoslide, script-to-timeline, FFmpeg slideshow, ТюмГУ 42 проекта доклад, автомонтаж, поясной кадр, GATI HeyGen.
Code owner is existing AORUS host utilities repo. Host catalog README.md points here. Proteus world registration should name project and task with exact file paths and test outcome; Google Doc is the speech source, not the executable.

## Follow-up after content review

1. Finalize slide images from the working Google Doc (twelve PNGs).
2. Record the lecture; export timestamped Whisper JSON.
3. Run align and inspect review_ids (only when nonempty).
4. Run render, check sample frames at actual boundaries and output audio.
5. Save final MP4 and receipt under the event's media folder; do not commit huge videos to Git.
