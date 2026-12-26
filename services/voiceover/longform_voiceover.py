# -*- coding: utf-8 -*-
"""Longform voiceover with the owner's CosyVoice3 clone, per docs/VOICEOVER_LONGFORM_RECIPE.md.

Why this exists: W48 v1.1 was synthesised in 350-char chunks with no check and came out with eaten words.
This pipeline enforces the mandatory recipe:
  * chunks are sentences, at most MAX_CHARS (default 180) characters;
  * every attempt is verified with the local Whisper service right after synthesis;
  * a bad attempt is regenerated with another seed (up to ATTEMPTS), then the chunk is split in two;
  * assembling is refused until the whole-file report passes the gate (>=96 % words, no tail loss >=3 words).

Two processes, because Whisper listens on Windows 127.0.0.1 and is NOT reachable from WSL (NAT):
  Windows (python 3.14):  plan, verify (daemon), report
  WSL (cosyvoice venv):   synth, assemble
They talk only through files in WORK (plan.json, chunks/*.wav, chunks/*.verdict.json).

Typical run (WORK = <dir>/v2, TEXT = cleaned text, paragraphs separated by blank lines):
  python longform_voiceover.py plan   --text clean2.txt --work WORK         (Windows)
  python longform_voiceover.py verify --work WORK                           (Windows, leave running)
  <wsl python> longform_voiceover.py synth --work WORK --ref ... --ref-config ...   (WSL, detached)
  python longform_voiceover.py report --work WORK                           (Windows, exit 0 = gate passed)
  <wsl python> longform_voiceover.py assemble --work WORK                   (WSL, refuses if gate not passed)
"""
import argparse, difflib, json, os, re, sys, time, zlib
from pathlib import Path

MAX_CHARS = 180
ATTEMPTS = 3
BASE_SEED = 20261106
MATCH_MIN = 0.95      # attempt fails below this share of reference words found in Whisper output
TAIL_MAX = 3          # attempt fails if >= this many last words are missing
HEAD_MAX = 2          # attempt fails if >= this many first words are missing
GATE_MATCH = 0.96     # whole-file gate
GAP_IN_PARA = 0.25    # seconds between chunks inside a paragraph
GAP_BETWEEN_PARA = 0.6

_norm_re = re.compile(r"[а-яa-z0-9]+")


def norm(s):
    return _norm_re.findall(s.lower().replace("ё", "е"))


# ---------------------------------------------------------------- text -> chunks
def split_long(sentence, max_chars):
    """Split one over-long sentence at the latest punctuation/space before max_chars."""
    res, cur = [], sentence.strip()
    while len(cur) > max_chars:
        idx = -1
        for sep in (", ", "; ", " — ", ": "):
            idx = max(idx, cur.rfind(sep, 0, max_chars))
        if idx < 40:
            idx = cur.rfind(" ", 0, max_chars)
        if idx < 20:
            idx = max_chars
        cut = idx + 1 if cur[idx:idx + 1] in ",;:" else idx
        res.append(cur[:cut].strip())
        cur = cur[cut:].strip()
    if cur:
        res.append(cur)
    return res


def split_paragraph(paragraph, max_chars=MAX_CHARS):
    sentences = re.split(r"(?<=[.!?…])\s+(?=[А-ЯЁA-Z«“\"(])", paragraph.strip())
    pieces = []
    for s in sentences:
        pieces.extend(split_long(s, max_chars))
    res, cur = [], ""
    for p in pieces:  # merge short neighbours, but never above max_chars
        if cur and len(cur) + 1 + len(p) <= max_chars:
            cur = cur + " " + p
        else:
            if cur:
                res.append(cur)
            cur = p
    if cur:
        res.append(cur)
    return res


