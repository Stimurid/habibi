"""The hub's registry of projects: name -> the ONE canonical checkout (owner 2026-12-02, answer to "the chat does not know where to work").

A chat used to hand the hub a raw path or invent one (and a new sibling folder appeared). Now it can say `repo: "scigit"` and the hub
resolves the name, alias or folder name to the canonical path; an unknown name is refused with the list of known projects, and a
NEW project goes through `new_repo` (the existing way), which is refused when its name is a known project, an alias of one, or an
obvious variant of one (`pallada-new`, `hydra-copy`, `scigit-20261202`): that is how fragmentation starts.

The checked-in projects.json is a seed. With AIYE_PROJECT_REGISTRY_FILE set,
that external file is the only source, including for registrations. The launcher
must pass the same absolute path to the service and to dispatch clients.
Initialize it explicitly: `python project_registry.py init <expected-seed-sha256>`.
Alternatively, after provisioning the runtime file, put the exact token
`aiye-project-registry-active-v1` in `<executor-root>/state/project-registry-active`
to activate `<executor-root>/projects.json` in fresh clients and service processes.
The explicit env path takes precedence. No seed merge or fallback happens once
the runtime registry has been explicitly selected.
  {"projects": [{"name", "path", "aliases": [], "default_ref", "proteus", "note", "confirmed"}], "duplicates": [{"path", "of", "note"}]}
A project created through new_repo is appended automatically (register()). Kill switch AIYE_PROJECT_REGISTRY=off.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import ntpath
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SEED_PATH = HERE / "projects.json"
EXECUTOR_ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT") or r"C:\AI\llm\aiye-executor")
REGISTRY_MARKER_TOKEN = b"aiye-project-registry-active-v1"


def _select_runtime_registry() -> tuple[str | None, bool]:
    """At import: explicit env wins; marker asserts activation, never nominates a path."""
    override = os.environ.get("AIYE_PROJECT_REGISTRY_FILE")
    if override:
        return override, False
    marker = EXECUTOR_ROOT / "state" / "project-registry-active"
    runtime = str(EXECUTOR_ROOT / "projects.json")
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None, False
    except OSError:
        return runtime, True
    try:
        if not stat.S_ISREG(info.st_mode) or info.st_size > len(REGISTRY_MARKER_TOKEN) + 2:
            return runtime, True
        with marker.open("rb") as stream:
            value = stream.read(len(REGISTRY_MARKER_TOKEN) + 3)
    except OSError:
        return runtime, True
    return runtime, value not in {
        REGISTRY_MARKER_TOKEN, REGISTRY_MARKER_TOKEN + b"\n", REGISTRY_MARKER_TOKEN + b"\r\n",
    }


CONFIGURED_REGISTRY, REGISTRY_MARKER_INVALID = _select_runtime_registry()
REGISTRY_PATH = Path(CONFIGURED_REGISTRY or SEED_PATH)

# folder-name tails that make a "new" repo a variant of an existing project, not a different one
VARIANT_TOKENS = ("live", "new", "copy", "backup", "bak", "fix", "integration", "integrate", "integrated", "old", "tmp", "temp",
                  "test", "clone", "work", "wt", "donor", "salvage", "candidate", "qa", "review", "main", "v2", "v1", "final")


def enabled() -> bool:
    return os.environ.get("AIYE_PROJECT_REGISTRY", "on").strip().lower() not in ("off", "0", "false", "no")


def _registry_data(raw: bytes, *, strict: bool) -> dict[str, Any]:
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise TypeError("expected an object")
    for key in ("projects", "duplicates"):
        rows = data.get(key, [] if not strict else None)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("invalid array: " + key)
        data[key] = rows
    if strict:
        names: set[str] = set()
        paths: set[str] = set()
        for row in data["projects"]:
            aliases = row.get("aliases", [])
            if (not isinstance(row.get("name"), str) or not row["name"].strip()
                    or not isinstance(row.get("path"), str) or not ntpath.isabs(row["path"])
                    or not isinstance(aliases, list) or any(not isinstance(x, str) for x in aliases)
                    or ("confirmed" in row and not isinstance(row["confirmed"], bool))):
                raise ValueError("invalid project row")
            keys = _names(row)
            key_path = ntpath.normcase(ntpath.normpath(row["path"]))
            if not keys or keys & names or key_path in paths:
                raise ValueError("ambiguous canonical project identity")
            names.update(keys)
            paths.add(key_path)
        for row in data["duplicates"]:
            if not isinstance(row.get("path"), str) or not ntpath.isabs(row["path"]):
                raise ValueError("invalid duplicate row")
    return data


def _runtime_path() -> Path:
    if REGISTRY_MARKER_INVALID:
        raise ValueError("PROJECT_REGISTRY_MARKER_INVALID: activation marker is invalid or unreadable; no source fallback.")
    path = REGISTRY_PATH
    if not path.is_absolute() or path.resolve().is_relative_to(HERE.parents[1]):
        raise ValueError("PROJECT_REGISTRY_RUNTIME_PATH_REQUIRED: use an absolute path outside the source checkout.")
    return path


def load(path: Path | None = None) -> dict[str, Any]:
    strict = path is None and bool(CONFIGURED_REGISTRY)
    actual = _runtime_path() if strict else (path or REGISTRY_PATH)
    try:
        return _registry_data(actual.read_bytes(), strict=strict)
    except (OSError, ValueError, TypeError) as exc:
        if strict:
            raise ValueError("PROJECT_REGISTRY_UNAVAILABLE: configured runtime registry cannot be read or is invalid; "
                             "no source fallback.") from exc
        return {"projects": [], "duplicates": []}


@contextlib.contextmanager
def _write_lock(path: Path):
    lock = path.with_name(path.name + ".lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise ValueError("PROJECT_REGISTRY_BUSY: another writer holds the registry lock; retry or inspect it.") from exc
    try:
        os.close(fd)
        yield
    finally:
        lock.unlink()


def _replace_registry(path: Path, raw: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def initialize_runtime(expected_seed_sha256: str) -> Path:
    """One explicit, pinned migration; never overwrite an existing runtime file."""
    if not CONFIGURED_REGISTRY:
        raise ValueError("PROJECT_REGISTRY_RUNTIME_PATH_REQUIRED: set AIYE_PROJECT_REGISTRY_FILE first.")
    path = _runtime_path()
    raw = SEED_PATH.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_seed_sha256.casefold():
        raise ValueError("PROJECT_REGISTRY_SEED_SHA_MISMATCH: no migration performed.")
    _registry_data(raw, strict=True)
    with _write_lock(path):
        if path.exists() or path.is_symlink():
            raise ValueError("PROJECT_REGISTRY_ALREADY_INITIALIZED: no migration performed.")
        _replace_registry(path, raw)
    return path


def norm(text: Any) -> str:
    return re.sub(r"[^0-9a-zа-яё]", "", str(text or "").lower())


def core(text: Any) -> str:
    """The name without dates and variant words: `Pallada-Admin-Mint-20261123` -> `palladaadminmint`; `hydra-copy` -> `hydra`."""
    parts = [p for p in re.split(r"[-_. ]+", str(text or "").lower()) if p]
    parts = [p for p in parts if not re.fullmatch(r"\d{6,8}|\d{8}_\d{6}", p)]
    while len(parts) > 1 and parts[-1] in VARIANT_TOKENS:
        parts.pop()
    return norm("".join(parts))


def _names(entry: dict[str, Any]) -> set[str]:
    out = {norm(entry.get("name"))}
    out.update(norm(a) for a in entry.get("aliases") or [])
    path = str(entry.get("path") or "")
    if path:
        out.add(norm(Path(path).name))
    out.discard("")
    return out


def find(name: Any, data: dict[str, Any] | None = None) -> dict[str, Any] | None:
    key = norm(name)
    if not key:
        return None
    for entry in (data or load())["projects"]:
        if key in _names(entry):
            return entry
    return None


def looks_like_path(value: str) -> bool:
    return bool(re.search(r"[\\/:]", value)) or value.startswith(".")


def known_text(data: dict[str, Any] | None = None, limit: int = 60) -> str:
    items = (data or load())["projects"]
    names = ", ".join(sorted(str(p.get("name")) for p in items)[:limit])
    return names or "(the registry is empty)"


def github_origin_slug(value: Any) -> str:
    match = re.fullmatch(r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?",
                         str(value or ""), re.I)
    return match[1].casefold() if match else ""


def checkout_identity(value: Any, data: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Match only a registered identity; a GitHub slug is not a filesystem path."""
    if not enabled() or not value:
        return None
    data = load() if data is None else data
    key = str(value).strip()
    slug = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)?([\w.-]+/[\w.-]+?)(?:\.git)?/?", key, re.I)
    if slug:
        for entry in data["projects"]:
            if str(entry.get("slug") or "").casefold() == slug[1].casefold():
                return entry
    if looks_like_path(key):
        if not ntpath.isabs(key) and not Path(key).is_absolute():
            return None
        path_key = ntpath.normcase(ntpath.normpath(key))
        for entry in data["projects"]:
            if entry.get("path") and ntpath.normcase(ntpath.normpath(entry["path"])) == path_key:
                return entry
        return None
    return find(key, data) or find_via_world(key, data)


