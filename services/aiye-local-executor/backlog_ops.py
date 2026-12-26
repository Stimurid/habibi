"""Task registration in project backlogs (owner 2026-12-07: «надо исправить и доделать хаб»).

Putting a task INTO a project's backlog is a management operation of its own, separate from ordering work (executor_order): the task must exist
in the project's canonical backlog, nothing is executed. Before this module a chat had to compose PowerShell + Markdown + git through
executor_host_exec; OpenAI's safety checks blocked exactly such a call (HYDRA-ACTIVITY-ROUTING-20261207). Here the caller sends DATA only
(project, id, title, Markdown text); the hub resolves the project, writes, commits, publishes and reads back.

Where a project's backlog lives:
  projects.json entry (project_registry) may carry  "backlog": {"kind": "git", "file": "docs/BACKLOG.md", "tasks_dir": "docs/tasks", "push": "hook|ff|none"}
  or {"kind": "google_doc", "file": "<doc id or link>"}. Without it the canonical repo is searched for *BACKLOG*.md (project_map.backlog_files);
  several candidates -> AMBIGUOUS_BACKLOG with the list (the caller passes backlog=<path>).

Git write discipline: only the backlog file and the spec file are touched (`git commit --only -- <paths>`): other people's staged or unstaged work
stays as it is; a backlog file with someone else's uncommitted edits is refused (BACKLOG_FILE_DIRTY); a repo in the middle of a merge/rebase is
refused. push: "hook" = the repo's own post-commit hook publishes (HYDRA), "ff" = the hub pushes the current branch to its upstream, never force,
"none" = commit only. GIT_* variables of the calling process are removed (the 2026-12-03 HYDRA incident).
Every write is journaled in <root>/state/backlog/journal.jsonl. Nothing here starts work on the task.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA = "AIYE_BACKLOG_RECEIPT_v1"
INBOX_HEADING = "## Задачи, поставленные через хаб"
ID_RX = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)+$")
MAX_SPEC = 200_000
LOCK_WAIT = 60
LOCK_STALE = 600
HOOK_WAIT = 90
SIMILAR_RATIO = 0.72
NO_STAGE = "не распределено"   # owner 2026-12-24: every task has a stage of docs/PLAN.md; an idea without one says so
STAGE_RX = re.compile(r"Этап:\s*([^·|\n]+)")

Doc = Callable[..., dict[str, Any]]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


# ---------------------------------------------------------------- git helpers

def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(repo: str | Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=_env(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _out(repo: str | Path, *args: str, timeout: int = 60) -> str | None:
    try:
        r = git(repo, *args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def git_state(repo: str | Path) -> dict[str, Any]:
    gd = _out(repo, "rev-parse", "--path-format=absolute", "--git-dir")
    if gd is None:
        return {"git": False}
    busy = [n for n in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD") if (Path(gd) / n).exists()]
    return {"git": True, "git_dir": gd, "branch": _out(repo, "branch", "--show-current") or "",
            "upstream": _out(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") or "", "busy": busy,
            "head": _out(repo, "rev-parse", "HEAD") or ""}


# ---------------------------------------------------------------- locate

def _registry():
    import project_registry as pr
    return pr


def _rel_backlogs(repo: str) -> list[dict[str, Any]]:
    import project_map
    return project_map.backlog_files(repo)


def locate(project: str, backlog: str = "") -> dict[str, Any]:
    """-> {ok, project, repo, kind, file, tasks_dir, push, ...} or {ok: False, error, ...}."""
    pr = _registry()
    data = pr.load()
    entry = pr.find(project, data) if str(project or "").strip() else None
    if entry is None:
        return {"ok": False, "error": "UNKNOWN_PROJECT", "project": project, "known": pr.known_text(data),
                "next_action": "pass project=<one of the known names or aliases>"}
    repo = str(entry.get("path") or "")
    cfg = dict(entry.get("backlog") or {}) if isinstance(entry.get("backlog"), dict) else {}
    kind = str(cfg.get("kind") or "git")
    base = {"ok": True, "project": entry.get("name"), "aliases": entry.get("aliases") or [], "repo": repo, "kind": kind}
    if kind == "google_doc":
        f = str(backlog or cfg.get("file") or "")
        if not f:
            return {**base, "ok": False, "error": "BACKLOG_NOT_CONFIGURED", "next_action": "the owner sets backlog.file in projects.json"}
        return {**base, "file": f, "tasks_dir": None, "push": "n/a", "source": "registry" if not backlog else "argument"}
    if not repo or not Path(repo).is_dir():
        return {**base, "ok": False, "error": "REPO_MISSING", "next_action": "the registry points to a folder that does not exist"}
    candidates = [b["path"] for b in _rel_backlogs(repo)]
    chosen, source = "", ""
    if backlog:
        chosen, source = backlog.replace("\\", "/").lstrip("/"), "argument"
    elif cfg.get("file"):
        chosen, source = str(cfg["file"]).replace("\\", "/"), "registry"
    elif len(candidates) == 1:
        chosen, source = candidates[0], "detected"
    elif not candidates:
        return {**base, "ok": False, "error": "NO_BACKLOG_FOUND", "searched": "*BACKLOG*.md in the repo root, docs/, docs/plans, plans, ops, backlogs",
                "next_action": "pass backlog=<path inside the repo>; the owner can fix it in projects.json (backlog.file)"}
    else:
        pref = [c for c in candidates if c.lower() in ("docs/backlog.md", "backlog.md")]
        if len(pref) == 1:
            chosen, source = pref[0], "detected"
        else:
            return {**base, "ok": False, "error": "AMBIGUOUS_BACKLOG", "candidates": candidates,
                    "next_action": "pass backlog=<one of the candidates>"}
    target = (Path(repo) / chosen).resolve()
    try:
        target.relative_to(Path(repo).resolve())
    except ValueError:
        return {**base, "ok": False, "error": "BACKLOG_OUTSIDE_REPO", "file": chosen}
    tasks_dir = str(cfg.get("tasks_dir") or "")
    if not tasks_dir:
        tasks_dir = "docs/tasks" if (Path(repo) / "docs" / "tasks").is_dir() else (Path(chosen).parent / "tasks").as_posix().lstrip("./") or "tasks"
    st = git_state(repo)
    push = str(cfg.get("push") or ("ff" if st.get("upstream") else "none"))
    return {**base, "file": chosen, "exists": target.is_file(), "tasks_dir": tasks_dir, "push": push, "source": source,
            "candidates": candidates, "branch": st.get("branch"), "upstream": st.get("upstream"), "git": st.get("git")}


# ---------------------------------------------------------------- text helpers

def _read(path: Path) -> tuple[str, str]:
    """(text with \\n, newline style)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return "", "\n"
    text = raw.decode("utf-8-sig", errors="replace")
    nl = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n"), nl


