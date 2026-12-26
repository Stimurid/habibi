"""Hub tools for the PROJECTD editorial runtime (pantheon-runtimes service, 127.0.0.1:8795).

The runtime is the same one the Projectd Dock Chrome extension uses through its native host (op `gateway-ask`). It is a loopback HTTP
service (python -m pantheon_runtimes.serve): GET /v1/status, POST /v1/ask, bearer token per client in
%LOCALAPPDATA%\\PantheonRuntimes\\tokens.json. The hub calls it as client `dock` (the only client whose profile may name modules), reading the
token from that file the way the Dock bridge does; the token is never returned or logged, provider keys stay inside the service.

status()  - read-only: is the service up, release, graph sha, models and key presence, the module list.
start()   - one editorial pass (one module or graph nodes) over a Google Doc (id/link) or plain text, in the BACKGROUND:
            returns op_id at once; result() gives the typed final answer (text, receipt, envelope nodes) or RUNNING.
The runtime never edits the manuscript. Writing back is a separate step with executor_doc_comment / executor_doc_suggest /
executor_doc_review_batch."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

PORT = 8795
import projectd_qwen
CLIENT = "dock"
# Mirror of pantheon_runtimes/runtimes/projectd/select.py MODULES keys (status() asks the live service for models, not for modules).
RC23 = ("RC23_ARTICLE", "RC23_PHILOSOPHY", "RC23_WRITE")
RC23_MODEL = "gpt-6-sol"
EDITORIAL = ("ARTICLE", "PHILOSOPHY") + RC23
MODULES = ("ARCH", "LOGIC", "CRAFT", "CRITIC", "EVIDENCE", "CHANGE", "EPISTEMIC", "METHOD", "FIELD", "RECOVERY", "EXPOSURE")
MODELS = ("MiniMax-M3", "MiniMax-M3.1-Flash")          # Habibi allowlist, same as the service
DOC_CAP = 120_000                                         # the dock profile cuts the document here
MAX_QUESTION = 16_000
_NODE = re.compile(r"^[A-Za-z][A-Za-z_0-9]{0,63}$")
SCRIPT = Path(__file__).resolve()


def _home() -> Path:
    env = os.environ.get("PANTHEON_RUNTIMES_HOME")
    return Path(env) if env else Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "PantheonRuntimes"


def _port() -> int:
    try:
        return int(os.environ.get("PROJECTD_RUNTIME_PORT") or PORT)
    except ValueError:
        return PORT


def _standby() -> bool:
    """Read-only. A running, disabled or missing task is not idle readiness."""
    if os.name != "nt" or _port() != PORT or os.environ.get("PANTHEON_RUNTIMES_HOME"):
        return False
    try:
        exe = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        cmd = ("$t=Get-ScheduledTask -TaskName PantheonRuntimes-Service -ErrorAction Stop;"
               "if($t.State -eq 'Ready' -and $t.Settings.AllowDemandStart "
               "-and $t.Actions.Arguments -like '-m pantheon_runtimes.serve*'){exit 0};exit 1")
        return subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-Command", cmd],
                              capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0
    except (OSError, subprocess.TimeoutExpired, KeyError):
        return False


def _wake() -> bool:
    """Start the existing owner task only; no shell arguments from a request."""
    import socket
    if os.name != "nt" or _port() != PORT or os.environ.get("PANTHEON_RUNTIMES_HOME"):
        return False
    try:
        exe = Path(os.environ["SystemRoot"]) / "System32" / "schtasks.exe"
        rc = subprocess.run([str(exe), "/Run", "/TN", "PantheonRuntimes-Service"],
                            capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)
        if rc.returncode:
            return False
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", PORT), timeout=0.4):
                    return True
            except OSError:
                time.sleep(0.15)
    except (OSError, subprocess.TimeoutExpired, KeyError):
        pass
    return False


def _call(method: str, path: str, body: dict | None = None, timeout: float = 10.0) -> dict[str, Any]:
    """One loopback call. Typed failure instead of an exception: RUNTIME_DOWN / RUNTIME_TOKEN_MISSING / RUNTIME_UNAUTHORIZED."""
    import urllib.error
    import urllib.request
    try:
        token = json.loads((_home() / "tokens.json").read_text(encoding="utf-8")).get(CLIENT)
    except (OSError, ValueError, AttributeError):
        token = None
    if not isinstance(token, str) or len(token) < 32:
        return {"ok": False, "error_code": "RUNTIME_TOKEN_MISSING",
                "next_action": "python -m pantheon_runtimes.serve --init-token dock (rotates the Dock token too: restart the service after)"}
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{_port()}{path}", data=data, method=method,
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        try:
            response = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.URLError as err:
            # A refused connection has sent no HTTP body. Timeouts and HTTP errors
            # may be post-dispatch and must never trigger a second model call.
            if (method == "GET" and path == "/v1/status"
                    and isinstance(err.reason, ConnectionRefusedError) and _standby()):
                return {"ok": True, "available": False, "state": "STANDBY", "activation": "on_demand",
                        "service": f"127.0.0.1:{PORT}", "modules": list(MODULES), "editorial_modes": list(EDITORIAL), "allowed_models": list(MODELS),
                        "next_action": "Use a confirmed run or forms call. Status does not start the service."}
            if not (method == "POST" and path in ("/v1/ask", "/v1/forms") and body
                    and body.get("user_confirmed") is True
                    and isinstance(err.reason, ConnectionRefusedError) and _wake()):
                raise
            response = urllib.request.urlopen(req, timeout=timeout)
        with response as resp:
            payload = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return {"ok": False, "error_code": "RUNTIME_UNAUTHORIZED", "next_action": "restart the pantheon_runtimes service (it loaded an older token)"}
        payload = e.read()
    except (urllib.error.URLError, OSError, TimeoutError):
        return {"ok": False, "error_code": "RUNTIME_DOWN",
                "next_action": f"the PROJECTD service is not answering on 127.0.0.1:{_port()}; start: python -m pantheon_runtimes.serve (cwd C:\\projects\\pantheon-runtimes)"}
    try:
        out = json.loads(payload)
    except ValueError:
        return {"ok": False, "error_code": "RUNTIME_BAD_REPLY"}
    return out if isinstance(out, dict) else {"ok": False, "error_code": "RUNTIME_BAD_REPLY"}


def status() -> dict[str, Any]:
    out = _call("GET", "/v1/status")
    if out.get("state") == "STANDBY":
        return out
    if "error_code" in out:
        return {**out, "available": False}
    return {"ok": True, "available": out.get("available") is True, "release": out.get("release"), "graph_sha": out.get("graph_sha"),
            "models": out.get("models"), "rc23": out.get("rc23"), "error": out.get("error"), "service": f"127.0.0.1:{_port()}", "client": out.get("client"),
            "modules": list(MODULES), "editorial_modes": list(EDITORIAL), "allowed_models": list(MODELS + projectd_qwen.MODELS),
            "rc23_allowed_models": [RC23_MODEL],
            "consent": "user_confirmed=true transmits the text to Habibi Codex for RC23, selected Qwen for explicit graph requests, MiniMax for legacy modes"}


def _read_doc(doc: str) -> tuple[dict[str, Any], str]:
    d = str(Path(__file__).resolve().parents[1] / "drive-fetch")
    if d not in sys.path:
        sys.path.insert(0, d)
    import drive_mcp
    parts, offset, meta = [], 0, {}
    while offset is not None and offset < DOC_CAP:
        r = drive_mcp.t_read(doc, offset=offset, max_chars=min(60_000, DOC_CAP - offset))
        meta = meta or r
        parts.append(r.get("text") or "")
        offset = r.get("next_offset")
    return {**meta, "_remaining": offset is not None}, "".join(parts)


def forms_payload(forms: dict[str, Any]) -> dict[str, Any]:
    """Versioned forms for /v1/ask (pantheon-runtimes docs/FORMS_INPUT_CONTRACT.md): sha256 over the canonical JSON of data, computed here when absent."""
    data = forms["data"]
    canon = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"registry_id": forms["registry_id"], "version": forms["version"],
            "sha256": forms.get("sha256") or hashlib.sha256(canon.encode("utf-8")).hexdigest(), "data": data}


def build_request(module: str, nodes: list[str], question: str, models: list[str], doc_id: str, revision: str, text: str,
                  op_id: str, selection: str = "", forms: dict[str, Any] | None = None) -> dict[str, Any]:
    surface: dict[str, Any] = {"doc": doc_id or "text", "rev": revision or "-", "document_text": text}
    if selection:
        surface["selection_text"] = selection
    # Explicit genre is independent from a graph operation. Reserved node aliases
    # allow clients whose transport still exposes only the older parameters.
    genre = module.upper() if module.upper() in EDITORIAL else ""
    aliases = ["EDITORIAL_" + name for name in EDITORIAL]
    if any(n.upper() in aliases for n in nodes):
        if len(nodes) != 1 or module.upper() not in ("", "LOGIC"):
            raise ValueError("EDITORIAL_CONFLICT")
        genre, nodes = nodes[0].upper()[10:], []
    if genre and (nodes or selection or len(text) > DOC_CAP):
        raise ValueError("EDITORIAL_CONTEXT_INVALID")
    chosen = [module.upper()] if module and not genre else []
    chosen += [n.upper() for n in nodes if n.upper() not in chosen]
    envelope: dict[str, Any] = {"client": CLIENT, "profile": "dock", "runtime": "projectd", "session_id": "hub-" + op_id,
                                "actor": "agent:habibi", "mode": "talk", "surface": surface}
    if chosen:
        envelope["nodes"] = chosen
    req = {"envelope": envelope, "question": question, "history": [], "models": models, "providers": ["MINIMAX"],
           "user_confirmed": True}
    if models[0] in projectd_qwen.MODELS:
        if genre or forms is not None or len(text) > DOC_CAP:
            raise ValueError("QWEN_GRAPH_ONLY")
        req["providers"] = [models[0].split("/")[0].upper()]
    if genre in RC23:
        if models != [RC23_MODEL] or forms is not None:
            raise ValueError("RC23_SUBSCRIPTION_ONLY")
        req["providers"] = ["CODEX"]
    elif RC23_MODEL in models:
        raise ValueError("RC23_MODE_REQUIRED")
    if genre:
        req["editorial_mode"] = genre.lower()
    if forms:
        req["forms"] = forms_payload(forms)
    return req


def validate(doc: str, text: str, module: str, nodes: list[str], question: str, models: list[str], user_confirmed: bool,
             forms: dict[str, Any] | None = None) -> str | None:
    if user_confirmed is not True:
        return "CONSENT_REQUIRED"
    if bool(doc) == bool(text):
        return "GIVE_DOC_OR_TEXT"
    if module and module.upper() not in MODULES + EDITORIAL:
        return "MODULE_UNKNOWN"
    if not isinstance(nodes, list) or len(nodes) > 12 or any(not (isinstance(n, str) and _NODE.match(n)) for n in nodes):
        return "NODES_INVALID"
    if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION:
        return "QUESTION_INVALID"
    if forms is not None and not (isinstance(forms, dict) and isinstance(forms.get("registry_id"), str) and forms["registry_id"]
                                  and forms.get("version") is not None and forms.get("data")):
        return "FORMS_INVALID"
    if len(models) == 1 and models[0] in projectd_qwen.MODELS:
        return "QWEN_GRAPH_ONLY" if module.upper() in EDITORIAL or forms is not None or len(text)>DOC_CAP else None
    if module.upper() in RC23:
        if models != [RC23_MODEL] or nodes or forms is not None or len(text)>DOC_CAP:
            return "RC23_SUBSCRIPTION_ONLY"
        return None
    if not models or len(set(models)) != len(models) or any(m not in MODELS for m in models):
        return "MODEL_NOT_ALLOWED"
    return None


def _dir(root: Path) -> Path:
    d = Path(root) / "projectd-runtime-ops"
    d.mkdir(parents=True, exist_ok=True)
    return d



def _write_hint(receipt: dict) -> str:
    """Write-back instruction that respects the runtime's per-operation verdict (verification.operations), not just DONE."""
    na = receipt.get("next_action") or {}
    base = "write findings back with executor_doc_comment / executor_doc_suggest / executor_doc_review_batch"
    if na.get("kind") in ("APPLY_ALLOWED", "REVIEW", "ANSWER_ONLY") or "allowed_operations" in na:
        allowed = na.get("allowed_operations") or []
        blocked = [b.get("index") for b in na.get("blocked_operations") or []]
        if not allowed:
            return "DONE but NO operation passed the mechanical checks: do not write edits into the document; show them as an answer only (see receipt.verification.operations)"
        if blocked:
            return f"{base} ONLY for operations {allowed}; operations {blocked} failed checks (receipt.verification.operations[].reasons): do not write them"
    return base


