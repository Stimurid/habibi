"""python cs.py sync|search|get|status|repos   (sync also runs under pythonw.exe for the scheduled task)."""
import argparse
import json
import msvcrt
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from code_search import core  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(prog="cs.py")
    ap.add_argument("--data-dir", type=Path, default=core.DATA_DIR)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="refresh the registry and the index, then compute missing vectors")
    s.add_argument("--only", default="", help="substring of a repository name")
    s.add_argument("--no-mirror", action="store_true")
    s.add_argument("--no-embed", action="store_true")
    s.add_argument("--embed-seconds", type=float)
    s.add_argument("--log", type=Path)
    f = sub.add_parser("search")
    f.add_argument("query")
    f.add_argument("--also", action="append", default=[], help="another wording of the question, e.g. in English")
    f.add_argument("--repo", default="")
    f.add_argument("--limit", type=int, default=8)
    f.add_argument("--mode", choices=("hybrid", "exact", "semantic"), default="hybrid")
    g = sub.add_parser("get")
    g.add_argument("id", type=int)
    g.add_argument("--context", type=int, default=0)
    sub.add_parser("status")
    sub.add_parser("repos")
    a = ap.parse_args()
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if a.cmd == "sync":
        a.data_dir.mkdir(parents=True, exist_ok=True)
        lock = open(a.data_dir / "sync.lock", "a+")
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 0  # another sync is running

        def log(msg: str) -> None:
            line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
            if sys.stdout:
                print(line, flush=True)
            if a.log:
                with open(a.log, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

        con = core.connect(a.data_dir)
        log(f"scan {core.scan(con, a.data_dir, mirror=not a.no_mirror, only=a.only, log=log)}")
        if not a.no_embed:
            log(f"embed {core.embed(con, a.data_dir, max_seconds=a.embed_seconds, log=log)}")
        return 0
    if a.cmd == "search":
        res = core.search(a.query, a.repo, a.limit, a.mode, a.data_dir, a.also)
    elif a.cmd == "get":
        res = core.get(a.id, a.context, data_dir=a.data_dir)
    elif a.cmd == "status":
        res = core.status(a.data_dir)
    else:
        con = core.connect(a.data_dir)
        res = [{"repo": n, "url": u, "clones": json.loads(c), "files": k} for n, u, c, k, _t in con.execute("SELECT * FROM repos ORDER BY name")]
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
