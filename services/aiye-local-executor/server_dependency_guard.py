"""Provider-independent check of declared server topology before dispatch."""
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

FIELDS = {"primary_host", "fallback_host", "server_host", "relay_host", "backup_host",
          "deployment_host", "server_dependencies", "server_hosts", "failover_host",
          "production_host", "server_plan"}
SERVER_OPS = {"deploy", "cutover", "failover", "server_restart", "install_service"}
PLAN = re.compile(r"(?im)^\s*(?:server_dependencies|server_hosts|server_plan|primary_host|fallback_host)\s*[:=]\s*(.+)$")


def forbidden():
    file = Path.home() / ".aiye/world/entities/entity.policy.server/claims.jsonl"
    try:
        rows = [json.loads(s) for s in file.read_text(encoding="utf-8").splitlines() if s.strip()]
        live = [c for c in rows if c.get("topic") == "server.dependencies"
                and c.get("status") in {"current", "conflict"}]
        if len(live) != 1 or live[0]["status"] != "current":
            raise ValueError
        names = json.loads(live[0]["text"])["excluded_hosts"]
        if not isinstance(names, list) or not names:
            raise ValueError
        extra = [c for c in rows if c.get("topic") == "server.excluded_aliases"
                 and c.get("status") in {"current", "conflict"}]
        if extra:
            if len(extra) != 1 or extra[0]["status"] != "current":
                raise ValueError
            aliases = json.loads(extra[0]["text"])
            if not isinstance(aliases, list):
                raise ValueError
            names = names + aliases
        return {normalize(n) for n in names}
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("SERVER_POLICY_UNAVAILABLE: cannot verify server dependencies") from exc


def normalize(host):
    return unicodedata.normalize("NFKC", host).strip().rstrip(".").casefold()


def values(obj):
    if isinstance(obj, dict) and obj:
        for value in obj.values():
            yield from values(value)
    elif isinstance(obj, (tuple, list)) and obj:
        for value in obj:
            yield from values(value)
    elif isinstance(obj, str) and obj.strip():
        yield obj.strip()
    else:
        raise ValueError("SERVER_PLAN_INVALID")


def check(spec, prompt=""):
    plan = {k: spec[k] for k in FIELDS if k in spec}
    params = spec.get("params")
    if isinstance(params, dict):
        plan.update({"params."+k: params[k] for k in FIELDS if k in params})
    if spec.get("declared_server_plan"):
        plan["submitted"] = spec["declared_server_plan"]
    for i, line in enumerate(PLAN.findall(prompt)):
        line = line.strip()
        plan["line"+str(i)] = json.loads(line) if line.startswith(("[", "{")) else line
    op = str(spec.get("operation") or spec.get("action") or spec.get("kind") or "").casefold()
    if op in SERVER_OPS:
        for k in ("host", "target", "primary", "fallback", "dependencies", "hosts"):
            if k in spec:
                plan[k] = spec[k]
        if not plan:
            raise ValueError("SERVER_PLAN_REQUIRED")
    if not plan:
        return {}
    deny = forbidden()
    for item in values(plan):
        if normalize(item) in deny:
            raise ValueError("SERVER_DEPENDENCY_BLOCKED")
        for part in re.split(r"[,;\s]+", item):
            url = urlsplit(part if "://" in part else "//"+part)
            if not url.hostname:
                raise ValueError("SERVER_PLAN_INVALID")
            host = normalize(url.hostname)
            if host in deny or host.split(".")[0] in deny:
                raise ValueError("SERVER_DEPENDENCY_BLOCKED")
    return plan
