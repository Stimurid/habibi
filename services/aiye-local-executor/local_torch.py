"""local_torch: one call to a torch/transformers model on AORUS's GPU, then exit.

The models passed the 2026-11-28 trial of tool_inventory candidates (Proteus topics cand-trial-*,
entity.service.aiye_local_executor; harness C:\\AI\\llm\\cand-trial-20261128). Weights stay in
C:\\AI\\llm\\models\\hf-cand-cache\\<cand-id> (offline, nothing downloaded at call time); inference runs in
the venv C:\\AI\\llm\\venv-torch-cand (transformers 5.x; ouro needs the -t4 venv, transformers 4.57).
Nothing stays resident. Same GPU rules as local_mm.py and the same lock file, so the two never overlap:
one call at a time, GPU_BUSY when free VRAM is short (llama-server :8089 holds ~9.7 GB).

  python local_torch.py --list
  python local_torch.py --model florence2-large --image scan.png [--task "<MORE_DETAILED_CAPTION>"]
  python local_torch.py --model pplx-embed-v2-late-06b --prompt "query" --doc "text 1" --doc @file.txt
  python local_torch.py --model pleias-rag-1b --prompt "Вопрос" --doc "источник 1" --doc @source2.txt
  python local_torch.py --model gemma3n-e2b --audio talk.wav --prompt "Перепиши дословно"
"""
from __future__ import annotations

import argparse, json, os, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = Path(r"C:\AI\llm\models\hf-cand-cache")
VENV5 = Path(r"C:\AI\llm\venv-torch-cand\Scripts\python.exe")
VENV4 = Path(r"C:\AI\llm\venv-torch-cand-t4\Scripts\python.exe")
PPLX = Path(r"C:\AI\llm\models\hf\pplx-embed-v2-late-0.6b")

# name: dict(cand id, HF repo in that cache, kind, VRAM GB measured in the trial, speed, venv, extra load kwargs, use)
M = {
    "florence2-large": dict(cand="cand-florence2-large", repo="florence-community/Florence-2-large", kind="florence", gb=2.0,
                            speed="22.7 tok/s", use="image -> text: OCR (digits and Latin good; Cyrillic words with letter errors), captions; --task <OCR> (default), <CAPTION>, <MORE_DETAILED_CAPTION>"),
    "pplx-embed-v2-late-06b": dict(cand="cand-pplx-embed-v2-late-06b", repo=None, kind="pplx", gb=1.6, speed="<1 s",
                                   use="query <-> documents late-interaction relevance scores (multilingual, 128-d per token); --doc repeated"),
    "pleias-rag-1b": dict(cand="cand-pleias-rag-1b", repo="PleIAs/Pleias-RAG-1B", kind="pleias", gb=2.5, speed="18.6 tok/s",
                          use="answer a question (--prompt) from sources (--doc, repeated, cites [n]); writes its analysis first, so ~1000 tokens per answer"),
    "gemma3n-e2b": dict(cand="cand-gemma3n-e2b", repo="unsloth/gemma-3n-E2B-it", kind="gemma3n", gb=10.6, speed="~4 tok/s",
                        use="image or Russian speech -> text; overlaps local-mm qwen25-omni-3b (faster, 5.8 GB), prefer that"),
    # research text LMs: 2-22 tok/s against 150-190 tok/s for granite-40-h-tiny in local-mm; for comparisons only
    "jamba2-3b": dict(cand="cand-ai21-jamba2-3b", repo="ai21labs/AI21-Jamba2-3B", kind="text", gb=6.4, speed="6.5 tok/s", research=True,
                      load={"use_mamba_kernels": False}),
    "falcon-h1-3b": dict(cand="cand-falcon-h1-3b", repo="tiiuae/Falcon-H1-3B-Base", kind="text", gb=6.4, speed="4.9 tok/s", research=True),
    "mamba-2.8b": dict(cand="cand-mamba-28b", repo="state-spaces/mamba-2.8b-hf", kind="text", gb=5.7, speed="5.5 tok/s", research=True),
    "olmoe-1b-7b": dict(cand="cand-olmoe-1b-7b", repo="allenai/OLMoE-1B-7B-0125-Instruct", kind="text", gb=10.3, speed="8.7 tok/s", research=True),
    "ouro-2.6b": dict(cand="cand-ouro-26b-rltt", repo="Vykos/Ouro-2.6B-RLTT", kind="text", gb=6.2, speed="1.8 tok/s", research=True,
                      venv="t4", trust=True),
    "pythia-2.8b": dict(cand="cand-pythia-28b", repo="EleutherAI/pythia-2.8b-deduped", kind="text", gb=5.5, speed="22.1 tok/s", research=True),
    "gemma2-2b": dict(cand="cand-gemma2-2b-scope", repo="unsloth/gemma-2-2b", kind="text", gb=5.3, speed="10.7 tok/s", research=True),
    "qwen3.5-2b-base": dict(cand="cand-qwen35-2b-scope", repo="Qwen/Qwen3.5-2B-Base", kind="text", gb=4.3, speed="2.7 tok/s", research=True),
    "rwkv7-g1-2.9b": dict(cand="cand-rwkv7-g1-29b", repo="BlinkDL/rwkv7-g1", kind="rwkv", gb=6.2, speed="4.1 tok/s", research=True,
                          file="rwkv7-g1l-2.9b-20261031-ctx34304.pth"),
    "zamba2-2.7b": dict(cand="cand-zamba2-27b", repo="Zyphra/Zamba2-2.7B-instruct", kind="text", gb=5.6, speed="5.4 tok/s", research=True),
}
for _m in M.values():
    if _m.get("research"):
        _m["use"] = "research text LM (base/instruct); slow, for comparisons only; use local-mm granite-40-h-tiny for real work"


