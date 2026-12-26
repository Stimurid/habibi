"""Weekly watch for new UNCENSORED local models on Hugging Face (owner 2026-12-12: faster, lighter or better than the resident one).

Read-only: queries the public HF API, writes a report, downloads nothing. Judging a candidate is a separate, manual step: the battery
C:\\AI\\llm\\bench\\local-models-battery-20261123 + the resource table (GPU total must stay <= ~10 GiB). Resident model: Qwen4-35B-A3B
OpenUncensored IQ3_XXS (battery 0.933).

  python watch.py            # since the last run (first run: last 14 days), writes <root>\\reports\\YYYY-MM-DD.md and latest.md
  python watch.py --days 30  # force a window
"""
import argparse, json, re, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(r"C:\AI\llm\model-watch")
HF = "https://huggingface.co/api/models"
QUERIES = ("uncensored", "abliterated", "heretic", "hauhaucs", "openuncensored")
FITS_GB = 33.0          # largest single quant we can run on this box (IQ4_XS of a 35B is ~32 GB; the GPU total limit is met by --n-cpu-moe)
MIN_PARAMS_B = 7        # below this a model adds nothing next to the resident one
LIGHTER_GB = 26.0       # the resident file is 26 GiB (27.9 GB)
SKIP = re.compile(r"mlx|nvfp4|awq|gptq|exl2|onnx|safetensors-only|lora|adapter|-bnb|int4-g|w4a16", re.I)


def get_json(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": "local-model-watch"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def search(term, limit=100):
    q = urllib.parse.urlencode({"search": term, "filter": "gguf", "sort": "createdAt", "direction": "-1", "limit": limit})
    return get_json(f"{HF}?{q}")


def params_b(model_id):
    """Rough billions of parameters from the name (35B, 27B, 0.6B, 8x7B); None when the name does not say."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*[bB](?![a-zA-Z])", model_id)
    return float(m.group(1)) if m else None


def is_moe(model_id):
    return bool(re.search(r"\bA\d+(?:\.\d+)?B\b|moe|\d+x\d+b", model_id, re.I))


def pick_new(models, seen, since):
    """Models created after `since`, not seen before, not obviously irrelevant. Newest first, deduplicated."""
    out, ids = [], set()
    for m in models:
        mid = m.get("id") or m.get("modelId")
        if not mid or mid in ids or mid in seen:
            continue
        created = datetime.fromisoformat(m["createdAt"].replace("Z", "+00:00"))
        if created < since or SKIP.search(mid):
            continue
        p = params_b(mid)
        if p is not None and p < MIN_PARAMS_B:
            continue
        ids.add(mid)
        out.append({"id": mid, "created": m["createdAt"][:10], "downloads": m.get("downloads", 0), "likes": m.get("likes", 0), "params_b": p, "moe": is_moe(mid)})
    return out


QUANT = re.compile(r"(i?q\d(?:_[a-z0-9]+)*|bf16|f16|f32|mxfp4|nvfp4)", re.I)


def group_quants(paths_sizes):
    """[(path, bytes)] -> [(quant label, GB)]: shards of one quant (-00001-of-00003) are summed, helper files dropped, biggest last."""
    groups = {}
    for p, size in paths_sizes:
        if not p.endswith(".gguf") or re.search(r"mmproj|mtp-|imatrix|lora", p, re.I):
            continue
        key = re.sub(r"-\d{5}-of-\d{5}", "", p)
        groups[key] = groups.get(key, 0) + size
    out = []
    for key, size in groups.items():
        stem = key.rsplit("/", 1)[-1][:-5]
        m = QUANT.findall(stem)
        out.append(((m[-1] if m else stem[-18:]).upper(), round(size / 1e9, 1)))
    return sorted(out, key=lambda x: x[1])


def gguf_sizes(model_id):
    try:
        tree = get_json(f"{HF}/{model_id}/tree/main?recursive=true")
    except Exception:
        return []
    return group_quants([(f.get("path", ""), f.get("size", 0)) for f in tree if f.get("type") == "file"])


def verdict(c):
    sizes = [s for _, s in c.get("files", [])]
    if not sizes:
        return "размеры не прочитаны"
    ok = [s for s in sizes if s <= FITS_GB]
    if not ok:
        return f"не влезет (минимум {min(sizes)} ГБ)"
    light = [s for s in ok if s <= LIGHTER_GB]
    tag = "легче текущей" if light else "по размеру как текущая"
    return f"влезает; {tag}" + (", MoE" if c["moe"] else ", плотная (медленнее MoE)")


def render(cands, since, today, total=None):
    lines = [f"# Новые расцензурированные модели на Hugging Face, {today}", "",
             f"Окно: с {since:%Y-%m-%d}. Текущая: Qwen4-35B-A3B OpenUncensored IQ3_XXS (батарея 0,933, потолок видеопамяти 10 ГиБ). "
             "Ничего не скачано. Решает владелец: батарея и таблица ресурсов гоняются после его слова.", ""]
    if not cands:
        lines.append("Новых подходящих нет.")
        return "\n".join(lines) + "\n"
    lines += ["| Модель | Создана | Скачиваний | Лайков | Квантов (ГБ) | Вывод |", "|---|---|---|---|---|---|"]
    for c in cands:
        q = ", ".join(f"{n} {s}" for n, s in c.get("files", [])[:5]) or "-"
        lines.append(f"| {c['id']} | {c['created']} | {c['downloads']} | {c['likes']} | {q} | {verdict(c)} |")
    if total and total > len(cands):
        lines.append(f"\nПоказаны {len(cands)} из {total} (по числу скачиваний). Остальные в state.json как просмотренные.")
    return "\n".join(lines) + "\n"


def run(days=None, root=ROOT, now=None):
    root.mkdir(parents=True, exist_ok=True)
    (root / "reports").mkdir(exist_ok=True)
    state_file = root / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    now = now or datetime.now(timezone.utc)
    last = state.get("last_run")
    since = now - timedelta(days=days) if days else (datetime.fromisoformat(last) - timedelta(days=1) if last else now - timedelta(days=14))
    seen = set(state.get("seen", []))
    found = []
    for term in QUERIES:
        try:
            found += search(term)
        except Exception as e:
            print(f"query {term!r} failed: {e}", file=sys.stderr)
    cands = pick_new(found, seen, since)
    from concurrent.futures import ThreadPoolExecutor
    cands = cands[:120]
    with ThreadPoolExecutor(8) as ex:
        for c, files in zip(cands, ex.map(lambda c: gguf_sizes(c["id"]), cands)):
            c["files"] = files
    cands.sort(key=lambda c: (-(min((s for _, s in c.get("files", [])), default=999) <= FITS_GB), -c["downloads"], -c["likes"]))
    report = render(cands[:30], since, f"{now:%Y-%m-%d}", total=len(cands))
    (root / "reports" / f"{now:%Y-%m-%d}.md").write_text(report, encoding="utf-8")
    (root / "latest.md").write_text(report, encoding="utf-8")
    state["last_run"] = now.isoformat()
    state["seen"] = sorted(seen | {c["id"] for c in cands})
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    return cands, report


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=None)
    a = ap.parse_args()
    cands, report = run(a.days)
    print(report)