def apply_pronunciation(text, dict_path):
    """dict file: one `source=replacement` per line, # comments. Whole-word, case-sensitive then case-insensitive."""
    if not dict_path or not Path(dict_path).is_file():
        return text, 0
    n = 0
    for line in Path(dict_path).read_text(encoding="utf8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        src, dst = [x.strip() for x in line.split("=", 1)]
        if not src:
            continue
        text, k = re.subn(r"(?<!\w)" + re.escape(src) + r"(?!\w)", dst, text)
        n += k
    return text, n


def cmd_plan(a):
    work = Path(a.work); (work / "chunks").mkdir(parents=True, exist_ok=True)
    raw = Path(a.text).read_text(encoding="utf8")
    raw, n = apply_pronunciation(raw, a.pronounce)
    paras = [p.strip() for p in raw.split("\n\n") if p.strip()]
    items = []
    for pi, p in enumerate(paras):
        cs = split_paragraph(p, a.max_chars)
        for ci, c in enumerate(cs):
            items.append(dict(id=f"p{pi:03d}_c{ci:02d}", text=c, last=(ci == len(cs) - 1)))
    (work / "plan.json").write_text(json.dumps(dict(max_chars=a.max_chars, items=items), ensure_ascii=False, indent=1), encoding="utf8")
    lens = [len(i["text"]) for i in items]
    print(f"PLAN paragraphs={len(paras)} chunks={len(items)} chars={sum(lens)} max={max(lens)} pronounce_subst={n}")


# ---------------------------------------------------------------- verification (Windows)
def score(ref_text, hyp_text):
    ref_w, hyp_w = norm(ref_text), norm(hyp_text)
    sm = difflib.SequenceMatcher(None, ref_w, hyp_w, autojunk=False)
    blocks = [b for b in sm.get_matching_blocks() if b.size]
    matched = sum(b.size for b in blocks)
    if blocks:
        head = max(0, blocks[0].a - blocks[0].b)
        tail = max(0, (len(ref_w) - (blocks[-1].a + blocks[-1].size)) - (len(hyp_w) - (blocks[-1].b + blocks[-1].size)))
    else:
        head, tail = len(ref_w), len(ref_w)
    ratio = matched / len(ref_w) if ref_w else 1.0
    ok = ratio >= MATCH_MIN and tail < TAIL_MAX and head < HEAD_MAX
    return dict(ref_words=len(ref_w), matched=matched, ratio=round(ratio, 4), head=head, tail=tail, ok=ok)


def cmd_verify(a):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "transcribe"))
    import _stt
    work = Path(a.work); ch = work / "chunks"
    texts = {}
    print("VERIFY watching", ch, flush=True)
    idle_exit = a.exit_when_idle
    last_work = time.monotonic()
    while True:
        plan_p = work / "plan.json"
        splits_p = work / "splits.json"
        did = False
        for wav in sorted(ch.glob("*.a*.wav")):
            if wav.name.endswith(".tmp.wav"):
                continue
            vp = wav.with_suffix(".verdict.json")
            if vp.is_file():
                continue
            uid = wav.name.rsplit(".a", 1)[0]
            ref = json.loads((wav.with_suffix(".txt.json")).read_text(encoding="utf8"))["text"] if wav.with_suffix(".txt.json").is_file() else None
            if ref is None:
                continue
            try:
                hyp = _stt.transcribe(wav, language="ru").get("text", "")
            except Exception as e:  # whisper busy/down: retry later, do not write a verdict
                print("VERIFY_RETRY", wav.name, str(e)[:120], flush=True); time.sleep(5); continue
            v = score(ref, hyp); v.update(file=wav.name, hyp=hyp, ref=ref)
            tmp = vp.with_suffix(".tmp"); tmp.write_text(json.dumps(v, ensure_ascii=False), encoding="utf8"); tmp.replace(vp)
            print(f"VERDICT {wav.name} ratio={v['ratio']} head={v['head']} tail={v['tail']} ok={v['ok']}", flush=True)
            did = True; last_work = time.monotonic()
        if not did:
            if idle_exit and (work / "synth_done.json").is_file():
                print("VERIFY done"); return
            time.sleep(1)


# ---------------------------------------------------------------- synthesis (WSL)
def unit_seed(uid, k):
    return BASE_SEED + (zlib.crc32(uid.encode()) % 100000) * 10 + k


def split_half(text):
    """Split a text in two near the middle at a clause boundary; None if too short."""
    if len(text) < 50:
        return None
    mid = len(text) // 2
    best, bd = None, 10 ** 9
    for sep in (", ", "; ", " — ", ": ", " и ", " но ", " что ", " "):
        for m in re.finditer(re.escape(sep), text):
            # cut after punctuation separators, before conjunction/space separators
            pos = m.end() if sep in (", ", "; ", ": ", " — ") else m.start() + 1
            if pos < 20 or len(text) - pos < 20:
                continue
            d = abs(pos - mid) + (0 if sep != " " else 15)
            if d < bd:
                best, bd = pos, d
    if best is None:
        return None
    return [text[:best].strip(), text[best:].strip()]


