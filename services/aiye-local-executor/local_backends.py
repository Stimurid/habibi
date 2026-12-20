"""local_backends: ONE entry for every local model; the hub (not the caller) knows which substrate runs it (owner 2026-11-29).

A model name maps to a backend; the backend decides how it is brought up and called:
  llama-server  the resident llama.cpp server (local_llm.py: started on demand, unloaded when idle) - the `local` provider's Qwen
  llama-oneshot one llama.cpp process per call (local_mm.py): small vision/audio/text models, nothing stays resident
  torch         one transformers call per call (local_torch.py): Florence, Gemma3n, research LMs
  ollama        the Ollama service on :11434 (phi4-mini, embeddings); it is always up, the hub only checks
A model that its substrate cannot run is listed with `blocked` and a reason: asking for it fails at once with that reason instead of a
backend's own 500 (2026-11-29: GPT got HTTP 500 from Ollama for Inkling-2-Mini, which Ollama does not know).

  python local_backends.py --list
  python local_backends.py --model qwen3-vl-2b --image scan.png --prompt "Распознай текст"
  python local_backends.py --model phi4-mini:3.8b --prompt "..."
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
OLLAMA = "http://127.0.0.1:11434"
RESIDENT_MODEL = "qwen4-35b-a3b"
# The resident model IS the uncensored build (OpenUncensored Qwen4-35B-A3B-Uncensored IQ3_XXS, local_llm.py MODEL; replaced Qwen3.6 HauhauCS on
# 2026-12-12 after the local battery: 0.933 vs 0.900). Callers that look for it by name (other chats) reach it under any of these spellings,
# including the old Qwen3.6 ones: that id now means "the resident local model".
RESIDENT_FULL_NAME = "OpenUncensored-Qwen4-35B-A3B-Uncensored-IQ3_XXS"
_OLD = ("qwen3.6-35b-a3b", "qwen3.6-uncensored", "qwen3.6-35b-a3b-uncensored", "qwen3.6-35b-uncensored", "qwen3.6-uncensored-hauhaucs",
        "qwen3.6-35b-a3b-uncensored-hauhaucs-aggressive", "hauhaucs", "qwen3.6-35b-a3b-uncensored-hauhaucs-aggressive-q4_k_m")
_NEW = ("qwen4-uncensored", "qwen4-35b-a3b-uncensored", "qwen4-35b-uncensored", "openuncensored", "openuncensored-qwen4", "uncensored-qwen")
ALIASES = {n: RESIDENT_MODEL for n in _OLD + _NEW}
ALIASES[RESIDENT_FULL_NAME.lower()] = RESIDENT_MODEL

# Models that exist on disk but no local substrate runs (yet): model -> why. Re-test after a llama.cpp upgrade.
BLOCKED = {
    "inkling-2-mini": "Ollama does not know architecture inkling2 (HTTP 500). llama.cpp b12588 runs its TEXT (-ngl 0/20, verified 2026-11-29) "
                      "but llama-mtmd-cli crashes (0xC0000409) as soon as the vision projector is loaded; needs a newer llama.cpp build for images",
}
# Ollama models by the names Ollama lists them under (also reachable as the short names on the left).
OLLAMA_MODELS = {"phi4-mini": "phi4-mini:3.8b", "phi4-mini:3.8b": "phi4-mini:3.8b", "bge-m3": "bge-m3:latest", "bge-m3:latest": "bge-m3:latest",
                 "qwen3-embedding": "qwen3-embedding:0.6b", "qwen3-embedding:0.6b": "qwen3-embedding:0.6b"}


class BackendError(RuntimeError):
    pass


# --- purpose passport: what each local model is FOR (owner 2026-12-20) ------
# Chats kept dragging 2-4B models (phi4-mini, qwen 7b, then Qwen3-VL-2B) into dialogs with tens of kilotokens of prompt; they cannot
# hold a dialog, so every such run only burnt tokens and time (Proteus claim.bf6c341985b8). The ONLY local dialog model is the
# resident Qwen4. Every other model has one narrow purpose, and a call that does not match it is refused BEFORE any process starts.
DIALOG_HINT = ("for dialog / reasoning / long prompts use the resident Qwen4: agent=local model=local/qwen4-35b-a3b, or OpenAI-style "
               "http://127.0.0.1:8089/v1/chat/completions model qwen4-35b-a3b (loads on demand, queues up to 600 s)")
# needs: "image" | "audio" | "media" (image or audio) | None;  only: "embed" (embeddings, never generation) | "experiment" (comparisons)
_PASSPORT_EXTRA = {
    "phi4-mini": {"use": "small 3.8B control model for A/B comparisons; weak on facts, cannot hold a dialog", "only": "experiment"},
    "bge-m3": {"use": "embeddings only (Ollama /api/embed)", "only": "embed"},
    "qwen3-embedding": {"use": "embeddings only (Ollama /api/embed)", "only": "embed"},
}


class PurposeRefused(BackendError):
    """The call does not match the model's purpose (owner 2026-12-20). Raised before any process or socket is touched."""


