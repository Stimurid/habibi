"""Hub job kind ``indago-hunt``: the agent process is ``python -m indago_port hunt``.

Same queue, gates and receipts as any other job (see direct.py). The OpenClaw model
chain lives in the Indago agent config, not as a new hub provider. This module only
builds the child argv, classifies the prompt, and maps the typed hunt status onto
the hub report. It never opens the TyumGU gate or calls a model.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
INDAGO_PORT = Path(os.environ.get("INDAGO_PORT_HOME", r"C:\projects\indago"))
KIND = "indago-hunt"
EXIT = {"PASS": 0, "PARTIAL": 10, "BLOCKED": 20, "DENIED": 30}
NO_DELIVERABLE = "NO_DELIVERABLE"
REMOTE_HOST_REFUSED = (
    "indago-hunt is local-only: a remote host would launch an agent CLI "
    "(kind indago-hunt must never start an agent CLI)"
)
ABNORMAL_LAUNCH = frozenset({"TIMED_OUT", "CANCELLED", "INTERRUPTED"})

# Re-exported for report.md
VERDICT = {
    "HUNT_PASS": "Охота Indago завершилась PASS: есть hunt_id и результат без деградаций.",
    "HUNT_PARTIAL": "Охота Indago завершилась PARTIAL: результат есть, но с деградациями (коды ниже).",
    "HUNT_BLOCKED": "Охота Indago заблокирована (BLOCKED): результата нет. Это отказ, не успех.",
    "HUNT_DENIED": "Запрос охоты Indago запрещён (DENIED): неверный агент или запрещённый вызов.",
    "NO_DELIVERABLE": "Процесс охоты завершился без hunt_id/результата: это не выполнено.",
}
NEXT = {
    "HUNT_PASS": "Прочитать result.md и оценить (`aiye-exec rate`). Публикацию в Drive канон решает владелец.",
    "HUNT_PARTIAL": "Прочитать коды деградации и result.md; решить, достаточно ли результата или повторить охоту.",
    "HUNT_BLOCKED": "Снять блокер (lease, изоляция агента, authority, неоднозначный ввод) и поставить задачу заново.",
    "HUNT_DENIED": "Повторить с агентом indago / корректным запросом; main и чужие id запрещены.",
    "NO_DELIVERABLE": "Считать работу несделанной; смотреть stdout/stderr и не помечать SUCCEEDED.",
    "EXIT_STATUS_MISMATCH": "JSON статус охоты не совпал с кодом выхода процесса: это отказ, не успех.",
    "LAUNCH_ABNORMAL": "Процесс охоты не завершился нормально (timeout/kill/crash): это отказ, даже если JSON уже напечатан.",
}


def eligible(spec: dict[str, Any] | None) -> bool:
    return str((spec or {}).get("kind") or "").lower() == KIND


def refuse_remote_host(spec: dict[str, Any] | None) -> None:
    """indago-hunt never leaves this host: a remote branch would start spec['agent'] as a CLI."""
    host = str((spec or {}).get("host") or "local").strip().lower()
    if host and host != "local":
        raise ValueError(REMOTE_HOST_REFUSED)


def _abnormal_launch(launch_status: str) -> str | None:
    raw = str(launch_status or "").strip()
    key = raw.upper()
    if key in ABNORMAL_LAUNCH:
        return key
    for needle, code in (("TIMEOUT", "TIMED_OUT"), ("KILL", "KILLED"), ("CRASH", "CRASHED")):
        if needle in key:
            return code
    return None


def classify_prompt(prompt: str, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """Task id vs caller query vs structured case vs ambiguous. Uses the port's typed classifier."""
    spec = spec or {}
    sys.path.insert(0, str(INDAGO_PORT))
    from indago_port.tasks import classify_hunt_target  # noqa: WPS433 - local import keeps hub import-light
    case = spec.get("case") if spec.get("case") is not None else spec.get("hunt_case")
    if case not in (None, ""):
        blob = json.dumps(case, ensure_ascii=False) if isinstance(case, dict) else str(case)
        return classify_hunt_target(blob)
    return classify_hunt_target(prompt, task=spec.get("task") or spec.get("hunt_task"),
                                query=spec.get("query") or spec.get("hunt_query"))