def resolve_repo(value: Any) -> str:
    """repo argument -> a path. A path is returned unchanged (the old behaviour); a bare name is looked up; unknown -> refusal."""
    text = str(value or "").strip()
    if not text or not enabled():
        return text
    data = load()
    entry = checkout_identity(text, data)
    if entry and entry.get("confirmed", True) and entry.get("path"):
        return str(entry["path"])
    if entry:
        raise ValueError("PROJECT_UNCONFIRMED: request canonical registration through Hub; nothing was queued.")
    if looks_like_path(text) and (Path(text).is_absolute() or ntpath.isabs(text)):
        return text  # Existing filesystem/preflight and branch-policy guards still apply.
    raise ValueError(
        f"UNKNOWN_PROJECT: '{text}' is not a project the hub knows. Known projects: {known_text(data)}. "
        "Pick one of them (name or alias), or pass the full path of an existing checkout. If this is a NEW project, "
        "send mode=code with new_repo=\"<short-lowercase-name>\" instead of repo; the hub creates and registers it. Nothing was queued.")


def check_new_name(name: Any) -> None:
    """Refuse a new_repo that duplicates a known project (same name or alias, or a variant of it); everything else is a new project."""
    if not enabled():
        return
    text = str(name or "").strip()
    data = load()
    entry = find(text, data)
    if entry is not None and str(entry.get("note") or "").startswith("created by job") and norm(text) == norm(entry.get("name")):
        return   # the same new_repo sent again (a retry after a failed submit): repo_creation handles the existing checkout
    if entry is None:
        c = core(text)
        for cand in data["projects"]:
            if c and c != norm(text) and c in {core(n) for n in _names(cand)} | _names(cand):
                entry = cand
                break
    if entry is not None:
        raise ValueError(
            f"PROJECT_EXISTS: '{text}' is already the project '{entry.get('name')}' ({entry.get('path')}); do not create another folder. "
            f"Work in it with repo=\"{entry.get('name')}\" (new branches belong inside it). Known projects: {known_text(data)}. "
            "If this really is a different project, choose a name that is not a variant of that one. Nothing was queued.")


