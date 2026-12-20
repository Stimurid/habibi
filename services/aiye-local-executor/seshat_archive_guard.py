"""SESHAT archive-base admission guard (Hub policy; not OS ACL).

Blocks Hub jobs on C:\\projects\\seshat (and matching remotes/handoffs) whose
resolved base SHA is not the coordinator-authorized integration pin, unless an
explicit owner integration-bypass lane applies. Read-only audit is allowed only
at the same approved SHA — archive SHAs stay refused.

Mutating (coding) jobs are fail-closed even on the approved pin: an approved
SHA alone never authorizes writes. Mutate requires SESHAT-ONE-TRUNK-* (on-pin)
or the integration-bypass ticket family (off-pin) AND a Hub-root admission that
the caller cannot forge — either an exact ticket/token entry in
``mutate_admissions`` or a ``job_id`` in ``allowed_mutate_job_ids`` inside
``<hub-root>/seshat_admission.json``. User-supplied ``owner_approved``,
``project_target``, or ticket prefix alone never suffice.

Limitation: ``submit()`` mints ``job_id`` after this check, so fresh submits
cannot use ``allowed_mutate_job_ids``; they need a pre-minted
``mutate_admissions`` grant (exact ticket and/or token). Job-id allowlisting
covers schedule/execute/resume of already-queued jobs. Until Hub-root policy
carries such a grant, SESHAT coding stays refused.

No per-process environment kill switch; only protected Hub-root policy controls enablement.
State file: <hub-root>/seshat_admission.json (see seshat_admission.example.json).

This module alone does not enforce anything until wired into executor.py and
deployed on the live Hub supervisor checkout with passing tests there.
"""
from __future__ import annotations

import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

FILE = "seshat_admission.json"
ENV_GUARD = "AIYE_SESHAT_ARCHIVE_GUARD"
ENV_COMMIT = "AIYE_SESHAT_INTEGRATION_COMMIT"
ENV_TRUSTED = "AIYE_SESHAT_TRUSTED_SHAS"
REFUSAL_PREFIX = "SESHAT_ARCHIVE_REFUSED: "
MUTATE_ADMISSION_FIELD = "seshat_mutate_admission"

# PR #102 integration pin (audit jx-5afe2ecdfce2 / owner dispatch).
DEFAULT_INTEGRATION_COMMIT = "8b0b16a9155c8b39b492f03a178a4cd51273d404"
DEFAULT_INTEGRATION_REF = "origin/integration/seshat-unified-m18-20261024"
DEFAULT_CANONICAL_REPO = r"C:\projects\seshat"
DEFAULT_ORIGIN_SUBSTRINGS = (
    "github.com/OWNER/SESHAT",
    "OWNER/SESHAT",
)
DEFAULT_ARCHIVE_PREFIXES = (
    r"C:\AI\llm\aiye-executor\handoffs\SESHAT-",
)
# Coordinator-authorized coding tickets pinned to the integration SHA.
AUTHORIZED_TRUNK_PREFIXES = ("SESHAT-ONE-TRUNK-",)
# Mutating work off the pin requires this ticket family + owner_approved + role
# AND Hub-root mutate admission (owner_approved alone never opens the lane).
INTEGRATION_BYPASS_PREFIXES = ("SESHAT-INTEGRATION-",)
CODING_ROLES = frozenset({"implement", "fix"})
IMPLICIT_BASE_SOURCES = frozenset({
    "configured_default", "env_default", "local_default_branch",
    "fallback_head", "legacy_default_branch",
})

DEFAULT_POLICY: dict[str, Any] = {
    "enabled": True,
    "canonical_repo": DEFAULT_CANONICAL_REPO,
    "origin_url_substrings": list(DEFAULT_ORIGIN_SUBSTRINGS),
    "integration_commit": DEFAULT_INTEGRATION_COMMIT,
    "trusted_integration_shas": [DEFAULT_INTEGRATION_COMMIT],
    "integration_ref": DEFAULT_INTEGRATION_REF,
    "forbid_default_base_without_explicit_ref": True,
    "archive_path_prefixes": list(DEFAULT_ARCHIVE_PREFIXES),
    "authorized_ticket_prefixes": list(AUTHORIZED_TRUNK_PREFIXES),
    "integration_bypass_ticket_prefixes": list(INTEGRATION_BYPASS_PREFIXES),
    # Hub-root only. Empty => all SESHAT coding fail-closed.
    "allowed_mutate_job_ids": [],
    "mutate_admissions": [],
}


