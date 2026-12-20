"""G3 evidence-return publisher: a minimal, safe, LOCAL-ONLY publication manifest.

Stdlib only. Pure derivation over an existing job's status.json / spec.json /
receipt.json (already written by executor.py) plus the byte-size and hash of
its stdout.log / stderr.log. Writes a sealed manifest.json next to the job's
receipt and an append-only ledger line; nothing here calls the network,
mutates Git, or reads a secret. An operator or authorized publisher collects
the sealed manifest afterwards and attaches it to an existing GitHub
issue/PR or Drive index by hand (or via their own authorized, out-of-band
process) — this module never does that itself.

Why "local-only": the work item asked for an honest export/manual gate when
unattended upload is not safely doable in this bounded run — so this module
implements no network sink. `record_delivery()` lets an operator who DID
publish elsewhere feed back an exact external readback hash for local
cross-check; it still performs no I/O beyond the local filesystem.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import semantic_gate

SCHEMA = "AIYE_PUBLICATION_MANIFEST_v0.1"
JOB_ID_RE = re.compile(r"jx-[a-f0-9]{12}")
BAD_QUALITY = {"SUSPECT_EMPTY", "INCOMPLETE", "NO_CODE_DELIVERABLE", "TESTS_FAILED"}

# Defence in depth: even though the fields this module reads are already
# derived/short (job control metadata, not prompt bodies), never let a
# credential-shaped string or a credential-named field reach the manifest.
CREDENTIAL_RE = re.compile(
    r"(?i)(api[_-]?key\s*[:=]|bearer\s+[A-Za-z0-9._-]{8,}|"
    r"AKIA[0-9A-Z]{12,}|sk-[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,})")
CREDENTIAL_KEY_RE = re.compile(r"(?i)(api[_-]?key|secret|token|password|credential|bearer)")

TEST_SUMMARY_RE = re.compile(
    r"(?im)^(?:=+\s*)?(\d+ passed[^\n]{0,80}|\d+ failed[^\n]{0,80}|OK \(\d[^\n]{0,40}|"
    r"FAILED \([^\n]{0,80}|Ran \d+ tests?[^\n]{0,60})")


class PublicationError(ValueError):
    """Refused: the job is unknown, still live, or lacks the evidence to derive a manifest."""


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def job_dir(root: Path, job_id: str) -> Path:
    if not re.fullmatch(r"jx-[a-f0-9]{12}", job_id):
        raise PublicationError("invalid job id")
    return root / "jobs" / job_id


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex[:8] + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _file_digest(path: Path) -> tuple[str, int]:
    if not path.exists():
        return "", 0
    data = path.read_bytes()
    return sha256_bytes(data), len(data)


def _redact_line(line: str) -> str:
    line = line.strip()[:300]
    return "[REDACTED: credential-shaped token]" if CREDENTIAL_RE.search(line) else line


def _test_evidence(stdout_path: Path, stderr_path: Path) -> str:
    """A short, pattern-matched test-runner summary line, or the literal NOT_RUN.

    Never the raw stdout/stderr: only a single matched summary line (already the
    pattern diagnose.py uses for failure evidence), itself redacted if it happens
    to look credential-shaped.
    """
    for path in (stdout_path, stderr_path):
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        m = TEST_SUMMARY_RE.search(text)
        if m:
            return _redact_line(m.group(0))
    return "NOT_RUN"


def _scrub(obj: Any) -> Any:
    """Recursively blank any field whose name or value looks credential-shaped."""
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            if isinstance(v, str) and (CREDENTIAL_KEY_RE.search(k) or CREDENTIAL_RE.search(v)):
                obj[k] = "[REDACTED]"
            else:
                _scrub(v)
    elif isinstance(obj, list):
        for item in obj:
            _scrub(item)
    return obj


def _manifest_id(job_id: str, attempt: int, terminal_status: str, error_class: str,
                 prompt_sha256: str, result_sha256: str, semantic_digest: str = "") -> str:
    """Deterministic: same job state in -> same manifest_id out, across retries of generate()."""
    basis = "|".join([job_id, str(attempt), terminal_status or "", error_class or "",
                      prompt_sha256 or "", result_sha256 or "", semantic_digest or ""])
    return "pm-" + hashlib.sha256(basis.encode()).hexdigest()[:24]


def classify_status(state: Optional[str], diag: Optional[dict[str, Any]], quality: Optional[str],
                    receipt_present: bool, semantic: Optional[dict[str, Any]] = None) -> tuple[str, list[str]]:
    """(publication_status, notes). Never READY for a job that is not terminal and evidenced."""
    if state in ("QUEUED", None):
        return "BLOCKED", ["job has not started; no evidence to publish yet"]
    if state == "RUNNING":
        return "BLOCKED", ["job is still RUNNING; refusing PUBLISH_READY while live (G3 rule)"]
    if not receipt_present:
        return "BLOCKED", [f"job ended {state} but receipt.json is missing; source status incomplete"]
    if state == "CANCELLED":
        return "BLOCKED", ["job was cancelled; no result to publish"]
    diag_class = (diag or {}).get("class")
    if diag_class == "auth":
        return "NEEDS_AUTH", ["provider authentication required; owner re-login needed before this evidence means anything"]
    if state == "TIMED_OUT":
        return "PARTIAL", ["hit the wall-clock limit before finishing; evidence may be partial"]
    if state == "FAILED":
        if diag_class == "no_code_deliverable":
            return "PARTIAL", ["process exit 0 but no git deliverable in the worktree; downstream after= jobs must not run"]
        return "PARTIAL", [f"job FAILED (diagnosis: {diag_class or 'unclassified'})"]
    if state == "INTERRUPTED":
        return "PARTIAL", ["supervisor restarted mid-run; terminal state is ambiguous"]
    # SUCCEEDED
    if quality in BAD_QUALITY:
        return "PARTIAL", [f"quality={quality}: exit 0 did not produce trustworthy evidence"]
    # Successful process exit, hashes and passing unit tests do NOT establish
    # correctness of the answer against the task's acceptance criteria.
    if semantic and semantic.get("status") == "PASS" and semantic.get("independent_verified"):
        return "READY", ["independent criterion review passed; ready for authorized "
                         "publication, but semantic truth and provider delivery are not guaranteed"]
    if semantic and semantic.get("status") == "FAIL" and semantic.get("independent_verified"):
        return "SEMANTIC_REJECTED", ["reviewed artifact fails task acceptance criteria; do not publish"]
    if semantic and semantic.get("status") == "PARTIAL" and semantic.get("independent_verified"):
        return "PARTIAL", ["reviewer marked one or more required criteria unknown"]
    if semantic and semantic.get("status") == "UNVERIFIED":
        return "AWAITING_SEMANTIC_REVIEW", ["unverified or stale semantic review: " + semantic.get("reason", "")]
    return "AWAITING_SEMANTIC_REVIEW", ["exit 0 plus a receipt cannot establish content correctness; "
                                      "separate bound independent semantic review required"]


def load_sources(root: Path, job_id: str) -> dict[str, Any]:
    folder = job_dir(root, job_id)
    status = _read_json(folder / "status.json")
    if status is None:
        raise PublicationError(f"unknown job {job_id}: status.json missing or unreadable")
    spec = _read_json(folder / "spec.json") or {}
    receipt = _read_json(folder / "receipt.json")
    return {"folder": folder, "status": status, "spec": spec, "receipt": receipt}


def generate(root: Path, job_id: str) -> dict[str, Any]:
    """Derive, write and return the sealed manifest for one job. Idempotent: calling it
    again on the same job state produces the same manifest_id and content (only
    `generated_at` and the append-only ledger grow)."""
    src = load_sources(root, job_id)
    folder, status, spec, receipt = src["folder"], src["status"], src["spec"], src["receipt"]
    state = status.get("state")
    diag = (receipt or {}).get("diagnosis")
    quality = (receipt or {}).get("quality")

    stdout_sha, stdout_bytes = _file_digest(folder / "stdout.log")
    stderr_sha, stderr_bytes = _file_digest(folder / "stderr.log")
    launch_sha, launch_bytes = _file_digest(folder / "launch.json")
    git_status_short = (receipt or {}).get("git_status_short") or ""
    result_sha256 = sha256_text("|".join([
        stdout_sha, stderr_sha, (receipt or {}).get("git_head") or "", sha256_text(git_status_short)]))
    prompt_sha256 = spec.get("prompt_sha256") or (receipt or {}).get("prompt_sha256") or ""
    attempt = int(spec.get("attempt") or 1)
    error_class = (diag or {}).get("class") or ""

    repo = spec.get("repo")
    delivery = {
        "git": {
            "state": "NOT_APPLICABLE" if not repo else "NOT_PUSHED",
            "repo": repo, "branch": (receipt or {}).get("git_branch") or status.get("git_branch") or None,
            "push_authorized": False, "merge_authorized": False,
        },
        "drive": {"state": "NOT_CONFIGURED"},
        "verified": False,
    }
    review_path = folder / "semantic_acceptance.json"
    semantic_review = _read_json(review_path)
    source_stdout = (folder / "stdout.log").read_bytes() if (folder / "stdout.log").is_file() else None
    semantic = semantic_gate.assess(root, job_id, result_sha256, spec, semantic_review,
                                    source_stdout=source_stdout)
    semantic_digest = sha256_text(json.dumps(semantic_review, sort_keys=True, ensure_ascii=False)) if semantic_review is not None else ""
    pub_status, notes = classify_status(state, diag, quality, receipt is not None, semantic=semantic)
    manifest_id = _manifest_id(job_id, attempt, state or "", error_class, prompt_sha256, result_sha256,
                               semantic_digest)

    manifest = {
        "schema": SCHEMA,
        "manifest_id": manifest_id,
        "job_id": job_id,
        "attempt_id": f"{job_id}#{attempt}",
        "retry_of": spec.get("retry_of"),
        "generated_at": utc(),
        "terminal_status": state,
        "error_class": error_class or None,
        "diagnosis_explanation": (diag or {}).get("explanation"),
        "agent": spec.get("agent"), "model": spec.get("model") or None,
        "role": spec.get("role"), "ticket": spec.get("ticket"), "client": spec.get("client"),
        "source": {"prompt_sha256": prompt_sha256 or None, "repo": repo, "ref": spec.get("ref")},
        "result": {
            "result_sha256": result_sha256,
            "git_head": (receipt or {}).get("git_head") or None,
            "git_status_short_present": bool(git_status_short),
        },
        "test_evidence": _test_evidence(folder / "stdout.log", folder / "stderr.log"),
        "output_manifest": {
            "stdout_sha256": stdout_sha or None, "stdout_bytes": stdout_bytes,
            "stderr_sha256": stderr_sha or None, "stderr_bytes": stderr_bytes,
            "launch_sha256": launch_sha or None, "launch_bytes": launch_bytes,
            "receipt_present": receipt is not None,
        },
        "delivery": delivery,
        "semantic_acceptance": semantic,
        "publication_status": pub_status,
        "publication_notes": notes,
    }
    _scrub(manifest)
    _write_and_log(root, folder, job_id, manifest)
    return manifest


def _content_hash(manifest: dict[str, Any]) -> str:
    clone = {k: v for k, v in manifest.items() if k != "generated_at"}
    return sha256_text(json.dumps(clone, sort_keys=True, ensure_ascii=False))


def _write_and_log(root: Path, folder: Path, job_id: str, manifest: dict[str, Any]) -> None:
    manifest_path = folder / "publication_manifest.json"
    existing = _read_json(manifest_path)
    changed = existing is None or _content_hash(existing) != _content_hash(manifest)
    _atomic_write(manifest_path, manifest)
    ledger = root / "logs" / "publication_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {"at": utc(), "job_id": job_id, "manifest_id": manifest["manifest_id"],
              "publication_status": manifest["publication_status"], "changed": changed}
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


REQUIRED_DELIVERY_FIELDS = {"channel", "external_ref", "readback_sha256", "verified_by", "verified_at"}


def record_delivery(root: Path, job_id: str, delivery_receipt: dict[str, Any]) -> dict[str, Any]:
    """Cross-check an operator-supplied delivery receipt against the local manifest.

    This performs NO network I/O and sends nothing anywhere: `delivery_receipt` must
    already have been produced by whatever authorized, out-of-band process actually
    published the manifest (e.g. attaching it to a GitHub issue) and read the result
    back. Only an exact `readback_sha256` match against this job's local result_sha256
    upgrades the manifest to PUBLISHED_VERIFIED; a mismatch is reported, never hidden.
    """
    folder = job_dir(root, job_id)
    manifest = _read_json(folder / "publication_manifest.json")
    if manifest is None:
        raise PublicationError(f"no publication manifest for {job_id}; call generate() first")
    missing = REQUIRED_DELIVERY_FIELDS - set(delivery_receipt)
    if missing:
        raise PublicationError("delivery receipt missing fields: " + ", ".join(sorted(missing)))
    channel = delivery_receipt["channel"]
    if channel not in ("git", "drive"):
        raise PublicationError("channel must be git or drive")
    match = delivery_receipt["readback_sha256"] == manifest["result"]["result_sha256"]
    manifest["delivery"][channel] = {
        "state": "SUPPLIED_RECEIPT_MATCH_UNVERIFIED" if match else "MISMATCH",
        "external_ref": str(delivery_receipt["external_ref"])[:500],
        "verified_by": str(delivery_receipt["verified_by"])[:200],
        "verified_at": str(delivery_receipt["verified_at"]),
    }
    if match:
        # This module has no authenticated provider read-back capability.
        # Matching a caller-supplied string is only a claim; it must never be
        # promoted to independently verified publication by local comparison.
        manifest["delivery"]["verified"] = False
        manifest["delivery"][channel]["state"] = "SUPPLIED_RECEIPT_MATCH_UNVERIFIED"
        manifest["publication_status"] = "PARTIAL"
        manifest["publication_notes"].append(
            f"{channel} supplied receipt hash matched locally, but provider-side authenticated readback is NOT VERIFIED")
    else:
        manifest["delivery"]["verified"] = False
        manifest["publication_status"] = "BLOCKED"
        manifest["publication_notes"].append(
            f"{channel} delivery receipt readback_sha256 does not match the local result_sha256: "
            "refusing to claim publication")
    _scrub(manifest)
    _write_and_log(root, folder, job_id, manifest)
    return manifest
