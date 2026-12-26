"""GitHub Issues -> existing AIYE executor, without Remote Desktop Commander.

Stage-2 bridge. Separate from the supervisor; stdlib + GitHub CLI (gh) only.
Issue text is untrusted data and is NEVER a command, authentication credential,
authority proof, executable script or permission-bypass request.

Normal mode: python github_issue_bridge.py --config <local-config> --once|--loop
Dry run:     python github_issue_bridge.py --config <local-config> --dry-run --once
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any
from urllib.parse import quote

import executor as ex

CONFIG_SCHEMA = "AIYE_GITHUB_BRIDGE_CONFIG_v1"
REQUEST_SCHEMA = "AIYE_HUB_REQUEST_v1"
JOURNAL_SCHEMA = "AIYE_GITHUB_BRIDGE_JOURNAL_v1"
REQUEST_PREFIX = "AIYE_HUB_REQUEST_V1\n"
LABEL_DEFAULT = "aiye-hub-request"
TERMINAL = ex.TERMINAL
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
REQUEST_ID_RE = re.compile(r"rq-[a-z0-9-]{8,55}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
ACCEPTED_KEYS = frozenset({
    "schema", "request_id", "prompt", "agent", "kind", "mode",
    "repo_key", "ref", "max_seconds", "max_turns", "role", "purpose",
    "ticket", "project_target", "acceptance_criteria",
})


class BridgeBlocked(ValueError):
    """Typed rejection: never export an untrusted exception string to GitHub."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def deterministic_job_id(repository: str, issue_number: int) -> str:
    """One issue, one job; edits and changed request IDs cannot create a second job."""
    return "jx-" + sha256(f"github-issue-v1:{repository.lower()}:{issue_number}")[:12]