def _norm_path(value: str | Path) -> str:
    return str(Path(str(value)).expanduser()).replace("/", "\\").rstrip("\\").lower()


def load_policy(root: Path | None = None) -> dict[str, Any]:
    """Hub-state policy with baked-in defaults; env overrides for drills/rollback."""
    policy = dict(DEFAULT_POLICY)
    policy["origin_url_substrings"] = list(DEFAULT_POLICY["origin_url_substrings"])
    policy["trusted_integration_shas"] = list(DEFAULT_POLICY["trusted_integration_shas"])
    policy["archive_path_prefixes"] = list(DEFAULT_POLICY["archive_path_prefixes"])
    policy["authorized_ticket_prefixes"] = list(DEFAULT_POLICY["authorized_ticket_prefixes"])
    policy["integration_bypass_ticket_prefixes"] = list(
        DEFAULT_POLICY["integration_bypass_ticket_prefixes"])
    policy["allowed_mutate_job_ids"] = list(DEFAULT_POLICY["allowed_mutate_job_ids"])
    policy["mutate_admissions"] = list(DEFAULT_POLICY["mutate_admissions"])
    if root is not None:
        path = Path(root) / FILE
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raw = None
        # No trusted fallback to an old PR tip if Hub policy is absent/corrupt.
        # A supervisor must never revive archived refs after config loss.
        if not isinstance(raw, dict):
            policy["integration_commit"] = ""
            policy["trusted_integration_shas"] = []
        if isinstance(raw, dict):
            for key, value in raw.items():
                if key in policy or key in ("enabled", "forbid_default_base_without_explicit_ref",
                                            "canonical_repo", "integration_commit", "integration_ref"):
                    policy[key] = value
            for list_key in ("origin_url_substrings", "trusted_integration_shas",
                             "archive_path_prefixes", "authorized_ticket_prefixes",
                             "integration_bypass_ticket_prefixes",
                             "allowed_mutate_job_ids"):
                if list_key in raw and isinstance(raw[list_key], list):
                    policy[list_key] = [str(x) for x in raw[list_key] if str(x).strip()]
            if "mutate_admissions" in raw and isinstance(raw["mutate_admissions"], list):
                cleaned: list[Any] = []
                for item in raw["mutate_admissions"]:
                    if isinstance(item, str) and item.strip():
                        cleaned.append(item.strip())
                    elif isinstance(item, dict):
                        cleaned.append(dict(item))
                policy["mutate_admissions"] = cleaned
    # Protected Hub root policy is authoritative; process environment cannot
    # disable archive guard or add retired SHA pins.

    return policy