def _write(path: Path, text: str, nl: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_bytes(text.replace("\n", nl).encode("utf-8"))
    os.replace(tmp, path)


def _id_rx(task_id: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(task_id) + r"(?![A-Za-z0-9_])")


def spec_name_for(task_id: str, spec_name: str = "") -> str:
    name = (spec_name or task_id).strip().replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "task"
    return name if name.lower().endswith(".md") else name + ".md"


def _norm_title(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s.lower())).strip()


def similar_items(text: str, title: str, task_id: str) -> list[dict[str, Any]]:
    """Lines (headings / checkbox items) whose wording resembles the new title: candidates for a duplicate, never a block."""
    want = _norm_title(title)
    if len(want) < 6:
        return []
    out = []
    for i, line in enumerate(text.split("\n"), 1):
        m = re.match(r"^\s*(?:#{1,6}\s+|[-*]\s*\[[ xX]\]\s*|[-*]\s+)(.+)$", line)
        if not m or _id_rx(task_id).search(line):
            continue
        cand = _norm_title(m.group(1))
        if not cand:
            continue
        r = difflib.SequenceMatcher(None, want, cand).ratio()
        if r >= SIMILAR_RATIO or (len(want) > 12 and want in cand):
            out.append({"line": i, "text": line.strip()[:200], "similarity": round(r, 2)})
    return sorted(out, key=lambda x: -x["similarity"])[:5]


def open_tasks(text: str) -> list[dict[str, Any]]:
    """Open top-level checkbox tasks of a backlog with their stage: `Этап: X` on the task line or below it (up to the next task/heading)."""
    out: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for i, line in enumerate(text.split("\n"), 1):
        m = re.match(r"^[-*]\s*\[([ xX~-])\]\s*(.+)$", line)
        if m or re.match(r"^#{1,6}\s", line):
            cur = None
        if m and m.group(1) == " ":
            body = m.group(2).strip()
            word = body.split()[0].rstrip(":.,") if body.split() else ""
            cur = {"line": i, "id": word if ID_RX.match(word) else body[:60], "stage": ""}
            out.append(cur)
        if cur is not None and not cur["stage"]:
            s = STAGE_RX.search(line)
            if s and s.group(1).strip().lower() != NO_STAGE:
                cur["stage"] = s.group(1).strip()
    return out


