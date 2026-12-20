# Migration to mcp-hub (nothing here has been executed)

Nothing below touches `~/.claude.json` until the owner runs it. Backups already exist in `C:\AI\mcp-backup\`
(`claude.json.bak-20261023-0452`, `scihub.txt`, `plaud.txt`, `paper-search.txt`).
`$HUB` = `C:\projects\aorus-ecosystem\services\mcp-hub` (path after this branch is merged into the main checkout).
`$PY` = `C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe`

## 0. Prepare state (safe, local files only)
```powershell
mkdir $env:LOCALAPPDATA\mcp-hub -Force
copy $HUB\servers.example.json $env:LOCALAPPDATA\mcp-hub\servers.json
cd $HUB
$env:PYTHONPATH=$HUB; & $PY -m mcphub warm scihub; & $PY -m mcphub warm paper-search   # builds manifests, stops servers
& $PY -m mcphub warm plaud   # optional; runs npx @plaud-ai/mcp@0.3.14 once (may hit network)
```

## 1. Lazy per-session shims (main win, no hub needed)
```powershell
claude mcp add -s user -e PYTHONPATH=$HUB scihub       -- $PY -X utf8 -m mcphub.shim scihub
claude mcp add -s user -e PYTHONPATH=$HUB paper-search -- $PY -X utf8 -m mcphub.shim paper-search
claude mcp add -s user -e PYTHONPATH=$HUB plaud        -- $PY -X utf8 -m mcphub.shim plaud
```
New sessions start only the shim; the real server starts on the first tool call and stops after `idle_ttl` (300 s).
Already-open sessions are unaffected (they do not re-read config).

## 2. Optional: one shared process for scihub and paper-search
Start the hub (foreground, from any terminal; it exits itself 15 min after the last lease):
```powershell
$env:PYTHONPATH=$HUB; & $PY -m mcphub serve --exit-when-idle 900
```
Shims with `--mode auto` (default) then use it automatically for servers marked `shared`; if the hub is not running they fall back to step 1 behaviour.
Check: `& $PY -m mcphub status` and `& $PY -m mcphub ps`.

## 3. Codex (`~/.codex/config.toml`)
```toml
[mcp_servers.scihub]
command = "C:\\Users\\<user>\\AppData\\Local\\Programs\\Python\\Python314\\python.exe"
args = ["-X", "utf8", "-m", "mcphub.shim", "scihub"]
env = { PYTHONPATH = "C:\\projects\\aorus-ecosystem\\services\\mcp-hub" }
```
(same for paper-search / plaud). Codex was not available for testing here.

## 4. Autostart of the hub (ONLY with the owner's permission)
```powershell
& $PY -m mcphub install --dry-run     # prints the schtasks command, changes nothing
& $PY -m mcphub install --apply       # creates Scheduled Task "mcp-hub" (ONLOGON, limited rights)
& $PY -m mcphub uninstall --apply     # removes it
```
Not needed for step 1; the hub can also just be started by hand.

## Cleanup of leftovers (dry-run by default, only mcp-hub's own recorded children)
```powershell
& $PY -m mcphub clean            # lists orphans of mcp-hub itself
& $PY -m mcphub clean --apply    # kills only those whose PID + creation time still match our record
```

## Rollback
```powershell
claude mcp remove -s user scihub; claude mcp remove -s user paper-search; claude mcp remove -s user plaud
claude mcp add -s user -e PYTHONUTF8=1 scihub -- C:\AI\scihub\venv-mcp\Scripts\python.exe C:\AI\scihub\Sci-Hub-MCP-Server\sci_hub_server.py
claude mcp add -s user -e PYTHONUTF8=1 -e PAPER_SEARCH_MCP_UNPAYWALL_EMAIL=owner@example.com paper-search -- C:\AI\scihub\venv-papersearch\Scripts\paper-search-mcp.exe
claude mcp add -s user plaud -- "C:\Program Files\nodejs\npx.cmd" -y @plaud-ai/mcp@0.3.14
```
Full restore: copy `C:\AI\mcp-backup\claude.json.bak-20261023-0452` over `~\.claude.json` with Claude Code closed.
