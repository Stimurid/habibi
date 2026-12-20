# Remote MCP front of the hub (B13, 2026-10-13)

## Currentness / per-conversation tool exposure (2026-10-16)

The 2026-10-13 text below describes a **historical accessibility state**, not the desired or universal route. The direct remote MCP facade was built and tested, with stable tool names `hub_catalog` and `hub_call`; see the 2026-10-14 [Cloud→Hub handoff](<GOOGLE_DOC_URL>). Tool exposure in any one ChatGPT conversation must nevertheless be inspected: a server or custom app existing does not prove that the tools are available to the current chat.

**Preferred:** if available, `hub_catalog` → `hub_call` with live executor schema and owner authority, rather than metered RDC. **If missing:** report `CONNECTOR_NOT_EXPOSED_IN_THIS_SCENE`, verify workspace app publication/session permissions/tunnel configuration; do not invent successful calls or claim Hub is dead. **Fallback:** `aiye-exec` via Desktop Commander only with owner permission and when direct connector cannot be used. Never paste an old tunnel URL as a credential; read authorized runtime `CONNECTOR_URL.txt` on the host or use the app's configured connection. Source protocol: [CALLER_PROTOCOL.md](CALLER_PROTOCOL.md). Google Drive access note: [HUB ACCESS FOR CHATGPT](<GOOGLE_DOC_URL>).


Goal: a ChatGPT chat talks to the hub directly, without spending metered RDC calls.

## How chats reach the hub today (checked 2026-10-13)
- Hestia/OpenClaw: stdio MCP `aiye-executor` (`mcp_server.py`), local only (`~/.openclaw/openclaw.json`).
- ChatGPT chats: no MCP path of their own. They drive the machine through RDC (Remote Desktop Commander) and run
  `aiye-exec` there, so every hub action costs RDC calls (free tier 10 000/month, counted by the vendor).
  The Hestia gateway does not give chats a way around RDC.

## What was built
`mcp_remote.py`: Streamable-HTTP MCP server on `127.0.0.1:8766` with a stable typed facade. Google Docs review verification uses `hub_doc_review_state` and read-only accepted/rejected/inline text uses `hub_doc_review_projection`, both through the Hub's own authorization; callers must not make a separate built-in Drive read a prerequisite for a Hub write:
`hub_catalog`, generic fallback `hub_call`, read-only `hub_read`, exact Docs tools `hub_doc_review_batch`,
`hub_doc_review_batch_status`, `hub_doc_review_state`, `hub_doc_review_projection`, `hub_doc_insert`, `hub_doc_create`, and `hub_doc_patch_text`, arbitrary audited `hub_host_exec`, named `hub_host_run`,
persistent `hub_process_action`, and receipt-bound `hub_job_deliver`. Docs operations are separate public tools rather than
an `operation + arguments` selector, so each has its own exact schema and safety annotations. Additive review/insert/create
tools are non-destructive and confined to the connected private account (`openWorldHint=false`); direct text patching is
separately marked destructive.
The host tools intentionally provide RDC parity through the Hub's existing guards and audit; they are not an alternate
shell backend. Keep these signatures stable once published. When adding a facade tool, use the plugin's **Refresh tools**
control (Dynamic tools) and review the New tools policy. The hub behind the facade changes daily. `remote_dispatch.py` runs every call in a fresh
process, so edits to mcp_server.py / executor.py / pipeline.py take effect on the next call with no reload, no Refresh in the
workspace, no re-authorization. Server restarts keep OAuth sessions (state.json); a stable URL (named tunnel) keeps the connector.
- Auth: own single-owner OAuth 2.1 server (dynamic client registration, PKCE S256, refresh-token rotation,
  access 1 h, refresh 90 d, `offline_access`-style refresh works because refresh tokens are always issued).
- The only way to get an authorization code is `/consent`, which needs the owner's passphrase
  (`C:\AI\llm\aiye-executor\remote\OWNER_PASSPHRASE.txt`; 5 wrong tries = 15 min lock).