def register(name: str, path: str, *, aliases: list[str] | None = None, note: str = "", confirmed: bool = True,
             registry: Path | None = None) -> bool:
    """Append a project (used after new_repo). Returns False when it was already there."""
    reg = registry or (_runtime_path() if CONFIGURED_REGISTRY else REGISTRY_PATH)
    try:   # a throwaway checkout (a test, a scratch run) is never a project
        if Path(path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()) and registry is None:
            return False
    except (OSError, ValueError):
        pass
    path_key = ntpath.normcase(ntpath.normpath(path))
    candidate = {"name": name, "path": str(path), "aliases": aliases or [], "default_ref": "", "proteus": "",
                 "note": note, "confirmed": confirmed}
    with _write_lock(reg):
        data = load(registry)
        if find(name, data) is not None:
            return False
        names = _names(candidate)
        if any(names & _names(entry) for entry in data["projects"]):
            raise ValueError("PROJECT_REGISTRY_CONFLICT: alias or checkout name is already registered.")
        for entry in data["projects"] + data["duplicates"]:
            other = str(entry.get("path") or "")
            if other and (path_key == ntpath.normcase(ntpath.normpath(other))
                          or Path(path).resolve() == Path(other).resolve()):
                raise ValueError("PROJECT_REGISTRY_CONFLICT: path is already registered or reserved as a duplicate.")
            if other and entry in data["duplicates"] and names & _names(entry):
                raise ValueError("PROJECT_REGISTRY_CONFLICT: name is reserved by an explicit duplicate.")
        data["projects"].append(candidate)
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if CONFIGURED_REGISTRY and registry is None:
            _registry_data(raw, strict=True)
        _replace_registry(reg, raw)
    return True


def _world_root() -> Path | None:
    """Proteus entities folder (read-only); AIYE_WORLD_ENTITIES overrides, absent folder = no world."""
    raw = os.environ.get("AIYE_WORLD_ENTITIES") or str(Path.home() / ".aiye" / "world" / "entities")
    path = Path(raw)
    return path if path.is_dir() else None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def world_entities_named(name: Any, world: Path | None = None) -> list[str]:
    """Ids of Proteus entities whose id tail, display name or alias is `name` (normalized). Read-only."""
    key = norm(name)
    world = world or _world_root()
    if not key or world is None:
        return []
    out = []
    try:
        dirs = [d for d in world.iterdir() if d.name.startswith("entity.") and d.is_dir()]
    except OSError:
        return []
    for d in dirs:
        ident = _read_json(d / "identity.json")
        names = {norm(d.name.split(".", 2)[-1]), norm(ident.get("display_name"))}
        names.update(norm(a) for a in ident.get("aliases") or [])
        if key in names:
            out.append(d.name)
    return out


