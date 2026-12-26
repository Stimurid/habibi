"""Named acceptance procedures: an organ job that runs an owner-registered command (2026-11-25).

Why: a chat (ChatGPT) that pasted large scripts with bot tokens and Telethon into a hub call was blocked by the
provider's safety checks before anything ran. The logic now lives here, on AORUS, under the owner's control; a chat
sends only a procedure name and allowed parameters, and gets a structured receipt back.

A procedure is a PASSPORT file `procedures/<id>.json` in this repository (committing it is the owner's approval):

    id, title, project, owner_grant {by, date, scope}      who allowed what
    repo, ref (full commit SHA)                            exactly which code runs; a disposable detached worktree
    host {ssh, base, python} (optional)                    run on another host: git archive -> $HOME/<base>/run-<job>
    command [argv], env {NAME: value}, max_seconds         `{python}` = interpreter (see `interpreter`), `{wt}` = code folder, `{param}`
    params {name: {"enum": [...], "default": ...}}         the only values a caller may choose
           or {name: {"pattern": "<full-match regex>", "max_len": N, "multiline": bool}}  bounded free value
    secret_refs [local paths]                              checked to exist, never read, never returned
    live: bool                                             label only: touches a real outside service (shown in receipt)
    test_bounds, acceptance {exit_code, require_regex, forbid_regex}, cleanup   text + machine checks
    stdout_chars (optional, <=20000)                       how much of stdout the receipt keeps (default 4000)

No extra switch: a committed passport IS the permission (owner 2026-11-25: no manual gates). Any caller may run it.

Passports in a PROJECT repo (2026-11-26): `hub-procedures/<id>.json` committed in the project itself. The caller passes
only `repo` + `ref` (commit/branch, pinned to a full SHA at submit); the hub reads the passport from that commit.
Inside such a passport `repo` and `ref` default to that same repo and commit. Why: a chat that WROTE a passport (account,
credential vault, invitation text) through a hub call was blocked like the scripts were; now the passport is written in
the project by the hub's own agent (executor_order) and the chat never carries its text.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pipeline

HERE = Path(__file__).resolve().parent
PROC_DIR = Path(os.environ.get("AIYE_PROCEDURES_DIR") or HERE / "procedures")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{2,60}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TAIL = 4000


def hub_root() -> Path:
    return Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))


PROJECT_DIR = "hub-procedures"
SEP = "::"


def pin(repo: str, ref: str) -> tuple[str, str]:
    """A project repo + any commit-ish -> (absolute repo path, full commit SHA)."""
    path = Path(os.path.expandvars(str(repo or ""))).expanduser()
    if not str(repo or "").strip() or not path.is_dir():
        raise ValueError(f"repo not found: {repo!r}")
    r = _git(str(path), "rev-parse", "--verify", "--end-of-options", f"{ref or 'HEAD'}^{{commit}}")
    if r.returncode != 0:
        raise ValueError(f"{repo}: no commit {ref!r}")
    return str(path.resolve()), r.stdout.strip()


def source_of(pid: str, repo: str | None = None, sha: str | None = None) -> str:
    return SEP.join([repo, sha, pid]) if repo else pid


def parse_source(source: str) -> tuple[str, str | None, str | None]:
    parts = str(source or "").split(SEP)
    return (parts[2], parts[0], parts[1]) if len(parts) == 3 else (str(source or ""), None, None)


def _read_passport(pid: str, repo: str | None, sha: str | None) -> tuple[dict[str, Any], str]:
    if not repo:
        path = PROC_DIR / f"{pid}.json"
        if not path.is_file():
            raise ValueError(f"unknown procedure {pid!r}; see executor_procedures")
        return json.loads(path.read_text(encoding="utf-8-sig")), path.name
    if not SHA_RE.match(sha or ""):
        raise ValueError(f"{pid}: project passport needs a full commit SHA")
    r = _git(repo, "show", f"{sha}:{PROJECT_DIR}/{pid}.json")
    if r.returncode != 0:
        raise ValueError(f"no {PROJECT_DIR}/{pid}.json in {repo} at {sha[:12]}")
    data = json.loads(r.stdout.lstrip("\ufeff"))
    data.setdefault("repo", repo)
    data.setdefault("ref", sha)
    data["passport_from"] = {"repo": repo, "commit": sha, "path": f"{PROJECT_DIR}/{pid}.json"}
    return data, f"{repo}@{sha[:12]}:{PROJECT_DIR}/{pid}.json"


def load(pid: str, repo: str | None = None, sha: str | None = None) -> dict[str, Any]:
    if repo is None and SEP in str(pid or ""):
        pid, repo, sha = parse_source(pid)
    if not ID_RE.match(pid or ""):
        raise ValueError(f"bad procedure id {pid!r}")
    data, name = _read_passport(pid, repo, sha)
    if data.get("id") != pid:
        raise ValueError(f"passport {name} has id {data.get('id')!r}")
    if not SHA_RE.match(str(data.get("ref") or "")):
        raise ValueError(f"{pid}: ref must be a full 40-hex commit SHA")
    if not isinstance(data.get("command"), list) or not data["command"]:
        raise ValueError(f"{pid}: command must be a non-empty argv list")
    return data


def catalog(repo: str | None = None, ref: str | None = None) -> list[dict[str, Any]]:
    out = []
    if repo:
        repo, sha = pin(repo, ref or "HEAD")
        r = _git(repo, "ls-tree", "--name-only", sha, f"{PROJECT_DIR}/")
        ids = sorted(Path(x).stem for x in r.stdout.splitlines() if x.endswith(".json"))
    else:
        sha, ids = None, [p.stem for p in sorted(PROC_DIR.glob("*.json"))]
    for pid in ids:
        try:
            p = load(pid, repo, sha)
        except (ValueError, OSError) as exc:
            out.append({"id": pid, "error": str(exc)})
            continue
        out.append({"id": p["id"], "title": p.get("title"), "project": p.get("project"),
                    "live": bool(p.get("live")),
                    "params": p.get("params") or {}, "test_bounds": p.get("test_bounds"),
                    "acceptance": p.get("acceptance"), "cleanup": p.get("cleanup"),
                    "owner_grant": p.get("owner_grant"), "ref": p["ref"], "max_seconds": p.get("max_seconds"),
                    **({"call": {"name": pid, "repo": repo, "ref": sha}} if repo else {})})
    return out


def resolve_params(p: dict[str, Any], given: dict[str, Any] | None) -> dict[str, str]:
    spec = p.get("params") or {}
    given = dict(given or {})
    extra = sorted(set(given) - set(spec))
    if extra:
        raise ValueError(f"{p['id']}: unknown params {extra}; allowed {sorted(spec)}")
    out = {}
    for name, rule in spec.items():
        value = given.get(name, rule.get("default"))
        if value is None:
            raise ValueError(f"{p['id']}: param {name!r} is required")
        value = str(value)
        if "pattern" in rule:
            # A free value the passport bounds by a full-match regex (2026-11-26: a Telegram chat id, a search
            # phrase, a message text). max_len (default 200, at most 4000); control characters are refused except
            # newline/tab when the rule says multiline. It always lands in ONE argv item, substituted once.
            limit = min(int(rule.get("max_len") or 200), 4000)
            ctrl = r"[\x00-\x08\x0b-\x1f]" if rule.get("multiline") else r"[\x00-\x1f]"
            if (len(value) > limit or re.search(ctrl, value)
                    or not re.fullmatch(str(rule["pattern"]), value, re.S)):
                raise ValueError(f"{p['id']}: param {name!r} must match {rule['pattern']} (max {limit} chars)")
        elif value not in [str(v) for v in rule.get("enum") or []]:
            raise ValueError(f"{p['id']}: param {name!r} must be one of {rule.get('enum')}")
        out[name] = value
    return out


# --- organ runner ---------------------------------------------------------------------------------------------------

def _git(repo: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def interpreter(p: dict[str, Any]) -> str:
    """`{python}` of a LOCAL procedure. A project passport gets the interpreter its project declares in
    `.aiye/pipeline.json` at the SAME pinned commit (2026-12-26, pantheon-runtimes issue 6: the project's procedures
    require it, the hub handed them its own). Hub passports and projects declaring none keep the hub's Python.
    A declared but unusable interpreter is refused, never silently replaced."""
    if not p.get("passport_from"):
        return sys.executable
    r = _git(p["repo"], "show", f"{p['ref']}:{pipeline.PROJECT_CONFIG}")
    if r.returncode != 0:
        return sys.executable
    try:
        value = json.loads(r.stdout.lstrip("\ufeff")).get("python")
    except (ValueError, AttributeError):
        raise ValueError(f"{p['id']}: {pipeline.PROJECT_CONFIG} at {p['ref'][:12]} is not a JSON object")
    if value in (None, "python", "python3"):
        return sys.executable
    why = pipeline.project_python_refusal(value, Path(p["repo"]))
    if why:
        raise ValueError(f"{p['id']}: {why}")
    return str(Path(value))


def _subst(value: str, wt: Path, params: dict[str, str], python: str = sys.executable) -> str:
    """One pass: a value that itself contains "{name}" is never substituted again."""
    table = {"python": python, "wt": str(wt), **params}
    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: table.get(m.group(1), m.group(0)), value)


def _pytest_summary(text: str) -> dict[str, int]:
    tail = text[-2000:]
    out = {k: int(n) for n, k in re.findall(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed)", tail)}
    ran = re.search(r"Ran (\d+) tests?", tail)                     # unittest
    if ran:
        out["ran"] = int(ran.group(1))
        for k, n in re.findall(r"(failures|errors|skipped)=(\d+)", tail[-300:]):
            out[k] = int(n)
    return out


# --- where a procedure runs: AORUS (local) or another host over SSH --------------------------------------------------

class LocalPlace:
    """Disposable detached git worktree on AORUS."""

    def __init__(self, p: dict[str, Any], workdir: Path):
        self.p, self.wt, self.python = p, Path(workdir) / f"proc-{p['id']}", sys.executable   # run() sets it

    def label(self) -> str:
        return "aorus"

    def missing_secrets(self) -> list[str]:
        return [s for s in self.p.get("secret_refs") or [] if not Path(os.path.expandvars(s)).expanduser().exists()]

    def prepare(self) -> str:
        add = _git(self.p["repo"], "worktree", "add", "--detach", str(self.wt), self.p["ref"])
        return "" if add.returncode == 0 else "worktree add failed: " + (add.stderr or add.stdout).strip()[:400]

    def execute(self, argv: list[str], env: dict[str, str], limit: int) -> tuple[int | None, str, str]:
        full = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", **env}
        try:
            proc = subprocess.run(argv, cwd=str(self.wt), env=full, capture_output=True, text=True, timeout=limit,
                                  encoding="utf-8", errors="replace")
            return proc.returncode, proc.stdout or "", proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            return None, str(exc.stdout or ""), f"TIMEOUT after {limit}s"

    def cleanup(self) -> dict[str, Any]:
        rm = _git(self.p["repo"], "worktree", "remove", "--force", str(self.wt))
        if self.wt.exists():
            shutil.rmtree(self.wt, ignore_errors=True)
            _git(self.p["repo"], "worktree", "prune")
        return {"removed": not self.wt.exists(), "git_rc": rm.returncode}


def _ssh_argv(target: str, script: str) -> list[str]:
    """Tests replace this with a local bash; production uses the owner's SSH key / Tailscale SSH."""
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", target, script]