def passport(model: str) -> dict:
    """{model, use, dialog, needs, only}: what this local model is for. Unknown/blocked models raise BackendError via backend_for."""
    import local_mm
    import local_torch
    m = _norm(model)
    kind = backend_for(m)
    if kind == "llama-server":
        return {"model": m, "use": "the resident dialog/reasoning/code model (2 slots x 64k context)", "dialog": True, "needs": None, "only": None}
    if kind == "llama-oneshot":
        inputs = local_mm.MODELS[m][3]
        if inputs == "image":
            return {"model": m, "use": "image -> text (OCR of scans/screenshots, fields); 8k context, one call", "dialog": False, "needs": "image", "only": None}
        if "audio" in inputs:
            return {"model": m, "use": "speech/audio or image -> text; 8k context, one call", "dialog": False, "needs": "media", "only": None}
        return {"model": m, "use": "short text -> text/JSON extraction (prompt <= 16 KB, one call); not a dialog model", "dialog": False, "needs": None, "only": None}
    if kind == "torch":
        t = local_torch.M[m]
        if t.get("research"):
            return {"model": m, "use": t.get("use", "research text LM"), "dialog": False, "needs": None, "only": "experiment"}
        needs = {"florence": "image", "gemma3n": "media"}.get(t.get("kind", ""))
        only = "experiment" if t.get("kind") == "pplx" else None   # relevance scores need --doc, the hub's one-call route has none
        return {"model": m, "use": t.get("use", ""), "dialog": False, "needs": needs, "only": only}
    extra = _PASSPORT_EXTRA.get(m.split(":", 1)[0], {})
    return {"model": m, "use": extra.get("use", "Ollama model"), "dialog": False, "needs": None, "only": extra.get("only")}


def check_purpose(model: str, image: str | None = None, audio: str | None = None, experiment: bool = False) -> dict:
    """Refuse a call that does not match the model's purpose. Returns the passport when it fits."""
    p = passport(model)
    m, use = p["model"], p["use"]
    if p["only"] == "embed":
        raise PurposeRefused(f"PURPOSE_REFUSED: {m} is {use}; it generates no text. {DIALOG_HINT}")
    if p["only"] == "experiment" and not experiment:
        raise PurposeRefused(f"PURPOSE_REFUSED: {m} is {use}. It is run only for a named comparison (experiment=\"why\"). {DIALOG_HINT}")
    needs = p["needs"]
    if needs == "image" and not image:
        raise PurposeRefused(f"PURPOSE_REFUSED: {m} is {use}: it needs an image and cannot hold a text dialog. {DIALOG_HINT}")
    if needs == "media" and not (image or audio):
        raise PurposeRefused(f"PURPOSE_REFUSED: {m} is {use}: it needs an image or audio and cannot hold a text dialog. {DIALOG_HINT}")
    return p


# --- the enforced bound of the one-call local route (H02 C1/C2/C3) ---------
# The `local` + `local_direct` route makes exactly one model call. Its token
# consumption is bounded by three things, all of them enforced rather than computed:
#
#   1. the backend's own context window -- llama.cpp `-c 8192` and Ollama
#      `num_ctx: 8192` clamp input+output to 8192 tokens inside the runtime;
#   2. the pinned output cap (`-n` / `num_predict` / `max_tokens`);
#   3. a pre-call prompt refusal in bytes, which is a tokenizer-independent UPPER
#      bound on prompt tokens: no BPE tokenizer emits more tokens than input bytes.
#
# So one invocation consumes at most ONE_CALL_CONTEXT_TOKENS tokens. What used to be
# an arithmetic note in a document is now an invariant this module enforces before
# the call and reconciles after it.
ONE_CALL_CONTEXT_TOKENS = 8192
ONE_CALL_MAX_OUTPUT_TOKENS = 4096
# Worst case is one token per byte, so this cap is also a bound on prompt tokens.
ONE_CALL_INPUT_CAP_BYTES = 2 * ONE_CALL_CONTEXT_TOKENS