def find_via_world(name: Any, data: dict[str, Any] | None = None, world: Path | None = None) -> dict[str, Any] | None:
    """A name the registry does not know, but a Proteus entity does (`Агентум` -> entity.agentum -> its checkout -> the project).
    Only a unique registered project counts; a miss or an ambiguity is None, never a guess."""
    world = world or _world_root()
    ids = world_entities_named(name, world)
    if not ids or world is None:
        return None
    data = data or load()
    hits: dict[int, dict[str, Any]] = {}
    for eid in ids:
        for entry in data["projects"]:
            if str(entry.get("proteus") or "") == eid:
                hits[id(entry)] = entry
        for row in _read_json(world / eid / "projects.json").get("projects") or []:
            want = ntpath.normcase(ntpath.normpath(str(row.get("project_path") or "")))
            for entry in data["projects"]:
                if entry.get("path") and ntpath.normcase(ntpath.normpath(entry["path"])) == want:
                    hits[id(entry)] = entry
    return next(iter(hits.values())) if len(hits) == 1 else None


def _origin_slug(checkout: Path) -> str:
    """GitHub slug of origin read from .git/config (no subprocess); '' when absent."""
    cfg = checkout / ".git" / "config"
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    block = re.search(r'\[remote "origin"\]([^\[]*)', text)
    url = re.search(r"url\s*=\s*(\S+)", block[1]) if block else None
    return github_origin_slug(url[1]) if url else ""


def auto_register_checkout(path: Any, projects_root: str = r"C:\projects") -> bool:
    """First order from an unregistered checkout: add it, but only when it is plainly a project and not a task clone:
    a direct child of the projects folder, a git repo, folder name = the GitHub repo name under OWNER, no leading `_`/`.`.
    Never raises; False when nothing was added. The record says it was automatic."""
    try:
        if not enabled() or not CONFIGURED_REGISTRY or not path:
            return False
        text = str(path)
        if not ntpath.isabs(text) or ntpath.normcase(ntpath.dirname(ntpath.normpath(text))) != ntpath.normcase(ntpath.normpath(projects_root)):
            return False
        name = ntpath.basename(ntpath.normpath(text))
        if name.startswith(("_", ".")) or not (Path(text) / ".git").exists():
            return False
        slug = _origin_slug(Path(text))
        if not slug.startswith("owner/") or slug.split("/", 1)[1] != name.casefold():
            return False
        if checkout_identity(text) is not None or find(name) is not None:
            return False
        ids = world_entities_named(name)
        done = register(name, text, note=f"auto-registered at first order (origin {slug})", confirmed=True)
        if done and len(ids) == 1:
            set_proteus(name, ids[0])
        return done
    except (OSError, ValueError, TypeError):
        return False


def set_proteus(name: str, entity_id: str, registry: Path | None = None) -> bool:
    """Fill an empty `proteus` link on an existing record; never overwrites a non-empty one."""
    reg = registry or (_runtime_path() if CONFIGURED_REGISTRY else REGISTRY_PATH)
    with _write_lock(reg):
        data = load(registry)
        entry = find(name, data)
        if entry is None or entry.get("proteus"):
            return False
        entry["proteus"] = entity_id
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if CONFIGURED_REGISTRY and registry is None:
            _registry_data(raw, strict=True)
        _replace_registry(reg, raw)
    return True


def physical_roots(data: dict[str, Any] | None = None) -> list[Path]:
    """Real folders of registered projects that are reached through a junction/symlink (C:\\projects\\projecth -> D:\\projects\\projecth).
    ecology_preflight.allowed_projects_roots() adds them: each is exactly ONE registered project, never a whole volume (owner 2026-12-02)."""
    out: list[Path] = []
    if not enabled():
        return out
    for entry in (data or load())["projects"]:
        try:
            logical = Path(str(entry.get("path") or ""))
            real = logical.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if str(logical) and real != Path(os.path.abspath(str(logical))) and real not in out:
            out.append(real)
    return out


def catalog(data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    data = data or load()
    return [{"name": p.get("name"), "aliases": p.get("aliases") or [], "path": p.get("path"),
             "default_ref": p.get("default_ref") or "", "note": p.get("note") or "",
             "exists": bool(p.get("path")) and Path(str(p["path"])).exists(),
             "confirmed": p.get("confirmed", True)} for p in data["projects"]]


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "init":
        try:
            print(initialize_runtime(argv[2]))
        except (OSError, ValueError, TypeError) as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0
    if len(argv) >= 2 and argv[1] == "list":
        for p in catalog():
            print(f"{p['name']:28} {'ok ' if p['exists'] else 'MISSING'} {p['path']}  {p['aliases']}")
        return 0
    if len(argv) >= 3 and argv[1] == "check":
        try:
            print(resolve_repo(argv[2]))
        except ValueError as exc:
            print(exc)
        try:
            check_new_name(argv[2])
            print("as new_repo: allowed")
        except ValueError as exc:
            print("as new_repo:", exc)
        return 0
    print("usage: project_registry.py list | check <name> | init <expected-seed-sha256>")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
