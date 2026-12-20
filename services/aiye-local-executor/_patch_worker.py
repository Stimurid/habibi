from pathlib import Path
p=Path('src/pallada_projectb/telegram_poller.py')
s=p.read_text(encoding='utf-8')
a='''API_BASE = "https://api.telegram.org"
BRIDGE_ENDPOINTS ='''
b='''API_BASE = "https://api.telegram.org"
TRUSTED_API_BASES = (API_BASE, "https://tg-api-proxy.owner.workers.dev")
BRIDGE_ENDPOINTS ='''
assert s.count(a)==1;s=s.replace(a,b)
a='''headers={"Content-Type": "application/json"})'''
b='''headers={"Content-Type": "application/json", "User-Agent": "Pallada-SAS-PROJECTB/1.0"})'''
assert s.count(a)>=1;s=s.replace(a,b,1)
a='''    ap.add_argument("--enable-live-bot", action="store_true",
                    help="REQUIRED to contact api.telegram.org; only for the owner-coordinated switch")
    ap.add_argument("--once", action="store_true")'''
b='''    ap.add_argument("--enable-live-bot", action="store_true",
                    help="REQUIRED for live Telegram transport; only for the owner-coordinated switch")
    ap.add_argument("--api-base-url", choices=TRUSTED_API_BASES, default=API_BASE,
                    help="Exact allowlisted Telegram Bot API endpoint")
    ap.add_argument("--once", action="store_true")'''
assert s.count(a)==1;s=s.replace(a,b)
a='''    api = HttpTelegramApi(_read_token(opts.token_file))'''
b='''    api = HttpTelegramApi(_read_token(opts.token_file), base_url=opts.api_base_url)'''
assert s.count(a)==1;s=s.replace(a,b)
p.write_text(s,encoding='utf-8')
q=Path('tests_projectb/telegram_unattended_preflight.py')
s=q.read_text(encoding='utf-8')
a='''    tp.urlopen=urllib.request.build_opener(
        urllib.request.ProxyHandler({}),TunnelHandler()).open
    api=tp.HttpTelegramApi(tp._read_token(
        ROOT/"secrets"/"sas_agros_bot.token"),http_timeout=8)'''
b='''    if os.environ.get("SAS_TG_TEST_API_BASE") == "https://tg-api-proxy.owner.workers.dev":
        base = "https://tg-api-proxy.owner.workers.dev"
        tp.urlopen = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    else:
        base = tp.API_BASE
        tp.urlopen=urllib.request.build_opener(
            urllib.request.ProxyHandler({}),TunnelHandler()).open
    api=tp.HttpTelegramApi(tp._read_token(
        ROOT/"secrets"/"sas_agros_bot.token"),base_url=base,http_timeout=8)'''
assert s.count(a)==1;s=s.replace(a,b)
q.write_text(s,encoding='utf-8')
print('PATCHED_ALLOWLISTED_WORKER_TRANSPORT')