class PromptOverCap(BackendError):
    """The composed prompt exceeds the one-call route's input cap. Raised BEFORE any call."""

    def __init__(self, prompt_bytes: int, cap_bytes: int):
        self.prompt_bytes = prompt_bytes
        self.cap_bytes = cap_bytes
        super().__init__(
            f"PROMPT_OVER_CAP: {prompt_bytes} bytes > {cap_bytes} bytes "
            f"(a byte is an upper bound on a token, so this is also a token cap)")


class ResidentRouteRefused(BackendError):
    """The resident llama-server model was asked for on the one-call route (H02 C3).

    The resident model keeps the opencode AGENT path, which is not one call: opencode
    adds a session-title request and a summary request and carries its own tool
    schemas. Its consumption cannot be bounded by inspection, so entering the
    one-call route must fail loudly instead of relying on a caller-side flag.
    """

    def __init__(self, model: str):
        self.model = model
        super().__init__(
            f"RESIDENT_ROUTE_REFUSED: {model} runs on llama-server, whose agent path is not a "
            f"single call; it cannot be a bounded one-call route")


def _usage(backend: str, prompt_tokens, completion_tokens, source: str) -> dict:
    measured = prompt_tokens is not None and completion_tokens is not None
    total = (prompt_tokens or 0) + (completion_tokens or 0) if measured else None
    return {
        "schema": "vazuf.local-usage.v1",
        "backend": backend,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total,
        "measured": measured,
        "source": source,
    }


def one_call_bound(prompt_bytes: int, max_tokens: int) -> dict:
    """The declared bound of ONE invocation on this route, plus how it was arrived at."""
    out = min(int(max_tokens), ONE_CALL_MAX_OUTPUT_TOKENS)
    return {
        "context_tokens": ONE_CALL_CONTEXT_TOKENS,
        "max_output_tokens": out,
        "input_cap_bytes": ONE_CALL_INPUT_CAP_BYTES,
        "prompt_bytes": prompt_bytes,
        "input_within_cap": prompt_bytes <= ONE_CALL_INPUT_CAP_BYTES,
        "total_upper_bound_tokens": ONE_CALL_CONTEXT_TOKENS,
        "derivation": (
            "the runtime clamps input+output to the context window (llama.cpp -c 8192, ollama "
            "num_ctx 8192); the output cap is pinned; a prompt above the byte cap is refused "
            "before the call. Bound = context window, not a sum of estimates."
        ),
    }


def check_one_call_prompt(prompt: str) -> int:
    """Refuse an oversized prompt BEFORE any budget claim or model call. Returns prompt bytes."""
    prompt_bytes = len((prompt or "").encode("utf-8"))
    if prompt_bytes > ONE_CALL_INPUT_CAP_BYTES:
        raise PromptOverCap(prompt_bytes, ONE_CALL_INPUT_CAP_BYTES)
    return prompt_bytes


def bound_violation(usage: dict) -> str | None:
    """Reconcile a MEASURED invocation against the declared bound (H02 C1).

    This is what turns the bound from a claim into a checked invariant: when the
    provider reports more tokens than the route is supposed to allow, the caller must
    fail the job instead of recording a bound nobody verified. An unmeasured backend
    returns None -- nothing is inferred from missing counters.
    """
    if not usage or not usage.get("measured"):
        return None
    bound = usage.get("bound") or {}
    total = usage.get("total_tokens")
    allowed = bound.get("total_upper_bound_tokens", ONE_CALL_CONTEXT_TOKENS)
    if total is None:
        return None
    if total > allowed:
        return (f"measured {total} tokens > declared bound {allowed} "
                f"(prompt {usage.get('prompt_tokens')} + completion "
                f"{usage.get('completion_tokens')}, backend {usage.get('backend')})")
    return None


def _norm(model: str) -> str:
    m = (model or "").strip().lower()
    m = m.split("/", 1)[1] if m.startswith("local/") else m
    return ALIASES.get(m, m)


def backend_for(model: str) -> str:
    """'llama-server' | 'llama-oneshot' | 'torch' | 'ollama'; raises BackendError for a blocked or unknown model."""
    import local_mm
    import local_torch
    m = _norm(model)
    if m in BLOCKED:
        raise BackendError(f"{m}: {BLOCKED[m]}")
    if m == RESIDENT_MODEL:
        return "llama-server"
    if m in local_mm.MODELS:
        return "llama-oneshot"
    if m in local_torch.M:
        return "torch"
    if m in OLLAMA_MODELS:
        return "ollama"
    raise BackendError(f"{m}: not a known local model (see --list)")