def cmd_synth(a):
    os.environ["HF_HUB_OFFLINE"] = "1"; os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    repo = Path(a.cosy_repo)
    sys.path.insert(0, str(repo)); sys.path.insert(0, str(repo / "third_party/Matcha-TTS"))
    import numpy as np, torch, soundfile as sf
    from cosyvoice.cli.cosyvoice import AutoModel
    work = Path(a.work); ch = work / "chunks"
    plan = json.loads((work / "plan.json").read_text(encoding="utf8"))
    cfg = json.loads(Path(a.ref_config).read_text(encoding="utf8"))
    prompt = "You are a helpful assistant.<|endofprompt|>" + cfg["reference_transcript"]
    free, _ = torch.cuda.mem_get_info()
    while free < a.min_free_gib * 1024 ** 3:
        print("WAIT_GPU free_mib", round(free / 1048576), flush=True); time.sleep(30); free, _ = torch.cuda.mem_get_info()
    cosy = AutoModel(model_dir=a.model, fp16=True); sr = cosy.sample_rate
    print("MODEL_READY", sr, flush=True)

    def gen(text, seed):
        torch.manual_seed(seed)
        out = []
        for item in cosy.inference_zero_shot(text, prompt, a.ref, stream=False):
            out.append(item["tts_speech"].detach().cpu().numpy().reshape(-1))
        if not out:
            return None
        x = np.concatenate(out).astype("float32")
        return x if np.isfinite(x).all() else None

    def wait_verdict(wav):
        vp = wav.with_suffix(".verdict.json"); t0 = time.monotonic(); warned = False
        while not vp.is_file():
            if time.monotonic() - t0 > 60 and not warned:
                print("WAIT_VERIFIER (start `verify` on Windows)", wav.name, flush=True); warned = True
            time.sleep(0.5)
        return json.loads(vp.read_text(encoding="utf8"))

    def do_unit(uid, text, depth):
        res_p = ch / f"{uid}.result.json"
        if res_p.is_file():
            return
        attempts = []
        for k in range(ATTEMPTS):
            wav = ch / f"{uid}.a{k}.wav"
            if not wav.is_file():
                x = gen(text, unit_seed(uid, k))
                if x is None:
                    attempts.append(dict(k=k, ratio=0.0, head=99, tail=99, ok=False, empty=True)); continue
                (ch / f"{uid}.a{k}.txt.json").write_text(json.dumps(dict(text=text), ensure_ascii=False), encoding="utf8")
                tmp = ch / f"{uid}.a{k}.tmp.wav"
                sf.write(str(tmp), x, sr, subtype="PCM_16"); tmp.replace(wav)
            v = wait_verdict(wav)
            attempts.append(dict(k=k, ratio=v["ratio"], head=v["head"], tail=v["tail"], ok=v["ok"], dur=round(sf.info(str(wav)).duration, 2)))
            print(f"UNIT {uid} a{k} ratio={v['ratio']} head={v['head']} tail={v['tail']} ok={v['ok']}", flush=True)
            if v["ok"]:
                break
        good = [t for t in attempts if t["ok"]]
        if good:
            best = good[-1]
            result = dict(ok=True, chosen=best["k"], attempts=attempts, text=text)
        else:
            halves = split_half(text) if depth < 2 else None
            if halves:
                kids = []
                for i, h in enumerate(halves):
                    kid = f"{uid}_s{i}"; kids.append(kid); do_unit(kid, h, depth + 1)
                result = dict(ok=True, children=kids, attempts=attempts, text=text)
                print(f"SPLIT {uid} -> {kids}", flush=True)
            else:
                cand = [t for t in attempts if not t.get("empty")]
                if not cand:
                    raise RuntimeError(f"all attempts empty for {uid}")
                best = max(cand, key=lambda t: (t["ratio"] - 0.1 * t["tail"] - 0.1 * t["head"]))
                result = dict(ok=False, chosen=best["k"], attempts=attempts, text=text)
                print(f"RESIDUAL_FAIL {uid} best a{best['k']} ratio={best['ratio']}", flush=True)
        if "chosen" in result:
            src = ch / f"{uid}.a{result['chosen']}.wav"
            tmp = ch / f"{uid}.tmp.wav"
            x, _sr = sf.read(str(src), dtype="float32"); sf.write(str(tmp), x, sr, subtype="PCM_16"); tmp.replace(ch / f"{uid}.wav")
        tmp = res_p.with_suffix(".tmp"); tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf8"); tmp.replace(res_p)

    t0 = time.monotonic(); n_all = len(plan["items"])
    for n, it in enumerate(plan["items"], 1):
        do_unit(it["id"], it["text"], 0)
        if n % 10 == 0:
            print(f"PROGRESS {n}/{n_all} wall {time.monotonic() - t0:.0f}s", flush=True)
    (work / "synth_done.json").write_text(json.dumps(dict(units=n_all)), encoding="utf8")
    print("SYNTH_DONE", flush=True)


# ---------------------------------------------------------------- leaf units, report, assemble
def leaves(work):
    work = Path(work); ch = work / "chunks"
    plan = json.loads((work / "plan.json").read_text(encoding="utf8"))
    out = []

    def walk(uid, last):
        r = json.loads((ch / f"{uid}.result.json").read_text(encoding="utf8"))
        if "children" in r:
            for i, kid in enumerate(r["children"]):
                walk(kid, last and i == len(r["children"]) - 1)
        else:
            out.append(dict(id=uid, last=last, result=r))
    for it in plan["items"]:
        walk(it["id"], it["last"])
    return out


