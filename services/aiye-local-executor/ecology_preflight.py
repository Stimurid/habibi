"""Machine-readable ecology preflight for aiye-local-executor (v0.1).

Stdlib only. No network, no Proteus entity creation, no Archivarius crawl.
Separates CARRIER (who runs the job) from AUTHORITY (what local sources were read).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA = "AIYE_ECOLOGY_PREFLIGHT_v0.1"
VERDICTS = ("PASS", "PARTIAL", "BLOCKED", "UNKNOWN")
PROJECTS_ROOT = Path(os.environ.get("AIYE_PROJECTS_ROOT", r"C:\projects"))
FORBIDDEN_REPO_NAMES = frozenset({".git", "node_modules", "venv", ".venv"})
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
REPO_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,59}\Z")


def missing_repo_help() -> str:
    root = PROJECTS_ROOT.resolve()
    return ("code mode with mutation requires a repository. A repo is a Git checkout used for "
            "an isolated worktree and commits. Repos must be Git top-level checkouts under "
            f"the projects root {root} (AIYE_PROJECTS_ROOT; default C:\\projects). "
            "If the project already has a repo, pass --repo <path> (or repo in the job spec). "
            "If it is new, pass new_repo: \"<name>\" (CLI: --new-repo <name> or "
            "aiye-exec repo-init <name>). The default place is "
            f"{root}\\<name>; choose a short lowercase name.")


def _is_reparse(path: Path) -> bool:
    """lstat detects Windows junctions as well as symlinks."""
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def new_repo_path(name: str) -> Path:
    """Validate a destination without creating files."""
    if not isinstance(name, str) or not REPO_NAME.fullmatch(name) or name in FORBIDDEN_REPO_NAMES:
        raise ValueError("invalid new_repo name: use 2..60 lowercase letters, digits, dots, underscores or hyphens; no path separators or forbidden names")
    source = PROJECTS_ROOT.absolute()
    for part in (source, *source.parents):
        if os.path.lexists(part) and _is_reparse(part):
            raise ValueError(f"projects root contains a reparse point: {part}")
    root = source.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"projects root is not a directory: {root}")
    path = root / name
    if os.path.lexists(path):
        if _is_reparse(path) or path.resolve(strict=True) != path:
            raise ValueError(f"new_repo path is a reparse point: {path}")
    return path


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stale_lock(lock: Path) -> bool:
    try:
        owner = json.loads((lock / "owner.json").read_text(encoding="utf-8"))
        return not _pid_alive(int(owner["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        # A process can die between mkdir and writing owner.json. Give it time to finish.
        try:
            return time.time() - lock.stat().st_mtime > 30
        except FileNotFoundError:
            return False


@contextlib.contextmanager
def _creation_guard(lock: Path):
    """Serialize lock takeover and creation across processes on this host."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        name = "Global\\AIYE-repo-init-" + hashlib.sha256(str(lock).casefold().encode("utf-8")).hexdigest()
        handle = kernel.CreateMutexW(None, False, name)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateMutexW failed")
        acquired = False
        try:
            result = kernel.WaitForSingleObject(handle, 30000)
            if result not in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED
                raise TimeoutError(f"timed out waiting for creation guard: {lock}")
            acquired = True
            yield
        finally:
            if acquired:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
    else:
        import fcntl

        # The parent directory has a stable inode; no removable sidecar lock is needed.
        fd = os.open(lock.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


@contextlib.contextmanager
def repo_creation(name: str, marker: Path | None = None):
    """Hold the per-name lock through publication and the caller's durable enqueue."""
    path = new_repo_path(name)
    lock = path.parent / f".{name}.init.lock"
    deadline = time.monotonic() + 120
    while True:
        with _creation_guard(lock):
            try:
                lock.mkdir()
                try:
                    (lock / "owner.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
                except BaseException:
                    (lock / "owner.json").unlink(missing_ok=True)
                    lock.rmdir()
                    raise
                break
            except FileExistsError:
                if _is_reparse(lock):
                    raise ValueError(f"new_repo creation lock is a reparse point: {lock}")
                if _stale_lock(lock):
                    abandoned = lock.with_name(lock.name + f".stale-{os.getpid()}-{time.time_ns()}")
                    try:
                        lock.rename(abandoned)
                    except (FileNotFoundError, PermissionError):
                        continue
                    shutil.rmtree(abandoned, onerror=_remove_readonly)
                    # A dead owner may have left staging with later user edits.
                    # Preserve every directory for inspection under a name that
                    # cannot be mistaken for a live initialization attempt.
                    # time_ns() ticks coarsely on Windows: two dirs moved in one tick got one name (WinError 183), so number them
                    for seq, old in enumerate(path.parent.glob(f".{name}.init-*")):
                        if old.is_dir() and not _is_reparse(old):
                            old.rename(path.parent / f".{name}.abandoned-{utc().replace(':', '')}-{time.time_ns()}-{seq}")
                    continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting to initialize {name}")
        time.sleep(0.05)
    staging: Path | None = None
    try:
        path = new_repo_path(name)
        if os.path.lexists(path):
            if _is_reparse(path) or not path.is_dir():
                raise ValueError(f"new_repo path is not a safe directory: {path}")
            try:
                resolved = resolve_repo(str(path))
            except (ValueError, RuntimeError):
                raise ValueError(f"new_repo path exists but is not a Git top-level checkout: {path}") from None
            # Keep caller-side validation and publication errors outside the checkout probe.
            yield resolved, "reused"
            return
        staging = Path(tempfile.mkdtemp(prefix=f".{name}.init-", dir=path.parent))
        _git(staging, "init", "-b", "master")
        (staging / "README.md").write_text(
            f"# {name}\n\nCreated by the AIYE local executor hub for a new code project.\n"
            "This Git repository provides isolated job worktrees and durable commits.\n", encoding="utf-8")
        (staging / "AGENTS.md").write_text(
            f"# {name}\n\nLocal project instructions are not yet defined. Follow the job scope and owner instructions.\n",
            encoding="utf-8")
        (staging / ".proteus").mkdir()
        (staging / ".proteus" / "ENTRY.md").write_text(
            f"# {name}\n\nNo project-specific Proteus entity has been linked yet.\n", encoding="utf-8")
        _git(staging, "add", "README.md", "AGENTS.md", ".proteus/ENTRY.md")
        commit_env = os.environ.copy()
        commit_env.update({
            "GIT_AUTHOR_NAME": "AIYE Executor Hub",
            "GIT_AUTHOR_EMAIL": "aiye-executor@localhost",
            "GIT_COMMITTER_NAME": "AIYE Executor Hub",
            "GIT_COMMITTER_EMAIL": "aiye-executor@localhost",
        })
        _git(staging, "commit", "-m", "Initialize project repository", env=commit_env)
        if marker is not None:
            # Durable intake precedes the atomic rename that publishes the repo.
            # Recovery can identify this exact initial commit even if spec.json
            # was never written.
            receipt = {"name": name, "repo": str(path), "initial_head": _git(staging, "rev-parse", "HEAD")}
            tmp_marker = marker.with_suffix(".tmp")
            with tmp_marker.open("w", encoding="utf-8") as f:
                json.dump(receipt, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_marker, marker)
        new_repo_path(name)
        if os.path.lexists(path):
            raise ValueError(f"new_repo path appeared during initialization: {path}")
        _publish_dir(staging, path)
        staging = None
        yield resolve_repo(str(path)), "created"
    finally:
        # A failed initialization may have left work in staging. Keep it for
        # inspection; a later attempt uses a fresh staging directory.
        # A contender reads owner.json while holding this guard. On Windows an
        # open reader can prevent unlink, so publish lock removal under it too.
        with _creation_guard(lock):
            (lock / "owner.json").unlink(missing_ok=True)
            lock.rmdir()


def init_repo(name: str) -> tuple[Path, str]:
    """Initialize a standalone checkout; submit() uses repo_creation as a transaction."""
    with repo_creation(name) as result:
        return result


def _publish_dir(staging: Path, path: Path, *, attempts: int = 10, pause: float = 0.2) -> None:
    """Rename the staged directory into place, retrying a Windows handle that is not free yet.

    A freshly written git checkout is picked up by the file indexer and the antivirus; while they
    hold a file inside the staging directory the rename fails with WinError 5 (access denied), and
    the intake dies on a lock it does not own. The publication stays atomic: the retry repeats the
    same rename, it never moves a partial tree, and a path that appeared meanwhile is still refused.
    """
    for attempt in range(attempts):
        try:
            staging.rename(path)
            return
        except PermissionError:
            if os.path.lexists(path):
                raise ValueError(f"new_repo path appeared during initialization: {path}") from None
            if attempt == attempts - 1:
                raise
            time.sleep(pause)


def _remove_readonly(func: Callable[..., Any], path: str, exc_info: Any) -> None:
    """Git object files may be read-only on Windows after a failed commit."""
    if not isinstance(exc_info[1], PermissionError):
        raise exc_info[1]
    os.chmod(path, stat.S_IWRITE)
    func(path)


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _git(repo: Path, *args: str, timeout: int = 30, env: dict[str, str] | None = None) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=NO_WINDOW,
        env=env,
    )
    if p.returncode != 0:
        raise RuntimeError("git " + " ".join(args) + " failed: " + p.stderr[-900:])
    return p.stdout.strip()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# Evidence vocabulary: this module can only prove BYTES were read and hashed by this process.
# It never proves that an LLM/agent semantically read, understood, or will comply with a file's
# content, and it never certifies a "FULL_READ" or a successful actor/body mount. `read`/`sha256`
# are kept as-is for backward compatibility; `evidence` is the honest, explicit label.
EVIDENCE_MISSING = "MISSING"
EVIDENCE_BYTES_HASHED = "BYTES_HASHED"
EVIDENCE_UNREADABLE = "UNREADABLE"


def _observe_file(path: Path, *, must_read: bool) -> dict[str, Any]:
    """BYTES_HASHED means this process hashed the file's bytes — nothing more. It is not proof
    that any model semantically read the content, and must never be reported as a certified
    FULL_READ or as evidence of a mounted actor/body."""
    out: dict[str, Any] = {
        "path": str(path), "present": path.is_file(), "read": False, "sha256": None,
        "evidence": EVIDENCE_MISSING,
    }
    if not path.is_file():
        if must_read:
            out["error"] = "missing"
        return out
    try:
        out["sha256"] = _sha256_file(path)
        out["read"] = True
        out["bytes"] = path.stat().st_size
        out["evidence"] = EVIDENCE_BYTES_HASHED
    except OSError as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["read"] = False
        out["evidence"] = EVIDENCE_UNREADABLE
    return out


def _safe_job_output_paths(root: Path | None, job_id: str | None) -> dict[str, Any]:
    if not root or not job_id:
        return {"safe": True, "note": "no job paths yet"}
    try:
        jdir = (root / "jobs" / job_id).resolve()
        wt = (root / "worktrees" / job_id).resolve()
        root_r = root.resolve()
        safe = jdir.is_relative_to(root_r) and wt.is_relative_to(root_r)
        return {"safe": safe, "job_dir": str(jdir), "worktree": str(wt)}
    except (OSError, ValueError) as exc:
        return {"safe": False, "error": str(exc)}


def allowed_projects_roots() -> tuple[Path, ...]:
    """Physical project roots explicitly allowed for repository-backed jobs.

    C:/projects remains the default root. A narrowly scoped secondary root
    supports Projectg's canonical checkout, physically stored on D: while its
    former C: project entry is a junction. Never allow the whole D: volume.
    """
    roots = [PROJECTS_ROOT.resolve()]
    projectg = Path(r"D:\projects\projectg")
    if os.name == "nt" and projectg.is_dir():
        resolved = projectg.resolve(strict=True)
        if resolved not in roots:
            roots.append(resolved)
    try:   # registered projects whose C: folder is a junction to D: (projecth, hestia, dedalum, ...): each real folder, never the volume
        import project_registry
        roots.extend(r for r in project_registry.physical_roots() if r not in roots)
    except Exception:  # noqa: BLE001 - the registry must never break repository checks
        pass
    return tuple(roots)


def _path_has_reparse_component(path: Path) -> bool:
    """Reject an alias supplied as the worktree path, including junction parents."""
    absolute = Path(os.path.abspath(str(path)))
    for part in (absolute, *absolute.parents):
        if os.path.lexists(part) and _is_reparse(part):
            return True
    return False


def _registered_canonical_git_dirs() -> tuple[Path, ...]:
    """Return .git directories belonging to registered canonical checkouts only."""
    try:
        import project_registry
        entries = project_registry.load().get("projects", []) if project_registry.enabled() else []
    except Exception:  # noqa: BLE001 - registry failure closes the exception path
        return ()
    allowed = allowed_projects_roots()
    git_dirs: list[Path] = []
    for entry in entries:
        try:
            canonical = Path(str(entry.get("path") or "")).expanduser().resolve(strict=True)
            git_dir = (canonical / ".git").resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if (any(canonical.is_relative_to(root) for root in allowed)
                and git_dir.is_dir() and git_dir not in git_dirs):
            git_dirs.append(git_dir)
    return tuple(git_dirs)


def _resolve_registered_hw_worktree(supplied: Path, resolved: Path) -> Path:
    """Prove an out-of-root path is an hw/* linked worktree of a registered repo."""
    if _path_has_reparse_component(supplied):
        raise ValueError("repository outside allowed projects roots uses a symlink or junction alias: " + str(supplied))
    top = Path(_git(resolved, "rev-parse", "--show-toplevel")).resolve(strict=True)
    if top != resolved:
        raise ValueError("repository outside allowed projects roots must equal its Git top-level checkout: " + str(top))
    common_raw = Path(_git(resolved, "rev-parse", "--git-common-dir"))
    common = (resolved / common_raw).resolve(strict=True) if not common_raw.is_absolute() else common_raw.resolve(strict=True)
    canonical_git_dirs = _registered_canonical_git_dirs()
    if not any(common == git_dir or common.is_relative_to(git_dir) for git_dir in canonical_git_dirs):
        raise ValueError("linked worktree common-dir is not inside a registered canonical repository .git directory")
    branch = _git(resolved, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch.startswith("hw/"):
        raise ValueError("linked worktree branch must start with hw/")
    return resolved


def resolve_repo(path: str) -> Path:
    supplied = Path(path).expanduser()
    try:
        p = supplied.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError('BLOCKED: repository path missing or inaccessible: ' + str(path)) from exc
    allowed = allowed_projects_roots()
    if not any(p.is_relative_to(root) for root in allowed):
        try:
            return _resolve_registered_hw_worktree(supplied, p)
        except RuntimeError as exc:
            raise ValueError("repository outside allowed projects roots is not an allowed linked worktree: "
                             + ", ".join(map(str, allowed))) from exc
    if p.name in FORBIDDEN_REPO_NAMES:
        raise ValueError("forbidden repository scope: " + p.name)
    top = Path(_git(p, "rev-parse", "--show-toplevel")).resolve()
    if top != p:
        raise ValueError("repo must equal its Git top-level checkout: " + str(top))
    return p


def project_invoked(spec: dict[str, Any]) -> bool:
    if spec.get("repo") or str(spec.get("project_target") or "").strip():
        return True
    if spec.get("mode") == "code":
        return True
    if str(spec.get("actor_mount") or spec.get("named_mount") or "").strip():
        return True
    if spec.get("require_actor_mount"):
        return True
    if str(spec.get("authority_pointer") or "").strip():
        return True
    return False


def run_preflight(
    spec: dict[str, Any],
    *,
    root: Path | None = None,
    job_id: str | None = None,
    phase: str = "submit",
    host: str | None = None,
    repo_resolver: Callable[[str], Path] | None = None,
) -> dict[str, Any]:
    """Build a deterministic preflight record. Raises ValueError only when caller maps BLOCKED to abort."""
    resolver = repo_resolver or resolve_repo
    blocks: list[str] = []
    unresolved: list[str] = []
    host_name = host or socket.gethostname()

    carrier = {
        "role": "CARRIER",
        "host": host_name,
        "client": spec.get("client"),
        "executor_phase": phase,
        "job_id": job_id,
        "agent": spec.get("agent"),
        "kind": spec.get("kind"),
    }
    authority: dict[str, Any] = {
        "role": "AUTHORITY",
        "project_target": str(spec.get("project_target") or "").strip() or None,
        # Honest label for the project_target check below: a text-mention match is a weak,
        # non-semantic signal, never proof of project identity. None while unchecked.
        "project_target_evidence": None,
        "pointer": None,
    }

    mode = spec.get("mode", "audit")
    allow_edits = bool(spec.get("allow_edits"))
    permission = {
        "mode": mode,
        "allow_edits": allow_edits,
        "write_authorized": mode == "code" and allow_edits,
        "code_without_allow_edits": mode == "code" and not allow_edits,
    }
    if permission["code_without_allow_edits"]:
        blocks.append("code mode requires allow_edits=true")

    bounds = {
        "max_seconds": int(spec.get("max_seconds", 3600)),
        "output_paths": _safe_job_output_paths(root, job_id),
    }

    # Mount statuses this module may ever emit: NOT_REQUESTED, NOT_MOUNTED. There is deliberately
    # no "MOUNTED" status here — no local adapter yet proves an actor/body mount, so none is ever
    # claimed. A future Proteus/Archivarius read-only adapter must prove mount independently rather
    # than invent a canonical record from this preflight.
    mount_name = str(spec.get("actor_mount") or spec.get("named_mount") or "").strip() or None
    mount = {"requested": mount_name, "status": "NOT_REQUESTED"}
    if mount_name:
        mount["status"] = "NOT_MOUNTED"
        unresolved.append(f"actor_mount:{mount_name}:no_local_mount_proof")
        if spec.get("require_actor_mount"):
            blocks.append(f"actor mount required but not proven for {mount_name}")

    invoked = project_invoked(spec)
    sources: dict[str, Any] = {"git": None, "agents_md": None, "proteus_entry": None}
    repo_path: Path | None = None

    if not invoked:
        verdict = "PASS"
        record = _assemble(
            verdict, carrier, authority, permission, bounds, sources, mount, blocks, unresolved, spec
        )
        return record

    repo_s = spec.get("repo")
    project_target = authority["project_target"]
    # Chiron prompt-only jobs carry bounded source passages in the prompt; the
    # exact model is enforced earlier by executor.validate. Other project or
    # mounted-context jobs retain the repository requirement.
    chiron_answer_only = (
        str(project_target or "").strip().casefold() == "chiron-didakt"
        and str(mode or "").lower() == "audit"
        and not repo_s
        and not spec.get("actor_mount")
        and not spec.get("goal_doc")
        and not spec.get("drive_tools")
        and not spec.get("tools")
        and not spec.get("allow_edits")
        and str(spec.get("kind") or "").lower() not in ("code", "structured")
        and str(spec.get("role") or "").lower() not in ("implement", "fix")
    )
    if project_target and not repo_s and not chiron_answer_only:
        blocks.append("project_target set but no repo path supplied")
    if mode == "code" and not repo_s:
        blocks.append(missing_repo_help())

    ref = str(spec.get("ref") or "HEAD")
    expected_sha = str(spec.get("ref_sha") or spec.get("expected_ref_sha") or "").strip() or None
    intake_sha = str((((spec.get("ecology_preflight") or {}).get("sources") or {}).get("git") or {}).get(
        "ref_resolved_sha") or "").strip() or None
    pin_validated_at_intake = phase != "execute" or not expected_sha or intake_sha == expected_sha
    if phase == "execute" and expected_sha and not pin_validated_at_intake:
        blocks.append("ref_sha was not validated by the recorded intake preflight")

    if repo_s:
        try:
            repo_path = resolver(str(repo_s))
        except (ValueError, OSError, RuntimeError) as exc:
            blocks.append(f"repo: {exc}")
        else:
            git_info: dict[str, Any] = {
                "repo": str(repo_path),
                "ref_requested": ref,
                "ref_expected_sha": expected_sha,
                "ref_sha_source": (
                    str(spec.get("ref_sha_source") or "caller_input") if expected_sha else None
                ),
                "ref_resolved_sha": None,
                "branch": None,
                "stale_ref": False,
            }
            try:
                if ref == "@after":
                    unresolved.append("ref:@after:resolved_at_worktree_creation")
                else:
                    checkout_ref = str(spec.get("base_sha") or ref) if ref == "HEAD" else ref
                    sha = _git(repo_path, "rev-parse", "--verify", checkout_ref + "^{commit}")
                    git_info["ref_resolved_sha"] = sha
                    if expected_sha and sha != expected_sha:
                        git_info["stale_ref"] = True
                        if phase == "execute" and pin_validated_at_intake:
                            # Intake already proved that the requested ref pointed at this
                            # exact commit. A branch is allowed to advance while a queued job
                            # waits; execution is pinned to expected_sha below rather than
                            # silently following the moving ref or aborting before dispatch.
                            pinned = _git(repo_path, "rev-parse", "--verify",
                                          expected_sha + "^{commit}")
                            git_info["pinned_sha"] = pinned
                            unresolved.append(
                                f"ref:{ref}:advanced_after_intake:{sha[:12]}; "
                                f"executing pinned {pinned[:12]}")
                        else:
                            # Keep both complete digests in the durable preflight record and in the
                            # failure reason. Twelve-character display abbreviations are useful in a
                            # UI, but are not sufficient evidence for a deterministic pinning failure.
                            blocks.append(f"ref_sha mismatch: expected {expected_sha} got {sha}")
                    elif expected_sha and pin_validated_at_intake:
                        # Also prove the pin is still present when the named ref has not moved.
                        git_info["pinned_sha"] = _git(repo_path, "rev-parse", "--verify",
                                                       expected_sha + "^{commit}")
                    with contextlib.suppress(Exception):
                        git_info["branch"] = _git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
            except RuntimeError as exc:
                blocks.append(f"git ref: {exc}")
            sources["git"] = git_info

            agents = _observe_file(repo_path / "AGENTS.md", must_read=True)
            sources["agents_md"] = agents
            if not agents.get("present"):
                # A repo without AGENTS.md is normal (projecte, 2026-12-08: the order was refused for it). The owner-wide
                # rules live in C:\projects\AGENTS.md and the cold entry; flag it, do not stop the work.
                unresolved.append("agents_md:missing_in_project_repo")
            elif not agents.get("read"):
                blocks.append("AGENTS.md present but unreadable in project repo")

            proteus = _observe_file(repo_path / ".proteus" / "ENTRY.md", must_read=False)
            sources["proteus_entry"] = proteus
            if not proteus.get("present"):
                unresolved.append("proteus_entry:missing")

    pointer = str(spec.get("authority_pointer") or "").strip()
    if pointer:
        ptr_path = Path(pointer).expanduser()
        if not ptr_path.is_file():
            blocks.append("authority_pointer file missing: " + pointer)
        else:
            obs = _observe_file(ptr_path, must_read=True)
            authority["pointer"] = obs
            if not obs.get("read"):
                blocks.append("authority_pointer not read")

    if project_target and repo_path and sources.get("agents_md", {}).get("read"):
        # Bounded identity: project name in AGENTS.md is a weak signal only, never sole authority.
        # A match is NOT semantic source identity and never certifies the project was "verified";
        # it only says the string occurs in the file's bytes. A caller must not treat PASS here as
        # resolved identity — see authority.project_target_evidence for the honest label.
        text = (repo_path / "AGENTS.md").read_text(encoding="utf-8", errors="replace")[:8000]
        if project_target.lower() in text.lower():
            authority["project_target_evidence"] = "TEXT_MENTION_WEAK"
        else:
            authority["project_target_evidence"] = "TEXT_MENTION_NOT_FOUND"
            unresolved.append(f"project_target:{project_target}:not_mentioned_in_agents_md")
    elif project_target and not repo_path:
        authority["project_target_evidence"] = "UNVERIFIED_NO_REPO"
        unresolved.append(f"project_target:{project_target}:repo_unresolved")
    elif project_target:
        authority["project_target_evidence"] = "UNVERIFIED_AGENTS_NOT_READ"

    if blocks:
        verdict = "BLOCKED"
    elif unresolved and invoked:
        verdict = "PARTIAL"
    elif invoked:
        verdict = "PASS"
    else:
        verdict = "UNKNOWN"

    return _assemble(verdict, carrier, authority, permission, bounds, sources, mount, blocks, unresolved, spec)


def _assemble(
    verdict: str,
    carrier: dict[str, Any],
    authority: dict[str, Any],
    permission: dict[str, Any],
    bounds: dict[str, Any],
    sources: dict[str, Any],
    mount: dict[str, Any],
    blocks: list[str],
    unresolved: list[str],
    spec: dict[str, Any],
) -> dict[str, Any]:
    if verdict not in VERDICTS:
        verdict = "UNKNOWN"
    return {
        "schema": SCHEMA,
        "verdict": verdict,
        "at": utc(),
        "project_invoked": project_invoked(spec),
        "carrier": carrier,
        "authority": authority,
        "permission": permission,
        "bounds": bounds,
        "sources": sources,
        "mount": mount,
        "blocks": blocks,
        "unresolved": sorted(unresolved),
    }


def publish_status() -> dict[str, Any]:
    """Honest defaults: nothing uploaded without proof."""
    return {
        "github": {"status": "PENDING", "proof": None},
        "drive": {"status": "PENDING", "proof": None},
        "ci": {"status": "PENDING", "proof": None},
        "notification": {"status": "PENDING", "proof": None},
    }


def assert_runnable(preflight: dict[str, Any]) -> None:
    if preflight.get("verdict") == "BLOCKED":
        blocks = preflight.get("blocks") or ["ecology preflight blocked"]
        raise ValueError("ecology preflight BLOCKED: " + "; ".join(blocks))
