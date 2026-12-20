"""local_mm: one local llama.cpp call on AORUS's GPU (image/audio/text -> text), then exit.

Models passed the 2026-11-27 trial of tool_inventory candidates (Proteus claims cand-trial-*,
entity.service.aiye_local_executor). Weights in C:\\AI\\llm\\models\\gguf-cand. Nothing stays resident:
the model loads for one answer (load ~3 s) and frees the GPU. Refuses when free VRAM is short
(one-heavy-process rule: llama-server :8089 holds ~9.7 GB) and runs one call at a time.

  python local_mm.py --model qwen3-vl-2b --image scan.png --prompt "Распознай текст"
  python local_mm.py --model qwen25-omni-3b --audio talk.wav --prompt "Перепиши дословно"
  python local_mm.py --model granite-40-h-tiny --prompt "Извлеки JSON ..."
  python local_mm.py --list
"""
from __future__ import annotations

import argparse, os, subprocess, sys, time
from pathlib import Path

BIN = Path(r"C:\AI\llm\llama-unsloth\b12588-cuda13-portable\bin")
ROOT = Path(r"C:\AI\llm\models\gguf-cand")
LOCK = Path(r"C:\AI\llm\aiye-executor\state\local_mm.lock")

# name: (dir, model file, mmproj or None, inputs, VRAM GB measured in the trial)
MODELS = {
    "qwen3-vl-2b": ("qwen3-vl-2b", "Qwen3-VL-2B-Instruct-Q8_0.gguf", "mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf",
                    "image", 3.7),
    "internvl3-2b": ("internvl3-2b", "InternVL3-2B-Instruct-Q8_0.gguf", "mmproj-InternVL3-2B-Instruct-Q8_0.gguf",
                     "image", 2.6),
    "qwen25-omni-3b": ("qwen25-omni-3b", "Qwen2.5-Omni-3B-Q8_0.gguf", "mmproj-Qwen2.5-Omni-3B-Q8_0.gguf",
                       "image, audio", 5.8),
    "granite-40-h-tiny": ("granite-40-h-tiny", "granite-4.0-h-tiny-Q4_K_M.gguf", None, "text", 4.5),
}


def paths(name: str) -> tuple[Path, Path | None]:
    d, m, p, _, _ = MODELS[name]
    return ROOT / d / m, (ROOT / d / p if p else None)


def installed(name: str) -> bool:
    m, p = paths(name)
    return m.is_file() and (p is None or p.is_file())


def free_vram_gb() -> float:
    out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, timeout=20).stdout
    return int(out.strip().splitlines()[0]) / 1024


def lock() -> bool:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime > 900:
        LOCK.unlink(missing_ok=True)          # stale: a call never takes 15 min
    try:
        os.close(os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False


def run(name: str, prompt: str, image: str | None, audio: str | None, max_tokens: int) -> str:
    m, p = paths(name)
    need = MODELS[name][4] + 0.5
    if (image or audio) and p is None:
        raise SystemExit(f"{name} takes text only")
    for f in (image, audio):
        if f and not Path(f).is_file():
            raise SystemExit(f"no such file: {f}")
    for _ in range(60):                       # wait up to ~2 min for the previous call
        if lock():
            break
        time.sleep(2)
    else:
        raise SystemExit("BUSY: another local_mm call is running")
    try:
        free = free_vram_gb()
        if free < need:
            raise SystemExit(f"GPU_BUSY: {free:.1f} GB VRAM free, {name} needs ~{need:.1f} GB "
                             "(another model holds the GPU; try later or use a cloud model)")
        common = ["-m", str(m), "-ngl", "99", "-c", "8192", "-n", str(max_tokens), "--temp", "0", "-lv", "0"]
        if p:       # -lv 0: only the answer on stdout (--log-disable would silence the answer too)
            cmd = [str(BIN / "llama-mtmd-cli.exe"), *common, "--mmproj", str(p), "-p", prompt]
            if image:
                cmd += ["--image", image]
            if audio:
                cmd += ["--audio", audio]
        else:       # one chat turn with the model's own template, then exit
            cmd = [str(BIN / "llama-completion.exe"), *common, "-cnv", "-st", "--no-display-prompt", "-p", prompt]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=600, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise SystemExit(f"llama.cpp exit {r.returncode}: {r.stderr[-800:]}")
        return r.stdout.strip().removesuffix("[end of text]").strip()
    finally:
        LOCK.unlink(missing_ok=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", choices=sorted(MODELS))
    ap.add_argument("--prompt")
    ap.add_argument("--image")
    ap.add_argument("--audio")
    ap.add_argument("--max-tokens", type=int, default=1024)
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list or not a.model:
        for n, (_, _, _, ins, gb) in MODELS.items():
            print(f"{n:20} {ins:14} ~{gb} GB VRAM  {'installed' if installed(n) else 'MISSING'}")
        return
    if not a.prompt:
        ap.error("--prompt is required")
    if not installed(a.model):
        raise SystemExit(f"{a.model}: weights missing in {ROOT}")
    ins = MODELS[a.model][3]
    if ins != "text" and not (a.image or a.audio):   # owner 2026-12-20: an OCR/speech model is not a text chat partner
        raise SystemExit(f"PURPOSE_REFUSED: {a.model} reads {ins} (8k context, one call) and cannot hold a text dialog; give --image/--audio. "
                         "For dialog use the resident Qwen4: http://127.0.0.1:8089/v1/chat/completions model qwen4-35b-a3b")
    sys.stdout.reconfigure(encoding="utf-8")
    print(run(a.model, a.prompt, a.image, a.audio, a.max_tokens))


if __name__ == "__main__":
    main()