def build_spec(task_id: str, title: str, spec_md: str, *, summary: str = "", problem: str = "", goals: str = "", scenarios: str = "",
               acceptance: str = "", constraints: str = "", priority: str = "", links: list[str] | None = None, origin: str = "",
               stage: str = "", caller: dict[str, str] | None = None) -> str:
    body = (spec_md or "").strip()
    parts = []
    if not body.startswith("#"):
        parts.append(f"# {task_id} — {title}")
    if body:
        parts.append(body)
    low = body.lower()
    for head, val in (("Кратко", summary), ("Исходная проблема", problem), ("Цели и требования", goals), ("Пользовательские сценарии", scenarios),
                      ("Критерии приёмки", acceptance), ("Ограничения", constraints)):
        if val and val.strip() and val.strip()[:60].lower() not in low:
            parts.append(f"## {head}\n\n{val.strip()}")
    meta = [f"- ID: `{task_id}`", f"- Поставлено: {today()} через хаб (executor_backlog_add); реализация не запускалась", f"- Этап: {stage.strip() or NO_STAGE}"]
    if priority:
        meta.append(f"- Приоритет: {priority}")
    c = caller or {}
    who = ", ".join(x for x in (origin.strip(), c.get("project") and f"проект-источник {c['project']}", c.get("chat_label") and f"чат «{c['chat_label']}»",
                                c.get("chat")) if x)
    if who:
        meta.append(f"- Откуда: {who}")
    for l in links or []:
        if str(l).strip():
            meta.append(f"- Ссылка: {str(l).strip()}")
    parts.append("## Регистрация\n\n" + "\n".join(meta))
    return "\n\n".join(parts).rstrip() + "\n"


def backlog_entry(task_id: str, title: str, *, summary: str = "", priority: str = "", spec_link: str = "", caller: dict[str, str] | None = None,
                  origin: str = "", stage: str = "") -> str:
    lines = [f"### {task_id} — {title}", "", f"- [ ] {task_id} — {title}"]
    c = caller or {}
    src = ", ".join(x for x in (origin.strip(), c.get("project"), c.get("chat_label") and f"«{c['chat_label']}»") if x)
    lines.append(f"- Поставлено: {today()} через хаб" + (f" ({src})" if src else "") + (f" · Приоритет: {priority}" if priority else ""))
    lines.append(f"- Этап: {stage.strip() or NO_STAGE}")
    if spec_link:
        lines.append(f"- Спецификация: {spec_link}")
    if summary.strip():
        lines += ["", summary.strip()]
    return "\n".join(lines) + "\n"


def insert_entry(text: str, entry: str) -> str:
    """Append under INBOX_HEADING (created once at the end of the file); existing content is never rewritten."""
    base = text.rstrip("\n")
    if INBOX_HEADING not in text:
        return (base + "\n\n" if base else "") + INBOX_HEADING + "\n\n" + entry
    idx = text.index(INBOX_HEADING)
    nxt = re.search(r"^## ", text[idx + len(INBOX_HEADING):], re.M)
    if nxt is None:
        return base + "\n\n" + entry
    cut = idx + len(INBOX_HEADING) + nxt.start()
    head = text[:cut].rstrip("\n")
    return head + "\n\n" + entry + "\n" + text[cut:]


def caller_from_env() -> dict[str, str]:
    return {k: v for k, v in (("project", os.environ.get("AIYE_CALLER_PROJECT", "")), ("chat_label", os.environ.get("AIYE_CALLER_LABEL", "")),
                              ("chat", os.environ.get("AIYE_CALLER_CHAT", ""))) if v}


# ---------------------------------------------------------------- lock + journal

class RepoLock:
    def __init__(self, root: Path, repo: str):
        import hashlib
        self.path = Path(root) / "state" / "backlog" / "locks" / (hashlib.sha1(str(repo).lower().encode()).hexdigest()[:16] + ".lock")

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + LOCK_WAIT
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {now_iso()}".encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > LOCK_STALE:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError("BACKLOG_LOCK_BUSY")
                time.sleep(0.5)

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass


def journal(root: Path, rec: dict[str, Any]) -> None:
    try:
        p = Path(root) / "state" / "backlog" / "journal.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now_iso(), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- git commit + publish