def _remote(target: str, script: str, data: bytes | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(_ssh_argv(target, script), input=data if data is not None else b"",
                          capture_output=True, timeout=timeout)


def _txt(b: bytes | None) -> str:
    return (b or b"").decode("utf-8", errors="replace")


class SshPlace:
    """`git archive` of the pinned commit unpacked into a private run folder on the host, removed afterwards.

    Passport: "host": {"ssh": "user@host", "base": "<folder under $HOME>", "python": "/usr/bin/python3"}.
    """

    def __init__(self, p: dict[str, Any], run_id: str):
        h = p["host"]
        self.p, self.target, self.python = p, h["ssh"], h.get("python") or "python3"
        self.base, self.run_id = h["base"].strip("/"), run_id
        self.dir = self.wt = ""

    def label(self) -> str:
        return self.target

    def health(self) -> str:
        try:
            r = _remote(self.target, "true", timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"host {self.target} unreachable: {type(exc).__name__}"
        return "" if r.returncode == 0 else f"host {self.target} unreachable: {_txt(r.stderr).strip()[:200]}"

    def missing_secrets(self) -> list[str]:
        refs = self.p.get("secret_refs") or []
        if not refs:
            return []
        script = 'cd "$HOME" && ' + "; ".join(f"{{ test -e {shlex.quote(r)} || echo {shlex.quote(r)}; }}" for r in refs)
        r = _remote(self.target, script, timeout=30)
        return [x for x in _txt(r.stdout).splitlines() if x.strip()] if r.returncode == 0 else list(refs)

    def prepare(self) -> str:
        arch = subprocess.run(["git", "-C", self.p["repo"], "archive", "--format=tar.gz", self.p["ref"]],
                              capture_output=True, timeout=120)
        if arch.returncode != 0:
            return "git archive failed: " + _txt(arch.stderr).strip()[:300]
        run = shlex.quote(f"{self.base}/run-{self.run_id}")
        script = f'set -e; umask 077; cd "$HOME"; mkdir -p {run}/code; tar -xzf - -C {run}/code; cd {run}; pwd'
        r = _remote(self.target, script, arch.stdout, timeout=300)
        if r.returncode != 0:
            return "upload failed: " + _txt(r.stderr).strip()[:300]
        self.dir = _txt(r.stdout).strip().splitlines()[-1]
        self.wt = self.dir + "/code"
        return ""

    def execute(self, argv: list[str], env: dict[str, str], limit: int) -> tuple[int | None, str, str]:
        full = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", **env}
        assigns = " ".join(f"{k}={shlex.quote(v)}" for k, v in full.items())
        script = (f"cd {shlex.quote(self.wt)} && exec timeout {int(limit)} env {assigns} "
                  + " ".join(shlex.quote(a) for a in argv))
        try:
            r = _remote(self.target, script, timeout=limit + 60)
        except subprocess.TimeoutExpired:
            return None, "", f"TIMEOUT after {limit}s (ssh)"
        if r.returncode == 124:
            return None, _txt(r.stdout), _txt(r.stderr) + f"\nTIMEOUT after {limit}s"
        return r.returncode, _txt(r.stdout), _txt(r.stderr)

    def cleanup(self) -> dict[str, Any]:
        if not self.dir:
            return {"removed": True, "host": self.target}
        if not self.dir.endswith(f"/{self.base}/run-{self.run_id}"):
            return {"removed": False, "host": self.target, "error": f"unexpected run dir {self.dir!r}, not removed"}
        q = shlex.quote(self.dir)
        try:
            r = _remote(self.target, f"rm -rf -- {q} && test ! -e {q}", timeout=60)
            return {"removed": r.returncode == 0, "host": self.target}
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"removed": False, "host": self.target, "error": type(exc).__name__}


def place_for(p: dict[str, Any], workdir: Path, run_id: str):
    return SshPlace(p, run_id) if p.get("host") else LocalPlace(p, workdir)


class ProcedureRunner:
    name = "procedure"

    def validate(self, spec: dict[str, Any]) -> None:
        p = load(str(spec.get("source") or ""))
        resolve_params(p, spec.get("params"))

    def health(self, spec: dict[str, Any] | None = None) -> tuple[bool, str]:
        try:
            p = load(str((spec or {}).get("source") or ""))
        except (ValueError, OSError) as exc:
            return False, f"procedure not runnable: {exc}"
        if not Path(p["repo"]).is_dir():
            return False, f"procedure repo missing: {p['repo']}"
        if p.get("host"):
            why = SshPlace(p, "health").health()
            if why:
                return False, why
        return True, ""

    def run(self, spec: dict[str, Any], folder: Path, workdir: Path) -> dict[str, Any]:
        started = time.time()
        p = load(str(spec["source"]))
        receipt: dict[str, Any] = {"ok": False, "name": self.name, "procedure": p["id"], "title": p.get("title"),
                                   "project": p.get("project"), "repo": p["repo"], "ref": p["ref"],
                                   "live": bool(p.get("live")), "owner_grant": p.get("owner_grant"),
                                   "test_bounds": p.get("test_bounds"), "criteria": [], "cleanup": {},
                                   "passport_from": p.get("passport_from") or {"hub": f"procedures/{p['id']}.json"}}
        try:
            params = resolve_params(p, spec.get("params"))
        except ValueError as exc:
            return {**receipt, "reason": str(exc)}
        import server_dependency_guard
        try:
            server_dependency_guard.check({**p, "params": params})
        except ValueError as exc:
            return {**receipt, "reason": str(exc)}
        receipt["params"] = params
        place = place_for(p, workdir, re.sub(r"[^a-z0-9-]", "", folder.name.lower())[-24:] or "run")
        receipt["host"] = place.label()
        missing = place.missing_secrets()
        receipt["secret_refs"] = {"count": len(p.get("secret_refs") or []), "missing": missing}
        if missing:
            return {**receipt, "reason": "SECRET_REF_MISSING (paths only, contents never read)"}
        if not p.get("host"):
            try:
                place.python = interpreter(p)
            except ValueError as exc:
                return {**receipt, "reason": str(exc)}
            receipt["python"] = place.python
        why = place.prepare()
        try:
            if why:
                return {**receipt, "reason": why}
            argv = [_subst(a, place.wt, params, place.python) for a in p["command"]]
            env = {k: _subst(str(v), place.wt, params, place.python) for k, v in (p.get("env") or {}).items()}
            receipt["command"] = [a.replace(place.python, "{python}") for a in argv]
            limit = int(p.get("max_seconds") or 900)
            rc, out, err = place.execute(argv, env, limit)
            (folder / "procedure_stdout.log").write_text(out, encoding="utf-8")
            (folder / "procedure_stderr.log").write_text(err, encoding="utf-8")
            both = out + "\n" + err
            receipt.update({"exit_code": rc, "stdout_tail": out[-min(int(p.get("stdout_chars") or TAIL), 20000):], "stderr_tail": err[-1500:],
                            "pytest": _pytest_summary(both)})
            acc = p.get("acceptance") or {}
            crit = [{"check": f"exit_code == {acc.get('exit_code', 0)}", "ok": rc == acc.get("exit_code", 0)}]
            for rx in acc.get("require_regex") or []:
                crit.append({"check": f"output matches {rx}", "ok": re.search(rx, both) is not None})
            for rx in acc.get("forbid_regex") or []:
                crit.append({"check": f"output does not match {rx}", "ok": re.search(rx, both) is None})
            receipt["criteria"] = crit
            receipt["ok"] = all(c["ok"] for c in crit)
            receipt["reason"] = "ACCEPTED" if receipt["ok"] else "REJECTED: " + "; ".join(
                c["check"] for c in crit if not c["ok"])
        finally:
            done = place.cleanup()
            receipt["cleanup"] = {**done, "worktree_removed": bool(done.get("removed")), "declared": p.get("cleanup")}
            receipt["seconds"] = round(time.time() - started, 1)
            if receipt["ok"] and not done.get("removed"):
                receipt["ok"], receipt["reason"] = False, "REJECTED: cleanup failed"
        return receipt


def submit(pid: str, ticket: str, params: dict[str, Any] | None = None, client: str = "AIYE",
           root: Path | None = None, repo: str | None = None, ref: str | None = None) -> dict[str, Any]:
    """Queue one procedure run as an organ job (shared by the CLI and MCP `executor_procedure`).

    repo/ref: the passport is `hub-procedures/<pid>.json` in that project commit (pinned to a full SHA now)."""
    import executor as ex
    root = root or ex.DEFAULT_ROOT
    sha = None
    if repo:
        repo, sha = pin(repo, ref or "HEAD")
    p = load(pid, repo, sha)
    # The generic duplicate gate compares prompts, while every call of one named procedure used to have the same
    # short prompt.  Validate with the procedure's actual passport first (including defaults), then distinguish
    # parameter variants with a digest of the canonical non-secret parameter map.  Only the digest enters the
    # prompt/duplicate diagnostics; parameter values remain in the organ spec where they already belong.
    try:
        resolved_params = resolve_params(p, params)
        canonical_params = json.dumps(resolved_params, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode("utf-8")
        params_digest = hashlib.sha256(canonical_params).hexdigest()
        spec = {"kind": "organ", "organ": "procedure", "source": source_of(pid, repo, sha),
                "params": resolved_params, "ticket": ticket,
                "max_seconds": int(p.get("max_seconds") or 900) + 120,
                "prompt": f"procedure {pid} params-sha256:{params_digest}", "client": client}
        jid = ex.submit(root, spec)
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    pid_ = ex.start_daemon(root)
    return {"ok": True, "job_id": jid, "state": "QUEUED", "procedure": pid, "live": bool(p.get("live")),
            "passport_from": p.get("passport_from") or {"hub": f"procedures/{pid}.json"},
            "ticket": ticket, "supervisor_pid": pid_,
            "next": "read the receipt with executor_report(job_id); do not poll"}


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="aiye-exec procedure")
    sub = ap.add_subparsers(dest="action", required=True)
    ls = sub.add_parser("list")
    r = sub.add_parser("run")
    for sp in (ls, r):
        sp.add_argument("--repo", help="project repo holding hub-procedures/<id>.json")
        sp.add_argument("--ref", help="commit/branch in --repo (pinned to a full SHA)")
    r.add_argument("id")
    r.add_argument("--ticket", required=True)
    r.add_argument("--param", action="append", default=[], help="name=value (only values the passport allows)")
    args = ap.parse_args(argv)
    if args.action == "run":
        params = dict(x.split("=", 1) for x in args.param)
        print(json.dumps(submit(args.id, args.ticket, params, client="AIYE", root=root, repo=args.repo, ref=args.ref),
                         ensure_ascii=False, indent=1))
    elif args.action == "list":
        print(json.dumps(catalog(args.repo, args.ref), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