def start(root: Path, doc: str = "", text: str = "", module: str = "", nodes: list[str] | None = None, question: str = "",
          model: str = "", user_confirmed: bool = False, selection: str = "", forms: dict[str, Any] | None = None) -> dict[str, Any]:
    nodes = list(nodes or [])
    models = [model] if model else [RC23_MODEL if module.upper() in RC23 else MODELS[0]]
    question = question.strip() or (f"Проведи модуль {module.upper()} по тексту." if module else "Дай редакционный разбор текста.")
    bad = validate(doc, text, module, nodes, question, models, user_confirmed, forms)
    if bad:
        return {"ok": False, "error_code": bad, "modules": list(MODULES), "editorial_modes": list(EDITORIAL), "models": list(MODELS),
                "next_action": "user_confirmed=true, exactly one of doc/text, module from the list, model from the list"}
    op = "ar-" + uuid.uuid4().hex[:10]
    job = {"op_id": op, "doc": doc, "text": text if not doc else "", "module": module, "nodes": nodes, "question": question,
           "models": models, "selection": selection, "forms": forms, "started": time.time()}
    (_dir(root) / f"{op}.job.json").write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    log = (_dir(root) / f"{op}.log").open("w", encoding="utf-8")
    subprocess.Popen([sys.executable, str(SCRIPT), "--run", str(_dir(root) / f"{op}.job.json")], stdout=log, stderr=subprocess.STDOUT,
                     env={**os.environ, "PYTHONUTF8": "1"},
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return {"ok": True, "op_id": op, "status": "RUNNING",
            "note": "Not blocking. Read the answer with executor_projectd_runtime_result(op_id). The runtime does not edit the document."}


def result(root: Path, op_id: str) -> dict[str, Any]:
    if not op_id.startswith("ar-") or not op_id[3:].isalnum():
        return {"ok": False, "error_code": "BAD_OP_ID"}
    base = _dir(root)
    if not (base / f"{op_id}.job.json").exists():
        return {"ok": False, "error_code": "UNKNOWN_OP"}
    f = base / f"{op_id}.result.json"
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"ok": True, "status": "RUNNING", "op_id": op_id}