_NAME = re.compile(r"(?<![\w-])(indago|индаго)(?![\w-])", re.IGNORECASE)
_SEARCH = re.compile(
    r"поиск|найд|ищи|исследуй|исследовательск|обзор литератур|литератур|статьи|статей|источник|охот|"
    r"search|hunt|literature|papers|sources|arxiv|survey", re.IGNORECASE)
_NON_CODE_KINDS = frozenset({"classification", "extraction", "reasoning", "structured", "unknown", "indago-hunt"})
INTAKE_OFF_ENV = "AIYE_INDAGO_INTAKE"


def inspect_intake(spec: dict[str, Any]) -> dict[str, Any]:
    """Does this submit name Indago (by organ/for field or in the text) and ask for a search?"""
    text = f"{spec.get('purpose') or ''}\n{spec.get('prompt') or ''}"
    declared = str(spec.get("organ") or spec.get("for_agent") or spec.get("target_agent") or "").strip().lower()
    return {
        "declared": declared in ("indago", "индаго"),
        "named": bool(_NAME.search(text)),
        "search": bool(_SEARCH.search(text)),
    }


# ---- fulltext: authenticated full-text acquisition (INDAGO-FULLTEXT-001) --------------------------------
# `--kind indago-fulltext` is an alias of the indago-hunt kind (same local-only/audit rules, same child env,
# same receipts) whose child is `python -m indago_port fulltext <op> ...`. The request is JSON: spec["fulltext"]
# or the prompt itself, e.g. {"op":"fetch","provider":"academia","url":"...","title":"...","author":"...",
# "year":2021,"corpus":"C:/AI/llm/research_sources/simondon_p1"}. Ops: see indago_port/fulltext/ops.py.
FT_KIND = "indago-fulltext"
FT_OPS = ("providers", "auth-status", "auth-check", "auth-keepalive", "request", "fetch", "scan-inbox", "ingest",
          "verify", "pending", "drive-push")
FT_KEYS = ("op", "provider", "url", "title", "author", "doi", "year", "kind", "expected_pages", "corpus", "file",
           "wave_id", "inbox", "wait_s", "min_interval_s", "force")  # no "apply": Drive writes stay CLI-only (reviewed push)
FT_GOOD = frozenset({"PASS", "FULLTEXT", "DUPLICATE"})
FT_DEGRADED = frozenset({"PARTIAL", "PREVIEW"})
FT_EXIT_OK = (0,)
FT_EVIDENCE = {
    "FULLTEXT_OK": "Полный текст получен/принят, долг поиска закрыт (FULLTEXT или DUPLICATE полного текста).",
    "FULLTEXT_OP_PASS": "Операция Indago fulltext выполнена (PASS).",
    "FULLTEXT_PARTIAL": "Получена только часть/превью (PARTIAL/PREVIEW): долг поиска ОСТАЁТСЯ ОТКРЫТЫМ, искать другие источники.",
    "FULLTEXT_AUTH_REQUIRED": "Нужен вход владельца (AUTH_REQUIRED): сессия потеряна или проверка бота. Владелец уведомлён через Гестию.",
    "FULLTEXT_FAILED": "Операция Indago fulltext не дала результата (статус ниже): это не выполнено.",
}
FT_NEXT = {
    "FULLTEXT_OK": "Прочитать indago_fulltext_result.json; при необходимости drive-push (CLI --apply) и оценка (`aiye-exec rate`).",
    "FULLTEXT_OP_PASS": "Прочитать indago_fulltext_result.json.",
    "FULLTEXT_PARTIAL": "Не считать долг закрытым; продолжить поиск полного текста в других источниках.",
    "FULLTEXT_AUTH_REQUIRED": "Ждать входа владельца в Chrome; Indago перепроверит сам, затем повторить задачу.",
    "FULLTEXT_FAILED": "Смотреть статус/причины в indago_fulltext_result.json; PROVIDER_UNAVAILABLE = повторить позже.",
}


