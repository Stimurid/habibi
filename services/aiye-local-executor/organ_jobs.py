"""Non-LLM organ jobs: run a local tool through the hub queue.

The hub otherwise sends every request to a language-model CLI. An organ job
(`kind: organ`) waits in the same queue (slots, ticket, receipt, dashboard,
caller) and then runs a registered runner — no LLM. The first organ is
`transcribe` (local Whisper). Add another tool by putting a few-line runner
in ``RUNNERS``.

Kill switches (each part independently):
- ``AIYE_ORGAN_JOBS=off`` — refuse kind=organ / transcribe intake
- ``AIYE_ORGAN_ROUTE=enforce|advice|off`` — default enforce: reroute a clear
  transcription request, refuse an ambiguous one; advice only warns; off skips
- ``AIYE_EXPECTED_OUTPUTS=off`` — skip the post-run deliverable check
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

JOBS_ENV = "AIYE_ORGAN_JOBS"
ROUTE_ENV = "AIYE_ORGAN_ROUTE"
OUTPUTS_ENV = "AIYE_EXPECTED_OUTPUTS"
ORGAN_AGENT = "organ"
ORGAN_MAX_SECONDS = 6 * 3600
MIN_TRANSCRIPT_BYTES = 500
DEFAULT_TRANSCRIBE_PY = str(Path(__file__).resolve().parents[1] / "transcribe" / "transcribe.py")
DEFAULT_LANGUAGE = "ru"
HEALTH_WAIT_SECONDS = 3600
HEALTH_RETRY_SECONDS = 60


class HealthConfigurationError(RuntimeError):
    """A broken tool installation cannot recover by waiting for a free slot."""

    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(detail)

# Intention verbs (RU/EN) plus the local Whisper organ name.
_INTENT_RE = re.compile(
    r"(?i)(?<![A-Za-z_])(?:transcribe|transcription|транскрибир\w*|расшифр\w*|"
    r"распозна[тьй]\w*(?:\s+реч\w*)?|recognis[ee](?:\s+speech)?|recognize(?:\s+speech)?|"
    r"whisper)(?![A-Za-z_])"
)
_MEDIA_EXT_RE = re.compile(
    r"(?i)(?:[A-Za-z]:)?[^\s'\"`|<>]+\.(?:mp3|wav|m4a|flac|ogg|opus|aac|mp4|mkv|mov|webm|avi)\b"
)
_PREFIX_SOURCE_RE = re.compile(
    r"(?i)\b(?:plaud|drive|url|youtube|yadisk):(\S+)"
)
# Plaud recording ids are `of_` + 32 hex digits (owner-facing form).
_PLAUD_ID_RE = re.compile(r"\bof_[0-9a-fA-F]{32}\b")
_CODE_TASK_RE = re.compile(
    r"(?i)\b(?:implement|unit test|юнит-тест|add a (?:function|helper|method|unit test)|"
    r"def |class |from |import |fix the|в функции|хелпер)\b"
)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`]+`")

REFUSE_HINT = (
    "USE_ORGAN_TRANSCRIBE: audio/video to text is an organ job, not an LLM task. "
    "Call `aiye-exec transcribe <source> --ticket KEY` or MCP `executor_transcribe`. "
    "No unambiguous source was found (local path, drive:ID, url:, youtube:, plaud:<id>, of_<32 hex>)."
)
JOBS_OFF = "ORGAN_JOBS_OFF: AIYE_ORGAN_JOBS=off; the hub will not queue a non-LLM organ job."


def jobs_enabled() -> bool:
    return os.environ.get(JOBS_ENV, "on").strip().lower() != "off"


def route_mode() -> str:
    raw = os.environ.get(ROUTE_ENV, "enforce").strip().lower()
    return raw if raw in ("enforce", "advice", "off") else "enforce"


def outputs_enabled() -> bool:
    return os.environ.get(OUTPUTS_ENV, "on").strip().lower() != "off"


def transcribe_py() -> Path:
    return Path(os.environ.get("AIYE_TRANSCRIBE_PY")
                or os.environ.get("TRANSCRIBE_PY")
                or DEFAULT_TRANSCRIBE_PY)


def _load_plaud():
    """Import services/plaud-watch/plaud_watch.py (reuse, never copy)."""
    cached = getattr(_load_plaud, "_mod", None)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parents[1] / "plaud-watch" / "plaud_watch.py"
    spec = importlib.util.spec_from_file_location("plaud_watch", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("plaud_watch.py is not importable")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    _load_plaud._mod = mod  # type: ignore[attr-defined]
    return mod


def plaud_watch_mod():
    return _load_plaud()


def plaud_config(**overrides: Any):
    pw = _load_plaud()
    ns = type("NS", (), {
        "plaud_bin": overrides.get("plaud_bin"),
        "transcribe_py": overrides.get("transcribe_py") or str(transcribe_py()),
        "inbox_dir": overrides.get("inbox_dir"),
        "intake_dir": overrides.get("intake_dir"),
        "openclaw_bin": overrides.get("openclaw_bin"),
        "state_dir": overrides.get("state_dir"),
        "days": int(overrides.get("days") or pw.DEFAULT_LOOKBACK_DAYS),
    })
    return pw.build_config(ns)


# ---------------------------------------------------------------------------
# Intake guard
# ---------------------------------------------------------------------------

def inspect_intake(text: str) -> dict[str, Any]:
    """Detect a request to turn audio/video into text. Code mentions are not intent."""
    text = text or ""
    fences = _CODE_FENCE_RE.findall(text)
    outside = _INLINE_CODE_RE.sub(" ", _CODE_FENCE_RE.sub(" ", text))
    source = extract_source(outside) or extract_source(text)
    intent_outside = bool(_INTENT_RE.search(outside))
    if _looks_like_code_mention(outside, source, intent_outside, fences):
        return {"intent": False, "source": None}
    intent = intent_outside or bool(source and _INTENT_RE.search(text))
    return {"intent": bool(intent), "source": source}


def extract_source(text: str) -> str | None:
    """One unambiguous media source, or None when missing/ambiguous."""
    found: list[str] = []
    for m in _PREFIX_SOURCE_RE.finditer(text or ""):
        prefix = m.group(0).split(":", 1)[0].lower()
        rest = m.group(1).rstrip(").,]\"'")
        found.append(f"{prefix}:{rest}")
    for m in _PLAUD_ID_RE.finditer(text or ""):
        token = f"plaud:{m.group(0)}"
        if token not in found and m.group(0) not in {s.split(":", 1)[-1] for s in found}:
            found.append(token)
    for m in _MEDIA_EXT_RE.finditer(text or ""):
        path = m.group(0).rstrip(").,]\"'")
        if path not in found:
            found.append(path)
    unique = list(dict.fromkeys(found))
    return unique[0] if len(unique) == 1 else None


def _looks_like_code_mention(outside: str, source: str | None, intent_outside: bool,
                             fences: list[str]) -> bool:
    if source:
        return False
    if _CODE_TASK_RE.search(outside) and not (intent_outside and _PLAUD_ID_RE.search(outside)):
        return True
    if fences and not intent_outside:
        return any("transcribe" in f.lower() or "whisper" in f.lower()
                   or "расшифр" in f.lower() for f in fences)
    return False


def advice_entry(source: str | None, ticket: str | None, applied: bool) -> dict[str, Any]:
    src = source or "<source>"
    key = ticket or "KEY"
    command = f"aiye-exec transcribe {src} --ticket {key}"
    return {
        "code": "use_organ_transcribe",
        "level": "warn",
        "message": (
            "audio/video to text is an organ job, not an LLM coding agent. "
            f"Use `{command}` or MCP executor_transcribe; never a coding agent."
        ),
        "suggest": {"command": command, "tool": "executor_transcribe", "source": source},
        "applied": applied,
    }


def apply_intake(raw: dict[str, Any]) -> dict[str, Any]:
    """Reroute / refuse / stamp advice on an LLM submit. Organ jobs pass through."""
    if str(raw.get("kind") or "").lower() == "organ" or raw.get("organ"):
        return raw
    # The manuscript may quote instructions. Explicit organ requests above still take precedence.
    if (raw.get("agent") == "codex" and raw.get("agent_locked") is True
            and raw.get("model") == "gpt-6-sol" and raw.get("mode") == "audit"
            and raw.get("kind") == "reasoning" and raw.get("max_turns") == 1
            and raw.get("tools") == [] and raw.get("drive_tools") is False and not raw.get("repo")
            and (raw.get("ticket"),raw.get("purpose")) in (
                ("ART-MODE-04","RC23 isolated philosophy/editor/judge audit"),
                ("PROJECTD-LIFECYCLE-BATCH","PROJECTD lifecycle batch or explicit relation audit"))):
        return raw
    text = f"{raw.get('purpose') or ''}\n{raw.get('prompt') or ''}"
    hit = inspect_intake(text)
    if not hit["intent"]:
        return raw
    mode = route_mode()
    if mode == "off":
        return raw
    raw = {**raw, "_organ_intent": hit}
    if mode == "advice":
        return raw
    if hit["source"]:
        prompt = str(raw.get("prompt") or "").strip() or f"transcribe {hit['source']}"
        return {
            **raw,
            "kind": "organ",
            "organ": "transcribe",
            "source": hit["source"],
            "agent": ORGAN_AGENT,
            "rerouted_to_organ": True,
            "prompt": prompt,
        }
    raise ValueError(REFUSE_HINT)


# ---------------------------------------------------------------------------
# Spec / outputs
# ---------------------------------------------------------------------------

def normalize_expected_outputs(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError("expected_outputs must be a list of paths or globs")
    return [x.strip() for x in raw][:32]


def _is_path_like(entry: str) -> bool:
    """expected_outputs is documented as paths/globs, but callers also pass phrases describing what the answer must contain
    ("exact source-path audit", "verified test receipts and blockers"). Looked up as workspace globs those never resolve, so
    every such job ended FAILED/NO_DELIVERABLE even with a real commit or a 4 KB answer (jx-f228d463e9be, jx-1788c67c44f9,
    the Citatnik job 2026-11-23). A single token, anything with a path separator or glob character, and anything ending in a
    file extension stays a path ("notes.txt", "out/*.txt", "My report.md"); a multi-word phrase with none of those is prose."""
    text = entry.strip()
    if not any(ch.isspace() for ch in text):
        return True
    # with whitespace in it, a '/' alone does not make a path ("full command output/test evidence" is prose)
    if any(ch in text for ch in "*?[") or re.match(r"^([A-Za-z]:[\\/]|[\\/])", text):
        return True
    return bool(re.search(r"\.[A-Za-z0-9]{1,8}$", text))


def missing_expected_outputs(spec: dict[str, Any], folder: Path, worktree: str) -> list[str]:
    """Names that do not resolve to a non-empty file. Empty list = ok or switch off."""
    if not outputs_enabled():
        return []
    patterns = spec.get("expected_outputs") or []
    if not patterns:
        return []
    workspace = Path(worktree) if worktree else folder / "workspace"
    missing: list[str] = []
    for pat in patterns:
        if not _is_path_like(pat):
            continue        # a description of the answer ("exact source-path audit"), not a file: nothing to look up on disk
        path = Path(pat)
        if path.is_absolute():
            hits = [path] if path.is_file() else []
        else:
            hits = list(workspace.glob(pat))
        if not any(p.is_file() and p.stat().st_size > 0 for p in hits):
            missing.append(pat)
    return missing


def validate_organ(spec: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    """A clean spec for kind=organ: no LLM agent, model or role ladder."""
    if not jobs_enabled():
        raise ValueError(JOBS_OFF)
    organ = str(spec.get("organ") or "").strip().lower()
    if organ not in RUNNERS:
        names = ", ".join(sorted(RUNNERS)) or "(none)"
        raise ValueError("organ must be one of: " + names)
    source = str(spec.get("source") or "").strip()
    if not source:
        source = extract_source(str(spec.get("prompt") or "")) or ""
    if not source:
        raise ValueError("organ job needs a source (path, drive:ID, url:, youtube:, plaud:<id>; procedure id)")
    params = spec.get("params") if isinstance(spec.get("params"), dict) else {}
    if hasattr(RUNNERS[organ], "validate"):
        RUNNERS[organ].validate({**spec, "source": source, "params": params})
    prompt = str(spec.get("prompt") or "").strip() or f"organ {organ} {source}"
    if not 1 <= len(prompt) <= 180000:
        raise ValueError("prompt required; max 180000 chars")
    language = str(spec.get("language") or DEFAULT_LANGUAGE).strip() or DEFAULT_LANGUAGE
    max_seconds = int(spec.get("max_seconds") or ORGAN_MAX_SECONDS)
    if not 20 <= max_seconds <= ORGAN_MAX_SECONDS:
        raise ValueError(f"max_seconds must be 20..{ORGAN_MAX_SECONDS} for an organ job")
    ticket = str(spec.get("ticket") or "").strip()[:80] or None
    expected = normalize_expected_outputs(spec.get("expected_outputs"))
    intent = spec.get("_organ_intent") or {}
    advice = []
    if spec.get("rerouted_to_organ") or intent:
        advice.append(advice_entry(source or intent.get("source"), ticket, bool(spec.get("rerouted_to_organ"))))
    import callerinfo
    import ecology_preflight
    clean = {
        "agent": ORGAN_AGENT, "mode": "audit", "allow_edits": False,
        "max_seconds": max_seconds, "max_turns": 1, "max_turns_requested": None,
        "repo": None, "ref": "HEAD", "prompt": prompt, "new_repo": None, "repo_state": None,
        "client": str(spec.get("client") or "AIYE")[:80],
        "caller": callerinfo.clean(spec.get("caller")),
        "purpose": str(spec.get("purpose") or "")[:240],
        "model": "", "model_tier": None, "model_source": "organ",
        "extra_high": False, "kind": "organ", "organ": organ, "source": source,
        "language": language, "params": {str(k): str(v) for k, v in params.items()},
        "deliver_inbox": bool(spec.get("deliver_inbox")),
        "rerouted_to_organ": bool(spec.get("rerouted_to_organ")),
        "expected_outputs": expected,
        "edits_source": False, "routing": None, "sensitive": False,
        "artifact_parent": None,
        "flags": {"fast_path": False, "long_context": False, "structured": False},
        "avoid": [], "attempt": int(spec.get("attempt") or 1), "retry_of": None,
        "not_before": spec.get("not_before") or None,
        "urgency": str(spec.get("urgency") or "now").lower(),
        "urgency_given": bool(spec.get("urgency")), "deliver_by": None,
        "unit_size": "small", "unit_size_given": False,
        "role": "organ", "role_source": "kind",
        "after": str(spec.get("after") or "") or None, "also_after": [],
        "ticket": ticket, "ticket_source": "explicit" if ticket else None,
        "experiment": None, "decision_id": str(spec.get("decision_id") or "")[:40] or None,
        "escalation_reason": None, "owner_approved": None, "agent_locked": True,
        "run_tests": False, "needs_tests_pass": False, "direct": None, "ecology": None,
        "duplicate_ok": None, "supersedes": None, "fix_for": None, "fix_cycles_left": 0,
        "review_rework_fix": False, "tests_ref": None, "context_from_after": False,
        "order_id": str(spec.get("order_id") or "")[:20] or None,
        "step_id": str(spec.get("step_id") or "")[:20] or None,
        "project_target": None, "ref_sha": None, "authority_pointer": None,
        "actor_mount": None, "goal_doc": None, "goal_refs": [], "outcome": None,
        "require_actor_mount": False, "acceptance_criteria": None,
        "loop_key": None, "loop_source": None, "loop_review_of": None, "loop_deadline_at": None,
        "allow_commands": [], "allow_commands_refused": [],
        "base_ref": "HEAD", "base_sha": "", "base_ref_source": "organ",
        "advice": advice,
    }
    preflight = ecology_preflight.run_preflight(clean, root=root, phase="validate")
    ecology_preflight.assert_runnable(preflight)
    clean["ecology_preflight"] = preflight
    return clean


def ready(spec: dict[str, Any]) -> tuple[bool, str]:
    """False means a temporary hold; configuration failures raise instead of waiting."""
    name = str(spec.get("organ") or "")
    runner = RUNNERS.get(name)
    if runner is None:
        raise HealthConfigurationError("organ_unknown", f"unknown organ {name!r}")
    return runner.health(spec)


def run_job(spec: dict[str, Any], folder: Path, workdir: Path) -> dict[str, Any]:
    name = str(spec.get("organ") or "")
    runner = RUNNERS[name]
    return runner.run(spec, folder, workdir)


# ---------------------------------------------------------------------------
# Transcribe runner
# ---------------------------------------------------------------------------

class TranscribeRunner:
    name = "transcribe"

    def health(self, spec: dict[str, Any] | None = None) -> tuple[bool, str]:
        script = transcribe_py()
        if not script.is_file():
            raise HealthConfigurationError("transcribe_cli_missing", f"transcribe CLI missing: {script}")
        try:
            proc = subprocess.run(
                [sys.executable, str(script), "health"],
                capture_output=True, text=True, timeout=30,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise HealthConfigurationError("transcribe_cli_unavailable", f"cannot launch transcribe CLI: {exc}") from exc
        except OSError as exc:
            return False, f"organ health not OK: cannot launch transcribe.py ({exc})"
        except subprocess.TimeoutExpired:
            return False, "organ health not OK: transcribe.py health timed out"
        if proc.returncode == 0:
            return True, ""
        result = _json_object(proc.stdout)
        if not result or not isinstance(result.get("reasons"), list) or not result["reasons"]:
            detail = (proc.stderr or proc.stdout or "health command returned no diagnosis").strip()[:300]
            raise HealthConfigurationError("transcribe_health_broken", detail)
        detail = "; ".join(str(reason) for reason in result["reasons"])[:300]
        return False, "organ health not OK: " + detail

    def run(self, spec: dict[str, Any], folder: Path, workdir: Path) -> dict[str, Any]:
        source = str(spec["source"])
        language = str(spec.get("language") or DEFAULT_LANGUAGE)
        cfg = plaud_config()
        inbox_path = None
        if source.lower().startswith("plaud:"):
            source = self._download_plaud(source.split(":", 1)[1], workdir, cfg)
        job_id, submit_err = self._submit(source, language)
        if not job_id:
            return self._fail(spec, "submit failed: " + submit_err, source)
        run_err, status = self._run(job_id)
        if run_err and not status:
            return self._fail(spec, run_err, source, transcribe_job=job_id)
        txt, status = self._transcript(job_id, status)
        status_text = json.dumps(status, ensure_ascii=False) if status else (run_err or "no status")
        if txt is None or not txt.is_file() or txt.stat().st_size <= MIN_TRANSCRIPT_BYTES:
            return self._fail(spec, "transcript.txt missing or shorter than "
                             f"{MIN_TRANSCRIPT_BYTES} bytes; {status_text}", source,
                             transcribe_job=job_id, status=status, transcript_path=str(txt) if txt else None)
        text = txt.read_text(encoding="utf-8", errors="replace")
        qa = (status or {}).get("qa") or {}
        duration = (status or {}).get("duration_sec") or qa.get("source_duration")
        if spec.get("deliver_inbox"):
            inbox_path = self._deliver(text, spec, duration, cfg)
        return {
            "ok": True,
            "reason": "transcript ready",
            "name": self.name,
            "source": spec["source"],
            "transcribe_job": job_id,
            "transcript_path": str(txt),
            "characters": len(text),
            "duration_sec": duration,
            "qa": qa,
            "status": status,
            "inbox_path": str(inbox_path) if inbox_path else None,
        }

    def _download_plaud(self, rec_id: str, workdir: Path, cfg) -> str:
        pw = _load_plaud()
        url = pw.get_audio_url(cfg, rec_id)
        suffix = Path(url.split("?", 1)[0]).suffix or ".audio"
        dest = workdir / f"{rec_id}{suffix}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        pw.download_file(url, dest)
        return str(dest)

    def _submit(self, source: str, language: str) -> tuple[str | None, str]:
        argv = [sys.executable, str(transcribe_py()), "submit", source, "--language", language]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"{type(exc).__name__}"
        if proc.returncode != 0:
            return None, (proc.stderr or proc.stdout or "submit failed").strip()[:500]
        job_id = (proc.stdout or "").strip().splitlines()[-1].strip() if proc.stdout else ""
        return (job_id, "") if job_id else (None, "submit did not return a job id")

    def _run(self, job_id: str) -> tuple[str, dict[str, Any] | None]:
        argv = [sys.executable, str(transcribe_py()), "run", job_id]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=ORGAN_MAX_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"run failed: {type(exc).__name__}", None
        status = _json_object(proc.stdout)
        if proc.returncode != 0:
            return "run failed: " + ((proc.stderr or proc.stdout or "nonzero").strip()[:500]), status
        return "", status

    def _transcript(self, job_id: str, status: dict[str, Any] | None) -> tuple[Path | None, dict[str, Any] | None]:
        if status is None:
            argv = [sys.executable, str(transcribe_py()), "status", job_id]
            try:
                proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                proc = None
            if proc is not None and proc.returncode == 0:
                status = _json_object(proc.stdout)
        if isinstance(status, dict):
            for key in ("txt", "transcript_path", "text_path", "output_path"):
                candidate = status.get(key)
                if candidate and Path(candidate).is_file():
                    return Path(candidate), status
        jobs = Path(os.environ.get("FAKE_TRANSCRIBE_JOBS") or "")
        if jobs and (jobs / job_id / "transcript.txt").is_file():
            return jobs / job_id / "transcript.txt", status
        default = transcribe_py().resolve().parent / "jobs" / job_id / "transcript.txt"
        if default.is_file():
            return default, status
        return None, status

    def _deliver(self, text: str, spec: dict[str, Any], duration: Any, cfg) -> Path:
        pw = _load_plaud()
        now = datetime.now(timezone.utc)
        source = str(spec.get("source") or "")
        rec_id = source.split(":", 1)[1] if source.lower().startswith("plaud:") else "organ"
        title = Path(source).stem or rec_id
        entry = {
            "id": rec_id,
            "title": title,
            "recorded_at": now.isoformat(),
            "duration_text": str(duration) if duration is not None else "",
        }
        filename = pw.build_inbox_filename(title, now)
        content = pw.build_inbox_content(entry, text, now)
        return pw.atomic_write_text(cfg.inbox_dir, filename, content)

    def _fail(self, spec: dict[str, Any], reason: str, source: str, **extra: Any) -> dict[str, Any]:
        return {
            "ok": False, "reason": reason, "name": self.name, "source": spec.get("source") or source,
            "transcript_path": extra.get("transcript_path"), "characters": 0,
            "duration_sec": (extra.get("status") or {}).get("duration_sec") if extra.get("status") else None,
            "qa": (extra.get("status") or {}).get("qa"), "status": extra.get("status"),
            "transcribe_job": extra.get("transcribe_job"), "inbox_path": None,
        }


def _json_object(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


# Registry: add a runner here (a few lines) to expose another local tool.
import procedures as _procedures  # noqa: E402  named owner-registered acceptance procedures

RUNNERS: dict[str, Any] = {"transcribe": TranscribeRunner(), "procedure": _procedures.ProcedureRunner()}


def register(name: str, runner: Any) -> None:
    """Used by tests and by a future inventory/janitor organ."""
    RUNNERS[name] = runner