def run_job(job_file: Path) -> dict[str, Any]:
    """The worker: read the document, call /v1/ask, write <op>.result.json. Also callable in-process (tests)."""
    job = json.loads(Path(job_file).read_text(encoding="utf-8"))
    op = job["op_id"]
    out: dict[str, Any]
    try:
        doc_id, revision, text = "", "", job.get("text") or ""
        if job.get("doc"):
            meta, text = _read_doc(job["doc"])
            if meta.get("_remaining") and RC23_MODEL in job["models"]:
                raise ValueError("RC23_DOCUMENT_TOO_LONG")
            doc_id, revision = meta.get("id") or job["doc"], str(meta.get("modifiedTime") or "")
        if not text.strip():
            out = {"ok": False, "error_code": "EMPTY_TEXT"}
        else:
            req = build_request(job.get("module", ""), job.get("nodes") or [], job["question"], job["models"], doc_id, revision, text, op,
                                job.get("selection", ""), job.get("forms"))
            r = projectd_qwen.ask(req, Path(job_file).parent, op) if job["models"][0] in projectd_qwen.MODELS else _call("POST", "/v1/ask", req, timeout=3300.0 if req.get("editorial_mode","").upper() in RC23 else 900.0 if req.get("editorial_mode") else 600.0)
            if r.get("ok") is True:
                receipt = r.get("receipt") or {}
                rstatus = receipt.get("status") or "DONE"            # runtime verdict of the method: DONE / PARTIAL / NEED / FAILED
                complete = rstatus == "DONE" and (receipt.get("selection") or {}).get("completed") is not False
                out = {"ok": complete, "status": "DONE" if complete else (rstatus if rstatus != "DONE" else "NEED"), "op_id": op, "text": r.get("text"), "turn_id": r.get("turn_id"),
                       "session_id": r.get("session_id"), "receipt": receipt,
                       "envelope": {"client": CLIENT, "profile": "dock", "nodes": req["envelope"].get("nodes", [])},
                       "document": {"id": doc_id or None, "revision": revision or None, "chars_sent": min(len(text), DOC_CAP)},
                       "forms_ref": ({k: req["forms"][k] for k in ("registry_id", "version", "sha256")} if req.get("forms") else None),
                       "runtime_next_action": receipt.get("next_action"),
                       "next_action": (_write_hint(receipt) if complete else
                                       "NOT complete: do not write this answer into the document; see receipt (missing_methods, needs, selection.remaining, output.finish_reason)")}
            else:
                out = {"ok": False, "status": "FAILED", "op_id": op, "error_code": r.get("error_code") or r.get("error") or "RUNTIME_FAILED",
                       "receipt": r.get("receipt"), "route_failure": r.get("route_failure"), "next_action": r.get("next_action")}
            if req.get("editorial_mode","").upper() in RC23:
                out["next_action"] = "Read-only report or draft. No automatic write."
            if req.get("editorial_mode"):
                out.update(editorial_mode=req["editorial_mode"], editorial=r.get("editorial"))
                if r.get("status") == "PARTIAL":
                    out.update(status="PARTIAL", turn_id=r.get("turn_id"), next_action="Review evidence gaps. No write.")
    except Exception as e:  # noqa: BLE001 - a typed result, not a traceback
        out = {"ok": False, "status": "FAILED", "op_id": op, "error_code": type(e).__name__, "detail": str(e)[:400]}
    (Path(job_file).parent / f"{op}.result.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def artifacts(op_id: str = "", stage: str = "", group_id: str = "", limit: int = 50) -> dict[str, Any]:
    """Read stored intermediate editorial forms (P1) from GET /v1/artifacts."""
    from urllib.parse import urlencode
    params: dict[str, Any] = {}
    if op_id:
        params["op_id"] = op_id
    if stage:
        params["stage"] = stage
    if group_id:
        params["group_id"] = group_id
    if limit and not op_id:
        params["limit"] = int(limit)
    qs = ("?" + urlencode(params)) if params else ""
    return _call("GET", "/v1/artifacts" + qs)


def metrics(namespace: str = "", accepted_edits: int | None = None) -> dict[str, Any]:
    """Read p50/p95 latency and token/cost accounting per accepted edit (P5) from GET /v1/metrics."""
    from urllib.parse import urlencode
    params: dict[str, Any] = {}
    if namespace:
        params["namespace"] = namespace
    if accepted_edits is not None:
        params["accepted_edits"] = int(accepted_edits)
    qs = ("?" + urlencode(params)) if params else ""
    return _call("GET", "/v1/metrics" + qs)


def forms_call(operation: str, text: str = "", doc: str = "", *, forms: dict[str, Any] | None = None,
               model: str = "", user_confirmed: bool = False, op_id: str = "", group_id: str = "",
               mode: str = "", scope: dict[str, Any] | None = None, registry_hash: str = "",
               protected: list[str] | None = None, fragment: dict[str, Any] | None = None,
               candidate: str = "", decision: str = "", statement: str = "", defect: str = "",
               section: str = "", allow_decisions: bool = False, group_overlaps: bool = False,
               allow_competing: bool = False, readback: bool = False) -> dict[str, Any]:
    """Typed /v1/forms call (thesaurus, lifecycle, patchset, readback, criterion, function, compete, build, audit)."""
    allowed_ops = ("thesaurus", "lifecycle", "patchset", "readback", "criterion", "function", "compete", "build", "audit")
    if user_confirmed is not True:
        return {"ok": False, "error_code": "CONSENT_REQUIRED"}
    if operation not in allowed_ops:
        return {"ok": False, "error_code": "OPERATION_INVALID", "allowed": list(allowed_ops)}
    if bool(doc) == bool(text):
        return {"ok": False, "error_code": "GIVE_DOC_OR_TEXT"}
    models = [model] if model else [MODELS[0]]
    if any(m not in MODELS for m in models):
        return {"ok": False, "error_code": "MODEL_NOT_ALLOWED"}
    doc_id, revision, content = "text", "r1", text
    if doc:
        meta, content = _read_doc(doc)
        doc_id = meta.get("id") or doc
        revision = str(meta.get("modifiedTime") or "r1")
    if not content.strip():
        return {"ok": False, "error_code": "EMPTY_TEXT"}
    body: dict[str, Any] = {
        "envelope": {"client": CLIENT, "profile": "dock", "runtime": "projectd",
                     "session_id": "hub-forms-" + (op_id or uuid.uuid4().hex[:10]),
                     "actor": "agent:habibi", "mode": "propose", "surface": {}},
        "operation": operation,
        "document": {"document_id": doc_id, "tab_id": "t1", "revision_id": revision, "text": content},
        "models": models,
        "providers": ["MINIMAX"],
        "user_confirmed": True,
    }
    if forms is not None:
        body["forms"] = forms_payload(forms)
    for k, v in (("op_id", op_id), ("group_id", group_id), ("mode", mode), ("registry_hash", registry_hash),
                 ("candidate", candidate), ("decision", decision), ("statement", statement),
                 ("defect", defect), ("section", section)):
        if v:
            body[k] = v
    for k, v in (("scope", scope), ("protected", protected), ("fragment", fragment)):
        if v is not None:
            body[k] = v
    for k, v in (("allow_decisions", allow_decisions), ("group_overlaps", group_overlaps),
                 ("allow_competing", allow_competing), ("readback", readback)):
        if v:
            body[k] = True
    return _call("POST", "/v1/forms", body, timeout=300.0)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run":
        run_job(Path(sys.argv[2]))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