def cmd_report(a):
    work = Path(a.work); ch = work / "chunks"
    if not (work / "synth_done.json").is_file():
        print("NOT_DONE: synth_done.json missing"); sys.exit(2)
    ls = leaves(work)
    ref_total = matched_total = 0; bad = []; tail_bad = []
    for l in ls:
        r = l["result"]; k = r["chosen"]
        v = json.loads((ch / f"{l['id']}.a{k}.verdict.json").read_text(encoding="utf8"))
        ref_total += v["ref_words"]; matched_total += v["matched"]
        if not v["ok"]:
            bad.append(dict(id=l["id"], ratio=v["ratio"], head=v["head"], tail=v["tail"], ref=v["ref"], hyp=v["hyp"]))
        if v["tail"] >= TAIL_MAX:
            tail_bad.append(l["id"])
    ratio = matched_total / ref_total if ref_total else 0
    split_n = sum(1 for l in ls if "_s" in l["id"])
    gate = ratio >= GATE_MATCH and not tail_bad
    rep = dict(gate_pass=gate, match=round(ratio, 4), leaf_units=len(ls), split_units=split_n, residual_fail=len(bad), tail_loss_units=tail_bad, residual=bad, ref_words=ref_total, matched_words=matched_total)
    (work / "report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf8")
    lines = [f"GATE {'PASS' if gate else 'FAIL'}  match={ratio:.4f} (need >= {GATE_MATCH}), tail-loss units={len(tail_bad)}",
             f"units={len(ls)} split={split_n} residual_fail={len(bad)} words={ref_total}"]
    for b in bad:
        lines.append(f"  {b['id']} ratio={b['ratio']} head={b['head']} tail={b['tail']}\n    REF: {b['ref']}\n    HYP: {b['hyp']}")
    (work / "report.txt").write_text("\n".join(lines), encoding="utf8")
    print("\n".join(lines))
    sys.exit(0 if gate else 1)


def cmd_assemble(a):
    import numpy as np, soundfile as sf
    work = Path(a.work); ch = work / "chunks"
    rp = work / "report.json"
    if not rp.is_file():
        print("REFUSED: no report.json — run `report` first"); sys.exit(2)
    rep = json.loads(rp.read_text(encoding="utf8"))
    if not rep.get("gate_pass") and not a.force:
        print("REFUSED: report gate FAILED (match=%s, tail-loss=%s). Fix the failures; --force only with the owner's word." % (rep["match"], rep["tail_loss_units"])); sys.exit(3)
    ls = leaves(work); arr = []; sr0 = None
    for n, l in enumerate(ls):
        x, sr = sf.read(str(ch / f"{l['id']}.wav"), dtype="float32"); sr0 = sr0 or sr; assert sr == sr0
        arr.append(x)
        if n < len(ls) - 1:
            arr.append(np.zeros(round(sr0 * (GAP_BETWEEN_PARA if l["last"] else GAP_IN_PARA)), dtype="float32"))
    final = np.concatenate(arr); out = work / (a.out or "voice_raw.wav")
    sf.write(str(out), final, sr0, subtype="PCM_16")
    print("ASSEMBLED", out, round(len(final) / sr0, 1), "sec")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("plan"); s.add_argument("--text", required=True); s.add_argument("--work", required=True)
    s.add_argument("--pronounce", default=r"C:\AI\llm\tts-eval\pronounce.txt"); s.add_argument("--max-chars", type=int, default=MAX_CHARS)
    s = sub.add_parser("verify"); s.add_argument("--work", required=True); s.add_argument("--exit-when-idle", action="store_true")
    s = sub.add_parser("synth"); s.add_argument("--work", required=True); s.add_argument("--ref", required=True); s.add_argument("--ref-config", required=True)
    s.add_argument("--model", default="/mnt/c/AI/llm/models/tts/Fun-CosyVoice3-0.5B-2512")
    s.add_argument("--cosy-repo", default="/home/user/.local/share/tts-engine-tools/vendor/CosyVoice"); s.add_argument("--min-free-gib", type=float, default=6.0)
    s = sub.add_parser("report"); s.add_argument("--work", required=True)
    s = sub.add_parser("assemble"); s.add_argument("--work", required=True); s.add_argument("--out"); s.add_argument("--force", action="store_true")
    a = p.parse_args(argv)
    {"plan": cmd_plan, "verify": cmd_verify, "synth": cmd_synth, "report": cmd_report, "assemble": cmd_assemble}[a.cmd](a)


if __name__ == "__main__":
    main()
