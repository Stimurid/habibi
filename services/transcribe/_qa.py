"""Validation rules mirroring transcribe_mps9_module2.py.validate()."""
from __future__ import annotations

from typing import Any


def validate(source_duration: float, result: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    text = (result.get("text") or "").strip()
    segments = result.get("segments") or []
    reported = float(result.get("duration") or 0)
    reasons: list[str] = []

    if result.get("model") != "large-v3-turbo":
        reasons.append("wrong_model")
    if result.get("device") != "cuda":
        reasons.append("not_cuda")
    if not text:
        reasons.append("empty_text")
    if source_duration >= 600 and len(text) < 1000:
        reasons.append("too_little_text")
    if source_duration >= 1800 and len(text) < 2000:
        reasons.append("too_little_text_long")
    if source_duration > 0 and reported > 0 and \
            abs(reported - source_duration) > max(15, source_duration * 0.03):
        reasons.append("duration_mismatch")
    if source_duration >= 600 and len(segments) < 10:
        reasons.append("too_few_segments")

    # Multi-language detection — produces a WARNING (not failure) when segments carry
    # ≥ 2 distinct `language` fields. Not every WhisperLive response has per-segment
    # language; faster-whisper usually sets it only when auto-detect ran per window.
    seg_languages = {s.get("language") for s in segments if s.get("language")}
    seg_languages.discard(None)
    multi_lang_detected = len(seg_languages) >= 2

    return (not reasons), {
        "source_duration": source_duration,
        "reported_duration": reported,
        "chars": len(text),
        "segments": len(segments),
        "reasons": reasons,
        "languages_detected": sorted(seg_languages) if seg_languages else None,
        "multi_lang_detected": multi_lang_detected,
    }