def write_policy(root: Path, policy: dict[str, Any]) -> dict[str, Any]:
    """Atomic write of Hub-state admission policy (same pattern as block.set_blocked)."""
    rec = {**DEFAULT_POLICY, **policy}
    tmp = Path(root) / (FILE + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(Path(root) / FILE)
    return rec


def mint_mutate_admission(
    root: Path,
    *,
    ticket: str,
    admission_id: str | None = None,
    job_id: str | None = None,
    base_sha: str | None = None,
    require_token: bool = True,
) -> dict[str, Any]:
    """Coordinator/Hub-only: append one mutate admission to Hub-root policy.

    Callers cannot forge this by putting fields on the job request; the grant
    must exist in ``seshat_admission.json`` under the Hub root.
    """
    ticket_s = str(ticket or "").strip()
    if not ticket_s:
        raise ValueError("mint_mutate_admission requires a non-empty ticket")
    pol = load_policy(root)
    pin = (base_sha or str(pol.get("integration_commit") or "")).lower()
    if not sha_approved(pin, pol):
        raise ValueError("admission must bind current exact approved SESHAT SHA")
    admissions = list(pol.get("mutate_admissions") or [])
    adm: dict[str, Any] = {
        "id": (admission_id or f"adm-{uuid.uuid4().hex}").strip(),
        "ticket": ticket_s,
        "base_sha": pin,
        "require_token": True,
    }
    if job_id:
        adm["job_id"] = str(job_id).strip()
    if require_token:
        adm["require_token"] = True
    admissions.append(adm)
    pol["mutate_admissions"] = admissions
    write_policy(root, pol)
    return adm


def allow_mutate_job(root: Path, job_id: str) -> list[str]:
    """Coordinator/Hub-only: add a job_id to the Hub-root mutate allowlist."""
    jid = str(job_id or "").strip()
    if not jid:
        raise ValueError("allow_mutate_job requires a non-empty job_id")
    pol = load_policy(root)
    allowed = [str(x).strip() for x in (pol.get("allowed_mutate_job_ids") or []) if str(x).strip()]
    if jid not in allowed:
        allowed.append(jid)
    pol["allowed_mutate_job_ids"] = allowed
    write_policy(root, pol)
    return allowed


def guard_enabled(root: Path | None = None, policy: dict[str, Any] | None = None) -> bool:
    pol = policy if policy is not None else load_policy(root)
    return bool(pol.get("enabled", True))


_ORIGIN_CACHE: dict[str, tuple[float, str]] = {}
ORIGIN_CACHE_SECONDS = 600.0


def _origin_url(repo: Path) -> str:
    """Cached for 10 min per repo: the dispatch loop evaluates every queued job on every pass and this spawned a `git` process each time
    (supervisor main thread profile 2026-11-24, 7 queued jobs starved dispatch and the heartbeat)."""
    import time as _time
    key = str(repo)
    hit = _ORIGIN_CACHE.get(key)
    if hit and _time.monotonic() - hit[0] < ORIGIN_CACHE_SECONDS:
        return hit[1]
    url = _origin_url_uncached(repo)
    _ORIGIN_CACHE[key] = (_time.monotonic(), url)
    return url


def _origin_url_uncached(repo: Path) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            check=False, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    return (completed.stdout or "").strip()


def applies(spec: dict[str, Any], *, root: Path | None = None,
            policy: dict[str, Any] | None = None) -> bool:
    """True when this job targets the SESHAT repository identity (path/remote/prefix)."""
    repo = spec.get("repo")
    if not repo:
        return False
    pol = policy if policy is not None else load_policy(root)
    path = Path(str(repo))
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    canon = str(pol.get("canonical_repo") or "").strip()
    resolved_norm = _norm_path(resolved)
    canonical_norm = _norm_path(canon) if canon else ""
    if canonical_norm and (
        resolved_norm == canonical_norm
        or resolved_norm.startswith(canonical_norm + "\\")
    ):
        return True
    if resolved_norm.startswith(_norm_path(r"C:\projects\seshat-")):
        return True
    for prefix in pol.get("archive_path_prefixes") or []:
        pref = str(prefix or "").strip()
        if pref and _norm_path(resolved).startswith(_norm_path(pref).rstrip("\\")):
            return True
    # Name heuristic for throwaway / sibling checkouts under projects\seshat.
    if resolved.name.lower() == "seshat":
        return True
    url = _origin_url(resolved if resolved.exists() else path)
    url_l = url.lower().replace("\\", "/")
    for needle in pol.get("origin_url_substrings") or []:
        if needle and needle.lower().replace("\\", "/") in url_l:
            return True
    return False


def _ticket(spec: dict[str, Any]) -> str:
    return str(spec.get("ticket") or "").strip()


def _ticket_matches(ticket: str, prefixes: list[str] | tuple[str, ...]) -> bool:
    t = (ticket or "").upper()
    return any(t.startswith(str(p).upper()) for p in prefixes if p)


def approved_shas(policy: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in [policy.get("integration_commit"), *(policy.get("trusted_integration_shas") or [])]:
        s = str(item or "").strip().lower()
        if s and s not in out:
            out.append(s)
    return out


def sha_approved(sha: str | None, policy: dict[str, Any]) -> bool:
    """Only exact, full 40-hex SHA pins can authorize access."""
    candidate = str(sha or "").strip().lower()
    return bool(re.fullmatch(r"[0-9a-f]{40}", candidate)) and candidate in approved_shas(policy)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def effective_base_sha(spec: dict[str, Any], *, root: Path | None = None) -> str:
    """Resolved base used for archive admission (spec pin, then @after predecessor)."""
    for key in ("base_sha", "ref_sha"):
        value = str(spec.get(key) or "").strip()
        if value:
            return value
    ref = str(spec.get("ref") or "").strip()
    if re.fullmatch(r"[0-9a-f]{7,40}", ref, flags=re.IGNORECASE):
        return ref
    if root is None:
        return ""
    after = str(spec.get("after") or "").strip()
    if not after:
        return ""
    folder = Path(root) / "jobs" / after
    receipt = _read_json(folder / "receipt.json")
    for key in ("git_head", "base_sha"):
        value = str(receipt.get(key) or "").strip()
        if value:
            return value
    evidence = receipt.get("git_evidence") if isinstance(receipt.get("git_evidence"), dict) else {}
    for key in ("head", "base_sha", "committed_head"):
        value = str(evidence.get(key) or "").strip()
        if value:
            return value
    parent = _read_json(folder / "spec.json")
    for key in ("base_sha", "ref_sha"):
        value = str(parent.get(key) or "").strip()
        if value:
            return value
    return ""


def integration_bypass(spec: dict[str, Any], policy: dict[str, Any]) -> bool:
    """Off-pin ticket+role signal. Not sufficient alone — needs Hub mutate admission."""
    if not str(spec.get("owner_approved") or "").strip():
        return False
    role = str(spec.get("role") or "").strip().lower()
    if role not in CODING_ROLES:
        return False
    prefixes = policy.get("integration_bypass_ticket_prefixes") or INTEGRATION_BYPASS_PREFIXES
    return _ticket_matches(_ticket(spec), prefixes)


def trunk_ticket_ok(spec: dict[str, Any], policy: dict[str, Any]) -> bool:
    prefixes = policy.get("authorized_ticket_prefixes") or AUTHORIZED_TRUNK_PREFIXES
    return _ticket_matches(_ticket(spec), prefixes)


def hub_mutate_authorized(spec: dict[str, Any], policy: dict[str, Any]) -> bool:
    """Protected Hub-root grant must match exact ticket, token and base SHA."""
    job_id = str(spec.get("job_id") or "").strip()
    ticket = _ticket(spec)
    sha = effective_base_sha(spec).lower()
    if not ticket or not sha_approved(sha, policy):
        return False
    allowed_ids = {str(x).strip() for x in (policy.get("allowed_mutate_job_ids") or []) if str(x).strip()}
    if job_id and job_id in allowed_ids:
        return True
    token = str(spec.get(MUTATE_ADMISSION_FIELD) or "").strip()
    if not token:
        return False
    for adm in policy.get("mutate_admissions") or []:
        if not isinstance(adm, dict):
            continue
        adm_id = str(adm.get("id") or adm.get("token") or "").strip()
        adm_ticket = str(adm.get("ticket") or "").strip()
        adm_sha = str(adm.get("base_sha") or "").strip().lower()
        if (adm_id and token == adm_id
                and adm_ticket.upper() == ticket.upper()
                and adm_sha == sha):
            return True
    return False


def _mutate_refusal(spec: dict[str, Any], policy: dict[str, Any], *, on_pin: bool) -> str:
    need = (
        "ticket SESHAT-ONE-TRUNK-* AND Hub-root mutate admission"
        if on_pin
        else "SESHAT-INTEGRATION-* + owner_approved coding role AND Hub-root mutate admission"
    )
    return (
        f"SESHAT coding job refused: approved SHA / caller fields alone never authorize "
        f"mutate; require {need} recorded in Hub-root {FILE} "
        f"(allowed_mutate_job_ids or mutate_admissions). "
        f"User-supplied owner_approved/project_target/ticket cannot self-attest. "
        f"Limitation: submit runs before job_id mint, so fresh coding needs a pre-minted "
        f"mutate_admissions grant; job-id allowlisting covers schedule/execute only "
        f"(ticket={_ticket(spec) or '-'}, job_id={spec.get('job_id') or '-'}, "
        f"project_target={spec.get('project_target') or '-'}, "
        f"hub_admission={hub_mutate_authorized(spec, policy)})"
    )


def _is_coding(spec: dict[str, Any]) -> bool:
    role = str(spec.get("role") or "").strip().lower()
    kind = str(spec.get("kind") or "").strip().lower()
    mode = str(spec.get("mode") or "").strip().lower()
    edits = bool(spec.get("edits_source") or spec.get("allow_edits"))
    if role in ("review", "analyze", "plan"):
        return edits
    if role in CODING_ROLES:
        return True
    return mode == "code" or kind in ("code",)


def _implicit_default_base(spec: dict[str, Any], policy: dict[str, Any]) -> bool:
    if not policy.get("forbid_default_base_without_explicit_ref", True):
        return False
    source = str(spec.get("base_ref_source") or "").strip()
    if source in IMPLICIT_BASE_SOURCES:
        return True
    # Omitted / HEAD-as-default without an explicit named integration pin.
    if source == "" and str(spec.get("ref") or "") in ("", "HEAD") and not spec.get("ref_sha"):
        # @after resolves through predecessor identity, not default base.
        return str(spec.get("ref") or "") != "@after" and not spec.get("after")
    return False


def _refusal(message: str) -> ValueError:
    return ValueError(REFUSAL_PREFIX + message)


def evaluate(spec: dict[str, Any], *, root: Path | None = None,
             policy: dict[str, Any] | None = None) -> str | None:
    """Fail closed at submit, scheduler and execute for old SESHAT Git refs."""
    pol = policy if policy is not None else load_policy(root)
    if not guard_enabled(root, pol) or not applies(spec, root=root, policy=pol):
        return None
    if _implicit_default_base(spec, pol):
        return (f"SESHAT jobs require explicit --ref and --ref-sha; implicit default "
                f"(source={spec.get('base_ref_source')!r}, ref={spec.get('ref')!r}) "
                "is refused")
    sha = effective_base_sha(spec, root=root)
    if not sha_approved(sha, pol):
        return (f"SESHAT base SHA {sha[:12] or '-'} is not the exact current "
                f"integration SHA {str(pol.get('integration_commit') or '')[:12]}; "
                "retired branches, historical commits, main fallback, "
                "off-pin bypass tickets and partial SHAs are refused")
    if not _is_coding(spec):
        return None
    if trunk_ticket_ok(spec, pol) and hub_mutate_authorized(spec, pol):
        return None
    return _mutate_refusal(spec, pol, on_pin=True)


def check_submit(clean: dict[str, Any], *, root: Path | None = None) -> None:
    """Submit-time refusal. Raises ValueError with SESHAT_ARCHIVE_REFUSED prefix."""
    message = evaluate(clean, root=root)
    if message:
        raise _refusal(message)


def check_launch(spec: dict[str, Any], *, root: Path | None = None) -> None:
    """Schedule/execute refusal; re-reads effective SHA (status-independent)."""
    message = evaluate(spec, root=root)
    if message:
        raise _refusal(message)


def launch_refusal(spec: dict[str, Any], *, root: Path | None = None) -> str | None:
    """Scheduler helper: full refusal string, or None when launch may proceed."""
    message = evaluate(spec, root=root)
    return (REFUSAL_PREFIX + message) if message else None


def guard_check(spec: dict[str, Any], *, root: Path | None = None) -> dict[str, Any]:
    """Read-only admission preview for callers (``aiye-exec guard-check``).

    Runs the very same ``evaluate`` used at submit/schedule/execute, so the
    answer cannot drift from enforcement, but it writes nothing, mints nothing
    and does not list the trusted-SHA set: it reveals only the current
    integration pin (needed to pin a call) and whether *this* SHA is approved.
    A positive answer is advisory: the real submit re-evaluates, and a
    mutating (coding) job still needs a Hub-root mutate admission.
    """
    pol = load_policy(root)
    enabled = guard_enabled(root, pol)
    is_seshat = applies(spec, root=root, policy=pol)
    sha = effective_base_sha(spec, root=root)
    message = evaluate(spec, root=root, policy=pol)
    if not enabled or not is_seshat:
        verdict = "NOT_APPLICABLE"
    else:
        verdict = "REFUSED" if message else "ADMITTED"
    return {
        "verdict": verdict,
        "guard_enabled": enabled,
        "targets_seshat": is_seshat,
        "coding_job": _is_coding(spec),
        "base_sha": sha,
        "sha_approved": sha_approved(sha, pol),
        "integration_commit": str(pol.get("integration_commit") or ""),
        "refusal": (REFUSAL_PREFIX + message) if message else None,
        "note": "read-only preview; submit re-evaluates; no state written",
    }