def is_fulltext(spec: dict[str, Any] | None) -> bool:
    spec = spec or {}
    return bool(spec.get("fulltext")) and str(spec.get("kind") or "").lower() == KIND


def fulltext_request(spec: dict[str, Any], prompt_text: str = "") -> dict[str, Any]:
    """Whitelisted request dict from spec['fulltext'] (dict) or from the prompt JSON. Raises ValueError if unusable."""
    raw = spec.get("fulltext")
    if not isinstance(raw, dict):
        try:
            raw = json.loads(prompt_text or spec.get("prompt") or "")
        except ValueError:
            raw = None
    if not isinstance(raw, dict) or str(raw.get("op") or "") not in FT_OPS:
        raise ValueError("indago-fulltext: JSON request with op in " + ", ".join(FT_OPS) + " is required")
    req = {k: raw[k] for k in FT_KEYS if raw.get(k) not in (None, "")}
    for key in ("year", "expected_pages", "wait_s", "min_interval_s"):
        if key in req:
            req[key] = int(req[key])
    for key in ("force",):
        if key in req:
            req[key] = bool(req[key])
    return req


def fulltext_argv(spec: dict[str, Any], prompt_file: Path) -> list[str]:
    req = fulltext_request(spec, prompt_file.read_text(encoding="utf-8"))
    argv = [sys.executable, "-m", "indago_port", "fulltext", req.pop("op")]
    for key, value in req.items():
        flag = "--" + key.replace("_", "-")
        if isinstance(value, bool):
            if value:
                argv.append(flag)
        else:
            argv += [flag, str(value)]
    return argv


def _ft_pick(res: dict[str, Any]) -> str:
    """The decisive status of a fulltext result: fetch/verify carry it at top level, auth ops inside `auth`."""
    auth = res.get("auth") or {}
    if auth.get("status") in ("AUTH_REQUIRED", "PROVIDER_UNAVAILABLE"):
        return str(auth["status"])
    return str(res.get("status") or "")


