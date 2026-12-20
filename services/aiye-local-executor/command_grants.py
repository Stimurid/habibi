"""Owner grants of shell commands for delegated Claude jobs (2026-10-14).

A headless Claude job cannot get a shell command approved, so anything that must RUN (a project's own Python, its test suite) used to end as
`needs_approval`. A job may now ask for commands with `allow_commands=[prefix, ...]`, but only prefixes the OWNER granted here are honoured: a chat or a
file text can never grant. Each grant is a command prefix (typically the full path of one interpreter) with an expiry and a reason, like the provider
gates. The hub passes the honoured prefixes to the Claude CLI as `--allowedTools "Bash(<prefix>:*)"`; nothing else gets a shell.

Honest limit: an interpreter can run any code, so a grant on `python.exe` is a grant to run Python in that job's isolated worktree as the owner's user.
Grant the narrowest interpreter, for hours, and revoke when the audit is done.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

FILE = "command-grants.json"
SAFE = re.compile(r"^[A-Za-z0-9_:\\/. \-=]{3,200}$")
MAX_HOURS = 72
_TASK_PREFLIGHT = re.compile(
    r"(?<![A-Za-z0-9_./-])python[ \t]+scripts/([A-Za-z0-9_-]+_preflight\.py)(?![A-Za-z0-9_./-])",
    re.IGNORECASE,
)
_MANDATE = re.compile(r"\b(must|required|mandatory|before editing|first run|run exactly)\b", re.IGNORECASE)


def _path(root: Path) -> Path:
    return Path(root) / FILE


def load(root: Path) -> dict[str, Any]:
    try:
        return json.loads(_path(root).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"grants": {}}


def _save(root: Path, data: dict[str, Any]) -> None:
    tmp = _path(root).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_path(root))


def grant(root: Path, prefix: str, hours: float, reason: str) -> dict[str, Any]:
    prefix = prefix.strip()
    if not SAFE.match(prefix):
        raise ValueError("a command prefix is 3-200 characters of letters, digits and _:\\/. -= (no shell operators, quotes or newlines)")
    if not 0 < float(hours) <= MAX_HOURS:
        raise ValueError(f"hours must be in (0, {MAX_HOURS}]")
    if len(reason.strip()) < 5:
        raise ValueError("say why (at least a few words): the reason is kept in the grant")
    data = load(root)
    data.setdefault("grants", {})[prefix] = {"until": time.time() + float(hours) * 3600, "reason": reason.strip()[:300], "granted_at": time.time()}
    _save(root, data)
    return data["grants"][prefix]


def revoke(root: Path, prefix: str) -> bool:
    data = load(root)
    gone = data.get("grants", {}).pop(prefix.strip(), None) is not None
    if gone:
        _save(root, data)
    return gone


def active(root: Path) -> dict[str, dict[str, Any]]:
    now = time.time()
    return {p: g for p, g in load(root).get("grants", {}).items() if g.get("until", 0) > now}


def honoured(root: Path, requested: Any) -> tuple[list[str], list[str]]:
    """(granted, refused) of what a job asked for."""
    asked = [str(p).strip() for p in (requested or [])][:6] if isinstance(requested, (list, tuple)) else []
    live = active(root)
    return [p for p in asked if p in live], [p for p in asked if p not in live]


# --- Safe shell defaults for headless code-mode jobs (HUB-SAFE-SHELL-001, owner decision 2026-10-20) ---
# A mode=code job running in its OWN isolated job worktree cannot get a shell command approved by anyone
# (nobody is there to approve it), so it could not even `git add` / `git commit` its own work or run the
# project's declared tests: jx-5d98273b1cc6 and jx-e0f78b13c315 delivered files that were never staged or
# tested and ended FAILED/needs_approval. These prefixes are honoured automatically, without an owner grant,
# ONLY for mode=code jobs that have a repository and a worktree (never audit mode, never a repo-less job).
# `git push` / remote / config / history-rewriting / deletion / networking / installers stay owner-grant-only
# forever: SAFE_SHELL_FORBIDDEN_PREFIXES below is checked against the defaults at import time (and against
# every resolved test command) so a bad edit to the data can never widen this on its own.
SAFE_SHELL_GIT_PREFIXES: tuple[str, ...] = (
    "git add", "git commit", "git status", "git diff", "git log", "git show",
    "git rev-parse", "git restore --staged",
)
SAFE_SHELL_FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "git push", "git remote", "git config", "git checkout", "git switch", "git branch -D",
    "git reset --hard", "git clean", "git stash",
    "rm", "del", "curl", "wget", "gh",
    "pip install", "pip uninstall", "npm install", "python -c",
)
# Test command argv comes from the project's own .aiye/pipeline.json (committed at the base ref) or the hub's
# own pipeline_defaults.json, run through subprocess.run with shell=False (pipeline.py): there is no shell to
# inject into. The agent CLI's OWN allow-list syntax is the only "shell" a prefix reaches, so this only needs
# to keep out the characters that would break out of that matching (quotes, backticks, pipes, redirects,
# newlines) - unlike SAFE above (free-form owner input), a glob like "test_*.py" is a normal, safe argv token.
TEST_PREFIX_UNSAFE = re.compile(r'[;&|`$<>"\'\n\r]')


def _is_forbidden_prefix(prefix: str) -> bool:
    low = prefix.strip().lower()
    return any(low == bad or low.startswith(bad + " ") for bad in SAFE_SHELL_FORBIDDEN_PREFIXES)


def _load_safe_shell_defaults() -> tuple[str, ...]:
    for prefix in SAFE_SHELL_GIT_PREFIXES:
        if _is_forbidden_prefix(prefix):
            raise ValueError(f"safe-shell default {prefix!r} matches a forbidden prefix and was rejected at load time")
    return SAFE_SHELL_GIT_PREFIXES


SAFE_SHELL_DEFAULTS: tuple[str, ...] = _load_safe_shell_defaults()

# --- Generic module-runner prefixes (HUB-SAFE-SHELL-002, owner 2026-10-21) ---
# test_command_prefixes() below only matches the EXACT argv the project's own .aiye/pipeline.json declares
# (e.g. "python -m unittest discover -p test_*.py"): a worker running `python -m unittest some_test.TestX`,
# or spelling the interpreter as `python3` / `py -3` / its own full venv path, does not start with that literal
# string and got "This command requires approval" on every python command (jx-05e416dd565f). These prefixes
# cover "<some python spelling> -m <module>" for the module runners a worker actually needs, with any arguments
# after the module name: unittest/pytest/py_compile all execute files already inside this job's own isolated
# worktree, the same repository code the hub pipeline runs anyway. `python -c`, arbitrary scripts, and pip stay
# forbidden (SAFE_SHELL_FORBIDDEN_PREFIXES) and are re-checked here at import time so a bad edit can never widen this.
PYTHON_MODULE_RUNNERS: tuple[str, ...] = ("unittest", "pytest", "py_compile")
PYTHON_INTERPRETER_SPELLINGS: tuple[str, ...] = ("python", "python3", "py -3", sys.executable)


def _module_runner_prefixes() -> tuple[str, ...]:
    out: list[str] = []
    for interpreter in dict.fromkeys(p for p in PYTHON_INTERPRETER_SPELLINGS if p):
        for module in PYTHON_MODULE_RUNNERS:
            prefix = f"{interpreter} -m {module}"
            if prefix not in out:
                out.append(prefix)
    return tuple(out)


def _load_module_runner_defaults() -> tuple[str, ...]:
    prefixes = _module_runner_prefixes()
    for prefix in prefixes:
        if _is_forbidden_prefix(prefix):
            raise ValueError(f"module-runner default {prefix!r} matches a forbidden prefix and was rejected at load time")
    return prefixes


SAFE_SHELL_MODULE_RUNNER_PREFIXES: tuple[str, ...] = _load_module_runner_defaults()


def safe_shell_enabled() -> bool:
    """AIYE_SAFE_SHELL=off restores pre-feature behaviour (no defaults, owner grants only); default on."""
    return os.environ.get("AIYE_SAFE_SHELL", "on").strip().lower() != "off"


def test_command_prefixes(commands: list[dict[str, Any]] | None) -> list[str]:
    """Bash prefixes for the project's own test commands, as resolved by pipeline.resolve_commands. The hub
    still runs the tests itself afterwards (pipeline.run_tests); this only lets the agent run them too, inside
    its own worktree, while it is working."""
    out: list[str] = []
    for cmd in commands or []:
        argv = [str(a) for a in (cmd.get("argv") or []) if isinstance(a, (str, int, float))]
        if not argv:
            continue
        prefix = " ".join(argv).strip()
        if not prefix or TEST_PREFIX_UNSAFE.search(prefix) or _is_forbidden_prefix(prefix) or prefix in out:
            continue
        out.append(prefix)
    return out


def safe_shell_prefixes(test_commands: list[dict[str, Any]] | None = None) -> list[str]:
    """Default prefixes honoured for a mode=code job in its own worktree: no owner grant needed."""
    out = list(SAFE_SHELL_DEFAULTS) + list(SAFE_SHELL_MODULE_RUNNER_PREFIXES)
    for prefix in test_command_prefixes(test_commands):
        if prefix not in out:
            out.append(prefix)
    return out


def opencode_bash_permission(prefixes: list[str]) -> dict[str, str]:
    """An opencode 'bash' permission map for a mode=code job: the catch-all comes first (opencode takes the
    LAST matching rule), forbidden prefixes stay deny, and the given prefixes may stay allow. The catch-all
    is 'allow', not 'ask': with no bash rule the stock build agent of opencode 1.18.34 already runs bash
    (verified with a fake model). A headless `opencode run` auto-rejects every 'ask', and 1.18.34 treats
    that rejection as the user stopping the session — the model gets no further turn (HUB-OPENCODE-BASH-ASK-001)."""
    perm: dict[str, str] = {"*": "allow"}
    for bad in SAFE_SHELL_FORBIDDEN_PREFIXES:
        perm[bad + "*"] = "deny"
    for prefix in prefixes:
        if not _is_forbidden_prefix(prefix):
            perm[prefix] = "allow"
            perm[prefix + " *"] = "allow"
    return perm


def task_preflight_commands(workspace: Path, prompt: str) -> list[str]:
    """Resolve exact mandatory, pre-existing repository preflight commands.

    This is deliberately narrower than an owner command grant.  The command
    must be mandated by the submitted task (not merely discovered in the
    repository), name a direct ``scripts/*_preflight.py`` file, and already
    exist in the isolated worktree before the worker starts.  The returned
    command has no wildcard, arguments, alternate interpreter, or shell
    operators, so it can be used as an exact headless-tool permission.
    """
    root = Path(workspace).resolve()
    found: set[str] = set()
    for match in _TASK_PREFLIGHT.finditer(str(prompt or "")):
        prefix = prompt[max(0, match.start() - 120):match.start()]
        if not _MANDATE.search(prefix):
            continue
        if re.search(r"\b(?:must\s+not|do\s+not|never)\b[^.\n]{0,80}$", prefix, re.IGNORECASE):
            continue
        # An argument or shell suffix means the task mandated a different,
        # broader command.  Do not silently grant its shorter prefix.
        tail = prompt[match.end():prompt.find("\n", match.end()) if "\n" in prompt[match.end():] else len(prompt)]
        if tail and tail[0].isspace() and tail.lstrip()[:1] not in ("", "`", "'", '"', ".", ",", ")"):
            continue
        candidate = (root / "scripts" / match.group(1)).resolve()
        if root not in candidate.parents or not candidate.is_file():
            continue
        found.add("python scripts/" + candidate.name)
    return sorted(found)