def load_config(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
        raise BridgeBlocked("CONFIG_SCHEMA_INVALID")
    repo = raw.get("repository")
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise BridgeBlocked("CONFIG_REPOSITORY_INVALID")
    authors = raw.get("allowed_authors")
    if not isinstance(authors, list) or not authors or any(
        not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", x)
        for x in authors
    ):
        raise BridgeBlocked("CONFIG_AUTHORS_INVALID")
    aliases = raw.get("repo_aliases", {})
    if not isinstance(aliases, dict) or any(
        not isinstance(k, str) or not re.fullmatch(r"[a-z0-9_-]{1,50}", k)
        or not isinstance(v, str) or not v
        for k, v in aliases.items()
    ):
        raise BridgeBlocked("CONFIG_ALIASES_INVALID")
    modes = raw.get("enabled_modes", ["audit"])
    if not isinstance(modes, list) or not modes or any(
        m not in ("audit", "code") for m in modes
    ):
        raise BridgeBlocked("CONFIG_MODES_INVALID")
    approvals = raw.get("code_approvals", {})
    if not isinstance(approvals, dict) or any(
        not re.fullmatch(r"[1-9][0-9]*", str(k))
        or not isinstance(v, str) or not SHA256_RE.fullmatch(v)
        for k, v in approvals.items()
    ):
        raise BridgeBlocked("CONFIG_APPROVALS_INVALID")
    label = raw.get("request_label", LABEL_DEFAULT)
    if not isinstance(label, str) or not re.fullmatch(r"[a-z0-9-]{3,50}", label):
        raise BridgeBlocked("CONFIG_LABEL_INVALID")
    if not isinstance(raw.get("enabled", False), bool):
        raise BridgeBlocked("CONFIG_ENABLED_INVALID")
    for key, default in (("max_new_per_cycle", 2), ("max_pending_jobs", 12)):
        value = raw.get(key, default)
        if type(value) is not int or not 1 <= value <= 100:
            raise BridgeBlocked("CONFIG_BACKPRESSURE_INVALID")
        raw[key] = value
    raw["enabled_modes"] = modes
    raw["request_label"] = label
    raw["allowed_authors"] = [x.casefold() for x in authors]
    raw["repo_aliases"] = aliases
    raw["code_approvals"] = approvals
    return raw


def _check_length(value: Any, maximum: int, name: str, *, mandatory: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (mandatory and not value.strip()):
        raise BridgeBlocked(f"REQUEST_{name}_INVALID")
    return value


def decode_request(issue: dict[str, Any], config: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
    """Validate the entire request before any call to executor or GitHub write."""
    number = issue.get("number")
    if not isinstance(number, int) or number < 1 or issue.get("pull_request"):
        raise BridgeBlocked("ISSUE_TYPE_INVALID")
    author = ((issue.get("user") or {}).get("login") or "").casefold()
    if author not in config["allowed_authors"]:
        raise BridgeBlocked("UNAUTHORIZED_AUTHOR")
    labels = {x.get("name") if isinstance(x, dict) else x for x in issue.get("labels", [])}
    if config["request_label"] not in labels or issue.get("state") != "open":
        raise BridgeBlocked("ISSUE_NOT_ELIGIBLE")
    body = issue.get("body")
    if not isinstance(body, str) or len(body.encode("utf-8")) > 60000:
        raise BridgeBlocked("REQUEST_BODY_INVALID")
    if not body.startswith(REQUEST_PREFIX):
        raise BridgeBlocked("REQUEST_PREFIX_INVALID")
    try:
        req = json.loads(body[len(REQUEST_PREFIX):])
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise BridgeBlocked("REQUEST_JSON_INVALID") from exc
    if not isinstance(req, dict) or set(req) - ACCEPTED_KEYS:
        raise BridgeBlocked("REQUEST_KEYS_INVALID")
    if req.get("schema") != REQUEST_SCHEMA:
        raise BridgeBlocked("REQUEST_SCHEMA_INVALID")
    request_id = _check_length(req.get("request_id"), 58, "ID", mandatory=True)
    if not REQUEST_ID_RE.fullmatch(request_id):
        raise BridgeBlocked("REQUEST_ID_INVALID")
    prompt = _check_length(req.get("prompt"), 20000, "PROMPT", mandatory=True)
    if len(prompt.encode("utf-8")) > 40000:
        raise BridgeBlocked("REQUEST_PROMPT_TOO_LARGE")
    agent = _check_length(req.get("agent", "auto"), 16, "AGENT")
    if agent not in (*ex.PROVIDERS, "auto"):
        raise BridgeBlocked("REQUEST_AGENT_INVALID")
    kind = _check_length(req.get("kind", "unknown"), 32, "KIND")
    if kind not in ex.KINDS:
        raise BridgeBlocked("REQUEST_KIND_INVALID")
    mode = _check_length(req.get("mode", "audit"), 8, "MODE")
    if mode not in config["enabled_modes"]:
        raise BridgeBlocked("UNAUTHORIZED_MODE")
    ref = _check_length(req.get("ref", "HEAD"), 120, "REF")
    role = _check_length(req.get("role", ""), 32, "ROLE")
    purpose = _check_length(req.get("purpose", ""), 240, "PURPOSE")
    ticket = _check_length(req.get("ticket", ""), 80, "TICKET")
    target = _check_length(req.get("project_target", ""), 120, "TARGET")
    secs, turns = req.get("max_seconds", 3600), req.get("max_turns", 8)
    if type(secs) is not int or not 20 <= secs <= 14400:
        raise BridgeBlocked("REQUEST_DURATION_INVALID")
    if type(turns) is not int or not 1 <= turns <= 80:
        raise BridgeBlocked("REQUEST_TURNS_INVALID")
    alias = req.get("repo_key")
    if alias is not None and (not isinstance(alias, str) or alias not in config["repo_aliases"]):
        raise BridgeBlocked("REQUEST_REPOSITORY_NOT_ALLOWLISTED")
    fingerprint = sha256(body)
    if mode == "code":
        if not alias:
            raise BridgeBlocked("CODE_REPOSITORY_REQUIRED")
        if not req.get("acceptance_criteria"):
            raise BridgeBlocked("CODE_ACCEPTANCE_REQUIRED")
        # The user/owner grants a separate, local, exact-body authorization:
        # issue authorship, issue labels, agent-produced text do not grant edits.
        if config["code_approvals"].get(str(number)) != fingerprint:
            raise BridgeBlocked("CODE_NOT_LOCALLY_APPROVED")
    spec = {
        "prompt": prompt, "agent": agent, "kind": kind, "mode": mode,
        "allow_edits": mode == "code", "repo": config["repo_aliases"].get(alias),
        "ref": ref, "max_seconds": secs, "max_turns": turns, "role": role or None,
        "purpose": purpose,
        # The Hub intake requires every outside call to name its work line (ticket_gate).
        # A GitHub issue IS that work line, so an issue without an explicit ticket gets a
        # deterministic per-issue key instead of being refused.
        "ticket": ticket or f"GHUB-{number:04d}",
        "project_target": target or None,
        "acceptance_criteria": req.get("acceptance_criteria"),
        "client": "GITHUB_ISSUE",
        "sensitive": False,
    }
    return spec, request_id, fingerprint


@contextmanager
def exclusive_bridge_lock(path: Path):
    """One consumer owns the *entire tick*: compatible with Windows and POSIX tests."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise BridgeBlocked("ANOTHER_CONSUMER_RUNNING") from exc
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise BridgeBlocked("ANOTHER_CONSUMER_RUNNING") from exc
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


class GitHubCli:
    """GH CLI is the only live network client; it never receives secret values as argv."""

    def __init__(self, repository: str, executable: str | None = None):
        if not REPO_RE.fullmatch(repository):
            raise BridgeBlocked("CONFIG_REPOSITORY_INVALID")
        self.repository = repository
        self.executable = executable or shutil.which("gh")
        if not self.executable:
            raise BridgeBlocked("GH_CLI_NOT_INSTALLED")

    def request(self, method: str, endpoint: str, data: dict[str, Any] | None = None) -> Any:
        if method not in ("GET", "POST") or not endpoint.startswith(
            f"repos/{self.repository}/"
        ):
            raise BridgeBlocked("GITHUB_API_ROUTE_INVALID")
        cmd = [self.executable, "api", "--method", method, endpoint]
        if data is not None:
            cmd += ["--input", "-"]
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}
        try:
            proc = subprocess.run(
                cmd, input=json.dumps(data, ensure_ascii=False) if data is not None else None,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, env=env,
                creationflags=ex.NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BridgeBlocked("GITHUB_TRANSPORT_UNAVAILABLE") from exc
        if proc.returncode != 0:
            # Never expose GitHub error bodies: they may include private request text.
            raise BridgeBlocked("GITHUB_API_FAILED")
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise BridgeBlocked("GITHUB_RESPONSE_INVALID") from exc

    def list_requests(self, label: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page in range(1, 6):
            path = (f"repos/{self.repository}/issues?state=open"
                    f"&labels={quote(label, safe='')}&per_page=100&page={page}")
            rows = self.request("GET", path)
            if not isinstance(rows, list):
                raise BridgeBlocked("GITHUB_RESPONSE_INVALID")
            out.extend(row for row in rows if isinstance(row, dict) and "pull_request" not in row)
            if len(rows) < 100:
                return out
        raise BridgeBlocked("GITHUB_QUEUE_PAGINATION_LIMIT")

    def comments(self, number: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page in range(1, 6):
            rows = self.request(
                "GET", f"repos/{self.repository}/issues/{number}/comments?per_page=100&page={page}"
            )
            if not isinstance(rows, list):
                raise BridgeBlocked("GITHUB_RESPONSE_INVALID")
            out.extend(x for x in rows if isinstance(x, dict))
            if len(rows) < 100:
                return out
        raise BridgeBlocked("GITHUB_COMMENTS_PAGINATION_LIMIT")

    def comment(self, number: int, body: str) -> None:
        self.request("POST", f"repos/{self.repository}/issues/{number}/comments", {"body": body})


def event_marker(issue_number: int, kind: str, fingerprint: str) -> str:
    return f"<!-- AIYE_HUB_EVENT_V1:{issue_number}:{kind}:{fingerprint[:16]} -->"


def event_body(record: dict[str, Any], kind: str, *, terminal: dict[str, Any] | None = None) -> str:
    marker = event_marker(record["issue_number"], kind, record["fingerprint"])
    # Only fixed enums and known job id are emitted. No agent output, prompt, trace,
    # shell command, local paths, environment, secrets or untrusted error message.
    lines = [
        marker,
        f"AIYE HUB **{kind}**",
        f"Request: \`{record['request_id']}\`",
    ]
    if record.get("job_id"):
        lines.append(f"Job: \`{record['job_id']}\`")
    if kind == "RUN_BLOCKED":
        lines.append(f"Reason code: \`{record['block_code']}\`")
    if terminal:
        state = terminal["state"]
        lines.append(f"Process state: \`{state}\`")
        lines.append("Semantic acceptance: **NOT ESTABLISHED** (requires separate evidence/review).")
    lines.append("RDC status/log polling is forbidden; use this issue as the receipt surface.")
    return "\n\n".join(lines)


class Bridge:
    def __init__(self, *, config: dict[str, Any], root: Path, client: Any, dry_run: bool = False):
        self.config = config
        self.root = root
        self.client = client
        self.dry_run = dry_run
        self.journal = root / "github-bridge" / "records"
        self.lock_file = root / "github-bridge" / "consumer.lock"

    def record_path(self, number: int) -> Path:
        return self.journal / f"issue-{number}.json"

    def _read_record(self, number: int) -> dict[str, Any] | None:
        path = self.record_path(number)
        if not path.exists():
            return None
        try:
            obj = ex.json_read(path)
            if obj["schema"] != JOURNAL_SCHEMA or obj["issue_number"] != number:
                raise ValueError("schema/issue mismatch")
            return obj
        except (ValueError, KeyError, OSError, json.JSONDecodeError) as exc:
            raise BridgeBlocked("LOCAL_JOURNAL_CORRUPT") from exc

    def _save(self, rec: dict[str, Any]) -> None:
        ex.json_write(self.record_path(rec["issue_number"]), rec)

    def _publish(self, rec: dict[str, Any], kind: str, terminal: dict[str, Any] | None = None) -> bool:
        if self.dry_run:
            return False
        marker = event_marker(rec["issue_number"], kind, rec["fingerprint"])
        existing = self.client.comments(rec["issue_number"])
        # Crash between remote POST and local ACK? Exact marker prevents duplicate.
        if not any(marker in str(c.get("body") or "") for c in existing):
            self.client.comment(rec["issue_number"], event_body(rec, kind, terminal=terminal))
        rec["last_published"] = kind
        self._save(rec)
        return True

    def _accept(self, issue: dict[str, Any]) -> str:
        number = int(issue["number"])
        prior = self._read_record(number)
        if prior:
            return "already_recorded"
        digest = sha256(str(issue.get("body") or ""))
        job_id = deterministic_job_id(self.config["repository"], number)
        try:
            spec, request_id, digest = decode_request(issue, self.config)
        except BridgeBlocked as exc:
            if self.dry_run:
                return "dry_run_blocked_" + exc.code
            rec = {
                "schema": JOURNAL_SCHEMA, "issue_number": number,
                "request_id": "INVALID", "fingerprint": digest, "job_id": None,
                "state": "BLOCKED", "block_code": exc.code, "created_at": ex.utc(),
            }
            self._save(rec)
            self._publish(rec, "RUN_BLOCKED")
            return "blocked"
        if self.dry_run:
            return "dry_run_authorized"
        rec = {
            "schema": JOURNAL_SCHEMA, "issue_number": number,
            "request_id": request_id, "fingerprint": digest,
            "job_id": job_id, "state": "ACCEPTED", "created_at": ex.utc(),
        }
        # One issue -> one deterministic job folder, even if the process dies between
        # executor.submit() and journal write. Never delete or overwrite an unknown folder.
        folder = ex.job_dir(self.root, job_id)
        if folder.exists():
            saved = folder / "spec.json"
            if not saved.exists():
                raise BridgeBlocked("INCOMPLETE_EXISTING_JOB_MANUAL_RECOVERY")
            old = ex.json_read(saved)
            if old.get("external_request_sha256") != digest:
                raise BridgeBlocked("EXISTING_JOB_DIGEST_CONFLICT")
        else:
            try:
                ex.submit(
                    self.root, spec, external_job_id=job_id,
                    external_request_sha256=digest,
                )
            except (ValueError, RuntimeError) as exc:
                # No arbitrary exception detail crosses the GitHub trust boundary.
                code = "EXECUTOR_PREFLIGHT_OR_VALIDATION_BLOCKED"
                if folder.exists():
                    raise BridgeBlocked("INCOMPLETE_EXISTING_JOB_MANUAL_RECOVERY") from exc
                rec.update(state="BLOCKED", block_code=code, job_id=None)
                self._save(rec)
                self._publish(rec, "RUN_BLOCKED")
                return "blocked"
        self._save(rec)
        # No parallel supervisor: executor.start_daemon() reuses a live supervisor.
        ex.start_daemon(self.root)
        self._publish(rec, "RUN_ACCEPTED")
        return "accepted"

    def _monitor(self, rec: dict[str, Any]) -> str:
        if rec.get("state") == "BLOCKED":
            if rec.get("last_published") != "RUN_BLOCKED":
                self._publish(rec, "RUN_BLOCKED")
            return "blocked"
        if rec.get("state") == "TERMINAL":
            return "terminal"
        if rec.get("last_published") != "RUN_ACCEPTED":
            self._publish(rec, "RUN_ACCEPTED")
        jid = rec["job_id"]
        try:
            st = ex.job_status(self.root, jid)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise BridgeBlocked("LOCAL_JOB_STATE_UNAVAILABLE") from exc
        if st.get("state") not in TERMINAL:
            return "active"
        terminal = {"state": st["state"]}
        kind = "RUN_COMPLETED" if st["state"] == "SUCCEEDED" else "RUN_FAILED"
        # The terminal receipt is deliberately not copied to GitHub.
        self._publish(rec, kind, terminal=terminal)
        rec["state"] = "TERMINAL"
        rec["terminal_state"] = st["state"]
        self._save(rec)
        return "terminal"

    def _pending_count(self) -> int:
        count = 0
        for status in (self.root / "jobs").glob("jx-*/status.json"):
            try:
                state = ex.json_read(status)["state"]
            except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
                raise BridgeBlocked("LOCAL_JOB_STATE_UNAVAILABLE") from exc
            count += int(state not in TERMINAL)
        return count

    def tick(self) -> dict[str, int]:
        if not self.config.get("enabled", False):
            raise BridgeBlocked("CONFIG_DISABLED")
        if self.dry_run:
            issues = self.client.list_requests(self.config["request_label"])
            return {"dry_run": len(issues),
                    "would_accept": sum(self._accept(i) == "dry_run_authorized" for i in issues)}
        with exclusive_bridge_lock(self.lock_file):
            # Retries after a transient GitHub failure are safe because both the
            # executor job ID and remote event markers are deterministic.
            issues = self.client.list_requests(self.config["request_label"])
            out = {"seen": len(issues), "accepted": 0, "blocked": 0,
                   "active": 0, "terminal": 0, "deferred": 0}
            pending = self._pending_count()
            for issue in issues:
                num = issue.get("number")
                if type(num) is not int or num < 1:
                    continue
                if self._read_record(num) is None and (
                    out["accepted"] >= self.config.get("max_new_per_cycle", 2)
                    or pending >= self.config.get("max_pending_jobs", 12)
                ):
                    out["deferred"] += 1
                    continue
                try:
                    result = self._accept(issue)
                except BridgeBlocked:
                    # Exact local corruption/collision is fail-closed and must not
                    # be silently reissued with a new job ID.
                    raise
                if result in out:
                    out[result] += 1
                if result == "accepted":
                    pending += 1
            if self.journal.exists():
                for path in sorted(self.journal.glob("issue-*.json")):
                    match = re.fullmatch(r"issue-([1-9][0-9]*)\.json", path.name)
                    if not match:
                        raise BridgeBlocked("LOCAL_JOURNAL_FILENAME_INVALID")
                    status = self._monitor(self._read_record(int(match.group(1))))
                    out[status] = out.get(status, 0) + 1
            return out


def main() -> None:
    p = argparse.ArgumentParser(description="Zero-RDC GitHub issue bridge for the local executor")
    p.add_argument("--config", type=Path, required=True, help="explicit local config; no GitHub-supplied config")
    p.add_argument("--root", type=Path, default=ex.DEFAULT_ROOT)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="read/validate only, never enqueue or post")
    p.add_argument("--poll-seconds", type=int, default=60)
    args = p.parse_args()
    if not 30 <= args.poll_seconds <= 3600:
        p.error("--poll-seconds must be 30..3600")
    config = load_config(args.config)
    client = GitHubCli(config["repository"])
    bridge = Bridge(config=config, root=args.root, client=client, dry_run=args.dry_run)
    while True:
        try:
            print(json.dumps(bridge.tick(), ensure_ascii=False), flush=True)
        except BridgeBlocked as exc:
            print(json.dumps({"bridge_status": "BLOCKED", "reason_code": exc.code}), flush=True)
            if args.once or exc.code in {
                "CONFIG_DISABLED", "LOCAL_JOURNAL_CORRUPT",
                "INCOMPLETE_EXISTING_JOB_MANUAL_RECOVERY", "EXISTING_JOB_DIGEST_CONFLICT",
                "ANOTHER_CONSUMER_RUNNING",
            }:
                raise SystemExit(2) from None
        if not args.loop:
            return
        if (args.root / "github-bridge" / "stop.request").exists():
            (args.root / "github-bridge" / "stop.request").unlink()
            return
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    main()