def interpret_fulltext(folder: Path, exit_code: int | None, launch_status: str, spec: dict[str, Any]) -> dict[str, Any]:
    stdout = ""
    log = folder / "stdout.log"
    if log.exists():
        stdout = log.read_text(encoding="utf-8", errors="replace")
    res = parse_hunt_stdout(stdout)
    (folder / "indago_fulltext_result.json").write_text(
        json.dumps(res or {"status": None, "error": "NO_FULLTEXT_JSON"}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    base = {"fulltext": {"op": (spec.get("fulltext") or {}).get("op") if isinstance(spec.get("fulltext"), dict) else None,
                         "status": None, "closes_debt": None},
            "launch_status": launch_status, "exit_code": exit_code, "hunt_id": None, "degradations": [], "models_used": []}
    abnormal = _abnormal_launch(launch_status)
    if abnormal:
        return {**base, "state": "FAILED", "reason": f"indago-fulltext: launch {abnormal}", "quality": "LAUNCH_ABNORMAL",
                "evidence": "LAUNCH_ABNORMAL", "reason_codes": [f"LAUNCH_{abnormal}"]}
    if not res:
        return {**base, "state": "FAILED", "reason": "indago-fulltext: no typed result", "quality": NO_DELIVERABLE,
                "evidence": NO_DELIVERABLE, "reason_codes": ["NO_FULLTEXT_JSON"]}
    status = _ft_pick(res)
    reasons = [str(r) for r in (res.get("reasons") or (res.get("download") or {}).get("reasons") or [])]
    base["fulltext"].update(status=status, closes_debt=res.get("closes_debt"),
                            owner_action=res.get("owner_action") or (res.get("auth") or {}).get("owner_action"))
    if status in FT_GOOD and exit_code in FT_EXIT_OK:
        ev = "FULLTEXT_OK" if status in ("FULLTEXT", "DUPLICATE") or res.get("closes_debt") else "FULLTEXT_OP_PASS"
        return {**base, "state": "SUCCEEDED", "reason": f"indago-fulltext {status}", "quality": "OK", "evidence": ev,
                "reason_codes": reasons}
    if status in FT_DEGRADED:
        return {**base, "state": "SUCCEEDED", "reason": f"indago-fulltext {status}: debt stays open",
                "quality": "DEGRADED", "evidence": "FULLTEXT_PARTIAL", "reason_codes": reasons or [status]}
    ev = "FULLTEXT_AUTH_REQUIRED" if status == "AUTH_REQUIRED" else "FULLTEXT_FAILED"
    return {**base, "state": "FAILED", "reason": f"indago-fulltext {status or 'NO_STATUS'} (exit {exit_code!r}): "
            + ", ".join(reasons), "quality": ev, "evidence": ev, "reason_codes": reasons or [status or "FAILED"]}


def apply_intake(spec: dict[str, Any], internal: bool = False) -> dict[str, Any]:
    """A research order addressed to Indago must reach Indago, never a bare model.

    ChatGPT submitted three research orders for Indago without kind=indago-hunt; the hub
    queued them for ordinary CLIs, which have none of Indago's prompts, providers, MCP
    aggregators or artifact rules (2026-11-23). Rules: kind/organ explicitly Indago, or a
    non-code audit order that names Indago and asks for a search, is rerouted to
    kind=indago-hunt. Development work on Indago's code (a code kind, edits, a repo, or the
    name only inside ``indago-port``) is left alone. An explicit Indago order that cannot
    run as a hunt (code mode, edits, remote host) is refused, never downgraded.
    """
    if str(spec.get("kind") or "").lower() == FT_KIND:  # alias first: it is an explicit order, not a guess
        req = fulltext_request(spec)  # ValueError on an unusable request, before the job is queued
        return {**spec, "kind": KIND, "mode": "audit", "fulltext": req,
                "prompt": str(spec.get("prompt") or "").strip() or json.dumps(req, ensure_ascii=False)}
    if internal or os.environ.get(INTAKE_OFF_ENV, "").lower() == "off":
        return spec
    kind = str(spec.get("kind") or "unknown").lower()
    if kind == KIND:
        return spec
    hit = inspect_intake(spec)
    if (not hit["declared"] and spec.get("agent") == "codex" and spec.get("agent_locked") is True
            and spec.get("model") == "gpt-6-sol" and spec.get("mode") == "audit" and kind == "reasoning"
            and (spec.get("ticket"), spec.get("purpose")) in (
                ("ART-MODE-04","RC23 isolated philosophy/editor/judge audit"),
                ("PROJECTD-LIFECYCLE-BATCH","PROJECTD lifecycle batch or explicit relation audit"))
            and spec.get("max_turns") == 1 and spec.get("tools") == []
            and spec.get("drive_tools") is False and not spec.get("repo")):
        return spec
    # Names in a locked PROJECTD reading are quoted corpus, not search orders.
    if (not hit["declared"] and spec.get("ticket") == "ART-MODE-04"
            and spec.get("purpose") == "RC23 isolated D21"
            and spec.get("agent") == "cursor" and spec.get("agent_locked") is True
            and spec.get("mode") == "audit" and kind in ("reasoning", "extraction")
            and spec.get("max_turns") == 1 and spec.get("tools") == []
            and spec.get("drive_tools") is False and not spec.get("repo")):
        return spec
    # The board's fixed-corpus reasoning cards cite Indago as provenance.
    # Reinterpreting those citations as a search recursively launches another hunt.
    if (not hit["declared"] and kind == "reasoning" and spec.get("mode") == "audit"
            and spec.get("ticket") == "SWARM-KANBAN-V1-001" and spec.get("max_turns") == 1
            and spec.get("direct") is True and spec.get("agent") in ("mai", "tyumgu")
            and re.fullmatch(r"swarm:[a-zA-Z0-9_.-]+:[a-zA-Z0-9_.-]+", str(spec.get("purpose") or ""))):
        return spec
    if kind == "organ":
        if not hit["declared"]:
            return spec
        kind = "unknown"
    if not (hit["declared"] or (hit["named"] and hit["search"])):
        return spec
    mode = str(spec.get("mode", "audit")).lower()
    dev = (mode == "code" or spec.get("allow_edits") is True or spec.get("repo") or spec.get("new_repo")
           or kind not in _NON_CODE_KINDS)
    host = str(spec.get("host") or "local").strip().lower()
    if dev or host != "local":
        if hit["declared"]:
            raise ValueError(
                "this order is addressed to Indago (a search/hunt organ). It cannot be a code, edit, repo or "
                "remote-host job; submit it as kind=indago-hunt in audit mode on the local host, or drop the "
                "Indago target if you really want an ordinary model.")
        return spec
    out = {**spec, "kind": KIND, "mode": "audit", "rerouted_to_indago": True}
    out.pop("organ", None)
    return out


# The hunting engine is a runtime of its own (owner 2026-12-24: call it directly, not through C:\\projects\\indago).
RUNTIME = Path(os.environ.get("INDAGO_RUNTIME_HOME", r"C:\projects\pantheon-runtimes"))
RUNTIME_PYTHON = os.environ.get("INDAGO_RUNTIME_PYTHON",
                                r"C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe")
HUNTS_HOME = os.environ.get("INDAGO_HUNTS", r"C:\AI\llm\pantheon-runtimes\indago-hunts")
_TASK_ID = re.compile(r"(?<![\w-])(?:[A-Z][A-Z0-9]+(?:_[A-Z0-9]+){2,}|[A-Z][A-Z0-9]+(?:-[A-Z0-9]+)+-\d+)(?![\w-])", re.ASCII)


def _order_text(prompt: str, spec: dict[str, Any]) -> str | None:
    """The caller's question or JSON case for the runtime. None: the order names a task of the Drive list, which only
    the old port can read, or INDAGO_HUB_ROUTE=port asks for the old way."""
    if os.environ.get("INDAGO_HUB_ROUTE") == "port" or spec.get("offline") or spec.get("task") or spec.get("hunt_task"):
        return None
    case = spec.get("case") if spec.get("case") is not None else spec.get("hunt_case")
    if case not in (None, ""):
        return json.dumps(case, ensure_ascii=False) if isinstance(case, dict) else str(case)
    if query := str(spec.get("query") or spec.get("hunt_query") or "").strip():
        return query
    text = prompt.strip()
    if text.startswith("{"):
        return text
    return None if _TASK_ID.search(text) else text


def is_direct(spec: dict[str, Any] | None, prompt_file: Path) -> bool:
    return not is_fulltext(spec) and _order_text(prompt_file.read_text(encoding="utf-8"), spec or {}) is not None


def hunt_argv(spec: dict[str, Any], prompt_file: Path) -> list[str]:
    """The runtime's ``order`` command; the old ``python -m indago_port hunt`` for a task id of the Drive list."""
    if is_fulltext(spec):
        return fulltext_argv(spec, prompt_file)
    prompt = prompt_file.read_text(encoding="utf-8")
    text = _order_text(prompt, spec)
    if text is not None:
        # Job-owned path only. Never take a file path from a submitted spec.
        dest = prompt_file.with_name("indago-query.txt")
        dest.write_bytes(_field(text, "query", 24000).encode("utf-8"))
        argv = [RUNTIME_PYTHON, "-m", "pantheon_runtimes.runtimes.indago", "--home", HUNTS_HOME,
                "order", "--query-file", str(dest.resolve())]
        for key, flag in (("waves", "--waves"), ("max_total", "--max-total")):
            if spec.get(key) not in (None, ""):
                argv += [flag, str(int(spec[key]))]
        return argv + ["--wait-lease", str(WAIT_LEASE_S)]
    target = classify_prompt(prompt, spec)
    argv = [sys.executable, "-m", "indago_port", "hunt"]
    if target.get("error"):
        # Still launch hunt: CLI/hunt returns BLOCKED AMBIGUOUS / NO_HUNT_TARGET as typed JSON.
        if target.get("task_id"):
            argv += ["--task", target["task_id"]]
        if target.get("query"):
            argv += ["--query", target["query"]]
        if target["error"] == "AMBIGUOUS_HUNT_TARGET" and spec.get("task") and spec.get("query"):
            argv += ["--task", str(spec["task"]), "--query", str(spec["query"])]
        elif target["error"] == "AMBIGUOUS_HUNT_TARGET":
            argv += ["--task", "AMBIGUOUS", "--query", prompt.strip()[:200] or "ambiguous"]
    elif target.get("kind") == "task_id" and target.get("task_id"):
        argv += ["--task", target["task_id"]]
    elif target.get("kind") in ("query", "caller_case") and target.get("query"):
        argv += ["--query", target["query"]]
    else:
        argv += ["--query", prompt.strip() or ""]
    if "--query" in argv:
        pos = argv.index("--query")
        query = _field(argv[pos + 1], "query", 24000)
        if len(query) > 4000:
            # Job-owned path only. Never take a file path from a submitted spec.
            dest = prompt_file.with_name("indago-query.txt")
            dest.write_bytes(query.encode("utf-8"))
            argv[pos:pos + 2] = ["--query-file", str(dest.resolve())]
    waves = spec.get("waves")
    if waves not in (None, ""):
        argv += ["--waves", str(int(waves))]
    timeout = spec.get("wave_timeout")
    if timeout not in (None, ""):
        argv += ["--wave-timeout", str(int(timeout))]
    total = spec.get("max_total")
    if total not in (None, ""):
        argv += ["--max-total", str(int(total))]
    # hunts queue behind the one running hunt instead of failing LEASE_BUSY (2026-12-03: 3 jobs died in 1-4 s)
    if "--wait-lease" not in argv:
        argv += ["--wait-lease", str(WAIT_LEASE_S)]
    # owner 2026-12-09: up to 3 plain hunts side by side (Indago lease slots); extra hunts still queue via --wait-lease
    if "--slots" not in argv:
        argv += ["--slots", str(max(1, int(os.environ.get("INDAGO_HUNT_SLOTS", "3"))))]
    if spec.get("offline"):
        argv.append("--offline")
    if spec.get("force"):
        argv.append("--force")
    return argv


def pythonpath(direct: bool = False) -> str:
    return str(RUNTIME if direct else INDAGO_PORT)


def parse_hunt_stdout(text: str) -> dict[str, Any] | None:
    blob = (text or "").strip()
    if not blob:
        return None
    try:
        data = json.loads(blob)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    dec = json.JSONDecoder()
    best, best_len = None, 0
    for i, ch in enumerate(blob):
        if ch != "{":
            continue
        try:
            val, end = dec.raw_decode(blob[i:])
        except ValueError:
            continue
        if isinstance(val, dict) and end > best_len and (val.get("schema") or val.get("status") or val.get("hunt_id")):
            best, best_len = val, end
    return best


def interpret_run(folder: Path, exit_code: int | None, launch_status: str,
                  spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """Map hunt JSON + process exit onto hub state / quality / report evidence.

    SUCCEEDED only when the child exited with the typed code (0 PASS / 10 PARTIAL),
    launch_status is not a timeout/kill/crash, and the parsed JSON status agrees
    with that exit code. BLOCKED / DENIED / LEASE_BUSY and any disagreement stay FAILED.
    A fulltext job (spec['fulltext']) is judged by interpret_fulltext instead.
    """
    if is_fulltext(spec):
        return interpret_fulltext(folder, exit_code, launch_status, spec or {})
    stdout = ""
    log = folder / "stdout.log"
    if log.exists():
        stdout = log.read_text(encoding="utf-8", errors="replace")
    hunt = parse_hunt_stdout(stdout)
    (folder / "indago_result.json").write_text(
        json.dumps(hunt or {"status": None, "error": "NO_HUNT_JSON"}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    status = str((hunt or {}).get("status") or "")
    hunt_id = (hunt or {}).get("hunt_id")
    reasons = list((hunt or {}).get("reason_codes") or [])
    degr = list((hunt or {}).get("degradations") or [])
    models = list((hunt or {}).get("models_used") or [])
    base = {
        "hunt": hunt, "degradations": degr, "models_used": models, "hunt_id": hunt_id,
        "launch_status": launch_status, "exit_code": exit_code,
    }
    if (hunt or {}).get("engine", {}) and isinstance(hunt.get("engine"), dict) and hunt["engine"].get("name") == "forest":
        base["forest"] = {"counts": hunt.get("counts") or {}, "stats": hunt.get("evidence_stats") or {},
                          "stop": hunt.get("stop_reason"), "version": hunt["engine"].get("version")}
    abnormal = _abnormal_launch(launch_status)
    if abnormal:
        extra = [f"LAUNCH_{abnormal}"]
        if not hunt or status not in EXIT:
            extra.append("NO_HUNT_JSON")
        elif EXIT.get(status) != exit_code:
            extra.append("EXIT_STATUS_MISMATCH")
        return {
            **base, "state": "FAILED",
            "reason": f"indago-hunt: launch {abnormal} (exit={exit_code!r}, json={status or 'none'})",
            "quality": "LAUNCH_ABNORMAL", "evidence": "LAUNCH_ABNORMAL",
            "reason_codes": reasons + extra,
        }
    if not hunt or status not in EXIT:
        return {
            **base, "state": "FAILED", "reason": "indago-hunt: no typed hunt result",
            "quality": NO_DELIVERABLE, "evidence": NO_DELIVERABLE,
            "reason_codes": reasons or ["NO_HUNT_JSON"],
        }
    expected = EXIT[status]
    if exit_code != expected:
        return {
            **base, "state": "FAILED",
            "reason": f"indago-hunt: JSON {status} disagrees with exit {exit_code!r} (expected {expected})",
            "quality": "EXIT_STATUS_MISMATCH", "evidence": "EXIT_STATUS_MISMATCH",
            "reason_codes": reasons + ["EXIT_STATUS_MISMATCH"],
        }
    if status in ("PASS", "PARTIAL") and not hunt_id:
        return {
            **base, "state": "FAILED", "reason": f"indago-hunt: {status} без hunt_id",
            "quality": NO_DELIVERABLE, "evidence": NO_DELIVERABLE,
            "reason_codes": reasons + ["NO_HUNT_ID"], "hunt_id": None,
        }
    if status == "PASS" and "forest" in base and not base["forest"]["counts"].get("read"):
        return {**base, "state": "SUCCEEDED", "reason": "Forest finished without reading evidence",
                "quality": "DEGRADED", "evidence": "HUNT_PARTIAL",
                "reason_codes": reasons + ["NO_READING_CARDS"], "degradations": degr + ["NO_READING_CARDS"]}
    if status == "PASS":
        return {
            **base, "state": "SUCCEEDED", "reason": "indago-hunt PASS",
            "quality": "OK", "evidence": "HUNT_PASS", "reason_codes": reasons, "degradations": [],
        }
    if status == "PARTIAL":
        return {
            **base, "state": "SUCCEEDED",
            "reason": "indago-hunt PARTIAL: " + ", ".join(degr or reasons),
            "quality": "DEGRADED", "evidence": "HUNT_PARTIAL", "reason_codes": reasons,
        }
    label = "HUNT_BLOCKED" if status == "BLOCKED" else "HUNT_DENIED"
    return {
        **base, "state": "FAILED",
        "reason": f"indago-hunt {status}: " + ", ".join(reasons),
        "quality": label, "evidence": label, "reason_codes": reasons,
    }


# Mirrors indago_port.config. Do not apply these windows to fulltext jobs.
HUNT_LIMITS = {"waves": (1, 70), "wave_timeout": (30, 7200), "max_total": (45, 172800)}
# A hunt ordered without numbers is a whole one (owner 2026-12-24): 3 h of waves plus the closing part.
DEFAULT_TOTAL_S = 12600
# Hunts go one at a time; the next one waits for a whole hunt, and the wait is not taken from its own time.
WAIT_LEASE_S = int(os.environ.get("INDAGO_WAIT_LEASE_S", "14400"))
OVERHEAD_S = WAIT_LEASE_S + 60
MAX_WALL_S = HUNT_LIMITS["max_total"][1] + OVERHEAD_S


def _field(value, key, cap):
    text = str(value)
    if len(text) > cap:
        if key in ("query", "hunt_query"):
            raise ValueError(f"indago-hunt {key} QUERY_TOO_LONG: {len(text)} > {cap}")
        raise ValueError(f"indago-hunt {key} exceeds {cap} characters; shorten explicitly")
    return text


def validate_target(spec: dict[str, Any]) -> None:
    """Do not queue a legacy-port job that can only return AMBIGUOUS_HUNT_TARGET."""
    if is_fulltext(spec):
        return
    prompt = str(spec.get("prompt") or "").strip()
    if _order_text(prompt, spec) is None and classify_prompt(prompt, spec).get("error") == "AMBIGUOUS_HUNT_TARGET":
        raise ValueError("AMBIGUOUS_HUNT_TARGET: supply a Drive task alone, an explicit query or a structured case")


def hunt_fields(spec: dict[str, Any]) -> dict[str, Any]:
    """Optional typed fields stored on the job spec."""
    out: dict[str, Any] = {}
    if isinstance(spec.get("fulltext"), dict):
        out["fulltext"] = fulltext_request(spec)  # whitelisted, typed; the hunt fields below do not apply
        return out
    if spec.get("query"):
        out["query"] = _field(spec["query"], "query", 24000)
    if spec.get("task"):
        out["task"] = str(spec["task"])[:200]
    if spec.get("hunt_task"):
        out["task"] = str(spec["hunt_task"])[:200]
    if spec.get("hunt_query"):
        out["query"] = _field(spec["hunt_query"], "hunt_query", 24000)
    for key, (lo, hi) in HUNT_LIMITS.items():
        if spec.get(key) in (None, ""):
            continue
        value = spec[key]
        if not str(value).isascii() or not str(value).isdigit() or not lo <= int(value) <= hi:
            raise ValueError(f"indago-hunt {key} must be an integer in {lo}..{hi}")
        out[key] = int(value)
    if spec.get("offline") is True:
        out["offline"] = True
    if spec.get("force") is True:
        out["force"] = True
    case = spec.get("case") if spec.get("case") is not None else spec.get("hunt_case")
    if isinstance(case, dict) and case.get("case_id") and case.get("name"):
        for key, cap in (("aliases", 16), ("known_links", 16), ("questions", 16), ("search_wave", 8)):
            values = case.get(key) or []
            if not isinstance(values, list) or len(values) > cap:
                raise ValueError(f"indago-hunt {key} must be an array of at most {cap} entries")
        out["case"] = {
            "case_id": _field(case["case_id"], "case_id", 200),
            "name": _field(case["name"], "name", 400),
            "aliases": [_field(a, "aliases", 200) for a in (case.get("aliases") or [])][:16],
            "known_links": [_field(a, "known_links", 400) for a in (case.get("known_links") or [])][:16],
            "questions": [_field(a, "questions", 400) for a in (case.get("questions") or [])][:16],
            "search_wave": list(case.get("search_wave") or [])[:8],
            **({"without": case["without"]} if case.get("without") else {}),
        }
    return out
