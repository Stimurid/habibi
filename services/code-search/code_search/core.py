"""Code search over every repository of the owner.

Unit = fragment of a git blob (content addressed): copies, worktrees, clones and forks collapse to one fragment.
Source = git object databases (local clones read in place, never modified; GitHub mirrored as bare repos).
Embeddings = the chat-memory engine (local Ollama only, int8 snapshot).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_HUB = Path(__file__).resolve().parents[2] / "aiye-local-executor"
if str(_HUB) not in sys.path:
    sys.path.append(str(_HUB))
import thoth_code  # noqa: E402  the vector engine lives in the Thoth repository

thoth_code.use()
from thoth.chat_memory import vectors as V  # noqa: E402

from .chunker import EXTENSIONS, chunk, redact  # noqa: E402

DATA_DIR = Path(os.environ.get("CODE_SEARCH_DATA", r"D:\AI\code-search"))
MODEL = "bge-m3"
ROOTS = [r"C:\projects", r"D:\projects", r"C:\AI\llm", str(Path.home())]
OWNERS = {"owner", "tyumenailab", "artscion", "aiport-cptr", "enicast", "scientificgitbank", "trytestmaker"}
SKIP_PATH = re.compile(r"(^|/)(node_modules|vendor|vendored|dist|dist-[\w-]+|build|target|release|\.venv|venv|site-packages|donors|third_party"
                       r"|\.next|__pycache__)/|\.min\.|bundle\.js$|\.d\.ts$")
SKIP_DIR = re.compile(r"[\\/](node_modules|AppData|\.codex|\.cargo|\.rustup|\.cache|donors|scoop)[\\/]", re.I)
MAX_BLOB = 300_000
RECENT_BRANCH_DAYS = 21
MAX_COMMITS = 3000
_NOWIN = 0x08000000 if os.name == "nt" else 0

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos(name TEXT PRIMARY KEY, url TEXT, clones TEXT, files INTEGER, updated TEXT);
CREATE TABLE IF NOT EXISTS blobs(sha TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL, blob TEXT, repo TEXT, symbol TEXT, kind TEXT,
  first INTEGER, last INTEGER, ts TEXT, branch TEXT NOT NULL DEFAULT '0', text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_sha ON chunks(sha256);
CREATE INDEX IF NOT EXISTS chunks_blob ON chunks(blob);
CREATE TABLE IF NOT EXISTS locations(blob TEXT, repo TEXT, path TEXT, ref TEXT, clone TEXT, prio INTEGER, PRIMARY KEY(blob, repo, path));
CREATE INDEX IF NOT EXISTS locations_repo ON locations(repo, path);
CREATE TABLE IF NOT EXISTS commits(repo TEXT, sha TEXT, PRIMARY KEY(repo, sha));
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(symbol, path, words, body, tokenize="unicode61 remove_diacritics 2");
CREATE TABLE IF NOT EXISTS chunk_vectors(chunk_sha256 TEXT NOT NULL, model TEXT NOT NULL, dim INTEGER NOT NULL, vector BLOB NOT NULL,
  PRIMARY KEY(chunk_sha256, model));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def connect(data_dir: Path = DATA_DIR) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data_dir / "code.sqlite3", timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def run(args: list[str], *, inp: bytes | None = None, cwd: str | None = None, timeout: int = 900) -> bytes:
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    r = subprocess.run(args, input=inp, cwd=cwd, capture_output=True, timeout=timeout, env=env, creationflags=_NOWIN)
    if r.returncode:
        raise RuntimeError(f"{' '.join(args[:5])}: {r.stderr.decode('utf-8', 'replace')[:300]}")
    return r.stdout


def git(d: str, *args: str, inp: bytes | None = None) -> str:
    return run(["git", "-c", "safe.directory=*", "-C", d, *args], inp=inp).decode("utf-8", "replace")


def slug(url: str) -> str:
    m = re.search(r"(?:github|gitlab)\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$", url.strip(), re.I)
    return f"{m.group(1)}/{m.group(2)}" if m else ""


# ------------------------------------------------------------------------------- discovery

def find_clones(roots: list[str] = ROOTS, depth: int = 4) -> list[str]:
    out = []

    def walk(d: str, level: int) -> None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            if e.name == ".git":
                out.append(d)
            elif level < depth and e.is_dir(follow_symlinks=False) and not SKIP_DIR.search(e.path + os.sep):
                walk(e.path, level + 1)

    for r in roots:
        walk(r, 1)
    return out


def mirror_github(data_dir: Path, log=print) -> None:
    """Bare copies (git objects only, no working files) of every non-fork repository the GitHub account can see."""
    rows = run(["gh", "api", "--paginate", "user/repos?per_page=100&affiliation=owner,collaborator,organization_member",
                "--jq", ".[] | [.full_name, .fork, .pushed_at] | @tsv"]).decode().splitlines()
    root = data_dir / "mirrors"
    root.mkdir(parents=True, exist_ok=True)
    state_p = root / "pushed_at.json"
    state = json.loads(state_p.read_text()) if state_p.exists() else {}
    auth = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    for row in rows:
        name, fork, pushed = row.split("\t")
        if fork == "true" or name.split("/")[0].lower() not in OWNERS:
            continue
        d = root / (name.replace("/", "__") + ".git")
        if d.exists() and state.get(name) == pushed:
            continue
        failed = root / (d.name + ".failed")  # a slow or broken repository is retried once a day, not every hour
        if failed.exists() and time.time() - failed.stat().st_mtime < 86400:
            continue
        try:
            if d.exists():
                run([*auth, "-C", str(d), "fetch", "--prune", "--quiet", "origin", "+refs/heads/*:refs/heads/*"])
            else:
                run([*auth, "clone", "--bare", "--quiet", f"https://github.com/{name}.git", str(d)], timeout=1800)
                log(f"mirrored {name}")
            state[name] = pushed
            state_p.write_text(json.dumps(state))
            failed.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            log(f"mirror failed {name}: {e}")
            failed.touch()


def registry(data_dir: Path, log=print) -> dict[str, dict]:
    """name -> {url, clones: [dir]}; a repository is identified by its GitHub slug, else by its folder."""
    mirrors = [str(p) for p in (data_dir / "mirrors").glob("*.git")]
    repos: dict[str, dict] = {}
    seen: set[str] = set()
    # canonical first: project folders before the home directory, short paths before long ones, mirrors last
    local = sorted(find_clones(), key=lambda p: (not re.match(r"[CD]:\\projects\\", p, re.I), len(p)))
    for d in [*local, *mirrors]:
        try:
            common = git(d, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
            if common in seen:
                continue
            seen.add(common)
            try:
                url = git(d, "remote", "get-url", "origin").strip()
            except RuntimeError:
                url = ""
            url = re.sub(r"//[^/@]+@", "//", url)  # never keep credentials embedded in a remote URL
            name = slug(url)
            if url and name.split("/")[0].lower() not in OWNERS:
                continue  # somebody else's code
            name = name or "local/" + Path(d).name
            r = repos.setdefault(name.lower(), {"name": name, "url": url, "clones": []})
            r["clones"].append(d)
        except Exception as e:  # noqa: BLE001
            log(f"skip {d}: {e}")
    return {r["name"]: r for r in repos.values()}


# ------------------------------------------------------------------------------- indexing

def tips(d: str) -> tuple[str, int, list[str]]:
    """(default branch ref, its commit time, other refs worth looking at: HEAD and recently touched branches)."""
    refs = git(d, "for-each-ref", "--format=%(refname:short)%09%(committerdate:unix)", "refs/heads", "refs/remotes")
    names = {}
    for ln in refs.splitlines():
        n, _, t = ln.partition("\t")
        names[n] = int(t or 0)
    found = [n for n in ("origin/master", "origin/main", "master", "main") if n in names]
    base = max(found, key=lambda n: names[n]) if found else "HEAD"
    cutoff = time.time() - RECENT_BRANCH_DAYS * 86400
    try:  # name the checked-out branch, so a hit says where it lives
        head = git(d, "symbolic-ref", "--short", "-q", "HEAD").strip() or "HEAD"
    except RuntimeError:
        head = "HEAD"
    other = [] if head == base else [head]
    other += [n for n, t in sorted(names.items(), key=lambda x: -x[1])
              if t > cutoff and n not in (base, head) and n != "origin" and not n.endswith("/HEAD")][:40]
    return base, names.get(base, 0), other


def _wanted(path: str) -> bool:
    return path.rsplit(".", 1)[-1].lower() in EXTENSIONS and not SKIP_PATH.search(path.lower())


def list_files(repo: dict, log=print) -> dict[tuple[str, str], tuple[str, str, int]]:
    """(blob, path) -> (ref, clone, priority). The newest default branch is listed whole; every other branch adds only
    what it changed since it forked, so old versions of unchanged files never enter the index."""
    files: dict[tuple[str, str], tuple[str, str, int]] = {}
    found = []
    for d in repo["clones"]:
        try:
            found.append((d, *tips(d)))
        except Exception as e:  # noqa: BLE001
            log(f"tips failed {d}: {e}")
    if not found:
        return files

    def put(sha, path, ref, clone, rank):
        if _wanted(path) and ((sha, path) not in files or rank < files[(sha, path)][2]):
            files[(sha, path)] = (ref, clone, rank)

    main = max(range(len(found)), key=lambda i: found[i][2])
    for ci, (d, base, _t, other) in enumerate(found):
        if ci == main:
            try:
                for e in git(d, "ls-tree", "-r", "-z", base).split("\0"):
                    if e:
                        meta, path = e.split("\t", 1)
                        _mode, typ, sha = meta.split()
                        if typ == "blob":
                            put(sha, path, base, d, ci)
            except RuntimeError as e:
                log(f"list failed {d} {base}: {e}")
        done: set[str] = set()
        for ref in other:
            try:
                tip = git(d, "rev-parse", "--verify", "--quiet", ref + "^{commit}").strip()
                if tip in done:
                    continue
                done.add(tip)
                raw = git(d, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--diff-filter=AM", f"{base}...{ref}")
            except RuntimeError:
                continue  # no common history with the default branch
            parts = raw.split("\0")
            for meta, path in zip(parts[::2], parts[1::2]):
                x = meta.split()
                if len(x) >= 5 and x[1] != "160000":
                    put(x[3], path, ref, d, 1000 + ci)
    return files


def cat_blobs(d: str, shas: list[str]):
    for i in range(0, len(shas), 200):
        part = shas[i:i + 200]
        check = git(d, "cat-file", "--batch-check", inp=("\n".join(part) + "\n").encode())
        small = [x[0] for x in (ln.split() for ln in check.splitlines()) if len(x) == 3 and int(x[2]) <= MAX_BLOB]
        if not small:
            continue
        out = run(["git", "-c", "safe.directory=*", "-C", d, "cat-file", "--batch"], inp=("\n".join(small) + "\n").encode())
        pos = 0
        for _ in small:
            eol = out.index(b"\n", pos)
            sha, _typ, size = out[pos:eol].split()
            data = out[eol + 1:eol + 1 + int(size)]
            pos = eol + 2 + int(size)
            yield sha.decode(), data


def split_words(text: str) -> str:
    """camelCase and snake_case identifiers opened into words, so a plain query word matches them."""
    ids = set(re.findall(r"[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+|[a-z]+[A-Z][A-Za-z0-9]*|[A-Z][a-z]+[A-Z][A-Za-z0-9]*", text))
    return " ".join(w.lower() for i in ids for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", i))


def add_chunk(con, *, blob, repo, symbol, kind, first, last, ts, path, body) -> None:
    text = f"{repo} {path} :: {symbol}\n{body}"
    cur = con.execute("INSERT INTO chunks(sha256, blob, repo, symbol, kind, first, last, ts, text) VALUES(?,?,?,?,?,?,?,?,?)",
                      (hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(), blob, repo, symbol, kind, first, last, ts, text))
    con.execute("INSERT INTO fts(rowid, symbol, path, words, body) VALUES(?,?,?,?,?)",
                (cur.lastrowid, symbol, path, split_words(f"{symbol} {path} {body}"), body))


def index_repo(con, repo: dict, log=print) -> dict:
    name = repo["name"]
    files = list_files(repo, log)
    known = {r[0] for r in con.execute("SELECT sha FROM blobs")}
    new: dict[str, dict[str, str]] = {}
    for (sha, path), (_ref, clone, _p) in sorted(files.items(), key=lambda x: x[1][2]):
        if sha not in known:
            new.setdefault(clone, {}).setdefault(sha, path)
    added = 0
    with con:
        con.execute("DELETE FROM locations WHERE repo=?", (name,))
        con.executemany("INSERT OR IGNORE INTO locations VALUES(?,?,?,?,?,?)",
                        [(sha, name, path, ref, clone, p) for (sha, path), (ref, clone, p) in files.items()])
        for clone, wanted in new.items():
            for sha, data in cat_blobs(clone, list(wanted)):
                if b"\0" in data[:4000]:
                    continue
                path = wanted[sha]
                for symbol, kind, first, last, body in chunk(path, data.decode("utf-8", "replace")):
                    add_chunk(con, blob=sha, repo=name, symbol=symbol, kind=kind, first=first, last=last, ts="", path=path, body=body)
                    added += 1
                con.execute("INSERT OR IGNORE INTO blobs VALUES(?)", (sha,))
        added += index_commits(con, repo, log)
        con.execute("INSERT OR REPLACE INTO repos VALUES(?,?,?,?,?)", (name, repo["url"], json.dumps(repo["clones"]), len(files), now()))
    return {"files": len(files), "added": added}


def index_commits(con, repo: dict, log=print) -> int:
    """Commit messages with the touched files: answers 'when and why did this operation appear'."""
    name, added = repo["name"], 0
    have = {r[0] for r in con.execute("SELECT sha FROM commits WHERE repo=?", (name,))}
    for d in repo["clones"]:
        try:
            out = git(d, "log", "--branches", "--remotes", "--no-merges", f"--max-count={MAX_COMMITS}", "--name-only",
                      "--date=short", "--format=%x01%H%x02%ad%x02%B%x02")
        except RuntimeError as e:
            log(f"log failed {d}: {e}")
            continue
        for rec in out.split("\x01")[1:]:
            sha, date, msg, names = rec.split("\x02", 3)
            if sha in have:
                continue
            have.add(sha)
            con.execute("INSERT OR IGNORE INTO commits VALUES(?,?)", (name, sha))
            msg = re.sub(r"(?im)^(co-authored-by|signed-off-by|🤖).*$", "", redact(msg)).strip()
            if len(msg) < 20:
                continue
            paths = [p for p in names.split("\n") if p.strip()][:15]
            add_chunk(con, blob=None, repo=name, symbol=sha[:12], kind="commit", first=0, last=0, ts=date, path=date,
                      body=(msg[:1400] + "\nfiles: " + ", ".join(paths))[:1800])
            added += 1
    return added


def prune(con) -> int:
    """Drop code whose blob is no longer present at any indexed tip."""
    with con:
        dead = "SELECT id FROM chunks WHERE blob IS NOT NULL AND blob NOT IN (SELECT blob FROM locations)"
        con.execute(f"DELETE FROM fts WHERE rowid IN ({dead})")
        n = con.execute(f"DELETE FROM chunks WHERE id IN ({dead})").rowcount
        con.execute("DELETE FROM blobs WHERE sha NOT IN (SELECT blob FROM locations)")
    return n


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scan(con, data_dir: Path = DATA_DIR, *, mirror: bool = True, only: str = "", log=print) -> dict:
    if mirror:
        try:
            mirror_github(data_dir, log)
        except Exception as e:  # noqa: BLE001 - offline: the local clones are still indexed
            log(f"github listing failed: {e}")
    repos = registry(data_dir, log)
    total = {"repos": 0, "files": 0, "added": 0, "failed": 0}
    for name, repo in sorted(repos.items()):
        if only and only.lower() not in name.lower():
            continue
        try:
            r = index_repo(con, repo, log)
            total["repos"] += 1
            total["files"] += r["files"]
            total["added"] += r["added"]
            if r["added"]:
                log(f"{name}: files={r['files']} new_fragments={r['added']}")
        except Exception as e:  # noqa: BLE001
            total["failed"] += 1
            log(f"FAILED {name}: {type(e).__name__}: {e}")
    if not only:
        total["pruned"] = prune(con)
        with con:
            con.execute("INSERT OR REPLACE INTO meta VALUES('last_scan', ?)", (now(),))
    return total


def embed(con, data_dir: Path = DATA_DIR, *, max_seconds: float | None = None, pause: float = 0.0, log=print) -> dict:
    last = [0.0]

    def progress(done, total, secs):
        if secs - last[0] > 60:
            last[0] = secs
            log(f"embedded {done}/{total} in {secs:.0f}s")
            V.sync_snapshot(con, MODEL, data_dir)

    res = V.embed_missing(con, V.Embedder(MODEL, keep_alive="2m"), max_seconds=max_seconds, pause=pause, progress=progress)
    res["snapshot"] = V.sync_snapshot(con, MODEL, data_dir)["rows_total"]
    return res


# ------------------------------------------------------------------------------- search

_STOP = {"the", "and", "for", "with", "that", "from", "how", "где", "как", "что", "для", "или", "это", "из", "по", "на", "не"}


def fts_query(q: str) -> str:
    words = re.findall(r"[^\W_]+", q.lower()) + split_words(q).split()
    terms = []
    for w in dict.fromkeys(words):
        if len(w) < 2 or w in _STOP:
            continue
        stem = w[:-2] if len(w) > 6 and re.search("[а-яё]", w) else w
        terms.append(f'"{stem}"*' if len(stem) > 3 else f'"{stem}"')
    return " OR ".join(terms)


_SIDE = re.compile(r"(^|/)(tests?|__tests__|examples?|demos?|samples?|fixtures|test-reports|evidence|archive|old)/|(^|/)test_|[._](test|spec)\.")


def weight(repo: str, path: str, active: dict[str, int]) -> float:
    """Where the owner is likely to mean: tests/demos and backup copies go down, repositories worked in recently go up."""
    w = 1.0
    if _SIDE.search(path.lower()):
        w *= 0.6
    if re.search(r"(^|/)backup[-_]|[-_]backup$", repo.lower()):
        w *= 0.6
    return w * (1 + 0.25 * min(1.0, active.get(repo, 0) / 150))


def search(query: str, repo: str = "", limit: int = 8, mode: str = "hybrid", data_dir: Path = DATA_DIR,
           also: list[str] | None = None) -> dict:
    """`also`: other phrasings of the same question (English words for a Russian question, likely identifiers)."""
    con = connect(data_dir)
    scores: dict[int, float] = {}
    note = ""
    pool = 1500 if repo else 400
    queries = [query] + [a.strip() for a in (also or [])[:4] if a and a.strip()]
    vi = emb = None
    if mode != "exact":
        try:
            vi = V.VectorIndex(MODEL, data_dir)
            emb = V.Embedder(MODEL, keep_alive="10m", timeout=60)
        except Exception as e:  # noqa: BLE001
            note = f"semantic part unavailable ({type(e).__name__}: {e}); exact words only"
    for text_q in queries:
        q = fts_query(text_q)
        if q and mode != "semantic":
            rows = con.execute("SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY bm25(fts, 8.0, 3.0, 2.0, 1.0) LIMIT ?", (q, pool))
            for i, (rid,) in enumerate(rows):
                scores[rid] = scores.get(rid, 0) + 1 / (60 + i)
        if emb is None:
            continue
        try:
            top = vi.top(emb.embed_query(text_q), pool)
            marks = ",".join("?" * len(top))
            sha_of = dict(con.execute(f"SELECT rowid, chunk_sha256 FROM chunk_vectors WHERE rowid IN ({marks})", [r for r, _ in top]))
            for i, (rid, _s) in enumerate(top):
                for (cid,) in con.execute("SELECT id FROM chunks WHERE sha256=?", (sha_of.get(rid, ""),)):
                    scores[cid] = scores.get(cid, 0) + 1 / (60 + i)
        except Exception as e:  # noqa: BLE001
            note = f"semantic part unavailable ({type(e).__name__}: {e}); exact words only"
            emb = None
    cutoff = datetime.fromtimestamp(time.time() - 45 * 86400, timezone.utc).strftime("%Y-%m-%d")
    active = dict(con.execute("SELECT repo, COUNT(*) FROM chunks WHERE kind='commit' AND ts>=? GROUP BY repo", (cutoff,)))
    hits, commits, seen = [], [], set()
    for cid, score in sorted(scores.items(), key=lambda x: -x[1]):
        row = con.execute("SELECT blob, repo, symbol, kind, first, last, ts, text FROM chunks WHERE id=?", (cid,)).fetchone()
        if not row:
            continue
        blob, rname, symbol, kind, first, last, ts, text = row
        if kind == "commit":
            if len(commits) < 4 and (not repo or repo.lower() in rname.lower()):
                commits.append({"repo": rname, "commit": symbol, "date": ts, "message": text.split("\n", 1)[1][:300]})
            continue
        locs = con.execute("SELECT repo, path, ref, clone FROM locations WHERE blob=? ORDER BY prio, length(path)", (blob,)).fetchall()
        if repo:
            locs = [x for x in locs if repo.lower() in x[0].lower()]
        locs = [x for x in locs if not SKIP_PATH.search(x[1].lower())]
        if not locs:
            continue
        lrepo, path, ref, clone = max(locs, key=lambda x: weight(x[0], x[1], active))
        key = (path.rsplit("/", 1)[-1], symbol)  # copies of one function in forks and backups are one answer
        if key in seen:
            continue
        seen.add(key)
        body = text.split("\n", 1)[1]
        hits.append({"id": cid, "repo": lrepo, "path": path, "lines": [first, last], "symbol": symbol, "ref": ref, "clone": clone,
                     "also_in": len({(x[0], x[1]) for x in locs}) - 1, "score": score * weight(lrepo, path, active),
                     "snippet": "\n".join(body.split("\n")[:10])[:600]})
        if len(hits) >= 80:
            break
    files: dict[tuple, list] = {}
    for h in sorted(hits, key=lambda h: -h["score"]):
        files.setdefault((h["repo"], h["path"]), []).append(h)
    # a file that answers with several fragments ranks higher; at most two of them are shown
    ranked = sorted(files.values(), key=lambda g: -(g[0]["score"] + (0.4 * g[1]["score"] if len(g) > 1 else 0)))
    hits = [h for g in ranked for h in g[:2]][:limit]
    for h in hits:
        h["score"] = round(h["score"], 4)
        try:
            h["last_commit"] = git(h["clone"], "log", "-1", "--date=short", "--format=%h %ad %s", h["ref"], "--", h["path"]).strip()[:160]
        except Exception:  # noqa: BLE001
            h["last_commit"] = ""
    con.close()
    return {"query": query, "hits": hits, "commits": commits, **({"note": note} if note else {})}


def get(chunk_id: int, context: int = 0, max_chars: int = 12000, data_dir: Path = DATA_DIR) -> dict:
    """Full text of the file fragment behind a search hit, read from git, with `context` lines around it."""
    con = connect(data_dir)
    row = con.execute("SELECT blob, symbol, first, last FROM chunks WHERE id=?", (int(chunk_id),)).fetchone()
    loc = row and row[0] and con.execute("SELECT repo, path, ref, clone FROM locations WHERE blob=? ORDER BY prio", (row[0],)).fetchone()
    con.close()
    if not loc:
        return {"ok": False, "error": "no such code fragment (re-run the search: the index may have changed)"}
    blob, symbol, first, last = row
    lines = git(loc[3], "cat-file", "blob", blob).split("\n")
    if symbol == "<module>":
        first, last = 1, min(len(lines), 200)
    a, b = max(1, first - context), min(len(lines), last + context)
    return {"ok": True, "repo": loc[0], "path": loc[1], "ref": loc[2], "clone": loc[3], "symbol": symbol, "lines": [a, b],
            "total_lines": len(lines), "text": redact("\n".join(lines[a - 1:b]))[:max_chars]}


def status(data_dir: Path = DATA_DIR) -> dict:
    con = connect(data_dir)
    one = lambda s: con.execute(s).fetchone()[0]  # noqa: E731
    res = {"repos": one("SELECT COUNT(*) FROM repos"), "files": one("SELECT COUNT(DISTINCT repo||'/'||path) FROM locations"),
           "code_fragments": one("SELECT COUNT(*) FROM chunks WHERE kind!='commit'"),
           "commits": one("SELECT COUNT(*) FROM chunks WHERE kind='commit'"),
           "pending_vectors": V.missing_count(con, MODEL), "model": MODEL,
           "last_scan": (con.execute("SELECT value FROM meta WHERE key='last_scan'").fetchone() or [""])[0]}
    con.close()
    return res
