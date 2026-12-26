"""Second public entrance of the hub facade through our own VM (owner 2026-12-20: chats break on the Tailscale Funnel path).

Same facade (mcp_remote.py), own OAuth state, own port: https://hub.example.net (Caddy on server1-prod-01) -> VM forwarder ->
reverse ssh tunnel from AORUS (scripts/hub-ru-tunnel.ps1) -> 127.0.0.1:8776. The Funnel facade on 8766 stays untouched. A separate file name
keeps `remote-mcp.ps1 stop` (which matches 'mcp_remote.py') from killing this instance. The owner passphrase hash is copied from the main state.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

MAIN = Path(os.environ.get("AIYE_REMOTE_MAIN_STATE", r"C:\AI\llm\aiye-executor\remote"))
STATE = Path(os.environ.get("AIYE_REMOTE_STATE_RU", r"C:\AI\llm\aiye-executor\remote-ru"))
os.environ.setdefault("AIYE_REMOTE_PUBLIC_URL", "https://hub.example.net")
os.environ.setdefault("AIYE_REMOTE_PORT", "8776")
os.environ["AIYE_REMOTE_STATE"] = str(STATE)
# Per-call journal (time, tool, duration, ok...) of THIS entrance, same rows as remote/calls.jsonl: remote_dispatch.log_call reads this at import
# and the warm workers inherit it. Set before any hub module is imported.
CALLS_LOG = STATE / "calls.jsonl"
os.environ.setdefault("AIYE_REMOTE_CALLS_LOG", str(CALLS_LOG))


def _seed_state() -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    if not (STATE / "state.json").exists() and (MAIN / "state.json").exists():
        owner = json.loads((MAIN / "state.json").read_text("utf-8")).get("owner") or {}
        (STATE / "state.json").write_text(json.dumps({"owner": owner}), encoding="utf-8")
    if not (STATE / "allowed_redirect_hosts.txt").exists() and (MAIN / "allowed_redirect_hosts.txt").exists():
        shutil.copyfile(MAIN / "allowed_redirect_hosts.txt", STATE / "allowed_redirect_hosts.txt")


if __name__ == "__main__":
    _seed_state()
    import mcp_remote
    import uvicorn
    print(f"aiye-hub RU entrance: public {mcp_remote.PUBLIC_URL}/mcp, port {mcp_remote.PORT}, state {mcp_remote.STATE_DIR}", flush=True)
    import time
    import remote_dispatch
    _warm = mcp_remote._dispatch_warm

    def _warm_logged(cmd: dict):
        """Warm workers are the hub's and log into remote/calls.jsonl; this entrance records its own row (time, tool, duration, ok) here.
        The fresh path needs nothing: its subprocess inherits AIYE_REMOTE_CALLS_LOG."""
        t0 = time.time()
        out = _warm(cmd)
        if out is not None:
            remote_dispatch.log_call(cmd, out, t0, warm=True, path=CALLS_LOG)
        return out

    mcp_remote._dispatch_warm = _warm_logged
    from access_log import AccessLog  # timestamped access lines, same as the main facade
    uvicorn.run(AccessLog(mcp_remote.build_app()), host="127.0.0.1", port=mcp_remote.PORT, log_level="info", access_log=False)
