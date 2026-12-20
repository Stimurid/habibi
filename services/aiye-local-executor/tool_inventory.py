"""Inventory of every tool/service on AORUS (owner 2026-11-26): tool_inventory.json + a cheap daily liveness check.

Each entry's "check" is a probe that costs no GPU and no model run:
  {"http": url}               any HTTP answer (even 404) within 3 s = live
  {"ollama": "bge-m3:latest"} the model is in Ollama's /api/tags
  {"catalog": [prov, model]}  the model is in the provider's daily catalog snapshot (provider_catalog.py; no new request)
  {"mcp": name}               the job_tools.json server answers initialize + tools/list over stdio
  {"files": [path, ...]}      all these files exist (local model weights run on demand, e.g. by local_mm.py)
Entries without a check keep their recorded status. Candidates are never probed and never attached.
The result goes to <root>/state/tool-inventory/status.json (runtime, not git); the supervisor runs tick() once a day.

  python tool_inventory.py check     probe now, print the table
  python tool_inventory.py summary   counts and the table from the last check
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
INVENTORY = HERE / "tool_inventory.json"
EVERY_SECONDS = 24 * 3600
OLLAMA = "http://127.0.0.1:11434"


def tools() -> list[dict[str, Any]]:
    return json.loads(INVENTORY.read_text(encoding="utf-8-sig"))["tools"]


def state_file(root: Path) -> Path:
    return Path(root) / "state" / "tool-inventory" / "status.json"


def _utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _http(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return True, f"HTTP {r.status}"
    except urllib.error.HTTPError as exc:          # the server answered
        return True, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"


def _ollama_tags(cache: dict[str, Any]) -> set[str] | None:
    if "ollama" not in cache:
        try:
            with urllib.request.urlopen(OLLAMA + "/api/tags", timeout=3.0) as r:
                cache["ollama"] = {m["name"] for m in json.load(r).get("models", [])}
        except Exception:  # noqa: BLE001
            cache["ollama"] = None
    return cache["ollama"]


def mcp_handshake(command: str, args: list[str], env: dict[str, str], timeout: float = 60.0) -> tuple[bool, str]:
    """initialize + tools/list over stdio; (ok, 'N tools')."""
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "aiye-tool-check", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    try:
        proc = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**os.environ, **env}, text=True, encoding="utf-8", errors="replace",
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as exc:
        return False, f"start failed: {exc}"
    try:
        assert proc.stdin and proc.stdout
        deadline = time.time() + timeout
        proc.stdin.write(json.dumps(msgs[0]) + "\n")
        proc.stdin.flush()
        sent_list = False
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                return False, "server closed stdout"
            try:
                msg = json.loads(line)
            except ValueError:
                continue                       # a server printing logs to stdout
            if msg.get("id") == 1 and not sent_list:
                proc.stdin.write(json.dumps(msgs[1]) + "\n" + json.dumps(msgs[2]) + "\n")
                proc.stdin.flush()
                sent_list = True
            elif msg.get("id") == 2:
                n = len((msg.get("result") or {}).get("tools") or [])
                return (n > 0), f"{n} tools"
        return False, "timeout"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"
    finally:
        proc.kill()
        proc.wait(timeout=10)
        for pipe in (proc.stdin, proc.stdout):
            if pipe:
                try:
                    pipe.close()
                except OSError:
                    pass


def probe(entry: dict[str, Any], root: Path | None, cache: dict[str, Any]) -> tuple[bool, str] | None:
    """(ok, detail) of the entry's check; None when it has no check or is a candidate."""
    check = entry.get("check")
    if not check or entry.get("status") in ("candidate", "tried"):
        return None
    if "http" in check:
        return _http(check["http"])
    if "ollama" in check:
        tags = _ollama_tags(cache)
        if tags is None:
            return False, "ollama not answering"
        return (check["ollama"] in tags), ("listed" if check["ollama"] in tags else "not in /api/tags")
    if "catalog" in check:
        import provider_catalog
        provider, model = check["catalog"]
        snap = provider_catalog.load(Path(root), provider) if root else None
        if not snap:
            return False, "no catalog snapshot"
        listed = model in (snap.get("models") or {})
        return listed, f"{'listed' if listed else 'not listed'} in catalog of {snap.get('fetched_at') or snap.get('ts')}"
    if "mcp" in check:
        import job_tools
        e = job_tools.entry(check["mcp"], "audit")
        ok, msg = job_tools.available(check["mcp"])
        return mcp_handshake(e["command"], e["args"], e["env"]) if ok else (False, msg)
    if "files" in check:
        return files_present(check["files"])
    return None


def files_present(files: list[str]) -> tuple[bool, str]:
    missing = [f for f in files if not Path(f).is_file()]
    return (not missing), ("files present" if not missing else "missing: " + ", ".join(missing))


def run_checks(root: Path | None) -> dict[str, Any]:
    cache: dict[str, Any] = {}
    out: dict[str, Any] = {}
    for entry in tools():
        res = probe(entry, root, cache)
        if res is None:
            continue
        ok, detail = res
        out[entry["id"]] = {"status": "live" if ok else "configured", "checked_at": _utc(), "detail": detail}
    return out


def merged(root: Path | None) -> list[dict[str, Any]]:
    """Inventory entries with the last check applied."""
    last = {}
    if root:
        try:
            last = json.loads(state_file(root).read_text(encoding="utf-8")).get("tools", {})
        except (OSError, ValueError):
            last = {}
    return [{**e, **last.get(e["id"], {})} for e in tools()]


def tick(root: Path, now: float | None = None, force: bool = False) -> dict[str, Any] | None:
    """Re-check once a day (supervisor). Returns the new status doc when it ran."""
    path = state_file(root)
    now = time.time() if now is None else now
    if not force:
        try:
            if now - float(json.loads(path.read_text(encoding="utf-8")).get("ts") or 0) < EVERY_SECONDS:
                return None
        except (OSError, ValueError):
            pass
    doc = {"ts": now, "checked_at": _utc(), "tools": run_checks(root)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return doc


def summary(root: Path | None) -> dict[str, Any]:
    items = merged(root)
    return {"total": len(items),
            "by_status": dict(Counter(e["status"] for e in items)),
            "by_type": dict(Counter(e["type"] for e in items)),
            "agents_see": sorted({a for e in items if e["status"] == "live" for a in e.get("agents") or []})}


def table(root: Path | None) -> str:
    rows = [f"{e['status']:<10} {e['type']:<15} {e['id']:<45} {(e.get('detail') or '')[:40]}"
            for e in merged(root) if e["status"] not in ("candidate", "tried")]
    return "\n".join(rows)


def main(argv: list[str]) -> int:
    sys.path.insert(0, str(HERE))
    root = Path(os.environ.get("AIYE_EXECUTOR_ROOT") or r"C:\AI\llm\aiye-executor")
    if argv[:1] == ["check"]:
        tick(root, force=True)
    print(table(root))
    print(json.dumps(summary(root), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