def weights(name: str) -> Path:
    m = M[name]
    if m["kind"] == "pplx":
        return PPLX / "config.json"
    snap = CACHE / m["cand"] / "hub" / ("models--" + m["repo"].replace("/", "--")) / "snapshots"
    for d in sorted(snap.glob("*")) if snap.is_dir() else []:
        f = d / (m.get("file") or "config.json")
        if f.is_file():
            return f
    return snap / "MISSING"


def installed(name: str) -> bool:
    return weights(name).is_file() and python_for(name).is_file()


def python_for(name: str) -> Path:
    return VENV4 if M[name].get("venv") == "t4" else VENV5


# ------------------------------------------------------------------ outer side (any python)

def call(a: argparse.Namespace) -> str:
    import local_mm                      # the same GPU lock and VRAM probe as local_mm.py
    m = M[a.model]
    need = m["gb"] + 0.5
    for f in [a.image, a.audio]:
        if f and not Path(f).is_file():
            raise SystemExit(f"no such file: {f}")
    for _ in range(60):
        if local_mm.lock():
            break
        time.sleep(2)
    else:
        raise SystemExit("BUSY: another local_mm/local_torch call is running")
    try:
        free = local_mm.free_vram_gb()
        if free < need:
            raise SystemExit(f"GPU_BUSY: {free:.1f} GB VRAM free, {a.model} needs ~{need:.1f} GB "
                             "(another model holds the GPU; try later or use your own model)")
        req = {k: getattr(a, k) for k in ("model", "prompt", "image", "audio", "task", "doc", "max_tokens")}
        env = dict(os.environ, HF_HOME=str(CACHE / m["cand"]), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8", TOKENIZERS_PARALLELISM="false",
                   HF_HUB_DISABLE_SYMLINKS_WARNING="1", TRANSFORMERS_VERBOSITY="error")
        r = subprocess.run([str(python_for(a.model)), str(Path(__file__).resolve()), "--_inner", json.dumps(req, ensure_ascii=False)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=900,
                           stdin=subprocess.DEVNULL)
        out = [l for l in r.stdout.splitlines() if l.startswith("ANSWER:")]
        if r.returncode != 0 or not out:
            raise SystemExit(f"{a.model} failed (exit {r.returncode}): {r.stderr[-800:]}")
        return json.loads(out[-1][7:])
    finally:
        local_mm.LOCK.unlink(missing_ok=True)


# ------------------------------------------------------------------ inner side (runs in the torch venv)

def _gen(model, inputs, n):
    import torch
    with torch.no_grad():
        out = model.generate(**inputs, max_new_tokens=n, do_sample=False)
    return out[0][inputs["input_ids"].shape[1]:]


def inner(req: dict) -> str:
    import torch
    name = req["model"]
    m = M[name]
    n = int(req.get("max_tokens") or 512)
    kind = m["kind"]
    if kind == "text":
        from transformers import AutoModelForCausalLM, AutoTokenizer
        tok = AutoTokenizer.from_pretrained(m["repo"], trust_remote_code=bool(m.get("trust")))
        model = AutoModelForCausalLM.from_pretrained(m["repo"], dtype=torch.bfloat16, device_map="cuda",
                                                     trust_remote_code=bool(m.get("trust")), **(m.get("load") or {})).eval()
        if getattr(tok, "chat_template", None):
            ids = tok.apply_chat_template([{"role": "user", "content": req["prompt"]}], add_generation_prompt=True,
                                          return_tensors="pt", return_dict=True)
        else:
            ids = tok(req["prompt"], return_tensors="pt")
        ids = {k: v.to("cuda") for k, v in ids.items() if k in ("input_ids", "attention_mask")}
        with torch.no_grad():
            out = model.generate(**ids, max_new_tokens=n, do_sample=False, pad_token_id=tok.pad_token_id or tok.eos_token_id)
        return tok.decode(out[0][ids["input_ids"].shape[1]:], skip_special_tokens=True).strip()
    if kind == "pleias":                 # Pleias RAG format: query + numbered sources -> analysis, draft, <|answer_start|>
        from transformers import AutoModelForCausalLM, AutoTokenizer
        docs = [Path(d[1:]).read_text(encoding="utf-8") if d.startswith("@") else d for d in (req.get("doc") or [])]
        if not docs:
            raise SystemExit("pleias-rag-1b needs --prompt (question) and at least one --doc (source)")
        tok = AutoTokenizer.from_pretrained(m["repo"])
        model = AutoModelForCausalLM.from_pretrained(m["repo"], dtype=torch.bfloat16, device_map="cuda").eval()
        text = (f"<|query_start|>{req['prompt']}<|query_end|>\n"
                + "".join(f"<|source_start|><|source_id|>{i} {d}<|source_end|>\n" for i, d in enumerate(docs, 1))
                + "<|language_start|>")
        ids = tok(text, return_tensors="pt", add_special_tokens=True).to("cuda")
        with torch.no_grad():
            out = model.generate(**ids, max_new_tokens=max(n, 1024), do_sample=False, pad_token_id=tok.eos_token_id)
        full = tok.decode(out[0][ids["input_ids"].shape[1]:], skip_special_tokens=False)
        if "<|answer_start|>" in full:
            return full.split("<|answer_start|>", 1)[1].split("<|answer_end|>", 1)[0].strip()
        return "NO_ANSWER_SECTION (model ran out of tokens or did not follow the format): " + full[-600:]
    if kind == "rwkv":
        os.environ.update(RWKV_V7_ON="1", RWKV_JIT_ON="1", RWKV_CUDA_ON="0")
        from rwkv.model import RWKV
        from rwkv.utils import PIPELINE, PIPELINE_ARGS
        f = str(weights(name))
        pipe = PIPELINE(RWKV(model=f[:-4], strategy="cuda bf16"), "rwkv_vocab_v20230424")
        return pipe.generate("User: " + req["prompt"] + "\n\nAssistant:", token_count=n,
                             args=PIPELINE_ARGS(temperature=1.0, top_p=0.0)).strip()
    from PIL import Image
    if kind == "florence":
        from transformers import AutoProcessor, Florence2ForConditionalGeneration
        if not req.get("image"):
            raise SystemExit("florence2-large needs --image")
        model = Florence2ForConditionalGeneration.from_pretrained(m["repo"], dtype=torch.bfloat16, device_map="cuda").eval()
        proc = AutoProcessor.from_pretrained(m["repo"])
        task = req.get("task") or "<OCR>"
        inp = proc(text=task, images=Image.open(req["image"]).convert("RGB"), return_tensors="pt").to("cuda", torch.bfloat16)
        with torch.no_grad():
            out = model.generate(**inp, max_new_tokens=n, do_sample=False, num_beams=1)
        return proc.batch_decode(out, skip_special_tokens=True)[0].strip()
    if kind == "gemma3n":
        from transformers import AutoProcessor, AutoModelForImageTextToText
        model = AutoModelForImageTextToText.from_pretrained(m["repo"], dtype=torch.bfloat16, device_map="cuda").eval()
        proc = AutoProcessor.from_pretrained(m["repo"])
        content = []
        if req.get("image"):
            content.append({"type": "image", "image": Image.open(req["image"]).convert("RGB")})
        if req.get("audio"):
            content.append({"type": "audio", "audio": req["audio"]})
        content.append({"type": "text", "text": req.get("prompt") or "Опиши."})
        inp = proc.apply_chat_template([{"role": "user", "content": content}], add_generation_prompt=True, tokenize=True,
                                       return_dict=True, return_tensors="pt").to("cuda", torch.bfloat16)
        return proc.decode(_gen(model, inp, n), skip_special_tokens=True).strip()
    if kind == "pplx":
        from transformers import AutoModel, AutoTokenizer
        docs = [Path(d[1:]).read_text(encoding="utf-8") if d.startswith("@") else d for d in (req.get("doc") or [])]
        if not docs:
            raise SystemExit("pplx-embed-v2-late-06b needs --prompt (query) and at least one --doc")
        model = AutoModel.from_pretrained(str(PPLX), trust_remote_code=True, dtype=torch.bfloat16, device_map="cuda").eval()
        tok = AutoTokenizer.from_pretrained(str(PPLX), trust_remote_code=True)

        def emb(texts):
            x = tok(texts, return_tensors="pt", padding=True, truncation=True, max_length=512).to("cuda")
            with torch.no_grad():
                o = model(**x)
            h = o.last_hidden_state if hasattr(o, "last_hidden_state") else o[0]
            return torch.nn.functional.normalize(h.float(), dim=-1), x["attention_mask"].bool()
        qh, qm = emb([req["prompt"]])
        dh, dm = emb(docs)
        scores = [float((qh[0][qm[0]] @ dh[i][dm[i]].T).max(dim=1).values.sum()) for i in range(len(docs))]
        order = sorted(range(len(docs)), key=lambda i: -scores[i])
        return json.dumps({"scores": [round(s, 3) for s in scores], "ranking": order}, ensure_ascii=False)
    raise SystemExit("unknown kind " + kind)


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[1] == "--_inner":
        sys.stdout.reconfigure(encoding="utf-8")
        print("ANSWER:" + json.dumps(inner(json.loads(sys.argv[2])), ensure_ascii=False), flush=True)
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", choices=sorted(M))
    ap.add_argument("--prompt")
    ap.add_argument("--image")
    ap.add_argument("--audio")
    ap.add_argument("--task", help="florence2 task token, default <OCR>")
    ap.add_argument("--doc", action="append", help="pplx-embed document text, or @file")
    ap.add_argument("--max-tokens", type=int, default=512)
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if a.list or not a.model:
        for k, m in M.items():
            print(f"{k:24} ~{m['gb']:>4} GB  {m['speed']:>10}  {'installed' if installed(k) else 'MISSING  '}  {m['use']}")
        return
    if not installed(a.model):
        raise SystemExit(f"{a.model}: weights or venv missing ({weights(a.model)})")
    if M[a.model]["kind"] in ("text", "rwkv", "pplx", "pleias") and not a.prompt:
        ap.error("--prompt is required")
    print(call(a))


if __name__ == "__main__":
    main()