- Redirect URIs allowed only on chatgpt.com, chat.openai.com, platform.openai.com (and localhost for tests), plus extra hosts listed one
  per line in `<state dir>\allowed_redirect_hosts.txt` (`#` comments; read on every registration, no restart needed). Grok Bot connector
  (2026-12-01) registers through `www.cursor.com`. A refused host is printed to `server.out.log` as `register refused: redirect host not allowed: <host>`.
- Host/Origin validation on (DNS-rebinding protection); state persisted in `...\remote\state.json` (outside Git).
- `hub_read` has a fixed read-only allowlist, so status and receipt calls do not inherit generic `hub_call` risk.
- `hub_doc_review_batch` exposes only additive comments and tracked suggestions; it cannot accept/reject suggestions,
  resolve/delete comments, create documents, patch source text, or choose another Hub operation.
- The same review batch accepts `suggest_image`: a native `insertInlineImage` under `writeMode=SUGGEST`, anchored to
  exact text and sourced from one public HTTPS URL, safe local raster, or private Drive file. Local/private PNG/JPEG/GIF
  bytes are served through an unguessable 15-minute `/doc-image/<token>` capability only until Google copies them;
  the file and token are then removed, while the receipt keeps hashes, object IDs and suggestion IDs.
- `hub_doc_review_projection` pages one tab through `PREVIEW_SUGGESTIONS_ACCEPTED`,
  `PREVIEW_WITHOUT_SUGGESTIONS`, or `SUGGESTIONS_INLINE`; it never changes suggestion state.
- New durable review receipts use `AIYE_DOC_REVIEW_BATCH_v2`: before/after suggestion IDs, their diff, comment payload
  byte counts/hashes, and exact request/operation suggestion mappings when Google returns an aligned response vector.
  Existing v1 receipts remain readable. Because Docs requires separate EDIT and SUGGEST batches,
  `receipt_status=PARTIAL` records a confirmed first stage plus a failed second stage; callers must submit only the
  explicitly unconfirmed operations, never replay the whole pass.
- `hub_host_exec` / `hub_process_action` preserve the Hub's command guard, timeout, audit and durable recovery receipts.
- `hub_job_deliver` accepts only a READY_FOR_HUMAN_ACCEPTANCE order and uses an ordinary non-force fast-forward push.
- Smoke: `python test_mcp_remote_live.py <public_url> <state_dir>`: 13 checks (401 without token, foreign redirect refused,
  wrong passphrase refused, code single use, tools/list = the stable facade tools, tool call, refresh rotation). ALL PASS locally and
  through a Cloudflare quick tunnel.

## Run
`scripts\remote-mcp.ps1 -Action start|stop|status`. Start launches a Cloudflare quick tunnel (no account;
`C:\AI\llm\bin\cloudflared.exe`, official signed build 2026.10.0), then the server with that public URL, and writes the
connector URL to `...\remote\CONNECTOR_URL.txt`.
**A quick-tunnel URL changes on every start** (the connector in ChatGPT must be re-created). Stable options, both need the owner's
login: Tailscale Funnel (Tailscale is installed, currently logged out) or a named Cloudflare tunnel on a domain he owns.

## Plan requirement (OpenAI help, updated 2026-10-08)
Full MCP with write tools: Business / Enterprise / Edu, web only. Pro/Plus: read/fetch only. Agent mode does not use custom apps;
deep research reads only. Admin/owner enables Developer mode (Business: only admins; each for themselves), then
Workspace settings -> Apps -> Create (URL = CONNECTOR_URL.txt, auth = OAuth, Scan Tools), publish. After any tool signature
change an admin must Refresh the tool list (frozen snapshot).

## Open
Owner connects the connector from his workspace and runs one write call (`executor_order` / `executor_submit` with a trivial
audit job); until then the write path in ChatGPT itself is unproven. Then: stable URL, a short prompt block for chats.
