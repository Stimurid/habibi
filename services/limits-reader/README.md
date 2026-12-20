# limits-reader

Real plan limits for the budget ledger, without scraping dashboards (Cloudflare blocks headless browsers).
Methods taken from the open-source tracker md2it/ai-limits (MIT); analogues are listed in its docs/product/analogues.tsv
(CodexBar, caut, OpenUsage, ...).

- claude: the `claude` CLI answers a `get_usage` control request itself (5h + weekly). No token handled by us.
- cursor: Cursor dashboard Connect-RPC at api2.cursor.sh using the desktop app's local token (read in-process,
  never printed). monthly cycle; api pool (named models) and auto pool (composer); the tighter one is recorded.
- codex: exact from its session logs via aorus_llm.collectors.

`python limits_collect.py` prints what it recorded. The executor supervisor runs it every 10 minutes (events
LIMITS_COLLECTED / LIMITS_PARTIAL / LIMITS_ERROR in logs/events.jsonl).
