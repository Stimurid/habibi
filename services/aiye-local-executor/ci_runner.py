"""CI runner management on the iMac-Linux (Mint) host: self-hosted GitHub Actions runners instead of paid GitHub-hosted ones.

Design (owner 2026-11-23: no paid Actions, runners must not eat Mint memory, load/unload on demand):
  * one runner per repository: name mint-<slug>, labels self-hosted,Linux,X64,aorus-ci,mint,
    dir ~/runners/<slug>, systemd unit gh-runner-<slug>.service in gh-runners.slice;
  * every unit carries its own MemoryHigh/MemoryMax/CPUQuota; the slice caps the sum; at most MAX_ACTIVE services run at once;
  * runners stay REGISTERED but their service is started on demand (`ensure`, `sweep` wakes a runner that has queued runs)
    and stopped after an idle period (`sweep`, `stop`). A registered offline runner keeps queued jobs waiting instead of failing them.
    Rationale: an idle Runner.Listener costs ~125 MB; six of them already sit at the slice's 2 GB high mark.
  * a runner is never stopped while a Runner.Worker process is alive in its cgroup (checked on Mint, not only via the API);
  * a missing runner is created on request, no owner approval (owner decision 2026-12-17): create defaults to True; pass create=False (--no-create) to only report.
Tokens (registration token) travel only over ssh stdin and are never logged or returned.
SSH and GitHub are injectable (run_ssh / run_gh) so the tests are hermetic.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

HOST = os.environ.get("AIYE_CI_HOST", "user@192.0.2.11")
ALLOWED_OWNERS = tuple(o for o in os.environ.get("AIYE_CI_OWNERS", "OWNER").split(",") if o)
LABELS = "self-hosted,Linux,X64,aorus-ci,mint"
RUNNERS_DIR = "/home/user/runners"
TEMPLATE_SLUG = "kairoskopion"  # an existing runner dir whose binaries are copied for a new runner
# Owner 2026-12-20: 3 slots / 2G slice starved runs (mint-proteus came up and went offline for 15 min while chiron and projecth
# held the slots and the slice sat at its 2G high mark). Mint has 24 GB / 4 cores, ~14 GB free: 6 slots, slice 6G/8G, 400%.
# The slice values are applied on Mint in /etc/systemd/system/gh-runners.slice (backup .bak-20261220); here they are reported.
MAX_ACTIVE = int(os.environ.get("AIYE_CI_MAX_ACTIVE", "6"))
IDLE_MINUTES = int(os.environ.get("AIYE_CI_IDLE_MIN", "15"))
UNIT_LIMITS = {"MemoryHigh": "1500M", "MemoryMax": "2G", "CPUQuota": "200%"}
SLICE_LIMITS = {"MemoryHigh": "6G", "MemoryMax": "8G", "CPUQuota": "400%", "CPUWeight": "50"}
LOG = Path(os.environ.get("AIYE_CI_LOG", str(Path(__file__).resolve().parent / "ci_runner.log")))
REPO_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})$")
SETUP_ETA = "runner will be ready in about 5 minutes"
_SECRET = re.compile(r"(?i)\b(token|authorization)\b[=: ]+\S+|gh[opsu]_[A-Za-z0-9]{20,}|\bA[A-Z0-9]{28,}\b")


class CiRunnerError(Exception):
    pass


def redact(text: str) -> str:
    return _SECRET.sub("[redacted]", text or "")


def _log(event: str, **kw: Any) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **{k: redact(str(v)) for k, v in kw.items()}}
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def run_ssh(script: str, timeout: float = 120) -> tuple[int, str, str]:
    """Run a bash script on Mint over ssh; the script travels on stdin (so a token never appears in an argv)."""
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", HOST, "bash", "-s"], input=script.replace(chr(13) + chr(10), chr(10)).encode("utf-8"),
                       capture_output=True, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # bytes: no CRLF translation
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def run_gh(args: list[str], timeout: float = 60) -> tuple[int, str, str]:
    p = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return p.returncode, p.stdout, p.stderr


class Ctx:
    def __init__(self, ssh: Callable | None = None, gh: Callable | None = None) -> None:
        self.ssh = ssh or run_ssh
        self.gh = gh or run_gh


def parse_repo(repo: str) -> tuple[str, str, str]:
    m = REPO_RE.match((repo or "").strip())
    if not m:
        raise CiRunnerError(f"bad repository {repo!r}: expected owner/name")
    owner, name = m.groups()
    if owner not in ALLOWED_OWNERS:
        raise CiRunnerError(f"owner {owner!r} is not allowed (AIYE_CI_OWNERS={','.join(ALLOWED_OWNERS)})")
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise CiRunnerError(f"bad repository name {name!r}")
    return owner, name, slug


def _gh_json(ctx: Ctx, args: list[str]) -> Any:
    rc, out, err = ctx.gh(args)
    if rc != 0:
        raise CiRunnerError(f"gh {' '.join(args[:2])} failed: {redact(err.strip())[:300]}")
    try:
        return json.loads(out) if out.strip() else {}
    except ValueError:
        raise CiRunnerError("gh returned non-JSON")


def github_runner(ctx: Ctx, owner: str, name: str, slug: str) -> dict | None:
    data = _gh_json(ctx, ["api", f"repos/{owner}/{name}/actions/runners"])
    for r in data.get("runners", []):
        if r.get("name") == f"mint-{slug}":
            return r
    return None


def queued_runs(ctx: Ctx, owner: str, name: str) -> int:
    data = _gh_json(ctx, ["api", f"repos/{owner}/{name}/actions/runs?status=queued&per_page=1"])
    return int(data.get("total_count", 0))


# ---- Mint side -------------------------------------------------------------------------------------------------------

_PROBE = r"""
now=$(date +%s)
for u in /etc/systemd/system/gh-runner-*.service; do
  [ -e "$u" ] || continue
  n=$(basename "$u" .service); s=${n#gh-runner-}
  act=$(systemctl is-active "$n" 2>/dev/null)
  mem=$(systemctl show "$n" -p MemoryCurrent --value 2>/dev/null)
  busy=0; pgrep -f "/runners/$s/bin/Runner.Worker" >/dev/null 2>&1 && busy=1
  last=$(ls -t /home/user/runners/$s/_diag/Worker_*.log 2>/dev/null | head -1)
  lm=0; [ -n "$last" ] && lm=$(stat -c %Y "$last")
  since=$(systemctl show "$n" -p ActiveEnterTimestampMonotonic --value 2>/dev/null)
  up=$(awk '{print int($1)}' /proc/uptime); [ -z "$since" ] && since=0
  age_start=$(( up - since/1000000 ))
  echo "RUNNER $s $act ${mem:-0} $busy $(( lm>0 ? now-lm : -1 )) $age_start"
done
echo "SLICE $(systemctl show gh-runners.slice -p MemoryCurrent,MemoryHigh,MemoryMax,CPUQuotaPerSecUSec --value | tr '\n' ' ')"
echo "MEMAVAIL $(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)"
"""


def probe(ctx: Ctx) -> dict:
    rc, out, err = ctx.ssh(_PROBE)
    if rc != 0:
        raise CiRunnerError(f"ssh to {HOST} failed: {redact(err.strip())[:300]}")
    runners: dict[str, dict] = {}
    info: dict[str, Any] = {}
    for line in out.splitlines():
        p = line.split()
        if p and p[0] == "RUNNER" and len(p) >= 7:
            runners[p[1]] = {"active": p[2], "mem_mb": round(int(p[3] or 0) / 1048576) if p[3].isdigit() else None,
                             "busy": p[4] == "1", "idle_s": int(p[5]) if p[5] != "-1" else None, "up_s": int(p[6])}
        elif p and p[0] == "SLICE":
            info["slice"] = " ".join(p[1:])
        elif p and p[0] == "MEMAVAIL" and len(p) > 1:
            info["mem_available_mb"] = int(p[1])
    return {"runners": runners, **info}


def active_count(snap: dict) -> int:
    return sum(1 for r in snap["runners"].values() if r["active"] == "active")


def status(ctx: Ctx, repo: str | None = None) -> dict:
    snap = probe(ctx)
    out: dict[str, Any] = {"host": HOST, "max_active": MAX_ACTIVE, "active": active_count(snap), "limits": {"unit": UNIT_LIMITS, "slice": SLICE_LIMITS},
                           "slice_state": snap.get("slice"), "mem_available_mb": snap.get("mem_available_mb"), "runners": snap["runners"]}
    if repo:
        owner, name, slug = parse_repo(repo)
        gr = github_runner(ctx, owner, name, slug)
        out["repo"] = repo
        out["github"] = {"registered": gr is not None, "status": gr and gr.get("status"), "busy": gr and gr.get("busy")}
        out["mint"] = snap["runners"].get(slug)
        out["queued_runs"] = queued_runs(ctx, owner, name)
    return out


def start_service(ctx: Ctx, slug: str) -> None:
    rc, _, err = ctx.ssh(f"sudo -n systemctl start gh-runner-{slug}.service && echo OK")
    if rc != 0:
        raise CiRunnerError(f"cannot start gh-runner-{slug}: {redact(err.strip())[:200]}")
    _log("start", slug=slug)


def stop_service(ctx: Ctx, slug: str, snap: dict | None = None) -> dict:
    snap = snap or probe(ctx)
    r = snap["runners"].get(slug)
    if r is None:
        return {"slug": slug, "stopped": False, "reason": "no such runner on Mint"}
    if r["active"] != "active":
        return {"slug": slug, "stopped": False, "reason": "already stopped"}
    if r["busy"]:
        return {"slug": slug, "stopped": False, "reason": "busy: a job is running, not stopping"}
    rc, _, err = ctx.ssh(f"sudo -n systemctl stop gh-runner-{slug}.service && echo OK")
    if rc != 0:
        raise CiRunnerError(f"cannot stop gh-runner-{slug}: {redact(err.strip())[:200]}")
    _log("stop", slug=slug)
    return {"slug": slug, "stopped": True}


def _make_room(ctx: Ctx, snap: dict, keep: str) -> list[str]:
    """Stop idle (not busy) active runners, longest idle first, until a slot is free. Returns stopped slugs."""
    stopped: list[str] = []
    while active_count(snap) - len(stopped) >= MAX_ACTIVE:
        cand = sorted(((s, r) for s, r in snap["runners"].items()
                       if s != keep and s not in stopped and r["active"] == "active" and not r["busy"]),
                      key=lambda x: -(x[1]["idle_s"] if x[1]["idle_s"] is not None else x[1]["up_s"]))
        if not cand:
            break
        res = stop_service(ctx, cand[0][0], snap)
        if res["stopped"]:
            stopped.append(cand[0][0])
        else:
            break
    return stopped


_CREATE = r"""set -e
S="{slug}"; D="{runners}/$S"; U="gh-runner-$S"; T="{runners}/{template}"
if [ -e "$D" ]; then echo "EXISTS $D"; exit 3; fi
rollback() {{ sudo -n systemctl disable --now "$U" 2>/dev/null || true; sudo -n rm -f "/etc/systemd/system/$U.service"; sudo -n systemctl daemon-reload || true; rm -rf "$D"; echo ROLLED_BACK; }}
mkdir "$D"; trap 'rc=$?; [ $rc -ne 0 ] && rollback; exit $rc' EXIT
(cd "$T" && tar cf - --exclude=_work --exclude=_diag --exclude=.runner --exclude=.credentials --exclude=.credentials_rsaparams --exclude=.env --exclude=.path --exclude=.service --exclude=.runner_migrated --exclude=.credentials_migrated --exclude=.credentials_rsaparams_migrated .) | (cd "$D" && tar xf -)
cd "$D"
./config.sh --unattended --replace --url "https://github.com/{owner}/{name}" --token "$TOKEN" --name "mint-$S" --labels "{labels}" --work _work >/dev/null
sudo -n tee "/etc/systemd/system/$U.service" >/dev/null <<UNIT
[Unit]
Description=GitHub Actions runner mint-$S ({owner}/{name})
After=network-online.target
Wants=network-online.target
[Service]
User=user
WorkingDirectory=$D
ExecStart=$D/run.sh
Restart=always
RestartSec=10
Slice=gh-runners.slice
MemoryHigh={mhigh}
MemoryMax={mmax}
CPUQuota={cpu}
Environment=DOTNET_gcServer=0
Environment=DOTNET_GCConserveMemory=7
KillMode=process
KillSignal=SIGTERM
TimeoutStopSec=5min
[Install]
WantedBy=multi-user.target
UNIT
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now "$U"
trap - EXIT
echo CREATED "$S"
"""


def create_runner(ctx: Ctx, owner: str, name: str, slug: str) -> None:
    rc, out, err = ctx.gh(["api", "-X", "POST", f"repos/{owner}/{name}/actions/runners/registration-token", "--jq", ".token"])
    token = out.strip()
    if rc != 0 or not token:
        raise CiRunnerError(f"cannot get a registration token (needs admin on {owner}/{name}): {redact(err.strip())[:200]}")
    script = _CREATE.format(slug=slug, runners=RUNNERS_DIR, template=TEMPLATE_SLUG, owner=owner, name=name, labels=LABELS,
                            mhigh=UNIT_LIMITS["MemoryHigh"], mmax=UNIT_LIMITS["MemoryMax"], cpu=UNIT_LIMITS["CPUQuota"])
    _log("create-begin", repo=f"{owner}/{name}", slug=slug)
    if not re.fullmatch(r"[A-Za-z0-9]{10,200}", token):
        raise CiRunnerError("registration token has an unexpected shape")
    rc, out, err = ctx.ssh(f"TOKEN='{token}'\n" + script, timeout=300)
    if rc != 0:
        _log("create-failed", repo=f"{owner}/{name}", out=out[-300:], err=err[-300:])
        raise CiRunnerError(f"runner creation failed and was rolled back: {redact((err or out).strip())[-300:]}")
    _log("create-ok", repo=f"{owner}/{name}", slug=slug)


def ensure(ctx: Ctx, repo: str, create: bool = True) -> dict:
    owner, name, slug = parse_repo(repo)
    snap = probe(ctx)
    mint = snap["runners"].get(slug)
    gr = github_runner(ctx, owner, name, slug)
    if mint is None or gr is None:
        if mint is not None and gr is None:
            return {"state": "needs_attention", "repo": repo,
                    "message": f"service gh-runner-{slug} exists on Mint but runner mint-{slug} is not registered on GitHub; fix by hand, hub will not guess"}
        if gr is not None and mint is None:
            return {"state": "needs_attention", "repo": repo, "message": f"runner mint-{slug} is registered on GitHub but has no service on Mint"}
        if not create:
            return {"state": "needs_creation", "repo": repo, "slug": slug, "labels": LABELS,
                    "message": f"no runner for {repo}; create=False was passed, nothing created - {SETUP_ETA}"}
        stopped = _make_room(ctx, snap, keep=slug)
        create_runner(ctx, owner, name, slug)
        return {"state": "creating", "repo": repo, "slug": slug, "stopped_for_room": stopped, "message": SETUP_ETA,
                "runs_on": "[self-hosted, linux, aorus-ci]"}
    if mint["active"] == "active":
        return {"state": "ready", "repo": repo, "github_status": gr.get("status"), "busy": mint["busy"], "runs_on": "[self-hosted, linux, aorus-ci]"}
    stopped = _make_room(ctx, snap, keep=slug)
    if active_count(snap) - len(stopped) >= MAX_ACTIVE:
        return {"state": "waiting_for_slot", "repo": repo, "message": f"{MAX_ACTIVE} runners are busy; retry in a few minutes"}
    start_service(ctx, slug)
    return {"state": "starting", "repo": repo, "stopped_for_room": stopped, "message": "service started; runner goes online within ~30 seconds",
            "runs_on": "[self-hosted, linux, aorus-ci]"}


def sweep(ctx: Ctx, idle_minutes: int = IDLE_MINUTES, dry_run: bool = False) -> dict:
    """Wake stopped runners whose repo has queued runs (respecting MAX_ACTIVE); stop runners idle longer than idle_minutes."""
    snap = probe(ctx)
    woke: list[str] = []
    stopped: list[str] = []
    skipped: list[dict] = []
    repos = {}
    for s in snap["runners"]:
        rc, out, _ = ctx.ssh(f"sed -n 's/.*(\\(.*\\)).*/\\1/p' /etc/systemd/system/gh-runner-{s}.service | head -1")
        repos[s] = out.strip() if rc == 0 else ""
    for s, r in sorted(snap["runners"].items()):
        repo = repos.get(s)
        if r["active"] == "active" and not r["busy"]:
            quiet = (r["idle_s"] if r["idle_s"] is not None else r["up_s"]) >= idle_minutes * 60 and r["up_s"] >= idle_minutes * 60
            if not quiet:
                continue
            try:
                owner, name, _ = parse_repo(repo) if repo else (None, None, None)
                if repo and queued_runs(ctx, owner, name) > 0:
                    skipped.append({"slug": s, "reason": "queued runs, keeping"})
                    continue
            except CiRunnerError as e:
                skipped.append({"slug": s, "reason": f"cannot check queue: {e}"})
                continue
            if dry_run:
                stopped.append(s)
            elif stop_service(ctx, s, snap)["stopped"]:
                stopped.append(s)
    current = active_count(snap) - (0 if dry_run else len(stopped))
    for s, r in sorted(snap["runners"].items()):
        repo = repos.get(s)
        if r["active"] != "active" and repo and current < MAX_ACTIVE:
            try:
                owner, name, _ = parse_repo(repo)
                if queued_runs(ctx, owner, name) > 0:
                    if not dry_run:
                        start_service(ctx, s)
                    woke.append(s)
                    current += 1
            except CiRunnerError as e:
                skipped.append({"slug": s, "reason": str(e)})
    _log("sweep", woke=woke, stopped=stopped, dry_run=dry_run)
    return {"woke": woke, "stopped": stopped, "skipped": skipped, "dry_run": dry_run, "idle_minutes": idle_minutes}


def missing_runners(ctx: Ctx, owner: str = "OWNER", limit: int = 100) -> dict:
    """Read-only: non-archived repos of the owner whose workflows exist but that have no mint runner (candidates for the owner's word)."""
    repos = _gh_json(ctx, ["repo", "list", owner, "--limit", str(limit), "--json", "nameWithOwner,isArchived,isFork"])
    snap = probe(ctx)
    cand = []
    for r in repos:
        if r.get("isArchived") or r.get("isFork"):
            continue
        try:
            _, name, slug = parse_repo(r["nameWithOwner"])
        except CiRunnerError:
            continue
        if slug in snap["runners"]:
            continue
        rc, out, _ = ctx.gh(["api", f"repos/{r['nameWithOwner']}/contents/.github/workflows", "--jq", "length"])
        if rc == 0 and out.strip().isdigit() and int(out.strip()) > 0:
            cand.append({"repo": r["nameWithOwner"], "workflows": int(out.strip())})
    return {"owner": owner, "needs_runner": cand}


# ---- supervisor thread (pattern of watch.py): hourly sweep ------------------------------------------------------------

DEFAULT_CONFIG: dict[str, Any] = {"enabled": True, "interval_minutes": 60, "idle_minutes": IDLE_MINUTES}
DEFAULT_ROOT = os.environ.get("AIYE_EXECUTOR_ROOT", "C:/AI/llm/aiye-executor")


def state_dir(root: Path) -> Path:
    return Path(root) / "state" / "ci-runner"


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def config(root: Path) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    own = _read_json(state_dir(root) / "config.json", {}) or {}
    cfg.update({k: v for k, v in own.items() if k in cfg})
    return cfg


def set_config(root: Path, key: str, value: Any) -> dict[str, Any]:
    if key not in DEFAULT_CONFIG:
        raise ValueError(f"unknown ci-runner setting {key!r}; known: {sorted(DEFAULT_CONFIG)}")
    sd = state_dir(root)
    sd.mkdir(parents=True, exist_ok=True)
    own = _read_json(sd / "config.json", {}) or {}
    own[key] = value
    (sd / "config.json").write_text(json.dumps(own, ensure_ascii=False, indent=1), encoding="utf-8")
    return config(root)


def tick(root: Path, now: float | None = None, ctx: Ctx | None = None, force: bool = False) -> dict | None:
    """Run one sweep when due. Returns the record, or None when disabled / not due.
    A Mint or GitHub failure becomes an `error` record, never an exception."""
    now = time.time() if now is None else now
    cfg = config(root)
    if not cfg["enabled"] and not force:
        return None
    sd = state_dir(root)
    prev = _read_json(sd / "latest.json")
    if not force and prev and now - float(prev.get("ts", 0)) < cfg["interval_minutes"] * 60:
        return None
    rec: dict[str, Any] = {"ts": now, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))}
    try:
        rec.update(sweep(ctx or Ctx(), int(cfg["idle_minutes"])))
    except Exception as exc:  # noqa: BLE001  (CiRunnerError, ssh/gh timeouts, OSError)
        rec["error"] = redact(f"{type(exc).__name__}: {exc}")[:300]
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "latest.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    journal = sd / f"journal-{time.strftime('%Y-%m-%d', time.localtime(now))}.jsonl"
    with journal.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + chr(10))
    return rec