def _ollama(model: str, prompt: str, max_tokens: int) -> tuple[str, dict]:
    """One request to Ollama. Returns the answer AND the provider's own counters (H02 C1).

    `num_ctx` is sent explicitly so the context window -- the actual upper bound -- is
    a property of the request rather than of whatever the server happens to default to.
    """
    body = json.dumps({"model": OLLAMA_MODELS[model], "prompt": prompt, "stream": False,
                       "options": {"num_predict": max_tokens, "temperature": 0,
                                   "num_ctx": ONE_CALL_CONTEXT_TOKENS}}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(OLLAMA + "/api/generate", body, {"Content-Type": "application/json"}), timeout=300) as r:
            data = json.load(r)
    except OSError as exc:
        raise BackendError(f"ollama not answering at {OLLAMA}: {exc}") from exc
    usage = _usage("ollama", data.get("prompt_eval_count"), data.get("eval_count"),
                   "ollama /api/generate prompt_eval_count + eval_count")
    return data["response"].strip(), usage


def _resident(prompt: str, max_tokens: int) -> tuple[str, dict]:
    import local_llm
    with local_llm.lease():
        try:
            local_llm.ensure_up()
        except local_llm.LocalLlmError as exc:
            raise BackendError(f"LOCAL_MODEL_UNAVAILABLE: {exc}") from exc
        body = json.dumps({"model": local_llm.ALIAS, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens, "temperature": 0.3}).encode()
        with urllib.request.urlopen(urllib.request.Request(local_llm.BASE_URL + "/chat/completions", body, {"Content-Type": "application/json"}), timeout=900) as r:
            data = json.load(r)
    used = data.get("usage") or {}
    usage = _usage("llama-server", used.get("prompt_tokens"), used.get("completion_tokens"),
                   "openai-compatible usage object")
    return data["choices"][0]["message"]["content"].strip(), usage


def call_with_usage(model: str, prompt: str, image: str | None = None, audio: str | None = None,
                    max_tokens: int = 1024, *, one_call_only: bool = False) -> tuple[str, dict]:
    """One invocation. Returns (answer, usage) where usage carries the bound and the meter.

    `one_call_only=True` makes the single-call shape a checked precondition (H02 C3)
    instead of a caller-side convention, and refuses an oversized prompt before any
    process or socket is touched (H02 C2).
    """
    prompt_bytes = len((prompt or "").encode("utf-8"))
    if one_call_only and prompt_bytes > ONE_CALL_INPUT_CAP_BYTES:
        raise PromptOverCap(prompt_bytes, ONE_CALL_INPUT_CAP_BYTES)

    kind = backend_for(model)
    if one_call_only and kind == "llama-server":
        raise ResidentRouteRefused(model)

    bound = one_call_bound(prompt_bytes, max_tokens)
    max_tokens = bound["max_output_tokens"]
    m = _norm(model)

    if kind == "llama-oneshot":
        import local_mm
        try:
            answer = local_mm.run(m, prompt, image, audio, max_tokens)
        except SystemExit as exc:                       # local_mm reports refusals (GPU_BUSY, BUSY, missing weights) by exiting
            raise BackendError(str(exc)) from exc
        # llama.cpp is run with -lv 0, so it prints no counters. The context window
        # (-c 8192) still clamps the invocation; the split is simply not reported.
        usage = _usage("llama-oneshot", None, None,
                       "llama.cpp -lv 0 prints no token counters; the -c 8192 context clamps the call")
        return answer, {**usage, "bound": bound}
    if kind == "torch":
        cmd = [sys.executable, str(HERE / "local_torch.py"), "--model", m, "--prompt", prompt, "--max-tokens", str(max_tokens)]
        cmd += ["--image", image] if image else []
        cmd += ["--audio", audio] if audio else []
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise BackendError((r.stderr or r.stdout)[-800:])
        usage = _usage("torch", None, None, "local_torch.py reports no token counters")
        return r.stdout.strip(), {**usage, "bound": bound}
    if image or audio:
        raise BackendError(f"{m} takes text only through {kind}")
    answer, usage = _resident(prompt, max_tokens) if kind == "llama-server" else _ollama(m, prompt, max_tokens)
    return answer, {**usage, "bound": bound}


