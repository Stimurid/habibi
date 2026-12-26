"""Тихая карта экосистемы (B6 v1): сборка модели + HTTP на 127.0.0.1:8773. Без голоса, только чтение."""
from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectors as C  # noqa: E402
import overlay as O  # noqa: E402

PORT = 8773
# owner 2026-12-26 (audit 2 group 4): measured ~2.5 s CPU per powershell collector, three of them a minute, for a map nobody watches by the minute
FAST_EVERY, SLOW_EVERY = 600, 3600
STALE = {"fast": 1800, "slow": 7200, "proteus": 86400}


def build_view(cat: dict, raw: dict, now: float | None = None) -> dict:
    """Чистая функция: сырые конверты источников -> модель карты. Каждое поле несёт source и read_at."""
    now = now or time.time()
    alias = ((raw.get("proteus") or {}).get("data") or {}).get("aliases", {})
    pr = raw.get("proteus") or {}

    def known(name):
        if not name:
            return {"value": False, "source": "catalog (нет алиаса Proteus)", "read_at": pr.get("read_at")}
        hit = alias.get(name.lower())
        return {"value": bool(hit), "entity": hit, "source": "proteus-index алиас «%s»" % name, "read_at": pr.get("read_at")}

    ts = raw.get("tailscale") or {}
    tsd = ts.get("data") or {}
    aorus_ports = raw.get("aorus_ports") or {}
    listening = {p["port"]: p for p in (aorus_ports.get("data") or [])}

    hosts = []
    for h in cat["hosts"]:
        row = {"id": h["id"], "label": h["label"], "recognized": known(h.get("proteus"))}
        t = tsd.get(h["tailscale"].lower())
        row["tailnet"] = {"online": (t or {}).get("online") if t else None, "ok": ts.get("ok"), "error": ts.get("error"),
                          "source": "tailscale status", "read_at": ts.get("read_at"), "ip": (t or {}).get("ip")}
        probe = raw.get("host_" + h["id"])
        if h["kind"] == "local-windows":
            tasks = raw.get("aorus_tasks") or {}
            row["probe"] = {"ok": aorus_ports.get("ok"), "error": aorus_ports.get("error"), "read_at": aorus_ports.get("read_at"),
                            "source": aorus_ports.get("source"), "ports": aorus_ports.get("data") or [],
                            "tasks": tasks.get("data") or [], "tasks_read_at": tasks.get("read_at"), "tasks_source": tasks.get("source")}
        elif probe:
            d = probe.get("data") or {}
            row["probe"] = {"ok": probe["ok"], "error": probe["error"], "read_at": probe["read_at"], "source": probe["source"],
                            "ports": d.get("ports", []), "containers": d.get("containers", []), "uptime": d.get("uptime"),
                            "running_tasks": d.get("running_tasks", [])}
        hosts.append(row)

    services = []
    cat_ports = {s["port"] for s in cat["services"] if s["host"] == "aorus"}
    for s in cat["services"]:
        live = None
        if s["host"] == "aorus" and aorus_ports:
            in_list = s["port"] in listening
            live = {"value": bool(in_list and C.tcp_alive(s["port"])) if aorus_ports.get("ok") else None,
                    "listener": (listening.get(s["port"]) or {}).get("proc"),
                    "source": "Get-NetTCPConnection + TCP connect", "read_at": aorus_ports.get("read_at")}
        services.append({"name": s["name"], "host": s["host"], "port": s["port"], "recognized": known(s.get("proteus")),
                         "catalog": True, "live": live})
    unknown = [{"port": p["port"], "proc": p.get("proc"), "addr": p.get("addr")} for p in listening.values()
               if p["port"] not in cat_ports and p["port"] < 20000 and p["port"] not in (135, 139, 445, 5040, 5357, 7680)
               and not (49152 <= p["port"] <= 65535)]

    pj = raw.get("projects") or {}
    projects = []
    for r in ((pj.get("data") or {}).get("repos") or []):
        projects.append({**r, "recognized": known(r["name"])})

    ages = {k: (None if not v else now - v["read_at"]) for k, v in raw.items()}
    sources = []
    for k, v in raw.items():
        if not v:
            continue
        kind = "proteus" if k == "proteus" else ("slow" if k == "projects" else "fast")
        sources.append({"key": k, "source": v["source"], "read_at": v["read_at"], "ok": v["ok"], "error": v["error"],
                        "age_s": ages[k], "stale": ages[k] > STALE[kind] if ages[k] is not None else True})
    return {"now": now, "hosts": hosts, "services": services, "unknown_ports": sorted(unknown, key=lambda x: x["port"]),
            "projects": projects, "service_dirs_count": (pj.get("data") or {}).get("service_dirs_count"), "sources": sources}


class Store:
    def __init__(self):
        self.raw: dict = {}
        self.cat = C.load_catalog()
        self.lock = threading.Lock()

    def refresh_fast(self):
        jobs = {"tailscale": C.collect_tailscale, "aorus_ports": C.collect_aorus_ports, "aorus_tasks": C.collect_aorus_tasks}
        for h in self.cat["hosts"]:
            if h["kind"].startswith("ssh"):
                jobs["host_" + h["id"]] = (lambda h=h: C.collect_host(h))
        with ThreadPoolExecutor(6) as ex:
            res = dict(zip(jobs, ex.map(lambda f: f(), jobs.values())))
        with self.lock:
            self.raw.update(res)

    def refresh_slow(self):
        res = {"projects": C.collect_projects(), "proteus": C.collect_proteus()}
        with self.lock:
            self.raw.update(res)

    def write_overlay(self):
        doc = O.build_overlay(self.view(), time.time())
        if doc:
            O.write_atomic(doc)

    def view(self):
        with self.lock:
            raw = dict(self.raw)
        return build_view(self.cat, raw)


def loop(fn, every, delay=0):
    time.sleep(delay)
    while True:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print("refresh error", e, file=sys.stderr)
        time.sleep(every)


def make_handler(store: Store):
    html = (Path(__file__).parent / "index.html").read_bytes()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # тихо
            pass

        def do_GET(self):
            if self.path.split("?")[0] == "/data.json":
                body, ct = json.dumps(store.view(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8"
            elif self.path.split("?")[0] in ("/", "/index.html"):
                body, ct = html, "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
    return H


def main():
    store = Store()
    threading.Thread(target=loop, args=(store.refresh_fast, FAST_EVERY), daemon=True).start()
    threading.Thread(target=loop, args=(store.refresh_slow, SLOW_EVERY), daemon=True).start()
    threading.Thread(target=loop, args=(store.write_overlay, FAST_EVERY, 40), daemon=True).start()  # после первого круга сборщиков
    ThreadingHTTPServer(("127.0.0.1", PORT), make_handler(store)).serve_forever()


if __name__ == "__main__":
    main()