def _commit(repo: str, paths: list[str], message: str, task_id: str, push: str, branch: str) -> dict[str, Any]:
    r = git(repo, "add", "--", *paths)
    if r.returncode != 0:
        return {"ok": False, "error": "GIT_ADD_FAILED", "detail": (r.stderr or r.stdout)[-400:]}
    try:
        r = git(repo, "commit", "--only", "-m", message, "--", *paths, timeout=600)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "GIT_COMMIT_TIMEOUT"}
    if r.returncode != 0:
        return {"ok": False, "error": "GIT_COMMIT_FAILED", "detail": (r.stderr or r.stdout)[-600:]}
    # a post-commit hook may have rebased the branch: find the commit by its task id, not by the old HEAD
    sha = _out(repo, "log", "-1", "--format=%H", "--fixed-strings", f"--grep={task_id}", "HEAD") or _out(repo, "rev-parse", "HEAD") or ""
    pub: dict[str, Any] = {"policy": push, "pushed": False}
    up = _out(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") or ""
    pub["upstream"] = up
    if push == "ff" and up:
        remote, _, rbranch = up.partition("/")
        try:
            pr_ = git(repo, "push", remote, f"HEAD:{rbranch}", timeout=120)
            pub["detail"] = (pr_.stderr or pr_.stdout).strip()[-300:]
        except subprocess.TimeoutExpired:
            pub["detail"] = "push timed out"
    if push in ("ff", "hook") and up:
        deadline = time.time() + (HOOK_WAIT if push == "hook" else 5)
        while True:
            if sha and git(repo, "merge-base", "--is-ancestor", sha, up).returncode == 0:
                pub["pushed"] = True
                break
            if time.time() > deadline:
                break
            time.sleep(2)
            sha = _out(repo, "log", "-1", "--format=%H", "--fixed-strings", f"--grep={task_id}", "HEAD") or sha
        if not pub["pushed"]:
            pub["next_action"] = ("the repo's post-commit hook did not publish it within the wait; it may still be running (HYDRA: .git/hydra-autopush.log)"
                                  if push == "hook" else "push refused (not fast-forward or no access): the commit is local; the owner/agent rebases and pushes")
    return {"ok": True, "commit": sha, "branch": branch, "publish": pub}


def _verify(repo: str, sha: str, rel_backlog: str, rel_spec: str | None, task_id: str) -> dict[str, Any]:
    rx = _id_rx(task_id)
    ref = sha or "HEAD"
    bl = _out(repo, "show", f"{ref}:{rel_backlog}") or ""
    v = {"backlog_has_task": bool(rx.search(bl)), "ref": ref}
    if rel_spec:
        sp = _out(repo, "show", f"{ref}:{rel_spec}")
        v["spec_saved"] = sp is not None and bool(rx.search(sp))
    v["ok"] = v["backlog_has_task"] and v.get("spec_saved", True)
    return v


# ---------------------------------------------------------------- operations

def _find_in_tasks(repo: str, tasks_dir: str, task_id: str) -> list[str]:
    d = Path(repo) / tasks_dir
    rx = _id_rx(task_id)
    out = []
    try:
        files = sorted(d.glob("*.md"))
    except OSError:
        return out
    for f in files:
        if rx.search(f.name):
            out.append(f"{tasks_dir}/{f.name}")
            continue
        try:
            head = f.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        if rx.search(head):
            out.append(f"{tasks_dir}/{f.name}")
    return out


def add(root: Path, project: str, task_id: str, title: str, spec_md: str = "", *, summary: str = "", problem: str = "", goals: str = "",
        scenarios: str = "", acceptance: str = "", constraints: str = "", priority: str = "", links: list[str] | None = None, origin: str = "",
        spec_name: str = "", backlog: str = "", stage: str = "", dry_run: bool = False, doc_read: Doc | None = None, doc_append: Doc | None = None) -> dict[str, Any]:
    task_id, title = str(task_id or "").strip(), re.sub(r"\s+", " ", str(title or "")).strip()
    rec: dict[str, Any] = {"schema": SCHEMA, "op": "add", "task_id": task_id, "title": title, "written": False, "implementation_started": False}
    if not ID_RX.match(task_id):
        return {**rec, "ok": False, "error": "BAD_TASK_ID", "next_action": "task_id like PROJECT-WORDS-20261207 (letters, digits, - _ .)"}
    if not title:
        return {**rec, "ok": False, "error": "TITLE_REQUIRED"}
    if len(spec_md or "") > MAX_SPEC:
        return {**rec, "ok": False, "error": "SPEC_TOO_LARGE", "limit": MAX_SPEC}
    loc = locate(project, backlog)
    rec["project"] = loc.get("project") or project
    if not loc.get("ok"):
        return {**rec, **loc, "ok": False}
    caller = caller_from_env()
    rec.update({"backlog": loc.get("file"), "kind": loc["kind"], "caller": caller})
    has_spec = bool((spec_md or "").strip() or any(x.strip() for x in (problem, goals, scenarios, acceptance, constraints)))
    spec_text = build_spec(task_id, title, spec_md, summary=summary, problem=problem, goals=goals, scenarios=scenarios, acceptance=acceptance,
                           constraints=constraints, priority=priority, links=links, origin=origin, stage=stage, caller=caller) if has_spec else ""
    rec["stage"] = stage.strip() or NO_STAGE

    if loc["kind"] == "google_doc":
        return _add_google_doc(root, rec, loc, task_id, title, summary, priority, spec_text, caller, origin, dry_run, doc_read, doc_append, stage)

    repo, rel_bl = loc["repo"], loc["file"]
    rel_spec = f"{loc['tasks_dir'].rstrip('/')}/{spec_name_for(task_id, spec_name)}" if has_spec else None
    rec.update({"repo": repo, "spec": rel_spec})
    st = git_state(repo)
    if not st.get("git"):
        return {**rec, "ok": False, "error": "NOT_A_GIT_REPO"}
    if st.get("busy"):
        return {**rec, "ok": False, "error": "REPO_BUSY", "detail": st["busy"], "next_action": "a merge/rebase is in progress there; retry later"}
    try:
        with RepoLock(root, repo):
            bl_path = Path(repo) / rel_bl
            text, nl = _read(bl_path)
            dup_bl = [i for i, l in enumerate(text.split("\n"), 1) if _id_rx(task_id).search(l)]
            dup_spec = _find_in_tasks(repo, loc["tasks_dir"], task_id)
            if rel_spec and (Path(repo) / rel_spec).exists() and rel_spec not in dup_spec:
                return {**rec, "ok": False, "error": "SPEC_FILE_EXISTS", "detail": rel_spec, "next_action": "pass another spec_name"}
            if dup_bl or dup_spec:
                return {**rec, "ok": True, "status": "ALREADY_EXISTS", "duplicate": True, "backlog_lines": dup_bl[:10], "spec_files": dup_spec,
                        "next_action": "the task is already registered: read it with executor_backlog_get, change it with executor_backlog_update"}
            similar = similar_items(text, title, task_id)
            dirty = _out(repo, "status", "--porcelain", "--", rel_bl) or ""
            if dirty.strip():
                return {**rec, "ok": False, "error": "BACKLOG_FILE_DIRTY", "detail": dirty[:200],
                        "next_action": "someone has uncommitted edits in the backlog file; the hub does not mix them in. Retry after they commit."}
            spec_link = ""
            if rel_spec:
                rel = os.path.relpath(Path(repo) / rel_spec, (Path(repo) / rel_bl).parent).replace("\\", "/")
                spec_link = f"[{rel_spec}]({rel})"
            entry = backlog_entry(task_id, title, summary=summary, priority=priority, spec_link=spec_link, caller=caller, origin=origin, stage=stage)
            new_text = insert_entry(text, entry)
            if dry_run:
                return {**rec, "ok": True, "status": "DRY_RUN", "similar": similar, "entry": entry, "spec_preview": spec_text[:3000],
                        "branch": st.get("branch"), "push": loc["push"]}
            if rel_spec:
                _write(Path(repo) / rel_spec, spec_text, nl)
            _write(bl_path, new_text, nl)
            msg = f"backlog: add {task_id} — {title[:80]} (via hub" + (f", from {caller.get('project')}" if caller.get("project") else "") + ")"
            paths = [rel_bl] + ([rel_spec] if rel_spec else [])
            c = _commit(repo, paths, msg, task_id, loc["push"], st.get("branch") or "")
            if not c.get("ok"):
                # leave the files as written so nothing is lost, but say exactly what happened
                out = {**rec, "ok": False, "status": "WRITTEN_NOT_COMMITTED", "written": True, **c,
                       "next_action": "the files are written in the working tree but not committed; the hub did not retry"}
                journal(root, out)
                return out
            v = _verify(repo, c["commit"], rel_bl, rel_spec, task_id)
            out = {**rec, "ok": v["ok"], "status": "REGISTERED" if v["ok"] else "VERIFY_FAILED", "written": True, "duplicate": False,
                   "similar": similar, "commit": c["commit"], "branch": c["branch"], "publish": c["publish"], "verification": v}
            journal(root, out)
            return out
    except TimeoutError:
        return {**rec, "ok": False, "error": "BACKLOG_LOCK_BUSY", "next_action": "another backlog write to this repo is running; retry in a minute"}


def _add_google_doc(root, rec, loc, task_id, title, summary, priority, spec_text, caller, origin, dry_run, doc_read, doc_append, stage=""):
    if doc_read is None or doc_append is None:
        return {**rec, "ok": False, "error": "GOOGLE_DOC_TOOLS_UNAVAILABLE"}
    f = loc["file"]
    text, off = "", 0
    for _ in range(20):
        r = doc_read(file=f, offset=off, max_chars=40000)
        if not isinstance(r, dict) or r.get("ok") is False or "error" in r and not r.get("text"):
            return {**rec, "ok": False, "error": "BACKLOG_READ_FAILED", "detail": str(r)[:400]}
        chunk = str(r.get("text") or r.get("content") or "")
        text += chunk
        nxt = r.get("next_offset")
        if not nxt or not chunk:
            break
        off = int(nxt)
    if _id_rx(task_id).search(text):
        return {**rec, "ok": True, "status": "ALREADY_EXISTS", "duplicate": True, "next_action": "the task is already in the document"}
    entry = backlog_entry(task_id, title, summary=summary, priority=priority, caller=caller, origin=origin, stage=stage)
    content = entry + ("\n" + spec_text.split("\n", 1)[1].strip() + "\n" if spec_text and "\n" in spec_text else "")
    similar = similar_items(text, title, task_id)
    if dry_run:
        return {**rec, "ok": True, "status": "DRY_RUN", "similar": similar, "entry": content[:4000]}
    r = doc_append(file=f, content=content, format="markdown")
    ok = isinstance(r, dict) and r.get("ok", True) is not False
    out = {**rec, "ok": ok, "status": "REGISTERED" if ok else "WRITE_FAILED", "written": ok, "duplicate": False, "similar": similar,
           "document": f, "verification": (r or {}).get("verification") if isinstance(r, dict) else None, "detail": None if ok else str(r)[:400]}
    journal(root, out)
    return out


def _section(text: str, task_id: str) -> dict[str, Any] | None:
    lines = text.split("\n")
    rx = _id_rx(task_id)
    for i, l in enumerate(lines):
        m = re.match(r"^(#{1,6})\s", l)
        if m and rx.search(l):
            lvl = len(m.group(1))
            j = i + 1
            while j < len(lines):
                m2 = re.match(r"^(#{1,6})\s", lines[j])
                if m2 and len(m2.group(1)) <= lvl:
                    break
                j += 1
            return {"start_line": i + 1, "end_line": j, "text": "\n".join(lines[i:j]).strip()}
    for i, l in enumerate(lines):
        if rx.search(l):
            return {"start_line": i + 1, "end_line": i + 1, "text": l.strip()}
    return None


def get(project: str, task_id: str, backlog: str = "", doc_read: Doc | None = None) -> dict[str, Any]:
    loc = locate(project, backlog)
    if not loc.get("ok"):
        return loc
    if loc["kind"] == "google_doc":
        if doc_read is None:
            return {"ok": False, "error": "GOOGLE_DOC_TOOLS_UNAVAILABLE"}
        r = doc_read(file=loc["file"], offset=0, max_chars=200000)
        sec = _section(str((r or {}).get("text") or ""), task_id)
        return {"ok": True, "found": bool(sec), "project": loc["project"], "document": loc["file"], "entry": sec}
    text, _ = _read(Path(loc["repo"]) / loc["file"])
    sec = _section(text, task_id)
    specs = _find_in_tasks(loc["repo"], loc["tasks_dir"], task_id)
    spec_files = []
    for s in specs[:3]:
        t, _ = _read(Path(loc["repo"]) / s)
        spec_files.append({"path": s, "text": t[:60000], "truncated": len(t) > 60000})
    committed = None
    if sec:
        committed = bool(_id_rx(task_id).search(_out(loc["repo"], "show", f"HEAD:{loc['file']}") or ""))
    status = None
    if sec:
        m = re.search(r"^\s*[-*]\s*\[([ xX~-])\]\s*" + re.escape(task_id), sec["text"], re.M)
        status = {" ": "open", "x": "done", "X": "done", "~": "dropped", "-": "dropped"}.get(m.group(1)) if m else None
    return {"ok": True, "found": bool(sec or spec_files), "project": loc["project"], "repo": loc["repo"], "backlog": loc["file"], "status": status,
            "committed": committed, "entry": sec, "spec_files": spec_files}


def search(project: str, query: str, backlog: str = "", limit: int = 20) -> dict[str, Any]:
    loc = locate(project, backlog)
    if not loc.get("ok"):
        return loc
    if loc["kind"] != "git":
        return {"ok": False, "error": "SEARCH_ONLY_FOR_GIT_BACKLOGS", "project": loc["project"]}
    words = [w for w in _norm_title(query).split() if len(w) > 2]
    if not words:
        return {"ok": False, "error": "QUERY_TOO_SHORT"}
    hits = []
    text, _ = _read(Path(loc["repo"]) / loc["file"])
    for i, l in enumerate(text.split("\n"), 1):
        n = _norm_title(l)
        score = sum(1 for w in words if w in n)
        if score and (score >= max(1, len(words) // 2) or len(words) == 1):
            hits.append({"where": f"{loc['file']}:{i}", "text": l.strip()[:220], "score": score})
    for f in sorted((Path(loc["repo"]) / loc["tasks_dir"]).glob("*.md")):
        t, _ = _read(f)
        n = _norm_title(f.name + " " + t[:3000])
        score = sum(1 for w in words if w in n)
        if score >= max(1, (len(words) + 1) // 2):
            first = next((x for x in t.split("\n") if x.strip()), "")
            hits.append({"where": f"{loc['tasks_dir']}/{f.name}", "text": first.strip()[:220], "score": score})
    hits.sort(key=lambda h: -h["score"])
    return {"ok": True, "project": loc["project"], "backlog": loc["file"], "tasks_dir": loc["tasks_dir"], "query": query, "hits": hits[:max(1, min(limit, 100))]}


STATUS_MARK = {"open": " ", "done": "x", "dropped": "~"}


def _set_stage(text: str, task_id: str, stage: str) -> str | None:
    """Replace the task's `Этап:` (on its line or below it) or add one; None when the task has no checkbox line."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if not re.match(r"^\s*[-*]\s*\[[ xX~-]\]\s*" + re.escape(task_id) + r"(?![A-Za-z0-9_-])", line):
            continue
        j = i
        while j < len(lines):
            if j > i and re.match(r"^(#{1,6}\s|[-*]\s*\[[ xX~-]\])", lines[j]):
                break
            if STAGE_RX.search(lines[j]):
                lines[j] = STAGE_RX.sub(lambda m: f"Этап: {stage}" + (" " if m.group(1).endswith(" ") else ""), lines[j], count=1)
                return "\n".join(lines)
            j += 1
        lines[i] = f"{line} · Этап: {stage}"
        return "\n".join(lines)
    return None


CLI_USAGE = "aiye-exec backlog locate|add|get|search|update --project P [--id ID] [--title T] [--stage S] ..."


def main(root: Path, argv: list[str]) -> int:
    """CLI over the same operations the MCP tools use (`aiye-exec backlog ...`). Prints the JSON receipt."""
    import argparse
    ap = argparse.ArgumentParser(prog="aiye-exec backlog", usage=CLI_USAGE)
    ap.add_argument("op", choices=("locate", "add", "get", "search", "update"))
    ap.add_argument("--project", required=True)
    ap.add_argument("--id", default="", dest="task_id")
    ap.add_argument("--title", default="")
    ap.add_argument("--stage", default="", help="stage id from docs/PLAN.md")
    ap.add_argument("--summary", default="")
    ap.add_argument("--priority", default="")
    ap.add_argument("--spec-file", type=Path)
    ap.add_argument("--note", default="")
    ap.add_argument("--status", default="")
    ap.add_argument("--origin", default="")
    ap.add_argument("--query", default="")
    ap.add_argument("--backlog", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    spec = a.spec_file.read_text(encoding="utf-8-sig") if a.spec_file else ""
    if a.op == "locate":
        out = locate(a.project, a.backlog)
    elif a.op == "add":
        out = add(root, a.project, a.task_id, a.title, spec, summary=a.summary, priority=a.priority, origin=a.origin,
                  stage=a.stage, backlog=a.backlog, dry_run=a.dry_run)
    elif a.op == "get":
        out = get(a.project, a.task_id, a.backlog)
    elif a.op == "search":
        out = search(a.project, a.query, a.backlog)
    else:
        out = update(root, a.project, a.task_id, spec_md=spec, append_note=a.note, status=a.status, priority=a.priority,
                     stage=a.stage, backlog=a.backlog, dry_run=a.dry_run)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


def update(root: Path, project: str, task_id: str, *, spec_md: str = "", append_note: str = "", status: str = "", priority: str = "",
           stage: str = "", backlog: str = "", dry_run: bool = False) -> dict[str, Any]:
    task_id = str(task_id or "").strip()
    rec: dict[str, Any] = {"schema": SCHEMA, "op": "update", "task_id": task_id, "written": False, "implementation_started": False}
    if status and status not in STATUS_MARK:
        return {**rec, "ok": False, "error": "BAD_STATUS", "allowed": sorted(STATUS_MARK)}
    if not (spec_md.strip() or append_note.strip() or status or priority or stage.strip()):
        return {**rec, "ok": False, "error": "NOTHING_TO_CHANGE"}
    loc = locate(project, backlog)
    rec["project"] = loc.get("project") or project
    if not loc.get("ok"):
        return {**rec, **loc, "ok": False}
    if loc["kind"] != "git":
        return {**rec, "ok": False, "error": "UPDATE_ONLY_FOR_GIT_BACKLOGS", "next_action": "edit the Google Doc with executor_doc_suggest/doc_append"}
    repo, rel_bl = loc["repo"], loc["file"]
    st = git_state(repo)
    if st.get("busy"):
        return {**rec, "ok": False, "error": "REPO_BUSY", "detail": st["busy"]}
    try:
        with RepoLock(root, repo):
            text, nl = _read(Path(repo) / rel_bl)
            if not _id_rx(task_id).search(text):
                return {**rec, "ok": False, "error": "TASK_NOT_FOUND", "next_action": "register it first with executor_backlog_add"}
            specs = _find_in_tasks(repo, loc["tasks_dir"], task_id)
            rel_spec = specs[0] if specs else None
            paths, changes = [], []
            new_bl = text
            if status or priority:
                lines = text.split("\n")
                for i, l in enumerate(lines):
                    if status and re.match(r"^\s*[-*]\s*\[[ xX~-]\]\s*" + re.escape(task_id) + r"\b", l):
                        lines[i] = re.sub(r"\[[ xX~-]\]", f"[{STATUS_MARK[status]}]", l, count=1)
                        changes.append(f"status={status}")
                    if priority and _id_rx(task_id).search("\n".join(lines[max(0, i - 4):i + 1])) and "Приоритет:" in l:
                        lines[i] = re.sub(r"Приоритет:\s*[^·]*", f"Приоритет: {priority} ", l).rstrip()
                        changes.append(f"priority={priority}")
                new_bl = "\n".join(lines)
                if status and f"status={status}" not in changes:
                    return {**rec, "ok": False, "error": "NO_CHECKBOX_FOR_TASK", "next_action": "the backlog line has no '- [ ] ID' checkbox; edit by hand"}
            if stage.strip():
                new_bl = _set_stage(new_bl, task_id, stage.strip())
                if new_bl is None:
                    return {**rec, "ok": False, "error": "NO_CHECKBOX_FOR_TASK", "next_action": "the backlog line has no '- [ ] ID' checkbox; edit by hand"}
                changes.append(f"stage={stage.strip()}")
            if new_bl != text:
                dirty = _out(repo, "status", "--porcelain", "--", rel_bl) or ""
                if dirty.strip():
                    return {**rec, "ok": False, "error": "BACKLOG_FILE_DIRTY", "detail": dirty[:200]}
                paths.append(rel_bl)
            new_spec = None
            if spec_md.strip() or append_note.strip():
                if not rel_spec:
                    rel_spec = f"{loc['tasks_dir'].rstrip('/')}/{spec_name_for(task_id)}"
                old, _ = _read(Path(repo) / rel_spec)
                if spec_md.strip():
                    head = next((l for l in old.split("\n") if l.startswith("# ")), f"# {task_id}")
                    new_spec = spec_md.strip() + "\n" if spec_md.lstrip().startswith("#") else f"{head}\n\n{spec_md.strip()}\n"
                    changes.append("spec replaced")
                else:
                    new_spec = (old.rstrip("\n") + "\n\n" if old else f"# {task_id}\n\n") + f"## Дополнение {today()}\n\n{append_note.strip()}\n"
                    changes.append("note appended")
                if (_out(repo, "status", "--porcelain", "--", rel_spec) or "").strip():
                    return {**rec, "ok": False, "error": "SPEC_FILE_DIRTY", "detail": rel_spec}
                paths.append(rel_spec)
            if dry_run:
                return {**rec, "ok": True, "status": "DRY_RUN", "changes": changes, "paths": paths}
            if not paths:
                return {**rec, "ok": True, "status": "NO_CHANGE", "changes": changes}
            if rel_bl in paths:
                _write(Path(repo) / rel_bl, new_bl, nl)
            if new_spec is not None:
                _write(Path(repo) / rel_spec, new_spec, nl)
            msg = f"backlog: update {task_id} ({', '.join(changes)}) via hub"
            c = _commit(repo, paths, msg, task_id, loc["push"], st.get("branch") or "")
            if not c.get("ok"):
                out = {**rec, "ok": False, "status": "WRITTEN_NOT_COMMITTED", "written": True, **c}
                journal(root, out)
                return out
            v = _verify(repo, c["commit"], rel_bl, rel_spec if new_spec is not None else None, task_id)
            out = {**rec, "ok": v["ok"], "status": "UPDATED" if v["ok"] else "VERIFY_FAILED", "written": True, "changes": changes,
                   "commit": c["commit"], "branch": c["branch"], "publish": c["publish"], "verification": v, "spec": rel_spec}
            journal(root, out)
            return out
    except TimeoutError:
        return {**rec, "ok": False, "error": "BACKLOG_LOCK_BUSY"}
