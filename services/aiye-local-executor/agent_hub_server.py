"""Hub side of variant C (host agents): a job spool on disk plus a long-poll HTTP server for outbound-connecting agents.

Flow: executor_host_* (fresh process per ChatGPT call) calls submit_job() -> writes spool/jobs/<host>/<id>.json and waits for
spool/results/<id>.json. The agent on the host POSTs /poll (long-poll, 25 s) and receives the job, runs it against ITS OWN
allowlist (host_agent.py), and POSTs /result. The server holds no state in memory, so restarts lose nothing but in-flight waits.

Bind: the tailnet address only (default 100.64.0.1:8780), never 0.0.0.0. Auth: per-host bearer token from
C:\\AI\\llm\\aiye-executor\\agent-tokens.json ({"host": "token"}); the file is outside git and never printed.

  python agent_hub_server.py serve [--bind 100.64.0.1] [--port 8780]
  python agent_hub_server.py token <host>        # creates/rotates the token for a host, writes it to <spool>/<host>.token (0 output of the secret)
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.environ.get("AIYE_AGENT_ROOT", r"C:\AI\llm\aiye-executor"))
SPOOL = Path(os.environ.get("AIYE_AGENT_SPOOL", str(ROOT / "agent-spool")))
TOKENS = Path(os.environ.get("AIYE_AGENT_TOKENS", str(ROOT / "agent-tokens.json")))
POLL_SECONDS = 25
JOB_TTL = 120
MAX_BODY = 400_000
HOST_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")


def _tokens() -> dict[str, str]:
    try:
        return json.loads(TOKENS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def make_token(host: str) -> Path:
    """Create or rotate the host's token; the secret goes only to <spool>/<host>.token for the owner to place on the host."""
    if not HOST_RE.match(host):
        raise ValueError("bad host name")
    t = _tokens()
    t[host] = secrets.token_urlsafe(32)
    TOKENS.parent.mkdir(parents=True, exist_ok=True)
    TOKENS.write_text(json.dumps(t), encoding="utf-8")
    out = SPOOL / f"{host}.token"
    SPOOL.mkdir(parents=True, exist_ok=True)
    out.write_text(t[host], encoding="utf-8")
    return out


def submit_job(host: str, op: str, args: dict, timeout: float = 30.0) -> tuple[int, str]:
    """Enqueue a job for `host` and wait for the agent's result. Returns (exit_code, output)."""
    jid = uuid.uuid4().hex
    jd = SPOOL / "jobs" / host
    jd.mkdir(parents=True, exist_ok=True)
    (SPOOL / "results").mkdir(parents=True, exist_ok=True)
    job = jd / f"{jid}.json"
    job.write_text(json.dumps({"id": jid, "op": op, "args": args, "ts": time.time()}), encoding="utf-8")
    res = SPOOL / "results" / f"{jid}.json"
    end = time.time() + timeout
    while time.time() < end:
        if res.exists():
            try:
                r = json.loads(res.read_text(encoding="utf-8"))
            finally:
                res.unlink(missing_ok=True)
            return int(r.get("code", 1)), str(r.get("output", ""))
        time.sleep(0.3)
    for p in (job, job.with_suffix(".taken")):
        p.unlink(missing_ok=True)
    return 124, f"agent {host!r} did not answer within {int(timeout)}s (offline or busy)"


def last_seen(host: str) -> float | None:
    p = SPOOL / "seen" / host
    try:
        return time.time() - p.stat().st_mtime
    except OSError:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "aiye-agent-hub"

    def log_message(self, *a):  # quiet; tokens must never reach logs
        pass

    def _json(self, code: int, obj: dict) -> None:
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _auth(self) -> str | None:
        host = self.headers.get("X-Agent-Host", "")
        tok = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        want = _tokens().get(host)
        if HOST_RE.match(host) and want and hmac.compare_digest(want, tok):
            return host
        return None

    def do_POST(self):  # noqa: N802
        host = self._auth()
        if not host:
            return self._json(401, {"error": "unauthorized"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad json"})
        (SPOOL / "seen").mkdir(parents=True, exist_ok=True)
        (SPOOL / "seen" / host).write_text(str(time.time()))
        if self.path == "/poll":
            jd = SPOOL / "jobs" / host
            end = time.time() + POLL_SECONDS
            while time.time() < end:
                for f in sorted(jd.glob("*.json")) if jd.exists() else []:
                    taken = f.with_suffix(".taken")
                    try:
                        os.replace(f, taken)  # atomic claim: one agent gets the job once
                    except OSError:
                        continue
                    job = json.loads(taken.read_text(encoding="utf-8"))
                    taken.unlink(missing_ok=True)
                    if time.time() - job.get("ts", 0) > JOB_TTL:
                        continue
                    return self._json(200, {"job": job})
                time.sleep(0.4)
            return self._json(200, {"job": None})
        if self.path == "/result":
            jid = str(body.get("id", ""))
            if not (len(jid) == 32 and jid.isalnum()):
                return self._json(400, {"error": "bad id"})
            (SPOOL / "results").mkdir(parents=True, exist_ok=True)
            (SPOOL / "results" / f"{jid}.json").write_text(
                json.dumps({"code": body.get("code", 1), "output": str(body.get("output", ""))[:60000], "host": host}),
                encoding="utf-8")
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "no route"})


def serve(bind: str, port: int) -> None:
    srv = ThreadingHTTPServer((bind, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"agent hub listening on {bind}:{port}", flush=True)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--bind", default="100.64.0.1"); s.add_argument("--port", type=int, default=8780)
    t = sub.add_parser("token"); t.add_argument("host")
    a = ap.parse_args()
    if a.cmd == "serve":
        serve(a.bind, a.port)
    else:
        print(f"token for {a.host} written to {make_token(a.host)}")
