"""Independent acceptance verification for publication manifests.

This module validates provenance and acceptance artifacts; it does NOT infer
semantic truth from exit=0, a hash, a test count, or a model's self-assessment.
A separate review job and scoped, predeclared criteria are required for READY.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

SCHEMA = "AIYE_SEMANTIC_ACCEPTANCE_v0.1"
JOB_ID = re.compile(r"^jx-[0-9a-f]{12}$")
MAX_CRITERIA = 30


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _criteria(spec: dict[str, Any]) -> list[dict[str, Any]] | None:
    given = spec.get("acceptance_criteria")
    if not isinstance(given, list) or not 1 <= len(given) <= MAX_CRITERIA:
        return None
    ids = set()
    for item in given:
        if not isinstance(item, dict):
            return None
        key = item.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key) or key in ids:
            return None
        if not isinstance(item.get("description"), str) or not item["description"].strip():
            return None
        # Only objectively checkable requirements may graduate a CLI result
        # to READY automatically. Subjective review remains separate/held.
        required = item.get("required_output_fragments")
        forbidden = item.get("forbidden_output_fragments", [])
        if not isinstance(required, list) or not (1 <= len(required) <= 8):
            return None
        if not isinstance(forbidden, list) or len(forbidden) > 8:
            return None
        for fragment in required + forbidden:
            if not isinstance(fragment, str) or not (3 <= len(fragment) <= 200):
                return None
        ids.add(key)
    return given


def assess(root: Path, job_id: str, result_sha256: str, spec: dict[str, Any],
           review: dict[str, Any] | None, source_stdout: bytes | None = None) -> dict[str, Any]:
    """Output is provenance verification, not a claim of model infallibility.

    Claim of independence requires another actual aiye-exec REVIEW job whose
    receipt, stdout and task prompt independently bind to this exact result.
    """
    base = {"status": "PENDING", "independent_verified": False,
            "objective_verified": False, "semantic_truth_guaranteed": False, "reviewer_job_id": None,
            "evidence": [], "reason": "independent semantic review missing"}
    if review is None:
        return base
    base["status"] = "UNVERIFIED"
    if review.get("schema") != SCHEMA or review.get("job_id") != job_id:
        base["reason"] = "semantic review schema or job identity mismatch"
        return base
    if review.get("result_sha256") != result_sha256:
        base["reason"] = "semantic review does not match current output hash"
        return base
    required = _criteria(spec)
    if required is None:
        base["reason"] = "no valid predeclared acceptance_criteria in original job spec"
        return base
    # Verify the task's BEFORE-EXECUTION objective checks against actual
    # source output, not the independent reviewer's claims or quotations.
    if source_stdout is None:
        base["reason"] = "source stdout unavailable for objective checks"
        return base
    try:
        artifact = source_stdout.decode("utf-8").casefold()
    except UnicodeDecodeError:
        base["reason"] = "source result is not valid UTF-8"
        return base
    for criterion in required:
        for fragment in criterion["required_output_fragments"]:
            if fragment.casefold() not in artifact:
                base["reason"] = "missing objective result evidence for " + criterion["id"]
                return base
        for fragment in criterion.get("forbidden_output_fragments", []):
            if fragment.casefold() in artifact:
                base["reason"] = "forbidden result content found for " + criterion["id"]
                return base
    base["objective_verified"] = True
    declared = {c["id"] for c in required}
    checks = review.get("checks")
    if not isinstance(checks, list) or len(checks) != len(required):
        base["reason"] = "acceptance checks missing or wrong count"
        return base
    checked = set()
    for item in checks:
        if not isinstance(item, dict):
            base["reason"] = "invalid acceptance check"
            return base
        key, outcome = item.get("id"), item.get("outcome")
        if key not in declared or key in checked or outcome not in {"PASS", "FAIL", "UNKNOWN"}:
            base["reason"] = "acceptance check mismatch or duplicate"
            return base
        ev = item.get("evidence_marker")
        if not isinstance(ev, str) or not 4 <= len(ev) <= 120:
            base["reason"] = "check must cite bounded reviewer evidence marker"
            return base
        checked.add(key)
    if checked != declared or review.get("verdict") not in {"PASS", "FAIL", "PARTIAL"}:
        base["reason"] = "incomplete checks or invalid verdict"
        return base
    reviewer_id = review.get("reviewer_job_id")
    base["reviewer_job_id"] = reviewer_id if isinstance(reviewer_id, str) else None
    if not isinstance(reviewer_id, str) or not JOB_ID.fullmatch(reviewer_id) or reviewer_id == job_id:
        base["reason"] = "reviewer must be a distinct aiye-exec job"
        return base
    reviewer = root / "jobs" / reviewer_id
    rstatus = read_json(reviewer / "status.json")
    rreceipt = read_json(reviewer / "receipt.json")
    rspec = read_json(reviewer / "spec.json")
    if not all((rstatus, rreceipt, rspec)):
        base["reason"] = "reviewer status, spec or receipt not found"
        return base
    if rstatus.get("state") != "SUCCEEDED" or rreceipt.get("state") != "SUCCEEDED" or rreceipt.get("exit_code") != 0:
        base["reason"] = "independent reviewer did not complete successfully"
        return base
    if rspec.get("role") not in {"review", "audit", "acceptance"}:
        base["reason"] = "reviewer job is not a review/audit role"
        return base
    if rspec.get("ticket") != spec.get("ticket"):
        base["reason"] = "reviewer not assigned to source ticket"
        return base
    # Check the reviewer was asked to inspect precisely this result.
    try:
        reviewer_prompt = (reviewer / "prompt.txt").read_text(encoding="utf-8")
        reviewer_output_bytes = (reviewer / "stdout.log").read_bytes()
        reviewer_output = reviewer_output_bytes.decode("utf-8")
    except (OSError, UnicodeError):
        base["reason"] = "reviewer input or output is unreadable"
        return base
    if job_id not in reviewer_prompt or result_sha256 not in reviewer_prompt:
        base["reason"] = "reviewer prompt is not bound to source job and output hash"
        return base
    if review.get("reviewer_stdout_sha256") != sha256(reviewer_output_bytes):
        base["reason"] = "reviewer stdout hash mismatch"
        return base
    if any(c["evidence_marker"] not in reviewer_output for c in checks):
        base["reason"] = "independent reviewer output lacks asserted criterion evidence"
        return base
    base["independent_verified"] = True
    base["evidence"] = sorted(checked)
    outcomes = {c["outcome"] for c in checks}
    verdict = review["verdict"]
    if verdict == "PASS" and outcomes == {"PASS"}:
        base["status"] = "PASS"
        base["reason"] = "independent reviewer and predeclared criterion evidence verified; semantic truth not guaranteed"
    elif verdict == "FAIL" or "FAIL" in outcomes:
        base["status"] = "FAIL"
        base["reason"] = "independent reviewer rejected one or more criteria"
    else:
        base["status"] = "PARTIAL"
        base["reason"] = "independent reviewer identified incomplete or unknown criteria"
    return base