def worker(root: Path, stop: Any, emit: Callable[..., None], check_every: float = 60.0) -> None:
    """Thread body for the supervisor: checks every minute whether the hourly sweep is due; never raises."""
    while not stop.is_set():
        try:
            rec = tick(root)
            if rec and rec.get("error"):
                emit("CI_RUNNER_SWEEP_ERROR", error=rec["error"])
            elif rec and (rec.get("stopped") or rec.get("woke")):
                emit("CI_RUNNER_SWEEP", stopped=rec.get("stopped"), woke=rec.get("woke"))
        except Exception as exc:  # noqa: BLE001
            try:
                emit("CI_RUNNER_SWEEP_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
            except Exception:  # noqa: BLE001
                pass
        stop.wait(check_every)


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ci-runner", description="self-hosted GitHub Actions runners on Mint (see module docstring)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="read-only: runners on Mint (+ GitHub state for REPO)")
    s.add_argument("repo", nargs="?")
    e = sub.add_parser("ensure", help="make sure a runner for REPO is up; a missing runner is created (no approval needed); --no-create only reports")
    e.add_argument("repo")
    e.add_argument("--create", dest="create", action="store_true", default=True, help=argparse.SUPPRESS)
    e.add_argument("--no-create", dest="create", action="store_false")
    st = sub.add_parser("stop", help="stop a runner service (refused while a job runs)")
    st.add_argument("repo")
    sw = sub.add_parser("sweep", help="wake runners with queued runs, stop idle ones")
    sw.add_argument("--idle-minutes", type=int, default=IDLE_MINUTES)
    sw.add_argument("--dry-run", action="store_true")
    m = sub.add_parser("missing", help="read-only: repos with workflows and no runner")
    m.add_argument("--owner", default=ALLOWED_OWNERS[0] if ALLOWED_OWNERS else "OWNER")
    c = sub.add_parser("config", help="hourly sweep settings in the hub state: config [KEY VALUE] (enabled false switches it off; idle_minutes, interval_minutes)")
    c.add_argument("key", nargs="?")
    c.add_argument("value", nargs="?")
    c.add_argument("--root", default=DEFAULT_ROOT)
    a = ap.parse_args(argv)
    ctx = Ctx()
    try:
        if a.cmd == "status":
            res = status(ctx, a.repo)
        elif a.cmd == "ensure":
            res = ensure(ctx, a.repo, a.create)
        elif a.cmd == "stop":
            res = stop_service(ctx, parse_repo(a.repo)[2])
        elif a.cmd == "sweep":
            res = sweep(ctx, a.idle_minutes, a.dry_run)
        elif a.cmd == "config":
            v = a.value
            if a.key:
                val = (v.lower() == "true") if v and v.lower() in ("true", "false") else (int(v) if v and v.isdigit() else v)
                res = set_config(Path(a.root), a.key, val)
            else:
                res = config(Path(a.root))
        else:
            res = missing_runners(ctx, a.owner)
    except (CiRunnerError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
