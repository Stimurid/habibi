"""local_jev: one typed decision from a local Jev-compatible model on AORUS's CPU, then exit.

The Jibril-Frej/jev-at-home models (Proteus topics cand-trial-jev-*, entity.service.aiye_local_executor),
built in C:\\AI\\llm\\cand-trial-jev. No GPU, nothing stays resident: the server starts for one request
(load 2-4 s), answers on 127.0.0.1 and is killed. Answers are probabilities, not text:
  choice  -> {"choice": "billing", "probabilities": {...}, "confidence": 0.93}
  noul    -> {"noul": 0.83}                      probability that the condition holds
  score   -> a position on the ordinal criteria you give

Models: ettin-1b-int8 (default, 1.5 GB, ~0.9 s, English AND Russian), b (575 MB, ~0.1 s, English only).
Low confidence on an answer is honest: take it as "unsure" and ask a stronger model instead.

  python local_jev.py --state "Меня дважды списали" --question "Какая команда?" \
      --choice billing="оплата, возвраты" --choice technical="сбои" --choice sales="цены"
  python local_jev.py --state "Данные удалены" --noul "Потеряны ли данные клиента?"
  python local_jev.py --request req.json        # full wire request {"state":..., "questions": {...}}
  python local_jev.py --list
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(r"C:\AI\llm\cand-trial-jev")
EXE = ROOT / "jibril" / "target" / "release" / "jevhome.exe"
ORT = ROOT / "venv" / "Lib" / "site-packages" / "onnxruntime" / "capi" / "onnxruntime.dll"
MINGW = Path(r"C:\msys64\mingw64\bin")
MODELS = {"ettin-1b-int8": "jevhome-ettin-1b-int8", "b": "jevhome-B"}


def model_dir(name: str) -> Path:
    return ROOT / "jibril" / "models" / MODELS[name]


def installed(name: str) -> bool:
    return EXE.is_file() and ORT.is_file() and (model_dir(name) / "model.onnx").is_file()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def decide(name: str, request: dict, timeout: int = 120) -> dict:
    if name not in MODELS:
        raise SystemExit(f"unknown model {name!r}; --list shows models")
    if not installed(name):
        raise SystemExit(f"LOCAL_JEV_UNAVAILABLE: {name} is not installed under {ROOT}")
    port = free_port()
    env = dict(os.environ, ORT_DYLIB_PATH=str(ORT), PATH=str(MINGW) + os.pathsep + os.environ.get("PATH", ""))
    srv = subprocess.Popen([str(EXE), "serve", str(model_dir(name)), "--host", "127.0.0.1", "--port", str(port)],
                           env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        deadline = time.time() + timeout
        while True:
            if srv.poll() is not None:
                raise SystemExit(f"LOCAL_JEV_UNAVAILABLE: server exited with {srv.returncode}")
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/systemone", body, {"content-type": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.load(r)
            except urllib.error.HTTPError as exc:
                raise SystemExit(f"LOCAL_JEV_BAD_REQUEST: HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:400]}")
            except OSError:
                if time.time() > deadline:
                    raise SystemExit("LOCAL_JEV_UNAVAILABLE: server did not answer in time")
                time.sleep(0.3)
    finally:
        srv.kill()
        srv.wait()


def build_request(a: argparse.Namespace) -> dict:
    if a.request:
        return json.loads(Path(a.request).read_text(encoding="utf-8-sig"))
    if not a.state:
        raise SystemExit("--state (or --request) is required")
    questions: dict = {}
    if a.choice:
        criteria = {}
        for item in a.choice:
            key, _, desc = item.partition("=")
            criteria[key.strip()] = desc.strip() or None
        questions["choice"] = {"type": "choice", "instructions": a.question or "Which option fits?", "criteria": criteria}
    if a.noul:
        questions["noul"] = {"type": "noul", "instructions": a.noul}
    if not questions:
        raise SystemExit("give --choice name=description (with --question) or --noul \"<condition>\"")
    return {"state": a.state, "questions": questions}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default="ettin-1b-int8")
    ap.add_argument("--state")
    ap.add_argument("--question")
    ap.add_argument("--choice", action="append")
    ap.add_argument("--noul")
    ap.add_argument("--request")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if a.list:
        for n in MODELS:
            print(f"{n:16} {'installed' if installed(n) else 'MISSING':10} cpu")
        return
    out = decide(a.model, build_request(a))
    print(json.dumps(out.get("answers", out), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
