"""Fail-closed branch lease manager for the AIYE/Habibi executor.

The durable database lives below the Hub runtime root, never in Git.  This
module deliberately uses the Python standard library only so the manager can
start even when the Hub's optional dependencies are unavailable.

Creating and updating leased work branches is a normal manager operation.
Unknown state is retained and surfaced; it is never cleaned automatically.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator


SCHEMA_VERSION = 2
MAX_ACTIVE_WORK_ORDERS = 3
MAX_ACTIVE_REPO_LEASES = 3
DEFAULT_LEASE_HOURS = 24
WORK_ID_RE = re.compile(r"^W-\d{8}-\d{4}$")
BRANCH_RE = re.compile(r"^work/(W-\d{8}-\d{4})$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SAFE_IDENTITY_RE = re.compile(r"^[A-Za-z0-9_.@:+/-]{1,160}$")
SECRET_NAME_RE = re.compile(
    r"(^|/)(?:\.env(?:\..*)?|id_(?:rsa|dsa|ecdsa|ed25519)(?:\..*)?|"
    r"(?:credentials?|secrets?|tokens?|cookies?)(?:\.(?:json|txt|ya?ml|pem))?|"
    r".*private[-_]?key.*)$",
    re.IGNORECASE,
)

ACTIVE_WORK_STATUSES = {
    "APPROVED", "ALLOCATING", "ALLOCATED", "RUNNING", "READY_FOR_REVIEW",
    "PR_OPEN", "CHECKS_PASSED", "OWNER_REVIEW", "MERGED", "ARCHIVING",
    "BLOCKED_EXTERNAL", "WAITING_OWNER", "EXPIRED_HOLD", "UNKNOWN_REQUIRES_OWNER",
}
ACTIVE_LEASE_STATUSES = {
    "ALLOCATING", "ALLOCATED", "RUNNING", "READY_FOR_REVIEW", "PR_OPEN",
    "CHECKS_PASSED", "OWNER_REVIEW", "MERGED", "ARCHIVING", "BLOCKED_EXTERNAL",
    "WAITING_OWNER", "EXPIRED_HOLD", "UNKNOWN_REQUIRES_OWNER",
}
# Held leases stay visible for reconciliation and recovery.
SLOT_WORK_STATUSES = ACTIVE_WORK_STATUSES - {"EXPIRED_HOLD"}
SLOT_LEASE_STATUSES = ACTIVE_LEASE_STATUSES - {"EXPIRED_HOLD"}
CLOSABLE_WORK_STATUSES = {"MERGED", "CANCELLED_ARCHIVED", "REJECTED", "ARCHIVING"}

POLICY_MODES = {"enforce", "observe", "hold"}
EXCEPTION_CAPABILITIES = {
    "legacy_hub_write",
    "unmanaged_repository",
}
PLANNED_EXCEPTION_CAPABILITIES = {
    "legacy_default_branch",
    "existing_legacy_branch",
    "extra_work_order_slot",
    "extra_repo_lease_slot",
    "path_scope_expand",
    "lease_extension",
    "agent_push_work_branch",
}
# These are deliberately absent from EXCEPTION_CAPABILITIES.  Keep the list in
# receipts/docs so a caller gets a precise answer instead of a generic refusal.
NON_WAIVABLE_RULES = {
    "direct_default_branch_push",
    "force_push",
    "delete_default_branch",
    "bypass_required_checks",
    "bypass_owner_review",
    "disable_ruleset",
    "skip_archive_restore_proof",
    "move_or_delete_tag",
    "share_credentials",
    "destructive_unknown_cleanup",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None = None) -> str:
    return (value or utc_now()).astimezone(timezone.utc).isoformat(timespec="seconds")


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class BranchManagerError(RuntimeError):
    def __init__(self, code: str, detail: str, **context: Any):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.context = context

    def receipt(self) -> dict[str, Any]:
        return {"ok": False, "error_code": self.code, "detail": self.detail, **self.context}


@dataclass(frozen=True)
class Repository:
    name: str
    slug: str
    path: Path
    required_checks: tuple[str, ...]
    default_branch: str
    policy_mode: str
    canonical_state: str


def load_repositories(path: Path) -> dict[str, Repository]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise BranchManagerError("REPOSITORY_REGISTRY_UNAVAILABLE", f"cannot read {path}: {exc}") from exc
    rows = raw.get("repositories") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        raise BranchManagerError("REPOSITORY_REGISTRY_INVALID", "repositories must be a non-empty array")
    found: dict[str, Repository] = {}
    for row in rows:
        try:
            repo = Repository(
                name=str(row["name"]), slug=str(row["slug"]), path=Path(str(row["path"])),
                required_checks=tuple(str(x) for x in row.get("required_checks") or []),
                default_branch=str(row.get("default_branch") or "main"),
                policy_mode=str(row.get("policy_mode") or "enforce"),
                canonical_state=str(row.get("canonical_state") or "canonical"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BranchManagerError("REPOSITORY_REGISTRY_INVALID", f"bad repository entry: {row!r}") from exc
        if repo.name in found or not re.fullmatch(r"[a-z0-9-]+", repo.name):
            raise BranchManagerError("REPOSITORY_REGISTRY_INVALID", f"duplicate/invalid name: {repo.name}")
        if not re.fullmatch(r"[^/]+/[^/]+", repo.slug):
            raise BranchManagerError("REPOSITORY_REGISTRY_INVALID", f"invalid slug: {repo.slug}")
        if repo.policy_mode not in POLICY_MODES:
            raise BranchManagerError("REPOSITORY_REGISTRY_INVALID", f"invalid policy_mode: {repo.policy_mode}")
        found[repo.name] = repo
    return found


class Git:
    def __init__(self, timeout: int = 120):
        self.timeout = timeout

    def run(self, repo: Path, *args: str, check: bool = True, binary: bool = False) -> subprocess.CompletedProcess:
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
                capture_output=True, text=not binary, encoding=None if binary else "utf-8",
                errors=None if binary else "replace", timeout=self.timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BranchManagerError("GIT_UNAVAILABLE", f"git {' '.join(args)}: {exc}") from exc
        if check and completed.returncode != 0:
            stderr = completed.stderr if isinstance(completed.stderr, str) else completed.stderr.decode("utf-8", "replace")
            raise BranchManagerError("GIT_FAILED", f"git {' '.join(args)} failed: {stderr[-1200:]}")
        return completed

    def text(self, repo: Path, *args: str) -> str:
        return str(self.run(repo, *args).stdout).strip()


class GitHub:
    """Small REST client. The short-lived installation token is injected, never stored."""

    def __init__(self, token: str | None = None, api: str = "https://api.github.com"):
        self.token = token or os.environ.get("BRANCH_MANAGER_GITHUB_TOKEN", "")
        self.api = api.rstrip("/")
        if not self.token:
            raise BranchManagerError("GITHUB_TOKEN_UNAVAILABLE", "short-lived manager installation token is unavailable")

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = canonical_json(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.api + path, data=data, method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2026-03-10",
                "Content-Type": "application/json",
                "User-Agent": "habibi-branch-manager/1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[-1600:]
            raise BranchManagerError("GITHUB_API_FAILED", f"{method} {path}: HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BranchManagerError("GITHUB_UNAVAILABLE", f"{method} {path}: {exc}") from exc
        return json.loads(payload) if payload else None


class BranchManager:
    def __init__(
        self,
        runtime_root: Path,
        repositories_file: Path,
        *,
        git: Git | None = None,
    ):
        self.runtime_root = runtime_root
        self.repositories_file = repositories_file
        self.repositories = load_repositories(repositories_file)
        self.github_inventory_file = repositories_file.with_name("branch_manager_github_inventory.json")
        self.db_path = runtime_root / "branch-manager.sqlite3"
        self.worktrees_root = runtime_root / "worktrees"
        self.hooks_root = runtime_root / "hooks"
        self.archives_root = runtime_root / "archives"
        self.git = git or Git()
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _init_db(self) -> None:
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS work_orders(
                  work_id TEXT PRIMARY KEY, requester TEXT NOT NULL, assigned_agent TEXT NOT NULL,
                  purpose TEXT NOT NULL, path_scope_json TEXT NOT NULL, acceptance_tests_json TEXT NOT NULL,
                  priority TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL, expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_order_repositories(
                  work_id TEXT NOT NULL REFERENCES work_orders(work_id), repository TEXT NOT NULL,
                  PRIMARY KEY(work_id, repository)
                );
                CREATE TABLE IF NOT EXISTS repo_leases(
                  lease_id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES work_orders(work_id),
                  repository TEXT NOT NULL, base_ref TEXT NOT NULL, base_sha TEXT NOT NULL,
                  branch_ref TEXT NOT NULL, worktree_path TEXT NOT NULL, current_head_sha TEXT NOT NULL,
                  agent_identity TEXT NOT NULL, lease_token_hash TEXT NOT NULL, expires_at TEXT NOT NULL,
                  status TEXT NOT NULL, UNIQUE(work_id, repository), UNIQUE(repository, branch_ref)
                );
                CREATE TABLE IF NOT EXISTS pull_requests(
                  repository TEXT NOT NULL, pr_number INTEGER NOT NULL, lease_id TEXT NOT NULL REFERENCES repo_leases(lease_id),
                  head_sha TEXT NOT NULL, base_sha TEXT NOT NULL, work_id TEXT NOT NULL, review_state TEXT NOT NULL,
                  check_receipts_json TEXT NOT NULL, merge_sha TEXT NOT NULL, url TEXT NOT NULL,
                  PRIMARY KEY(repository, pr_number), UNIQUE(lease_id)
                );
                CREATE TABLE IF NOT EXISTS archives(
                  archive_id TEXT PRIMARY KEY, lease_id TEXT NOT NULL REFERENCES repo_leases(lease_id),
                  source_refs_json TEXT NOT NULL, dirty_manifest_json TEXT NOT NULL, bundle_path TEXT NOT NULL,
                  bundle_hash TEXT NOT NULL, restore_test_json TEXT NOT NULL, disposition TEXT NOT NULL,
                  created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events(
                  sequence INTEGER PRIMARY KEY AUTOINCREMENT, utc_timestamp TEXT NOT NULL, actor TEXT NOT NULL,
                  repository TEXT NOT NULL, work_id TEXT NOT NULL, lease_id TEXT NOT NULL,
                  event_type TEXT NOT NULL, payload_json TEXT NOT NULL, previous_event_hash TEXT NOT NULL,
                  event_hash TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS emergency_overrides(
                  override_id TEXT PRIMARY KEY, actor TEXT NOT NULL, reason TEXT NOT NULL,
                  work_id TEXT NOT NULL, lease_id TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS exception_requests(
                  exception_id TEXT PRIMARY KEY, requested_by TEXT NOT NULL, repository TEXT NOT NULL,
                  capabilities_json TEXT NOT NULL, reason TEXT NOT NULL, work_id TEXT NOT NULL,
                  ticket TEXT NOT NULL, branch_ref TEXT NOT NULL, paths_json TEXT NOT NULL,
                  requested_at TEXT NOT NULL, requested_expires_at TEXT NOT NULL, status TEXT NOT NULL,
                  decided_by TEXT NOT NULL, decision_reason TEXT NOT NULL,
                  granted_capabilities_json TEXT NOT NULL, decided_at TEXT NOT NULL,
                  expires_at TEXT NOT NULL, max_uses INTEGER NOT NULL, uses INTEGER NOT NULL,
                  last_used_at TEXT NOT NULL
                );
                """
            )
            connection.execute(
                "INSERT INTO metadata(key,value) VALUES('schema_version',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def _event(
        self, connection: sqlite3.Connection, event_type: str, *, actor: str,
        repository: str = "", work_id: str = "", lease_id: str = "", payload: dict[str, Any] | None = None,
    ) -> str:
        row = connection.execute("SELECT event_hash FROM events ORDER BY sequence DESC LIMIT 1").fetchone()
        previous = str(row["event_hash"]) if row else "0" * 64
        stamp = iso()
        event = {
            "utc_timestamp": stamp, "actor": actor, "repository": repository,
            "work_id": work_id, "lease_id": lease_id, "event_type": event_type,
            "payload": payload or {}, "previous_event_hash": previous,
        }
        digest = sha256_bytes((previous + canonical_json(event)).encode("utf-8"))
        connection.execute(
            "INSERT INTO events(utc_timestamp,actor,repository,work_id,lease_id,event_type,payload_json,previous_event_hash,event_hash) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (stamp, actor, repository, work_id, lease_id, event_type, canonical_json(payload or {}), previous, digest),
        )
        return digest

    @staticmethod
    def _identity(value: str, field: str) -> str:
        value = value.strip()
        if not SAFE_IDENTITY_RE.fullmatch(value):
            raise BranchManagerError("INVALID_IDENTITY", f"invalid {field}")
        return value

    def _repo(self, name: str) -> Repository:
        try:
            return self.repositories[name]
        except KeyError as exc:
            raise BranchManagerError("REPOSITORY_NOT_ALLOWED", f"repository {name!r} is not managed") from exc

    @staticmethod
    def _same_path(left: str | Path, right: str | Path) -> bool:
        try:
            return Path(left).resolve() == Path(right).resolve()
        except (OSError, RuntimeError, ValueError):
            return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))

    def repository_policy(self, value: str, *, new_repository: bool = False) -> dict[str, Any]:
        """Classify every repository entering the Hub, not only the three consolidated ones.

        Explicit Branch Manager entries are enforce/hold as configured.  A canonical Hub
        project that has not yet been consolidated is observe-only.  Duplicate/donor and
        unknown paths are held.  This lets policy cover the whole estate without pretending
        that an unconsolidated checkout is already safe to hard-enforce.
        """
        text = str(value or "").strip()
        if new_repository:
            return {"repository": text, "mode": "observe", "canonical_state": "new_intake",
                    "reason": "new repository enters observation until canonical checkout and default branch are confirmed"}
        lowered = text.lower()
        for repo in self.repositories.values():
            if lowered in {repo.name.lower(), repo.slug.lower()} or self._same_path(text, repo.path):
                return {"repository": repo.name, "slug": repo.slug, "path": str(repo.path),
                        "default_branch": repo.default_branch, "mode": repo.policy_mode,
                        "canonical_state": repo.canonical_state, "reason": "explicit branch-manager policy"}
        project_data: dict[str, Any] = {"projects": [], "duplicates": []}
        try:
            import project_registry
            project_data = project_registry.load()
            for duplicate in project_data.get("duplicates") or []:
                path = str(duplicate.get("path") or "")
                if path and (lowered == path.lower() or self._same_path(text, path)):
                    return {"repository": text, "path": path, "mode": "hold", "canonical_state": "duplicate",
                            "reason": f"duplicate/do-not-use checkout of {duplicate.get('of') or 'unknown canonical project'}"}
            for project in project_data.get("projects") or []:
                names = {str(project.get("name") or "").lower(), *(str(a).lower() for a in project.get("aliases") or [])}
                path = str(project.get("path") or "")
                if lowered in names or path and self._same_path(text, path):
                    return {"repository": str(project.get("name") or text), "path": path,
                            "default_branch": str(project.get("default_ref") or ""), "mode": "observe",
                            "canonical_state": "registered_unconsolidated",
                            "reason": "canonical Hub project; branch contract is observed until consolidation"}
        except Exception:  # noqa: BLE001 - unreadable inventory may never turn an unknown repo into allowed
            pass
        try:
            remote_rows = json.loads(self.github_inventory_file.read_text(encoding="utf-8-sig")).get("repositories") or []
        except (OSError, ValueError, UnicodeError):
            remote_rows = []
        for remote in remote_rows:
            slug = str(remote.get("slug") or "")
            name = str(remote.get("name") or "")
            if lowered not in {slug.lower(), name.lower()}:
                continue
            registered = None
            try:
                import project_registry
                registered = project_registry.find(name, project_data)
            except Exception:  # noqa: BLE001
                registered = None
            if registered and not remote.get("archived"):
                return {"repository": name, "slug": slug,
                        "path": str(registered.get("path") or ""),
                        "default_branch": str(remote.get("default_branch") or registered.get("default_ref") or ""),
                        "mode": "observe", "canonical_state": "registered_unconsolidated",
                        "reason": "GitHub repository is mapped to a canonical Hub project but not consolidated"}
            state = "archived" if remote.get("archived") else "github_only_unconsolidated"
            return {"repository": name or slug, "slug": slug,
                    "default_branch": str(remote.get("default_branch") or ""),
                    "mode": "hold", "canonical_state": state,
                    "reason": "remote repository is archived or has no confirmed canonical Hub checkout"}
        return {"repository": text, "mode": "hold", "canonical_state": "unknown",
                "reason": "repository is not mapped to a canonical Hub project"}

    def policy_inventory(self) -> dict[str, Any]:
        """Current local coverage, including registered projects and do-not-use duplicates."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for repo in self.repositories.values():
            row = self.repository_policy(repo.name)
            rows.append(row)
            seen.add(str(row["repository"]).lower())
        duplicates: list[dict[str, Any]] = []
        remote_only: list[dict[str, Any]] = []
        try:
            import project_registry
            data = project_registry.load()
            for project in data.get("projects") or []:
                name = str(project.get("name") or "")
                if name.lower() not in seen:
                    rows.append(self.repository_policy(name))
                    seen.add(name.lower())
            for duplicate in data.get("duplicates") or []:
                path = str(duplicate.get("path") or "")
                if path:
                    duplicates.append(self.repository_policy(path))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error_code": "PROJECT_INVENTORY_UNAVAILABLE", "detail": str(exc),
                    "repositories": rows, "duplicates": duplicates}
        try:
            snapshot = json.loads(self.github_inventory_file.read_text(encoding="utf-8-sig"))
            for remote in snapshot.get("repositories") or []:
                slug = str(remote.get("slug") or "")
                name = str(remote.get("name") or "")
                if name.lower() in seen or slug.lower() in seen:
                    continue
                row = self.repository_policy(slug or name)
                remote_only.append(row)
                seen.update({name.lower(), slug.lower()})
            remote_snapshot = {"owner": snapshot.get("owner"), "captured_at": snapshot.get("captured_at"),
                               "count": len(snapshot.get("repositories") or [])}
        except (OSError, ValueError, UnicodeError):
            remote_snapshot = {"count": 0, "unavailable": True}
        all_rows = [*rows, *duplicates, *remote_only]
        counts = {mode: sum(1 for row in all_rows if row["mode"] == mode) for mode in POLICY_MODES}
        return {"ok": True, "repositories": rows, "duplicates": duplicates, "remote_only": remote_only,
                "remote_snapshot": remote_snapshot, "counts": counts,
                "unknown_default": "hold", "new_repository_default": "observe",
                "non_waivable_rules": sorted(NON_WAIVABLE_RULES)}

    def repository_inventory(self, repository: str) -> dict[str, Any]:
        """Read the complete local Git carrier inventory without changing refs or files."""
        repo = self._repo(repository)
        refs_text = self.git.text(
            repo.path, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(objecttype)",
        )
        refs = []
        for line in refs_text.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                refs.append({"ref": parts[0], "sha": parts[1], "object_type": parts[2]})
        worktrees_text = self.git.text(repo.path, "worktree", "list", "--porcelain")
        worktrees: list[dict[str, Any]] = []
        for block in worktrees_text.split("\n\n"):
            row: dict[str, Any] = {}
            for line in block.splitlines():
                key, _, value = line.partition(" ")
                if key in {"worktree", "HEAD", "branch"}:
                    row[key.lower()] = value
                elif key:
                    row[key] = True
            if not row.get("worktree"):
                continue
            path = Path(str(row["worktree"]))
            try:
                status = self.git.text(path, "status", "--porcelain=v1")
            except BranchManagerError as exc:
                row["status_error"] = exc.receipt()
                status = ""
            row["dirty"] = bool(status)
            row["status"] = status.splitlines()
            worktrees.append(row)
        stashes_text = self.git.text(repo.path, "stash", "list", "--format=%H%09%gd%09%gs")
        reflogs = self.git.run(
            repo.path, "reflog", "show", "--all", "--date=iso-strict", "--format=%H%09%gD%09%gs",
            check=False,
        )
        reflog_text = str(reflogs.stdout or "").strip()
        local_unique = self.git.text(repo.path, "rev-list", "--branches", "--not", "--remotes=origin")
        remote_unique = self.git.text(repo.path, "rev-list", "--remotes=origin", "--not", "--branches")
        all_commits = self.git.text(repo.path, "rev-list", "--all")
        default_local = self.git.run(repo.path, "rev-parse", f"refs/heads/{repo.default_branch}", check=False)
        default_remote = self.git.run(repo.path, "rev-parse", f"refs/remotes/origin/{repo.default_branch}", check=False)
        return {
            "ok": True, "repository": repo.name, "slug": repo.slug, "path": str(repo.path),
            "default_branch": repo.default_branch,
            "default_local_sha": str(default_local.stdout or "").strip() if default_local.returncode == 0 else "",
            "default_remote_sha": str(default_remote.stdout or "").strip() if default_remote.returncode == 0 else "",
            "refs": refs,
            "counts": {
                "local_branches": sum(item["ref"].startswith("refs/heads/") for item in refs),
                "remote_branches": sum(item["ref"].startswith("refs/remotes/origin/") for item in refs),
                "tags": sum(item["ref"].startswith("refs/tags/") for item in refs),
                "worktrees": len(worktrees), "dirty_worktrees": sum(bool(item["dirty"]) for item in worktrees),
                "stashes": len([line for line in stashes_text.splitlines() if line]),
                "reflog_entries": len([line for line in reflog_text.splitlines() if line]),
                "all_reachable_commits": len([line for line in all_commits.splitlines() if line]),
                "local_unique_commits": len([line for line in local_unique.splitlines() if line]),
                "remote_unique_commits": len([line for line in remote_unique.splitlines() if line]),
            },
            "worktrees": worktrees,
            "stashes": stashes_text.splitlines() if stashes_text else [],
            "local_unique_commits": local_unique.splitlines() if local_unique else [],
            "remote_unique_commits": remote_unique.splitlines() if remote_unique else [],
            "reflog_sha256": sha256_bytes(reflog_text.encode("utf-8")),
            "captured_at": iso(),
        }

    def preserve_repository(
        self, repository: str, *, actor: str, disposition: str, apply: bool = False,
    ) -> dict[str, Any]:
        """Create a verified all-refs bundle plus hashed dirty-state carriers; never delete or merge."""
        actor = self._identity(actor, "actor")
        if len(disposition.strip()) < 8:
            raise BranchManagerError("DISPOSITION_REQUIRED", "record why this repository snapshot is being preserved")
        repo = self._repo(repository)
        inventory = self.repository_inventory(repository)
        preservation_id = "P-" + uuid.uuid4().hex[:20]
        folder = self.archives_root / "pre-migration" / repository / preservation_id
        if not apply:
            return {"ok": True, "status": "DRY_RUN", "preservation_id": preservation_id,
                    "folder": str(folder), "inventory": inventory}
        folder.mkdir(parents=True, exist_ok=False)
        bundle = folder / "all-refs.bundle"
        self.git.run(repo.path, "bundle", "create", str(bundle), "--all")
        verify = self.git.run(repo.path, "bundle", "verify", str(bundle))
        refs_text = self.git.text(
            repo.path, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(objecttype)",
        )
        reflogs = self.git.run(
            repo.path, "reflog", "show", "--all", "--date=iso-strict", "--format=%H%09%gD%09%gs", check=False,
        )
        (folder / "refs.tsv").write_text(refs_text + "\n", encoding="utf-8")
        (folder / "reflogs.tsv").write_text(str(reflogs.stdout or ""), encoding="utf-8")
        dirty_manifests = []
        omitted_secret_like: list[dict[str, str]] = []
        missing_untracked: list[dict[str, str]] = []
        for index, item in enumerate(inventory["worktrees"]):
            if not item["dirty"]:
                continue
            worktree = Path(str(item["worktree"]))
            target = folder / "dirty-worktrees" / f"{index:03d}"
            target.mkdir(parents=True, exist_ok=False)
            staged = self.git.run(worktree, "diff", "--cached", "--binary", binary=True).stdout
            unstaged = self.git.run(worktree, "diff", "--binary", binary=True).stdout
            (target / "staged.patch").write_bytes(staged)
            (target / "unstaged.patch").write_bytes(unstaged)
            raw = self.git.text(worktree, "ls-files", "--others", "--exclude-standard", "-z")
            paths = [path for path in raw.split("\0") if path]
            files = []
            allowed = []
            for relative in sorted(paths):
                normal = self._normal_path(relative)
                if SECRET_NAME_RE.search(normal):
                    omitted_secret_like.append({"worktree": str(worktree), "path": normal})
                    continue
                source = worktree / Path(*PurePosixPath(normal).parts)
                if source.is_file():
                    allowed.append((normal, source))
                    files.append({"path": normal, "sha256": sha256_file(source), "size": source.stat().st_size})
                else:
                    missing_untracked.append({"worktree": str(worktree), "path": normal})
            if allowed:
                with zipfile.ZipFile(target / "untracked.zip", "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for normal, source in allowed:
                        archive.write(source, normal)
            dirty_manifest = {
                "worktree": str(worktree), "head": item.get("head", ""), "branch": item.get("branch", ""),
                "status": item["status"], "staged_patch_sha256": sha256_file(target / "staged.patch"),
                "unstaged_patch_sha256": sha256_file(target / "unstaged.patch"), "untracked": files,
            }
            (target / "manifest.json").write_text(
                json.dumps(dirty_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            dirty_manifests.append(dirty_manifest)
        inventory_path = folder / "inventory.json"
        inventory_path.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        artifact_hashes = []
        for path in sorted(item for item in folder.rglob("*") if item.is_file()):
            artifact_hashes.append({"path": path.relative_to(folder).as_posix(),
                                    "sha256": sha256_file(path), "size": path.stat().st_size})
        manifest = {
            "preservation_id": preservation_id, "repository": repository, "slug": repo.slug,
            "disposition": disposition.strip(), "created_at": iso(), "bundle_sha256": sha256_file(bundle),
            "bundle_verified": verify.returncode == 0, "bundle_verify_output":
                (str(verify.stdout or "") + str(verify.stderr or ""))[-2000:],
            "dirty_worktrees": dirty_manifests, "omitted_secret_like": omitted_secret_like,
            "missing_untracked": missing_untracked,
            "complete": verify.returncode == 0 and not omitted_secret_like and not missing_untracked,
            "artifacts": artifact_hashes,
        }
        manifest_path = folder / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self._transaction() as connection:
            self._event(connection, "REPOSITORY_PRESERVED", actor=actor, repository=repository,
                        payload={"preservation_id": preservation_id, "folder": str(folder),
                                 "bundle_sha256": manifest["bundle_sha256"], "complete": manifest["complete"],
                                 "omitted_secret_like": omitted_secret_like})
        return {"ok": True, "status": "PRESERVED", "folder": str(folder), **manifest}

    def _next_work_id(self, connection: sqlite3.Connection) -> str:
        day = utc_now().strftime("%Y%m%d")
        key = f"work_id_counter:{day}"
        row = connection.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        counter = int(row["value"]) + 1 if row else 1
        connection.execute(
            "INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(counter)),
        )
        return f"W-{day}-{counter:04d}"

    def request(
        self, *, requester: str, assigned_agent: str, purpose: str, repositories: list[str],
        path_scope: dict[str, list[str]], acceptance_tests: list[str], priority: str = "normal",
        expires_hours: int = DEFAULT_LEASE_HOURS, actor: str = "owner",
    ) -> dict[str, Any]:
        requester = self._identity(requester, "requester")
        assigned_agent = self._identity(assigned_agent, "assigned_agent")
        actor = self._identity(actor, "actor")
        repos = sorted(set(repositories))
        if not repos or len(repos) > len(self.repositories):
            raise BranchManagerError("INVALID_REPOSITORIES", "select one to three managed repositories")
        for name in repos:
            self._repo(name)
            scopes = path_scope.get(name)
            if not scopes:
                raise BranchManagerError("PATH_SCOPE_REQUIRED", f"path scope is required for {name}")
            for item in scopes:
                self._normal_path(item)
        if not purpose.strip() or not acceptance_tests:
            raise BranchManagerError("INCOMPLETE_WORK_ORDER", "purpose and acceptance tests are required")
        expires = iso(utc_now() + timedelta(hours=max(1, min(int(expires_hours), 168))))
        with self._transaction() as connection:
            active = connection.execute(
                f"SELECT COUNT(*) AS n FROM work_orders WHERE status IN ({','.join('?' for _ in SLOT_WORK_STATUSES)})",
                tuple(sorted(SLOT_WORK_STATUSES)),
            ).fetchone()["n"]
            status = "APPROVED" if int(active) < MAX_ACTIVE_WORK_ORDERS else "QUEUED"
            work_id = self._next_work_id(connection)
            connection.execute(
                "INSERT INTO work_orders VALUES(?,?,?,?,?,?,?,?,?,?)",
                (work_id, requester, assigned_agent, purpose.strip(), canonical_json(path_scope),
                 canonical_json(acceptance_tests), priority, iso(), status, expires),
            )
            connection.executemany(
                "INSERT INTO work_order_repositories(work_id,repository) VALUES(?,?)",
                [(work_id, repo) for repo in repos],
            )
            self._event(connection, "WORK_ORDER_REQUESTED", actor=actor, work_id=work_id,
                        payload={"status": status, "repositories": repos, "assigned_agent": assigned_agent})
        return {"ok": True, "work_id": work_id, "status": status, "repositories": repos, "expires_at": expires}

    def _work(self, connection: sqlite3.Connection, work_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM work_orders WHERE work_id=?", (work_id,)).fetchone()
        if row is None:
            raise BranchManagerError("WORK_ORDER_NOT_FOUND", work_id)
        return row

    def _work_repositories(self, connection: sqlite3.Connection, work_id: str) -> list[str]:
        return [str(row[0]) for row in connection.execute(
            "SELECT repository FROM work_order_repositories WHERE work_id=? ORDER BY repository", (work_id,)
        ).fetchall()]

    def _base_sha(self, repo: Repository, *, refresh: bool) -> str:
        if not repo.path.exists():
            raise BranchManagerError("REPOSITORY_UNAVAILABLE", f"{repo.name}: {repo.path}")
        if refresh:
            self.git.run(repo.path, "fetch", "--prune", "origin", repo.default_branch)
        sha = self.git.text(repo.path, "rev-parse", f"refs/remotes/origin/{repo.default_branch}")
        if not SHA_RE.fullmatch(sha):
            raise BranchManagerError("INVALID_MAIN_SHA", f"{repo.name}: {sha}")
        return sha

    def allocate(
        self, work_id: str, *, agent_identity: str, actor: str = "branch-manager", apply: bool = False,
    ) -> dict[str, Any]:
        agent_identity = self._identity(agent_identity, "agent_identity")
        actor = self._identity(actor, "actor")
        branch = f"work/{work_id}"
        if not WORK_ID_RE.fullmatch(work_id) or not BRANCH_RE.fullmatch(branch):
            raise BranchManagerError("INVALID_WORK_ID", work_id)
        with contextlib.closing(self._connect()) as connection:
            work = self._work(connection, work_id)
            repos = self._work_repositories(connection, work_id)
            if work["status"] not in {"APPROVED", "QUEUED"}:
                raise BranchManagerError("WORK_ORDER_NOT_ALLOCATABLE", f"status={work['status']}")
            active = int(connection.execute(
                f"SELECT COUNT(*) FROM work_orders WHERE status IN ({','.join('?' for _ in SLOT_WORK_STATUSES)})",
                tuple(sorted(SLOT_WORK_STATUSES)),
            ).fetchone()[0])
            if work["status"] == "QUEUED" and active >= MAX_ACTIVE_WORK_ORDERS:
                raise BranchManagerError("WORK_ORDER_QUEUED", "all global work-order slots are occupied")
            if connection.execute("SELECT 1 FROM repo_leases WHERE work_id=?", (work_id,)).fetchone():
                raise BranchManagerError("LEASE_ALREADY_EXISTS", work_id)
            for name in repos:
                count = connection.execute(
                    f"SELECT COUNT(*) FROM repo_leases WHERE repository=? AND status IN ({','.join('?' for _ in SLOT_LEASE_STATUSES)})",
                    (name, *sorted(SLOT_LEASE_STATUSES)),
                ).fetchone()[0]
                if int(count) >= MAX_ACTIVE_REPO_LEASES:
                    raise BranchManagerError("REPOSITORY_SLOT_FULL", name)
        preview = []
        for name in repos:
            repo = self._repo(name)
            base_sha = self._base_sha(repo, refresh=False)
            preview.append({"repository": name, "base_sha": base_sha, "branch_ref": branch,
                            "worktree_path": str(self.worktrees_root / name / work_id)})
        if not apply:
            return {"ok": True, "status": "DRY_RUN", "work_id": work_id, "leases": preview,
                    "next_action": "repeat with apply=true to create the leased branch and worktree"}
        refreshed = {name: self._base_sha(self._repo(name), refresh=True) for name in repos}
        expires_at = str(work["expires_at"])
        leases: list[dict[str, Any]] = []
        with self._transaction() as connection:
            work = self._work(connection, work_id)
            if work["status"] not in {"APPROVED", "QUEUED"}:
                raise BranchManagerError("WORK_ORDER_NOT_ALLOCATABLE", f"status={work['status']}")
            active = int(connection.execute(
                f"SELECT COUNT(*) FROM work_orders WHERE status IN ({','.join('?' for _ in SLOT_WORK_STATUSES)})",
                tuple(sorted(SLOT_WORK_STATUSES)),
            ).fetchone()[0])
            if work["status"] == "QUEUED" and active >= MAX_ACTIVE_WORK_ORDERS:
                raise BranchManagerError("WORK_ORDER_QUEUED", "all global work-order slots are occupied")
            for name in repos:
                count = connection.execute(
                    f"SELECT COUNT(*) FROM repo_leases WHERE repository=? AND status IN ({','.join('?' for _ in SLOT_LEASE_STATUSES)})",
                    (name, *sorted(SLOT_LEASE_STATUSES)),
                ).fetchone()[0]
                if int(count) >= MAX_ACTIVE_REPO_LEASES:
                    raise BranchManagerError("REPOSITORY_SLOT_FULL", name)
            connection.execute("UPDATE work_orders SET status='ALLOCATING' WHERE work_id=?", (work_id,))
            for name in repos:
                lease_id = "L-" + uuid.uuid4().hex[:20]
                lease_token = uuid.uuid4().hex + uuid.uuid4().hex
                worktree = self.worktrees_root / name / work_id
                row = {
                    "lease_id": lease_id, "work_id": work_id, "repository": name, "base_ref": self._repo(name).default_branch,
                    "base_sha": refreshed[name], "branch_ref": branch, "worktree_path": str(worktree),
                    "current_head_sha": refreshed[name], "agent_identity": agent_identity,
                    "lease_token_hash": sha256_bytes(lease_token.encode("ascii")),
                    "lease_token": lease_token, "expires_at": expires_at, "status": "ALLOCATING",
                }
                connection.execute(
                    "INSERT INTO repo_leases VALUES(:lease_id,:work_id,:repository,:base_ref,:base_sha,:branch_ref,"
                    ":worktree_path,:current_head_sha,:agent_identity,:lease_token_hash,:expires_at,:status)", row,
                )
                leases.append(row)
            self._event(connection, "LEASES_RESERVED", actor=actor, work_id=work_id,
                        payload={"repositories": repos, "branch_ref": branch})
        try:
            for lease in leases:
                repo = self._repo(lease["repository"])
                worktree = Path(lease["worktree_path"])
                if worktree.exists():
                    raise BranchManagerError("WORKTREE_PATH_OCCUPIED", str(worktree))
                remote = self.git.run(repo.path, "ls-remote", "--exit-code", "--heads", "origin", branch, check=False)
                if remote.returncode == 0 and str(remote.stdout).strip():
                    raise BranchManagerError("REMOTE_BRANCH_ALREADY_EXISTS", f"{repo.name}:{branch}")
                self.git.run(repo.path, "push", "origin", f"{lease['base_sha']}:refs/heads/{branch}")
                worktree.parent.mkdir(parents=True, exist_ok=True)
                self.git.run(repo.path, "worktree", "add", "-b", branch, str(worktree), lease["base_sha"])
                self._install_git_workflow(lease)
            with self._transaction() as connection:
                connection.execute("UPDATE repo_leases SET status='ALLOCATED' WHERE work_id=?", (work_id,))
                connection.execute("UPDATE work_orders SET status='ALLOCATED' WHERE work_id=?", (work_id,))
                for lease in leases:
                    self._event(connection, "LEASE_ALLOCATED", actor=actor, repository=lease["repository"],
                                work_id=work_id, lease_id=lease["lease_id"],
                                payload={"base_sha": lease["base_sha"], "branch_ref": branch,
                                         "worktree_path": lease["worktree_path"]})
        except Exception as exc:
            with self._transaction() as connection:
                connection.execute("UPDATE repo_leases SET status='BLOCKED_EXTERNAL' WHERE work_id=?", (work_id,))
                connection.execute("UPDATE work_orders SET status='BLOCKED_EXTERNAL' WHERE work_id=?", (work_id,))
                self._event(connection, "ALLOCATION_HELD", actor=actor, work_id=work_id,
                            payload={"error": f"{type(exc).__name__}: {exc}"})
            raise
        return {"ok": True, "status": "ALLOCATED", "work_id": work_id,
                "leases": [{**{k: v for k, v in lease.items() if k != "lease_token_hash"},
                            "git_workflow": {
                                "commands": ["git add", "git commit", "git fetch", "git pull", "git push"],
                                "push_ref": f"refs/heads/{lease['branch_ref']}",
                                "credential_required": False,
                            }} for lease in leases]}

    def _install_git_workflow(self, lease: dict[str, Any]) -> None:
        """Give one leased worktree ordinary Git commands with a worktree-local push guard.

        This is intentionally an operational boundary, not an authentication system: the
        lease is bound to the assigned worktree and exact remote ref, with no new password,
        owner allowlist or agent credential.
        """
        worktree = Path(str(lease["worktree_path"]))
        hook_dir = self.hooks_root / str(lease["lease_id"])
        hook_dir.mkdir(parents=True, exist_ok=False)
        python = Path(sys.executable).resolve().as_posix()
        branchctl = Path(__file__).resolve().with_name("branchctl.py").as_posix()
        root = self.runtime_root.resolve().as_posix()
        registry = self.repositories_file.resolve().as_posix()
        hook = hook_dir / "pre-push"
        command = " ".join(shlex.quote(value) for value in (
            python, branchctl, "--root", root, "--repositories", registry,
            "guard-push", str(lease["lease_id"]),
        ))
        hook.write_text(f"#!/bin/sh\nexec {command}\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        # One common repository can have several leases at once.  worktreeConfig keeps each
        # hook path local to its own worktree instead of replacing hooks for every checkout.
        self.git.run(worktree, "config", "extensions.worktreeConfig", "true")
        self.git.run(worktree, "config", "--worktree", "core.hooksPath", hook_dir.resolve().as_posix())
        self.git.run(worktree, "config", "--worktree", "push.default", "simple")
        self.git.run(worktree, "config", "--worktree", f"branch.{lease['branch_ref']}.remote", "origin")
        self.git.run(worktree, "config", "--worktree", f"branch.{lease['branch_ref']}.merge",
                     f"refs/heads/{lease['branch_ref']}")

    def _validate_lease_head(self, lease: sqlite3.Row, head: str, *, repository: Path) -> list[str]:
        if not SHA_RE.fullmatch(head):
            raise BranchManagerError("INVALID_PUSH_SHA", head)
        if self.git.run(repository, "cat-file", "-e", f"{head}^{{commit}}", check=False).returncode != 0:
            raise BranchManagerError("PUSH_OBJECT_MISSING", head)
        if self.git.run(repository, "merge-base", "--is-ancestor", str(lease["base_sha"]), head,
                        check=False).returncode != 0:
            raise BranchManagerError("LEASE_HISTORY_REWRITE", "proposed head does not descend from the leased base")
        with contextlib.closing(self._connect()) as connection:
            work = self._work(connection, str(lease["work_id"]))
        changed_raw = self.git.text(repository, "diff", "--name-only", "-z", "--no-renames",
                                    str(lease["base_sha"]), head)
        changed = sorted(self._normal_path(item) for item in changed_raw.split("\0") if item)
        scopes = json.loads(work["path_scope_json"]).get(lease["repository"], [])
        refused = [path for path in changed if SECRET_NAME_RE.search(path)]
        if refused:
            raise BranchManagerError("SECRET_LIKE_PUSH_PATH", ", ".join(refused[:20]))
        outside = [path for path in changed if not self._path_allowed(path, scopes)]
        if outside:
            raise BranchManagerError("PATH_SCOPE_VIOLATION", ", ".join(outside[:20]))
        return changed

    def guard_push(self, lease_id: str, updates: str, *, actor: str = "lease-worktree") -> dict[str, Any]:
        """Validate the real pre-push stdin for one allocated worktree.

        Git itself calls this through the generated ``pre-push`` hook.  No password or
        lease token is used; the exact worktree/lease/ref relationship is the control.
        """
        actor = self._identity(actor, "actor")
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            self._assert_live_lease(lease)
        rows = [line.split() for line in updates.splitlines() if line.strip()]
        if not rows:
            return {"ok": True, "status": "NO_UPDATES", "lease_id": lease_id,
                    "branch_ref": lease["branch_ref"], "changed_paths": []}
        if len(rows) != 1 or len(rows[0]) != 4:
            raise BranchManagerError("ONE_LEASE_REF_ONLY", "push must update exactly one ref")
        local_ref, local_sha, remote_ref, remote_sha = rows[0]
        expected_ref = f"refs/heads/{lease['branch_ref']}"
        if remote_ref != expected_ref:
            raise BranchManagerError("LEASE_REF_MISMATCH", f"expected {expected_ref}, got {remote_ref}")
        if set(local_sha) == {"0"}:
            raise BranchManagerError("LEASE_BRANCH_DELETE_REFUSED", expected_ref)
        if set(remote_sha) == {"0"}:
            raise BranchManagerError("LEASE_REMOTE_BRANCH_MISSING", "Branch Manager must create the remote branch")
        worktree = Path(str(lease["worktree_path"]))
        current_branch = self.git.text(worktree, "branch", "--show-current")
        if current_branch != lease["branch_ref"]:
            raise BranchManagerError("LEASE_LOCAL_BRANCH_MISMATCH", current_branch)
        if self.git.run(worktree, "merge-base", "--is-ancestor", remote_sha, local_sha,
                        check=False).returncode != 0:
            raise BranchManagerError("NON_FAST_FORWARD_REFUSED", f"{remote_sha} is not an ancestor of {local_sha}")
        changed = self._validate_lease_head(lease, local_sha, repository=worktree)
        with self._transaction() as connection:
            connection.execute("UPDATE repo_leases SET current_head_sha=?,status='RUNNING' WHERE lease_id=?",
                               (local_sha, lease_id))
            connection.execute("UPDATE work_orders SET status='RUNNING' WHERE work_id=?", (lease["work_id"],))
            self._event(connection, "GIT_PUSH_AUTHORIZED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id,
                        payload={"local_ref": local_ref, "remote_ref": remote_ref,
                                 "previous_head": remote_sha, "proposed_head": local_sha,
                                 "changed_paths": changed})
        return {"ok": True, "lease_id": lease_id, "branch_ref": lease["branch_ref"],
                "previous_head": remote_sha, "proposed_head": local_sha, "changed_paths": changed}

    def sync_lease_head(self, lease_id: str, *, actor: str = "branch-manager") -> dict[str, Any]:
        """Read back the actual remote branch after an agent push and persist its head."""
        actor = self._identity(actor, "actor")
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            self._assert_live_lease(lease)
        repo = self._repo(str(lease["repository"]))
        remote = self.git.text(repo.path, "ls-remote", "--heads", "origin", lease["branch_ref"])
        parts = remote.split()
        if len(parts) != 2 or parts[1] != f"refs/heads/{lease['branch_ref']}":
            raise BranchManagerError("LEASE_REMOTE_BRANCH_MISSING", str(lease["branch_ref"]))
        head = parts[0]
        self.git.run(repo.path, "fetch", "origin", lease["branch_ref"])
        changed = self._validate_lease_head(lease, head, repository=repo.path)
        with self._transaction() as connection:
            connection.execute("UPDATE repo_leases SET current_head_sha=?,status='RUNNING' WHERE lease_id=?",
                               (head, lease_id))
            connection.execute("UPDATE work_orders SET status='RUNNING' WHERE work_id=?", (lease["work_id"],))
            self._event(connection, "LEASE_HEAD_SYNCED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id,
                        payload={"remote_head": head, "changed_paths": changed})
        return {"ok": True, "lease_id": lease_id, "branch_ref": lease["branch_ref"],
                "remote_head": head, "changed_paths": changed}

    @staticmethod
    def _normal_path(value: str) -> str:
        value = value.replace("\\", "/").strip()
        while value.startswith("./"):
            value = value[2:]
        path = PurePosixPath(value)
        if not value or path.is_absolute() or ".." in path.parts:
            raise BranchManagerError("INVALID_PATH_SCOPE", value)
        return path.as_posix()

    @classmethod
    def _path_allowed(cls, value: str, scopes: list[str]) -> bool:
        path = cls._normal_path(value)
        normalized = [cls._normal_path(scope).rstrip("/") for scope in scopes]
        return any(path == scope or path.startswith(scope + "/") for scope in normalized)

    @staticmethod
    def _patch_paths(text: str) -> list[str]:
        found: set[str] = set()
        for line in text.splitlines():
            match = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
            if match:
                found.update((match.group(1), match.group(2)))
            elif line.startswith("+++ b/") or line.startswith("--- a/"):
                found.add(line[6:])
        return sorted(found)

    def _lease(self, connection: sqlite3.Connection, lease_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM repo_leases WHERE lease_id=?", (lease_id,)).fetchone()
        if row is None:
            raise BranchManagerError("LEASE_NOT_FOUND", lease_id)
        return row

    def _assert_live_lease(self, lease: sqlite3.Row) -> None:
        expires = datetime.fromisoformat(str(lease["expires_at"]).replace("Z", "+00:00"))
        if expires <= utc_now():
            with self._transaction() as connection:
                connection.execute("UPDATE repo_leases SET status='EXPIRED_HOLD' WHERE lease_id=?", (lease["lease_id"],))
                connection.execute("UPDATE work_orders SET status='EXPIRED_HOLD' WHERE work_id=?", (lease["work_id"],))
                self._event(connection, "LEASE_EXPIRED_HOLD", actor="branch-manager", repository=lease["repository"],
                            work_id=lease["work_id"], lease_id=lease["lease_id"])
            raise BranchManagerError("LEASE_EXPIRED_HOLD", lease["lease_id"])
        if lease["status"] not in ACTIVE_LEASE_STATUSES:
            raise BranchManagerError("LEASE_NOT_ACTIVE", f"status={lease['status']}")

    def renew(self, lease_id: str, *, hours: int = DEFAULT_LEASE_HOURS, actor: str) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        expires = iso(utc_now() + timedelta(hours=max(1, min(int(hours), 168))))
        with self._transaction() as connection:
            lease = self._lease(connection, lease_id)
            if lease["status"] not in ACTIVE_LEASE_STATUSES:
                raise BranchManagerError("LEASE_NOT_RENEWABLE", f"status={lease['status']}")
            connection.execute("UPDATE repo_leases SET expires_at=? WHERE lease_id=?", (expires, lease_id))
            connection.execute("UPDATE work_orders SET expires_at=? WHERE work_id=?", (expires, lease["work_id"]))
            self._event(connection, "LEASE_RENEWED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id, payload={"expires_at": expires})
        return {"ok": True, "lease_id": lease_id, "expires_at": expires}

    def submit_patch(
        self, lease_id: str, patch_path: Path, *, lease_token: str, actor: str, message: str,
    ) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            supplied = sha256_bytes(lease_token.encode("utf-8"))
            if not hmac.compare_digest(supplied, str(lease["lease_token_hash"])):
                raise BranchManagerError("LEASE_TOKEN_INVALID", lease_id)
            self._assert_live_lease(lease)
            work = self._work(connection, lease["work_id"])
        data = patch_path.read_text(encoding="utf-8")
        paths = [self._normal_path(item) for item in self._patch_paths(data)]
        scopes = json.loads(work["path_scope_json"]).get(lease["repository"], [])
        scopes = [self._normal_path(item).rstrip("/") for item in scopes]
        if not paths or any(SECRET_NAME_RE.search(path) for path in paths):
            raise BranchManagerError("PATCH_REFUSED", "empty patch or secret-like path")
        outside = [path for path in paths if not self._path_allowed(path, scopes)]
        if outside:
            raise BranchManagerError("PATH_SCOPE_VIOLATION", ", ".join(outside[:20]))
        worktree = Path(lease["worktree_path"])
        self.git.run(worktree, "apply", "--check", str(patch_path))
        try:
            self.git.run(worktree, "apply", "--index", str(patch_path))
            self.git.run(worktree, "commit", "-m", f"[{lease['work_id']}] {message.strip()}")
            head = self.git.text(worktree, "rev-parse", "HEAD")
            self.git.run(worktree, "push", "origin", f"HEAD:refs/heads/{lease['branch_ref']}")
        except Exception as exc:
            with self._transaction() as connection:
                connection.execute("UPDATE repo_leases SET status='BLOCKED_EXTERNAL' WHERE lease_id=?", (lease_id,))
                self._event(connection, "SUBMIT_HELD", actor=actor, repository=lease["repository"],
                            work_id=lease["work_id"], lease_id=lease_id,
                            payload={"error": f"{type(exc).__name__}: {exc}", "paths": paths})
            raise
        with self._transaction() as connection:
            connection.execute(
                "UPDATE repo_leases SET current_head_sha=?, status='RUNNING' WHERE lease_id=?", (head, lease_id)
            )
            connection.execute("UPDATE work_orders SET status='RUNNING' WHERE work_id=?", (lease["work_id"],))
            self._event(connection, "PATCH_SUBMITTED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id,
                        payload={"head_sha": head, "paths": paths, "patch_sha256": sha256_file(patch_path)})
        return {"ok": True, "lease_id": lease_id, "head_sha": head, "paths": paths}

    def submit_patch_text(
        self, lease_id: str, patch_text: str, *, lease_token: str, actor: str, message: str,
    ) -> dict[str, Any]:
        if len(patch_text.encode("utf-8")) > 16 * 1024 * 1024:
            raise BranchManagerError("PATCH_TOO_LARGE", "patch exceeds 16 MiB")
        intake = self.runtime_root / "intake"
        intake.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="patch-", dir=intake) as folder:
            path = Path(folder) / "submission.patch"
            path.write_text(patch_text, encoding="utf-8", newline="\n")
            return self.submit_patch(
                lease_id, path, lease_token=lease_token, actor=actor, message=message,
            )

    def open_pr(self, lease_id: str, *, title: str, body: str, actor: str, github: GitHub | None = None) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        # The agent pushes with ordinary Git.  Read the real remote head before
        # creating the PR instead of trusting the pre-push authorization receipt.
        self.sync_lease_head(lease_id, actor=actor)
        github = github or GitHub()
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            self._assert_live_lease(lease)
            existing = connection.execute("SELECT * FROM pull_requests WHERE lease_id=?", (lease_id,)).fetchone()
            if existing:
                return {"ok": True, "status": "EXISTS", **dict(existing)}
        repo = self._repo(lease["repository"])
        payload = github.request("POST", f"/repos/{repo.slug}/pulls", {
            "title": f"[{lease['work_id']}] {title}", "head": lease["branch_ref"], "base": repo.default_branch,
            "body": f"Work-ID: {lease['work_id']}\nLease-ID: {lease_id}\n\n{body}", "draft": True,
        })
        if payload.get("base", {}).get("ref") != repo.default_branch or payload.get("head", {}).get("repo", {}).get("full_name") != repo.slug:
            raise BranchManagerError("PR_SHAPE_INVALID", "PR is not canonical-repo work branch -> configured default branch")
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO pull_requests VALUES(?,?,?,?,?,?,?,?,?,?)",
                (lease["repository"], int(payload["number"]), lease_id, payload["head"]["sha"],
                 payload["base"]["sha"], lease["work_id"], "PENDING", "[]", "", payload["html_url"]),
            )
            connection.execute("UPDATE repo_leases SET status='PR_OPEN' WHERE lease_id=?", (lease_id,))
            connection.execute("UPDATE work_orders SET status='PR_OPEN' WHERE work_id=?", (lease["work_id"],))
            self._event(connection, "PR_OPENED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id,
                        payload={"number": payload["number"], "url": payload["html_url"], "head_sha": payload["head"]["sha"]})
        return {"ok": True, "status": "PR_OPEN", "number": payload["number"], "url": payload["html_url"]}

    def review_status(self, lease_id: str, *, actor: str, github: GitHub | None = None) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        github = github or GitHub()
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            record = connection.execute("SELECT * FROM pull_requests WHERE lease_id=?", (lease_id,)).fetchone()
            if record is None:
                raise BranchManagerError("PR_NOT_FOUND", lease_id)
        repo = self._repo(lease["repository"])
        pr = github.request("GET", f"/repos/{repo.slug}/pulls/{record['pr_number']}")
        reviews = github.request("GET", f"/repos/{repo.slug}/pulls/{record['pr_number']}/reviews?per_page=100")
        checks = github.request("GET", f"/repos/{repo.slug}/commits/{pr['head']['sha']}/check-runs?per_page=100")
        latest: dict[str, str] = {}
        for review in reviews:
            login = str((review.get("user") or {}).get("login") or "")
            if login:
                latest[login] = str(review.get("state") or "").upper()
        approvals = sorted(login for login, state in latest.items() if state == "APPROVED")
        changes_requested = sorted(login for login, state in latest.items() if state == "CHANGES_REQUESTED")
        check_map = {str(item.get("name")): str(item.get("conclusion") or item.get("status"))
                     for item in checks.get("check_runs") or []}
        required = tuple(repo.required_checks) + ("branch-manager/lease",)
        missing = [name for name in required if check_map.get(name) != "success"]
        valid = (
            pr["base"]["ref"] == repo.default_branch and pr["head"]["repo"]["full_name"] == repo.slug
            and pr["head"]["ref"] == lease["branch_ref"] and pr["head"]["sha"] == lease["current_head_sha"]
            and bool(approvals) and not changes_requested and not missing
        )
        state = "CHECKS_PASSED" if valid else "PR_OPEN"
        receipt = {"head_sha": pr["head"]["sha"], "approvals": approvals,
                   "changes_requested": changes_requested, "checks": check_map, "missing": missing}
        with self._transaction() as connection:
            connection.execute(
                "UPDATE pull_requests SET head_sha=?, base_sha=?, review_state=?, check_receipts_json=? WHERE lease_id=?",
                (pr["head"]["sha"], pr["base"]["sha"], state, canonical_json(receipt), lease_id),
            )
            connection.execute("UPDATE repo_leases SET status=? WHERE lease_id=?", (state, lease_id))
            self._event(connection, "PR_REVIEW_STATUS", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id, payload={"state": state, **receipt})
        return {"ok": True, "ready": valid, "state": state, **receipt}

    def publish_lease_check(
        self, lease_id: str, *, actor: str = "branch-manager", github: GitHub | None = None,
    ) -> dict[str, Any]:
        """Revalidate the GitHub head and publish ``branch-manager/lease``."""
        actor = self._identity(actor, "actor")
        github = github or GitHub()
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            order = connection.execute(
                "SELECT path_scope_json FROM work_orders WHERE work_id=?", (lease["work_id"],)
            ).fetchone()
            record = connection.execute("SELECT * FROM pull_requests WHERE lease_id=?", (lease_id,)).fetchone()
            if record is None or order is None:
                raise BranchManagerError("PR_NOT_FOUND", lease_id)
        repo = self._repo(lease["repository"])
        pr = github.request("GET", f"/repos/{repo.slug}/pulls/{record['pr_number']}")
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = github.request(
                "GET", f"/repos/{repo.slug}/pulls/{record['pr_number']}/files?per_page=100&page={page}"
            )
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        scope = json.loads(order["path_scope_json"]).get(lease["repository"], [])
        changed = [self._normal_path(str(item.get("filename") or "")) for item in files]
        out_of_scope = [path for path in changed if not self._path_allowed(path, scope)]
        expired = datetime.fromisoformat(str(lease["expires_at"]).replace("Z", "+00:00")) <= utc_now()
        shape_ok = (
            pr["base"]["ref"] == repo.default_branch
            and pr["head"]["repo"]["full_name"] == repo.slug
            and pr["head"]["ref"] == lease["branch_ref"]
            and pr["head"]["sha"] == lease["current_head_sha"]
            and lease["branch_ref"] == f"work/{lease['work_id']}"
        )
        active = lease["status"] not in {"CLOSED", "BLOCKED_EXTERNAL", "UNKNOWN_REQUIRES_OWNER"}
        valid = shape_ok and active and not expired and not out_of_scope
        evidence = {
            "lease_id": lease_id, "work_id": lease["work_id"], "shape_ok": shape_ok,
            "active": active, "expired": expired, "out_of_scope": out_of_scope,
        }
        check = github.request("POST", f"/repos/{repo.slug}/check-runs", {
            "name": "branch-manager/lease", "head_sha": pr["head"]["sha"],
            "status": "completed", "conclusion": "success" if valid else "failure",
            "output": {
                "title": "Lease valid" if valid else "Lease rejected",
                "summary": canonical_json(evidence),
            },
        })
        with self._transaction() as connection:
            self._event(
                connection, "LEASE_CHECK_PUBLISHED", actor=actor, repository=lease["repository"],
                work_id=lease["work_id"], lease_id=lease_id,
                payload={"valid": valid, "check_run_id": check.get("id"), "evidence": evidence},
            )
        return {
            "ok": valid, "valid": valid, "check_run_id": check.get("id"),
            "conclusion": "success" if valid else "failure", "evidence": evidence,
        }

    def merge(
        self, lease_id: str, *, owner_approved_by: str, reason: str, actor: str = "branch-manager",
        github: GitHub | None = None,
    ) -> dict[str, Any]:
        owner_approved_by = self._identity(owner_approved_by, "owner_approved_by")
        actor = self._identity(actor, "actor")
        if len(reason.strip()) < 8:
            raise BranchManagerError("OWNER_REASON_REQUIRED", "record a meaningful merge reason")
        github = github or GitHub()
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            record = connection.execute("SELECT * FROM pull_requests WHERE lease_id=?", (lease_id,)).fetchone()
            if record is None or record["review_state"] != "CHECKS_PASSED":
                raise BranchManagerError("MERGE_GATE_FAILED", "review/check receipt is not CHECKS_PASSED")
        repo = self._repo(lease["repository"])
        current_main = github.request("GET", f"/repos/{repo.slug}/git/ref/heads/{repo.default_branch}")["object"]["sha"]
        if current_main != record["base_sha"]:
            raise BranchManagerError("DEFAULT_BRANCH_MOVED", f"expected {record['base_sha']}, current {current_main}")
        result = github.request("PUT", f"/repos/{repo.slug}/pulls/{record['pr_number']}/merge", {
            "sha": record["head_sha"], "merge_method": "merge",
            "commit_title": f"Merge {lease['work_id']}",
            "commit_message": f"Owner approval: {owner_approved_by}\nReason: {reason.strip()}",
        })
        if not result.get("merged") or not SHA_RE.fullmatch(str(result.get("sha") or "")):
            raise BranchManagerError("GITHUB_MERGE_REFUSED", str(result.get("message") or result))
        merge_sha = str(result["sha"])
        with self._transaction() as connection:
            connection.execute("UPDATE pull_requests SET merge_sha=? WHERE lease_id=?", (merge_sha, lease_id))
            connection.execute("UPDATE repo_leases SET status='MERGED' WHERE lease_id=?", (lease_id,))
            remaining = connection.execute(
                "SELECT COUNT(*) FROM repo_leases WHERE work_id=? AND status!='MERGED'", (lease["work_id"],)
            ).fetchone()[0]
            if int(remaining) == 0:
                connection.execute("UPDATE work_orders SET status='MERGED' WHERE work_id=?", (lease["work_id"],))
            self._event(connection, "LEASE_MERGED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id,
                        payload={"merge_sha": merge_sha, "owner_approved_by": owner_approved_by, "reason": reason})
        try:
            cleanup = self.close(lease_id, actor=actor, apply=True)
        except BranchManagerError as exc:
            with self._transaction() as connection:
                self._event(connection, "MERGE_CLEANUP_HELD", actor=actor, repository=lease["repository"],
                            work_id=lease["work_id"], lease_id=lease_id,
                            payload={"merge_sha": merge_sha, **exc.receipt()})
            return {"ok": True, "lease_id": lease_id, "merge_sha": merge_sha,
                    "slot_released": False, "cleanup": exc.receipt()}
        return {"ok": True, "lease_id": lease_id, "merge_sha": merge_sha,
                "slot_released": cleanup.get("status") == "CLOSED", "cleanup": cleanup}

    def archive(self, lease_id: str, *, disposition: str, actor: str) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        if len(disposition.strip()) < 5:
            raise BranchManagerError("DISPOSITION_REQUIRED", "archive disposition is required")
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
        worktree = Path(lease["worktree_path"])
        if not worktree.exists():
            raise BranchManagerError("WORKTREE_UNAVAILABLE", str(worktree))
        archive_id = "A-" + uuid.uuid4().hex[:20]
        folder = self.archives_root / lease["repository"] / lease["work_id"] / archive_id
        folder.mkdir(parents=True, exist_ok=False)
        bundle = folder / "repository.bundle"
        self.git.run(worktree, "bundle", "create", str(bundle), lease["branch_ref"])
        verify = self.git.text(worktree, "bundle", "verify", str(bundle))
        head = self.git.text(worktree, "rev-parse", "HEAD")
        source_status = self.git.text(worktree, "status", "--porcelain=v1")
        staged = self.git.run(worktree, "diff", "--cached", "--binary", binary=True).stdout
        unstaged = self.git.run(worktree, "diff", "--binary", binary=True).stdout
        (folder / "staged.patch").write_bytes(staged)
        (folder / "unstaged.patch").write_bytes(unstaged)
        untracked_raw = self.git.text(worktree, "ls-files", "--others", "--exclude-standard", "-z")
        untracked = [item for item in untracked_raw.split("\0") if item]
        refused = [path for path in untracked if SECRET_NAME_RE.search(path)]
        if refused:
            raise BranchManagerError("SECRET_LIKE_ARCHIVE_PATH", ", ".join(refused[:20]))
        manifest_files: list[dict[str, Any]] = []
        if untracked:
            with zipfile.ZipFile(folder / "untracked.zip", "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for relative in sorted(untracked):
                    normal = self._normal_path(relative)
                    source = worktree / Path(*PurePosixPath(normal).parts)
                    if source.is_file():
                        archive.write(source, normal)
                        manifest_files.append({"path": normal, "sha256": sha256_file(source), "size": source.stat().st_size})
        with tempfile.TemporaryDirectory(prefix="branch-manager-restore-") as temporary:
            restore = Path(temporary) / "restore"
            restored = self._restore_archive_payload(
                folder=folder, bundle=bundle, branch_ref=str(lease["branch_ref"]), target=restore,
                expected_head=head, expected_status=source_status, untracked=manifest_files,
            )
        restore_test = {**restored, "bundle_verify": verify[-1200:]}
        if not restore_test["ok"]:
            raise BranchManagerError("ARCHIVE_RESTORE_FAILED", canonical_json(restore_test))
        dirty_manifest = {
            "staged_patch_sha256": sha256_file(folder / "staged.patch"),
            "unstaged_patch_sha256": sha256_file(folder / "unstaged.patch"),
            "untracked": manifest_files,
        }
        bundle_hash = sha256_file(bundle)
        manifest = {"archive_id": archive_id, "lease_id": lease_id, "work_id": lease["work_id"],
                    "repository": lease["repository"], "branch_ref": lease["branch_ref"], "head": head,
                    "bundle_sha256": bundle_hash, "dirty": dirty_manifest, "restore_test": restore_test,
                    "source_status": source_status, "disposition": disposition, "created_at": iso()}
        (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO archives VALUES(?,?,?,?,?,?,?,?,?)",
                (archive_id, lease_id, canonical_json([lease["branch_ref"]]), canonical_json(dirty_manifest),
                 str(bundle), bundle_hash, canonical_json(restore_test), disposition, iso()),
            )
            connection.execute("UPDATE repo_leases SET status='ARCHIVING' WHERE lease_id=?", (lease_id,))
            connection.execute("UPDATE work_orders SET status='ARCHIVING' WHERE work_id=?", (lease["work_id"],))
            self._event(connection, "LEASE_ARCHIVED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id,
                        payload={"archive_id": archive_id, "bundle_sha256": bundle_hash,
                                 "restore_test": restore_test, "disposition": disposition})
        return {"ok": True, "archive_id": archive_id, "folder": str(folder), "bundle_sha256": bundle_hash,
                "restore_test": restore_test}

    def _restore_archive_payload(
        self, *, folder: Path, bundle: Path, branch_ref: str, target: Path,
        expected_head: str, expected_status: str, untracked: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.git.run(target.parent, "clone", "--branch", branch_ref, str(bundle), str(target))
        restored_head = self.git.text(target, "rev-parse", "HEAD")
        staged_patch = folder / "staged.patch"
        unstaged_patch = folder / "unstaged.patch"
        if staged_patch.stat().st_size:
            self.git.run(target, "apply", "--index", str(staged_patch))
        if unstaged_patch.stat().st_size:
            self.git.run(target, "apply", str(unstaged_patch))
        archive_path = folder / "untracked.zip"
        if archive_path.exists():
            with zipfile.ZipFile(archive_path, "r") as archive:
                for item in untracked:
                    normal = self._normal_path(str(item["path"]))
                    destination = target / Path(*PurePosixPath(normal).parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(normal, "r") as source, destination.open("xb") as output:
                        shutil.copyfileobj(source, output)
        mismatched = []
        for item in untracked:
            normal = self._normal_path(str(item["path"]))
            restored_file = target / Path(*PurePosixPath(normal).parts)
            if not restored_file.is_file() or sha256_file(restored_file) != item["sha256"]:
                mismatched.append(normal)
        restored_status = self.git.text(target, "status", "--porcelain=v1")
        result = {
            "ok": restored_head == expected_head and restored_status == expected_status and not mismatched,
            "expected_head": expected_head, "restored_head": restored_head,
            "expected_status": expected_status, "restored_status": restored_status,
            "untracked_verified": len(untracked) - len(mismatched), "untracked_mismatched": mismatched,
        }
        if not result["ok"]:
            raise BranchManagerError("ARCHIVE_RESTORE_FAILED", canonical_json(result))
        return result

    def restore_archive(
        self, archive_id: str, *, target: Path, actor: str, apply: bool = False,
    ) -> dict[str, Any]:
        """Materialize a verified archive without overwriting an existing path."""
        actor = self._identity(actor, "actor")
        target = target.resolve()
        with contextlib.closing(self._connect()) as connection:
            archive = connection.execute("SELECT * FROM archives WHERE archive_id=?", (archive_id,)).fetchone()
            if archive is None:
                raise BranchManagerError("ARCHIVE_NOT_FOUND", archive_id)
            lease = self._lease(connection, str(archive["lease_id"]))
        folder = Path(str(archive["bundle_path"])).parent
        bundle = Path(str(archive["bundle_path"]))
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        if sha256_file(bundle) != str(archive["bundle_hash"]):
            raise BranchManagerError("ARCHIVE_HASH_MISMATCH", str(bundle))
        if target.exists():
            raise BranchManagerError("RESTORE_TARGET_EXISTS", str(target))
        preview = {"ok": True, "status": "DRY_RUN", "archive_id": archive_id,
                   "target": str(target), "bundle_sha256": archive["bundle_hash"]}
        if not apply:
            return preview
        target.parent.mkdir(parents=True, exist_ok=True)
        restored = self._restore_archive_payload(
            folder=folder, bundle=bundle, branch_ref=str(lease["branch_ref"]), target=target,
            expected_head=str(manifest["head"]), expected_status=str(manifest.get("source_status") or ""),
            untracked=list((manifest.get("dirty") or {}).get("untracked") or []),
        )
        with self._transaction() as connection:
            self._event(connection, "ARCHIVE_RESTORED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease["lease_id"],
                        payload={"archive_id": archive_id, "target": str(target), **restored})
        return {"ok": True, "status": "RESTORED", "archive_id": archive_id,
                "target": str(target), **restored}

    def close(self, lease_id: str, *, actor: str, apply: bool = False) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        with contextlib.closing(self._connect()) as connection:
            lease = self._lease(connection, lease_id)
            archive = connection.execute("SELECT * FROM archives WHERE lease_id=? ORDER BY created_at DESC", (lease_id,)).fetchone()
            pr = connection.execute("SELECT * FROM pull_requests WHERE lease_id=?", (lease_id,)).fetchone()
        worktree = Path(lease["worktree_path"])
        status = self.git.text(worktree, "status", "--porcelain") if worktree.exists() else ""
        proof = "archive" if archive and json.loads(archive["restore_test_json"]).get("ok") else ""
        if pr and pr["merge_sha"]:
            repo = self._repo(lease["repository"])
            self.git.run(repo.path, "fetch", "--prune", "origin", repo.default_branch)
            contained = self.git.run(repo.path, "merge-base", "--is-ancestor", lease["current_head_sha"], f"origin/{repo.default_branch}", check=False)
            if contained.returncode == 0:
                proof = "merged"
        if not proof:
            raise BranchManagerError("CLOSE_PROOF_MISSING", "need verified merge reachability or verified archive restore")
        if status and proof != "archive":
            raise BranchManagerError("DIRTY_WORKTREE_HOLD", status[:1200])
        if not apply:
            return {"ok": True, "status": "DRY_RUN", "lease_id": lease_id, "proof": proof,
                    "dirty_state_preserved": bool(status and proof == "archive"),
                    "would_remove": str(worktree), "would_delete_remote": lease["branch_ref"]}
        repo = self._repo(lease["repository"])
        self.git.run(repo.path, "push", "origin", "--delete", lease["branch_ref"])
        if worktree.exists():
            arguments = ["worktree", "remove"]
            if status and proof == "archive":
                arguments.append("--force")
            arguments.append(str(worktree))
            self.git.run(repo.path, *arguments)
        hook_dir = self.hooks_root / lease_id
        if hook_dir.is_dir() and hook_dir.parent.resolve() == self.hooks_root.resolve():
            shutil.rmtree(hook_dir)
        with self._transaction() as connection:
            connection.execute("UPDATE repo_leases SET status='CLOSED' WHERE lease_id=?", (lease_id,))
            remaining = connection.execute(
                "SELECT COUNT(*) FROM repo_leases WHERE work_id=? AND status!='CLOSED'", (lease["work_id"],)
            ).fetchone()[0]
            if int(remaining) == 0:
                final = "CLOSED" if proof == "merged" else "CANCELLED_ARCHIVED"
                connection.execute("UPDATE work_orders SET status=? WHERE work_id=?", (final, lease["work_id"]))
            self._event(connection, "LEASE_CLOSED", actor=actor, repository=lease["repository"],
                        work_id=lease["work_id"], lease_id=lease_id, payload={"proof": proof})
        return {"ok": True, "status": "CLOSED", "lease_id": lease_id, "proof": proof}

    def reconcile(self, *, actor: str = "branch-manager", apply: bool = False) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        with contextlib.closing(self._connect()) as connection:
            leases = [dict(row) for row in connection.execute(
                f"SELECT * FROM repo_leases WHERE status IN ({','.join('?' for _ in ACTIVE_LEASE_STATUSES)})",
                tuple(sorted(ACTIVE_LEASE_STATUSES)),
            ).fetchall()]
        registered = {(lease["repository"], lease["branch_ref"]): lease for lease in leases}
        remote_without_lease: list[dict[str, str]] = []
        lease_without_remote: list[dict[str, str]] = []
        missing_worktrees: list[dict[str, str]] = []
        expired_leases: list[dict[str, str]] = []
        for name, repo in self.repositories.items():
            output = self.git.text(repo.path, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/work")
            remotes = {line.removeprefix("origin/") for line in output.splitlines() if line.strip()}
            expected = {lease["branch_ref"] for lease in leases if lease["repository"] == name}
            remote_without_lease.extend({"repository": name, "branch_ref": branch} for branch in sorted(remotes - expected))
            lease_without_remote.extend({"repository": name, "branch_ref": branch} for branch in sorted(expected - remotes))
        for lease in leases:
            if not Path(lease["worktree_path"]).exists():
                missing_worktrees.append({"lease_id": lease["lease_id"], "worktree_path": lease["worktree_path"]})
            if datetime.fromisoformat(str(lease["expires_at"]).replace("Z", "+00:00")) <= utc_now():
                expired_leases.append({"lease_id": lease["lease_id"], "repository": lease["repository"],
                                       "work_id": lease["work_id"], "expires_at": lease["expires_at"]})
        report = {"remote_without_lease": remote_without_lease, "lease_without_remote": lease_without_remote,
                  "missing_worktrees": missing_worktrees, "expired_leases": expired_leases,
                  "timeout_archives": [], "timeout_archive_failures": [],
                  "active_leases": len(leases), "applied": False}
        if apply and (lease_without_remote or missing_worktrees):
            affected = {item.get("lease_id") for item in missing_worktrees}
            affected.update(
                lease["lease_id"] for key, lease in registered.items()
                if any(item["repository"] == key[0] and item["branch_ref"] == key[1] for item in lease_without_remote)
            )
            with self._transaction() as connection:
                for lease_id in sorted(x for x in affected if x):
                    lease = self._lease(connection, lease_id)
                    connection.execute("UPDATE repo_leases SET status='UNKNOWN_REQUIRES_OWNER' WHERE lease_id=?", (lease_id,))
                    connection.execute("UPDATE work_orders SET status='UNKNOWN_REQUIRES_OWNER' WHERE work_id=?", (lease["work_id"],))
                    self._event(connection, "RECONCILE_HOLD", actor=actor, repository=lease["repository"],
                                work_id=lease["work_id"], lease_id=lease_id, payload=report)
            report["applied"] = True
        if apply and expired_leases:
            for item in expired_leases:
                lease_id = item["lease_id"]
                with self._transaction() as connection:
                    lease = self._lease(connection, lease_id)
                    connection.execute("UPDATE repo_leases SET status='EXPIRED_HOLD' WHERE lease_id=?", (lease_id,))
                    connection.execute("UPDATE work_orders SET status='EXPIRED_HOLD' WHERE work_id=?", (lease["work_id"],))
                    self._event(connection, "LEASE_EXPIRED_HOLD", actor=actor, repository=lease["repository"],
                                work_id=lease["work_id"], lease_id=lease_id,
                                payload={"expires_at": lease["expires_at"], "source": "reconciler"})
                try:
                    archived = self.archive(
                        lease_id, disposition="automatic timeout preservation; no deletion", actor=actor,
                    )
                except BranchManagerError as exc:
                    report["timeout_archive_failures"].append({"lease_id": lease_id, **exc.receipt()})
                else:
                    report["timeout_archives"].append(archived)
            report["applied"] = True
        return {"ok": True, **report}

    def request_exception(
        self, *, requested_by: str, repository: str, capabilities: list[str], reason: str,
        work_id: str = "", ticket: str = "", branch_ref: str = "",
        paths: list[str] | None = None, requested_hours: int = 2,
    ) -> dict[str, Any]:
        """Record an agent request.  A request grants nothing until an owner decision."""
        requested_by = self._identity(requested_by, "requested_by")
        policy = self.repository_policy(repository)
        requested = sorted(set(str(item).strip() for item in capabilities if str(item).strip()))
        if not requested:
            raise BranchManagerError("EXCEPTION_CAPABILITY_REQUIRED", "request at least one scoped capability")
        forbidden = sorted(set(requested) & NON_WAIVABLE_RULES)
        unwired = sorted(set(requested) & PLANNED_EXCEPTION_CAPABILITIES)
        unknown = sorted(set(requested) - EXCEPTION_CAPABILITIES - PLANNED_EXCEPTION_CAPABILITIES - NON_WAIVABLE_RULES)
        if forbidden:
            raise BranchManagerError("RULE_NOT_WAIVABLE", ", ".join(forbidden),
                                     non_waivable_rules=sorted(NON_WAIVABLE_RULES))
        if unwired:
            raise BranchManagerError("EXCEPTION_CAPABILITY_UNWIRED", ", ".join(unwired),
                                     wired_capabilities=sorted(EXCEPTION_CAPABILITIES))
        if unknown:
            raise BranchManagerError("UNKNOWN_EXCEPTION_CAPABILITY", ", ".join(unknown),
                                     allowed_capabilities=sorted(EXCEPTION_CAPABILITIES))
        if len(reason.strip()) < 12:
            raise BranchManagerError("EXCEPTION_REASON_REQUIRED", "a specific reason of at least 12 characters is required")
        if work_id and not WORK_ID_RE.fullmatch(work_id):
            raise BranchManagerError("INVALID_WORK_ID", work_id)
        normalized_paths = sorted(set(self._normal_path(item).rstrip("/") for item in (paths or [])))
        hours = max(1, min(int(requested_hours), 72))
        exception_id = "E-" + uuid.uuid4().hex[:20]
        requested_at = iso()
        requested_expires_at = iso(utc_now() + timedelta(hours=hours))
        canonical_repository = str(policy["repository"])
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO exception_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (exception_id, requested_by, canonical_repository, canonical_json(requested), reason.strip(), work_id,
                 ticket.strip()[:80], branch_ref.strip()[:120], canonical_json(normalized_paths), requested_at,
                 requested_expires_at, "PENDING", "", "", "[]", "", "", 0, 0, ""),
            )
            self._event(connection, "EXCEPTION_REQUESTED", actor=requested_by, repository=canonical_repository,
                        work_id=work_id, payload={"exception_id": exception_id, "capabilities": requested,
                                                   "reason": reason.strip(), "ticket": ticket.strip()[:80],
                                                   "paths": normalized_paths,
                                                   "policy_mode": policy["mode"], "requested_expires_at": requested_expires_at})
        return {"ok": True, "exception_id": exception_id, "status": "PENDING",
                "repository": canonical_repository, "policy": policy, "capabilities": requested,
                "paths": normalized_paths,
                "requested_expires_at": requested_expires_at,
                "next_action": "owner reviews and approves or denies; this request grants no authority"}

    def decide_exception(
        self, exception_id: str, *, decision: str, decided_by: str, reason: str,
        capabilities: list[str] | None = None, expires_hours: int = 2, max_uses: int = 1,
    ) -> dict[str, Any]:
        """Decision from a non-agent surface. Approval may narrow a request, never broaden it."""
        decided_by = self._identity(decided_by, "decided_by")
        verdict = decision.strip().upper()
        if verdict not in {"APPROVE", "DENY"}:
            raise BranchManagerError("INVALID_EXCEPTION_DECISION", "decision must be approve or deny")
        if len(reason.strip()) < 12:
            raise BranchManagerError("EXCEPTION_DECISION_REASON_REQUIRED", "a specific decision reason is required")
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM exception_requests WHERE exception_id=?", (exception_id,)).fetchone()
            if row is None:
                raise BranchManagerError("EXCEPTION_NOT_FOUND", exception_id)
            if row["status"] != "PENDING":
                raise BranchManagerError("EXCEPTION_ALREADY_DECIDED", f"status={row['status']}")
            requested = set(json.loads(row["capabilities_json"]))
            granted = set(capabilities if capabilities is not None else requested) if verdict == "APPROVE" else set()
            if not granted.issubset(requested):
                raise BranchManagerError("EXCEPTION_CANNOT_BROADEN", ", ".join(sorted(granted - requested)))
            requested_deadline = datetime.fromisoformat(str(row["requested_expires_at"]).replace("Z", "+00:00"))
            deadline = min(requested_deadline, utc_now() + timedelta(hours=max(1, min(int(expires_hours), 72))))
            status = "APPROVED" if verdict == "APPROVE" else "DENIED"
            uses = max(1, min(int(max_uses), 10)) if status == "APPROVED" else 0
            connection.execute(
                "UPDATE exception_requests SET status=?,decided_by=?,decision_reason=?,granted_capabilities_json=?,"
                "decided_at=?,expires_at=?,max_uses=? WHERE exception_id=?",
                (status, decided_by, reason.strip(), canonical_json(sorted(granted)), iso(), iso(deadline), uses, exception_id),
            )
            self._event(connection, "EXCEPTION_DECIDED", actor=decided_by, repository=row["repository"],
                        work_id=row["work_id"], payload={"exception_id": exception_id, "status": status,
                                                         "granted_capabilities": sorted(granted),
                                                         "expires_at": iso(deadline), "max_uses": uses,
                                                         "reason": reason.strip()})
        return {"ok": True, "exception_id": exception_id, "status": status,
                "granted_capabilities": sorted(granted), "expires_at": iso(deadline), "max_uses": uses}

    def exception_status(self, exception_id: str = "", *, requested_by: str = "") -> dict[str, Any]:
        query = "SELECT * FROM exception_requests"
        values: tuple[Any, ...] = ()
        if exception_id:
            query += " WHERE exception_id=?"
            values = (exception_id,)
        elif requested_by:
            query += " WHERE requested_by=?"
            values = (self._identity(requested_by, "requested_by"),)
        query += " ORDER BY requested_at DESC LIMIT 100"
        with contextlib.closing(self._connect()) as connection:
            rows = [dict(row) for row in connection.execute(query, values).fetchall()]
        for row in rows:
            for key in ("capabilities_json", "paths_json", "granted_capabilities_json"):
                row[key.removesuffix("_json")] = json.loads(row.pop(key))
            if row["status"] == "APPROVED" and row["expires_at"] and datetime.fromisoformat(row["expires_at"]) <= utc_now():
                row["effective_status"] = "EXPIRED"
            elif row["status"] == "APPROVED" and row["uses"] >= row["max_uses"]:
                row["effective_status"] = "EXHAUSTED"
            else:
                row["effective_status"] = row["status"]
        if exception_id and not rows:
            raise BranchManagerError("EXCEPTION_NOT_FOUND", exception_id)
        return {"ok": True, "exceptions": rows}

    def authorize_exception(
        self, exception_id: str, *, requested_by: str, repository: str, capability: str,
        work_id: str = "", ticket: str = "", branch_ref: str = "", consume: bool = True,
    ) -> dict[str, Any]:
        """Validate an exact approved grant and optionally consume one bounded use."""
        policy = self.repository_policy(repository)
        canonical_repository = str(policy["repository"])
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM exception_requests WHERE exception_id=?", (exception_id,)).fetchone()
            if row is None:
                raise BranchManagerError("EXCEPTION_NOT_FOUND", exception_id)
            if row["status"] != "APPROVED":
                raise BranchManagerError("EXCEPTION_NOT_APPROVED", f"status={row['status']}")
            if row["requested_by"] != requested_by:
                raise BranchManagerError("EXCEPTION_REQUESTER_MISMATCH", requested_by)
            if row["repository"].lower() != canonical_repository.lower():
                raise BranchManagerError("EXCEPTION_REPOSITORY_MISMATCH", canonical_repository)
            granted = set(json.loads(row["granted_capabilities_json"]))
            if capability not in granted:
                raise BranchManagerError("EXCEPTION_CAPABILITY_NOT_GRANTED", capability)
            if row["work_id"] and row["work_id"] != work_id:
                raise BranchManagerError("EXCEPTION_WORK_MISMATCH", work_id)
            if row["ticket"] and row["ticket"] != ticket:
                raise BranchManagerError("EXCEPTION_TICKET_MISMATCH", ticket)
            if row["branch_ref"] and row["branch_ref"] != branch_ref:
                raise BranchManagerError("EXCEPTION_BRANCH_MISMATCH", branch_ref)
            if datetime.fromisoformat(row["expires_at"]) <= utc_now():
                raise BranchManagerError("EXCEPTION_EXPIRED", row["expires_at"])
            if int(row["uses"]) >= int(row["max_uses"]):
                raise BranchManagerError("EXCEPTION_EXHAUSTED", f"uses={row['uses']}/{row['max_uses']}")
            if consume:
                connection.execute("UPDATE exception_requests SET uses=uses+1,last_used_at=? WHERE exception_id=?",
                                   (iso(), exception_id))
                self._event(connection, "EXCEPTION_USED", actor=requested_by, repository=canonical_repository,
                            work_id=work_id, payload={"exception_id": exception_id, "capability": capability,
                                                       "ticket": ticket, "use": int(row["uses"]) + 1})
        return {"ok": True, "exception_id": exception_id, "capability": capability,
                "repository": canonical_repository, "paths": json.loads(row["paths_json"]),
                "consumed": consume}

    def admit_hub_write(
        self, *, repository: str, requested_by: str, exception_id: str = "",
        work_id: str = "", ticket: str = "", branch_ref: str = "",
        paths: list[str] | None = None, consume: bool = True, new_repository: bool = False,
    ) -> dict[str, Any]:
        """Common Hub submit gate for all repository-writing jobs."""
        policy = self.repository_policy(repository, new_repository=new_repository)
        normalized_paths = sorted(set(self._normal_path(item).rstrip("/") for item in (paths or [])))
        if work_id:
            canonical_repository = str(policy["repository"])
            with contextlib.closing(self._connect()) as connection:
                lease = connection.execute(
                    "SELECT * FROM repo_leases WHERE work_id=? AND repository=?",
                    (work_id, canonical_repository),
                ).fetchone()
                if lease is None:
                    raise BranchManagerError("LEASE_NOT_FOUND", f"{work_id}:{canonical_repository}")
                self._assert_live_lease(lease)
            if branch_ref != lease["branch_ref"]:
                raise BranchManagerError("LEASE_REF_MISMATCH",
                                         f"expected {lease['branch_ref']}, got {branch_ref or '<empty>'}")
            worktree = Path(str(lease["worktree_path"]))
            if not worktree.is_dir():
                raise BranchManagerError("WORKTREE_UNAVAILABLE", str(worktree))
            return {
                "ok": True, "decision": "LEASE", "policy": policy,
                "lease": {
                    "lease_id": lease["lease_id"], "work_id": lease["work_id"],
                    "repository": lease["repository"], "branch_ref": lease["branch_ref"],
                    "worktree_path": lease["worktree_path"], "agent_identity": lease["agent_identity"],
                    "expires_at": lease["expires_at"],
                },
                "requested_by": requested_by,
            }
        if policy["mode"] == "observe":
            with self._transaction() as connection:
                self._event(connection, "POLICY_OBSERVED", actor=requested_by or "hub", repository=str(policy["repository"]),
                            work_id=work_id, payload={"ticket": ticket, "canonical_state": policy["canonical_state"],
                                                     "path_scope": normalized_paths})
            return {"ok": True, "decision": "OBSERVE", "policy": policy, "path_scope": normalized_paths}
        if policy["canonical_state"] in {"duplicate", "donor", "archived"} and not exception_id:
            raise BranchManagerError("NONCANONICAL_REPOSITORY",
                                     f"{policy['repository']}: {policy['reason']}; use the canonical Hub project.")
        if policy["mode"] == "hold" and normalized_paths and not exception_id:
            if not ticket:
                raise BranchManagerError("PATH_SCOPED_TICKET_REQUIRED",
                                         "a path-scoped unmanaged-repository job needs a ticket")
            with self._transaction() as connection:
                self._event(connection, "PATH_SCOPED_ADMISSION", actor=requested_by or "hub",
                            repository=str(policy["repository"]), work_id=work_id,
                            payload={"ticket": ticket, "path_scope": normalized_paths,
                                     "canonical_state": policy["canonical_state"]})
            return {"ok": True, "decision": "PATH_SCOPE", "policy": policy,
                    "path_scope": normalized_paths,
                    "constraints": ["isolated_worktree", "no_push", "no_merge", "changed_paths_enforced"]}
        capability = "legacy_hub_write" if policy["mode"] == "enforce" else "unmanaged_repository"
        if not exception_id:
            code = "BRANCH_POLICY_ENFORCED" if policy["mode"] == "enforce" else "BRANCH_POLICY_HOLD"
            raise BranchManagerError(code,
                                     f"{policy['repository']}: {policy['reason']}; request capability {capability} through Hub",
                                     policy=policy, required_exception_capability=capability)
        granted = self.authorize_exception(exception_id, requested_by=requested_by, repository=repository,
                                           capability=capability, work_id=work_id, ticket=ticket,
                                           branch_ref=branch_ref, consume=consume)
        return {"ok": True, "decision": "EXCEPTION", "policy": policy, "exception": granted,
                "path_scope": granted.get("paths") or normalized_paths}

    def status(self, work_id: str = "") -> dict[str, Any]:
        with contextlib.closing(self._connect()) as connection:
            if work_id:
                work = dict(self._work(connection, work_id))
                work["repositories"] = self._work_repositories(connection, work_id)
                work["leases"] = [dict(row) for row in connection.execute(
                    "SELECT * FROM repo_leases WHERE work_id=? ORDER BY repository", (work_id,)
                ).fetchall()]
                for lease in work["leases"]:
                    lease.pop("lease_token_hash", None)
                return {"ok": True, "work_order": work}
            works = [dict(row) for row in connection.execute("SELECT * FROM work_orders ORDER BY created_at DESC").fetchall()]
            counts = {name: int(connection.execute(
                f"SELECT COUNT(*) FROM repo_leases WHERE repository=? AND status IN ({','.join('?' for _ in SLOT_LEASE_STATUSES)})",
                (name, *sorted(SLOT_LEASE_STATUSES)),
            ).fetchone()[0]) for name in self.repositories}
            active = sum(1 for work in works if work["status"] in SLOT_WORK_STATUSES)
        return {"ok": True, "active_work_orders": active,
                "free_global_slots": max(0, MAX_ACTIVE_WORK_ORDERS - active),
                "active_repo_leases": counts,
                "free_repo_slots": {name: max(0, MAX_ACTIVE_REPO_LEASES - count) for name, count in counts.items()},
                "work_orders": works}

    def verify_event_chain(self) -> dict[str, Any]:
        previous = "0" * 64
        checked = 0
        with contextlib.closing(self._connect()) as connection:
            rows = connection.execute("SELECT * FROM events ORDER BY sequence").fetchall()
        for row in rows:
            event = {
                "utc_timestamp": row["utc_timestamp"], "actor": row["actor"], "repository": row["repository"],
                "work_id": row["work_id"], "lease_id": row["lease_id"], "event_type": row["event_type"],
                "payload": json.loads(row["payload_json"]), "previous_event_hash": row["previous_event_hash"],
            }
            expected = sha256_bytes((previous + canonical_json(event)).encode("utf-8"))
            if row["previous_event_hash"] != previous or row["event_hash"] != expected:
                return {"ok": False, "checked": checked, "broken_sequence": row["sequence"]}
            previous = row["event_hash"]
            checked += 1
        return {"ok": True, "checked": checked, "head_hash": previous}

    def backup(self, destinations: list[Path], *, actor: str) -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        unique = []
        for path in destinations:
            resolved = path.resolve()
            if resolved not in unique:
                unique.append(resolved)
        if len(unique) < 2:
            raise BranchManagerError("TWO_BACKUPS_REQUIRED", "two independent destination paths are required")
        receipts = []
        source = self._connect()
        try:
            for destination in unique:
                destination.parent.mkdir(parents=True, exist_ok=True)
                target = sqlite3.connect(destination)
                try:
                    source.backup(target)
                finally:
                    target.close()
                receipts.append({"path": str(destination), "sha256": sha256_file(destination),
                                 "size": destination.stat().st_size})
        finally:
            source.close()
        with self._transaction() as connection:
            self._event(connection, "DATABASE_BACKED_UP", actor=actor, payload={"copies": receipts})
        return {"ok": True, "copies": receipts}

    def emergency_unlock(self, *, actor: str, reason: str, work_id: str = "", lease_id: str = "") -> dict[str, Any]:
        actor = self._identity(actor, "actor")
        if len(reason.strip()) < 12:
            raise BranchManagerError("OVERRIDE_REASON_REQUIRED", "a specific emergency reason is required")
        override_id = "O-" + uuid.uuid4().hex[:20]
        with self._transaction() as connection:
            if work_id:
                self._work(connection, work_id)
            if lease_id:
                lease = self._lease(connection, lease_id)
                work_id = work_id or str(lease["work_id"])
            connection.execute("INSERT INTO emergency_overrides VALUES(?,?,?,?,?,?)",
                               (override_id, actor, reason.strip(), work_id, lease_id, iso()))
            self._event(connection, "EMERGENCY_UNLOCK", actor=actor, work_id=work_id, lease_id=lease_id,
                        payload={"override_id": override_id, "reason": reason.strip()})
        return {"ok": True, "override_id": override_id, "recorded": True,
                "note": "this records the operator override; actor is an audit label, not authentication"}


def default_paths() -> tuple[Path, Path]:
    here = Path(__file__).resolve().parent
    runtime = Path(os.environ.get("AIYE_BRANCH_MANAGER_ROOT", r"C:\AI\llm\aiye-executor\branch-manager"))
    registry = Path(os.environ.get("AIYE_BRANCH_MANAGER_REPOSITORIES", str(here / "branch_manager_repositories.json")))
    return runtime, registry


def manager() -> BranchManager:
    runtime, registry = default_paths()
    return BranchManager(runtime, registry)


def receipt(callable_: Any) -> dict[str, Any]:
    try:
        return callable_()
    except BranchManagerError as exc:
        return exc.receipt()