def call(model: str, prompt: str, image: str | None = None, audio: str | None = None, max_tokens: int = 1024) -> str:
    """Answer only. Kept for callers that do not need the meter."""
    return call_with_usage(model, prompt, image, audio, max_tokens)[0]


def _live_ollama() -> tuple[list[str], str]:
    """Tags the Ollama daemon really holds right now (the hard-coded OLLAMA_MODELS is only a fallback)."""
    try:
        import json as _j
        import urllib.request as _u
        with _u.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as r:
            return [m["name"] for m in _j.load(r)["models"]], ""
    except Exception as exc:  # daemon down is a fact to show, not a reason to hide the other backends
        return [], f"Ollama daemon not answering ({type(exc).__name__}); list below is the static fallback"


def _gguf_on_disk(known_blob: str) -> list[dict]:
    """GGUF files lying in the models folders that no backend above mentions (downloaded, not yet wired)."""
    rows, seen = [], set()
    for root in (Path(r"C:\AI\llm\models\gguf"), Path(r"D:\AI\llm\models")):
        if not root.is_dir():
            continue
        for f in sorted(root.rglob("*.gguf")):
            if "mmproj" in f.name.lower() or "-00002-of-" in f.name:
                continue
            if f.name.lower() in seen:
                continue
            seen.add(f.name.lower())
            if f.name.lower() not in known_blob and f.parent.name.lower() not in known_blob:
                rows.append({"model": f.name, "backend": "file-only", "inputs": f"{f.stat().st_size / 1e9:.1f} GB on disk, not wired to any backend",
                             "why": str(f)})
    return rows


def listing() -> list[dict]:
    import local_mm
    import local_torch
    rows = [{"model": RESIDENT_MODEL, "backend": "llama-server", "inputs": "text, image (mmproj on CPU)",
             "why": f"= {RESIDENT_FULL_NAME} (uncensored; llama.cpp b13171); started on demand, unloaded after 15 min idle; port 8089 silent when idle is normal"}]
    rows += [{"model": n, "backend": "llama-oneshot", "inputs": v[3]} for n, v in local_mm.MODELS.items()]
    rows += [{"model": n, "backend": "torch", "inputs": v.get("kind", "")} for n, v in local_torch.M.items()]
    live, warn = _live_ollama()
    names = live or [n for n in OLLAMA_MODELS if ":" in n]
    orow = [{"model": n, "backend": "ollama", "inputs": "text/embeddings"} for n in names]
    if warn and orow:
        orow[0]["why"] = warn
    rows += orow
    for r in rows:                       # purpose passport on every runnable row (owner 2026-12-20)
        try:
            p = passport(r["model"])
            r["use"] = ("DIALOG OK: " if p["dialog"] else "NOT FOR DIALOG: ") + p["use"]
        except BackendError:
            r["use"] = "NOT FOR DIALOG: not wired to the hub's call route"
    rows += [{"model": n, "backend": "BLOCKED", "inputs": "-", "why": why} for n, why in BLOCKED.items()]
    known =" ".join(f"{r['model']} {r.get('why', '')} {RESIDENT_FULL_NAME}" for r in rows).lower()
    rows += _gguf_on_disk(known)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model")
    ap.add_argument("--prompt")
    ap.add_argument("--image")
    ap.add_argument("--audio")
    ap.add_argument("--max-tokens", type=int, default=1024)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--json", action="store_true", help="machine-readable list of every local model on every backend")
    ap.add_argument("--experiment", default="", help="why: a named comparison run (needed for research-only models such as phi4-mini)")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if a.json:
        import json
        print(json.dumps(listing(), ensure_ascii=False, indent=1))
        return
    if a.list or not a.model:
        print(f"ONLY dialog model: {RESIDENT_MODEL} ({DIALOG_HINT}). Small models below have one narrow purpose each.\n")
        for r in listing():
            print(f"{r['model']:28} {r['backend']:14} {r['inputs']}" + (f"\n    {r['use']}" if r.get("use") else "")
                  + (f"\n    {r['why']}" if r.get("why") else ""))
        return
    if not a.prompt:
        ap.error("--prompt is required")
    try:
        check_purpose(a.model, a.image, a.audio, experiment=bool(a.experiment.strip()))
        print(call(a.model, a.prompt, a.image, a.audio, a.max_tokens))
    except BackendError as exc:
        raise SystemExit(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
