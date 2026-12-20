"""Hub auto-snapshot guard (issue #60): private paths and secrets never enter a snapshot commit.

The hub commits whatever an agent left uncommitted so a follower can start `--after` the job. A blanket `git add -A` once
captured 152 private research receipts (`.replay_acceptance/**`) into a commit. The guard runs on the STAGED set before the
commit: denied paths and files with secret-looking content are unstaged (left untouched in the worktree), and the branch is
marked QUARANTINED_NO_PUSH. Only paths and rule names are reported, never content.
"""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path
from typing import Callable

# Directory names / file globs that must never be snapshotted (research corpora, receipts, local state, credentials).
DENY_DIRS = (".replay_acceptance", ".private", "private", "receipts", "research-receipts", ".secrets", "secrets", ".aws", ".ssh")
DENY_GLOBS = ("*.pem", "*.key", "*.pfx", "*.p12", "id_rsa", "id_ed25519", ".env", ".env.*", "credentials*.json", "token*.json",
              "*.sqlite", "*.db", "case-manifest*.json")
SECRET_PATTERNS = {
    "private-key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "github-token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    "anthropic-key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    "openai-key": re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"),
    "aws-access-key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "bearer-literal": re.compile(r"(?i)\b(?:api[_-]?key|secret|password|token)\b\s*[:=]\s*['\"][A-Za-z0-9_\-/+=]{24,}['\"]"),
}
MAX_SCAN_BYTES = 1_000_000


def denied_rule(path: str) -> str | None:
    p = path.replace("\\", "/").strip("/")
    parts = p.split("/")
    for d in DENY_DIRS:
        if d in parts[:-1]:
            return f"dir:{d}"
    name = parts[-1]
    for g in DENY_GLOBS:
        if fnmatch.fnmatch(name.lower(), g.lower()):
            return f"glob:{g}"
    return None


def secret_rule(workdir: Path, path: str) -> str | None:
    try:
        data = (Path(workdir) / path).read_bytes()[:MAX_SCAN_BYTES]
    except OSError:
        return None
    if b"\0" in data[:4096]:
        return None
    text = data.decode("utf-8", errors="ignore")
    for name, rx in SECRET_PATTERNS.items():
        if rx.search(text):
            return f"secret:{name}"
    return None


def blocked_among(workdir: Path, staged: list[str]) -> dict[str, str]:
    """{path: rule} for staged paths the snapshot must not contain."""
    out: dict[str, str] = {}
    for path in staged:
        rule = denied_rule(path) or secret_rule(workdir, path)
        if rule:
            out[path] = rule
    return out


def apply(workdir: Path, git: Callable[..., str]) -> dict[str, str]:
    """Unstage everything blocked from the current index; return {path: rule}. Files stay in the worktree."""
    staged = [p for p in git(workdir, "diff", "--cached", "--name-only", "-z", raw=True).split("\0") if p]
    blocked = blocked_among(workdir, staged)
    for path in blocked:
        git(workdir, "rm", "--cached", "-q", "-f", "--", path)
    if blocked:
        marker = Path(workdir) / git(workdir, "rev-parse", "--git-dir")
        marker = marker if marker.is_absolute() else Path(workdir) / marker
        (marker / "aiye-quarantine.json").write_text(json.dumps(
            {"status": "QUARANTINED_NO_PUSH", "blocked": blocked, "note": "paths/rules only; contents were never logged"}, indent=1),
            encoding="utf-8")
    return blocked
