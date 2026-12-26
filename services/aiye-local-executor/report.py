"""Per-job human-readable report (report.md) and a structured `outcome` for the receipt.

Why (owner, 2026-10-12): a receipt that says SUCCEEDED and exit_code 0 tells a coordinator nothing about WHAT was
produced. Coordinators (Hephaestus, ChatGPT) then guess, or take three green statuses for three finished tasks.
The report states, from facts the hub can see: what changed (files, diffstat, commits), whether it is committed, what
the agent said it did and what it claimed about tests (claimed, NOT verified by the hub), the agent's final message,
and who has to act next. Written for every job, next to receipt.json, never by the agent itself.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

TEST_LINE = re.compile(
    r"(\bRan \d+ tests?\b|\b\d+ (?:tests?|passed|failed)\b|\bOK\b\s*$|\bFAILED\b|"
    r"тест\w*\s+(?:не\s+)?(?:запуск|прошл|пройден)|не\s+запуск\w+|did not run|not run|could not run|cannot run|"
    r"\bpytest\b|\bunittest\b|\bcargo test\b)", re.IGNORECASE)


def tests_claimed(text: str, limit: int = 6) -> list[str]:
    """Lines of the agent's own output that talk about tests. These are CLAIMS: the hub did not run anything."""
    out: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip().strip("`*-• ")
        if 6 <= len(line) <= 220 and TEST_LINE.search(line) and line not in out:
            out.append(line)
    return out[-limit:]


def outcome(mode: str, allow_edits: bool, has_repo: bool, status_short: str, head_start: str, head_end: str,
            git: Callable[..., str] | None, worktree: str, output_chars: int, snapshot_sha: str = "") -> dict[str, Any]:
    """What the job produced, as facts. `evidence`: COMMITTED / UNCOMMITTED_CHANGES / NO_CHANGES / ANSWER_ONLY."""
    lines = [ln for ln in (status_short or "").splitlines() if ln.strip()]
    untracked = [ln[3:] for ln in lines if ln.startswith("??")]
    changed = [ln[3:] for ln in lines if not ln.startswith("??")]
    committed = bool(head_start and head_end and head_start != head_end)
    out: dict[str, Any] = {"mode": mode, "output_chars": output_chars, "files_modified": len(changed),
                           "files_untracked": len(untracked), "committed": committed,
                           "head_start": head_start or None, "head_end": head_end or None,
                           "insertions": None, "deletions": None, "commits": [], "snapshot_by_hub": snapshot_sha or None}
    if git and worktree and has_repo:
        try:
            stat = git(Path(worktree), "diff", "--shortstat", f"{head_start}..HEAD" if snapshot_sha and head_start else "HEAD")
            ins = re.search(r"(\d+) insertion", stat)
            dele = re.search(r"(\d+) deletion", stat)
            out["insertions"], out["deletions"] = int(ins.group(1)) if ins else 0, int(dele.group(1)) if dele else 0
            if committed:
                out["commits"] = git(Path(worktree), "log", "--oneline", f"{head_start}..{head_end}").splitlines()[:20]
        except Exception:  # noqa: BLE001 - a report must never break the receipt
            pass
    if mode == "code" and allow_edits and has_repo:
        out["evidence"] = "COMMITTED_BY_HUB" if snapshot_sha else "COMMITTED" if committed else ("UNCOMMITTED_CHANGES" if (changed or untracked) else "NO_CHANGES")
    else:
        out["evidence"] = "ANSWER_ONLY"
    return out


VERDICT = {
    "NOT_STARTED": "Задача не запускалась: проверка готовности органа завершилась ошибкой. Результат не получен.",
    "COMMITTED": "Код сделан и закоммичен в ветке задачи.",
    "COMMITTED_BY_HUB": "Код сделан; агент не коммитил, поэтому ХАБ сохранил снимок правок коммитом в ветке задачи "
                        "(не рецензирован, хабом не тестирован). Следующая задача `--after` стартует уже с этими правками.",
    "UNCOMMITTED_CHANGES": "Код сделан, но НЕ закоммичен: изменения лежат в рабочей папке задачи (хаб сам не коммитит).",
    "NO_CHANGES": "ИЗМЕНЕНИЙ НЕТ. Процесс завершился с кодом 0, но работа не сделана: exit 0 не равно результату.",
    "ANSWER_ONLY": "Задача без правок кода: результат — текст ответа ниже.",
    "REQUIRED_ARTIFACT_MISSING": "Агент завершился, но обязательные артефакты, заявленные заказчиком, отсутствуют или пусты (список ниже): работа НЕ принята.",
    "NEEDS_INPUT": "Агент не мог продолжить без ответов и остановился с вопросами. Это РЕЗУЛЬТАТ, а не сбой: вопросы и предложенные по умолчанию ответы — в тексте ниже.",
    "HUNT_PASS": "Охота Indago завершилась PASS: есть hunt_id и результат без деградаций.",
    "HUNT_PARTIAL": "Охота Indago завершилась PARTIAL: результат есть, но с деградациями (коды ниже). Это успех с деградацией, не BLOCKED.",
    "HUNT_BLOCKED": "Охота Indago заблокирована (BLOCKED): usable result нет. Это отказ, не SUCCEEDED.",
    "HUNT_DENIED": "Запрос охоты Indago запрещён (DENIED).",
    "NO_DELIVERABLE": "Охота завершилась без hunt_id/результата: exit 0 не равен результату.",
    "EXIT_STATUS_MISMATCH": "JSON статус охоты не совпас с кодом выхода процесса: это отказ, не успех.",
    "LAUNCH_ABNORMAL": "Процесс охоты не завершился нормально (таймаут/kill/crash): это отказ, даже если JSON уже напечатан.",
}
NEXT = {
    "NOT_STARTED": "Исправить причину в диагнозе; повторять задачу только если результат ещё нужен.",
    "COMMITTED_BY_HUB": "Нужны: просмотр диффа снимка, запуск тестов и независимая приёмка; слияние решает владелец.",
    "COMMITTED": "Нужны: проверка тестами (хаб их не запускает) и независимая приёмка; слияние решает владелец.",
    "UNCOMMITTED_CHANGES": "Нужны: просмотр диффа, запуск тестов, коммит (в рабочей папке) и независимая приёмка.",
    "NO_CHANGES": "Прочитать финальное сообщение: если агент пишет «заблокирован / нужен доступ / нет данных» — снять блокер и "
                  "поставить задачу заново; зависимые задачи (after) не стартуют.",
    "ANSWER_ONLY": "Нужно: прочитать ответ и оценить результат (`aiye-exec rate`).",
    "REQUIRED_ARTIFACT_MISSING": "Дописать недостающее (поставить задачу заново с этим в промпте) или снять требование; зависимые задачи (after) отменены.",
    "NEEDS_INPUT": "Ответить на вопросы (или принять ответы по умолчанию) и поставить задачу заново с ответами в промпте; если вопросы про ещё не существующего участника, сначала поставить задачу на его подготовку.",
    "HUNT_PASS": "Прочитать result.md охоты и оценить (`aiye-exec rate`). Публикацию в Drive канон решает владелец.",
    "HUNT_PARTIAL": "Прочитать коды деградации и result.md; решить, достаточно ли результата достаточно.",
    "HUNT_BLOCKED": "Снять блокер (lease, изоляция агента, authority, неоднозначный ввод) и поставить задачу заново.",
    "HUNT_DENIED": "Повторить с агентом indago; main и чужие id запрещены.",
    "NO_DELIVERABLE": "Считать работу несделанной; смотреть stdout/stderr охоты.",
    "EXIT_STATUS_MISMATCH": "Считать работу несделанной; сверить stdout охоты с кодом выхода и не помечать SUCCEEDED.",
    "LAUNCH_ABNORMAL": "Считать работу несделанной; timeout/kill/crash переписывает JSON PASS/PARTIAL в отказ.",
}


VERDICT.update({
    "FULLTEXT_OK": "Indago fulltext: полный текст получен/принят, долг поиска закрыт.",
    "FULLTEXT_OP_PASS": "Indago fulltext: операция выполнена (PASS).",
    "FULLTEXT_PARTIAL": "Indago fulltext: получена только часть/превью (PARTIAL/PREVIEW): долг поиска ОСТАЁТСЯ ОТКРЫТЫМ.",
    "FULLTEXT_AUTH_REQUIRED": "Indago fulltext: нужен вход владельца (AUTH_REQUIRED); владелец уведомлён через Гестию.",
    "FULLTEXT_FAILED": "Indago fulltext: результата нет (статус в indago_fulltext_result.json): это не выполнено.",
})
NEXT.update({
    "FULLTEXT_OK": "Прочитать indago_fulltext_result.json; drive-push (CLI --apply) и оценка (`aiye-exec rate`).",
    "FULLTEXT_OP_PASS": "Прочитать indago_fulltext_result.json.",
    "FULLTEXT_PARTIAL": "Не считать долг закрытым; искать полный текст в других источниках.",
    "FULLTEXT_AUTH_REQUIRED": "Ждать входа владельца в Chrome; Indago перепроверит сам, затем повторить задачу.",
    "FULLTEXT_FAILED": "Смотреть статус и причины в indago_fulltext_result.json; PROVIDER_UNAVAILABLE = повторить позже.",
})


def _turns_lines(folder: Path, receipt: dict[str, Any]) -> list[str]:
    """Human-readable turn trace, only when the hub actually split a JSON stream."""
    if receipt.get("turns_used") is None and not receipt.get("loop_suspect"):
        return []
    used, mx = receipt.get("turns_used"), receipt.get("max_turns")
    loop = ""
    if receipt.get("loop_suspect"):
        loop = " · LOOP на " + str(receipt.get("loop_pattern") or "?")
    line = f"- Ходы: {used}/{mx}{loop} · правки: {receipt.get('edits_count') or 0} · прогоны тестов агентом: {receipt.get('tests_run_count') or 0}"
    extra = [f"- Трасса ходов: `{folder / 'trace.jsonl'}`"] if (folder / "trace.jsonl").is_file() else []
    return [line, *extra]


def write_report(folder: Path, spec: dict[str, Any], receipt: dict[str, Any], out_tail: str, backfilled: bool = False) -> Path:
    o = receipt.get("outcome") or {}
    ev = "NEEDS_INPUT" if receipt.get("quality") == "NEEDS_INPUT" else o.get("evidence", "ANSWER_ONLY")
    if receipt.get("error_class") == "REQUIRED_ARTIFACT_MISSING":
        ev = "REQUIRED_ARTIFACT_MISSING"
    ws, branch = receipt.get("workspace"), receipt.get("git_branch")
    seconds = ""
    try:
        from datetime import datetime
        seconds = f"{(datetime.fromisoformat(receipt['ended_at']) - datetime.fromisoformat(receipt['started_at'])).total_seconds():.0f} с"
    except Exception:  # noqa: BLE001
        pass
    claimed = [] if o.get("forest") else tests_claimed(out_tail)
    # A salvage failure can be attached while an interrupted/legacy receipt is
    # only partially populated.  Reporting that failure is more important than
    # requiring the normal executor epilogue fields to have been written first.
    job_id = receipt.get("job_id") or spec.get("job_id") or folder.name
    state = receipt.get("state") or "FAILED"
    agent = receipt.get("agent") or spec.get("agent") or "unknown"
    started_at = receipt.get("started_at") or "unknown"
    ended_at = receipt.get("ended_at") or "unknown"
    L = [f"# Отчёт по задаче {job_id}",
         "",
         *(["> Составлен задним числом по квитанции и текущему состоянию рабочей папки (задача шла до появления отчётов); "
            "«коммит до» восстановлен по ссылке задачи, цифры приблизительные.", ""] if backfilled else []),
         f"**Состояние:** {state}" + (f" · качество: {receipt['quality']}" if receipt.get("quality") else "")
         + (f" · диагноз: {receipt['error_class']}" if receipt.get("error_class") else ""),
         f"**Итог:** {VERDICT.get(ev, ev)}",
         f"**Дальше:** {NEXT.get(ev, '')}",
         "",
         "## Кто и что",
         f"- Исполнитель: {agent} / {receipt.get('model') or '(по умолчанию)'} · роль: {receipt.get('role') or '—'}",
         f"- Тикет: {receipt.get('ticket') or '—'} · отправитель: {receipt.get('client')} · решение планировщика: {receipt.get('decision_id') or '—'}",
         f"- Цель: {spec.get('purpose') or '—'}",
         f"- Время: {started_at} → {ended_at}" + (f" ({seconds})" if seconds else ""),
         f"- Причина завершения: {receipt.get('reason')}",
         *(_turns_lines(folder, receipt)),
         "",
         "## Что изменилось"]
    tokens = receipt.get("tokens") or {}
    L.insert(-2, f"- Tokens: {tokens.get('input', 0) + tokens.get('output', 0)} "
                 f"(input {tokens.get('input', 0)}, output {tokens.get('output', 0)}; "
                 f"source: {tokens.get('source', 'unknown')})")
    if ws and spec.get("repo"):
        L += [f"- Ветка: `{branch}` · рабочая папка: `{ws}`",
              f"- Коммит до → после: `{(o.get('head_start') or '')[:10]}` → `{(o.get('head_end') or '')[:10]}`"
              + (" (коммитов нет)" if not o.get("committed") else ""),
              f"- Файлов изменено: {o.get('files_modified', 0)}, новых: {o.get('files_untracked', 0)}"
              + (f", строк +{o.get('insertions')}/−{o.get('deletions')}" if o.get("insertions") is not None else "")]
        if o.get("commits"):
            L += ["- Коммиты:"] + [f"  - {c}" for c in o["commits"]]
        status = (receipt.get("git_status_short") or "").rstrip()
        if status:
            L += ["", "```", status[:2500], "```"]
        L += ["", f"Посмотреть дифф: `git -C \"{ws}\" diff HEAD` (новые файлы — в статусе выше)."]
    else:
        L += ["- Репозиторий не использовался (задача без правок кода)."]
    org = receipt.get("organ")
    if org and org.get("name") == "procedure":
        L += ["", f"## Процедура `{org.get('procedure')}` (не LLM, запущена ХАБОМ)",
              f"- **Вердикт: {org.get('reason')}** · {org.get('seconds')} с · код выхода {org.get('exit_code')}",
              f"- Код: `{org.get('repo')}` @ `{org.get('ref')}` · параметры: {org.get('params')}",
              f"- Где запущено: {org.get('host') or 'aorus'}",
              f"- Живая (внешний сервис): {'да' if org.get('live') else 'нет'}",
              f"- Тесты (по выводу, проверено хабом): {org.get('pytest') or '—'}",
              "- Критерии приёмки:", *[f"  - {'PASS' if c.get('ok') else 'FAIL'} — {c.get('check')}" for c in org.get("criteria") or []],
              f"- Очистка: одноразовая копия удалена = {(org.get('cleanup') or {}).get('worktree_removed')}",
              f"- Границы теста: {org.get('test_bounds')}"]
        if not org.get("ok") and org.get("stdout_tail"):
            L += ["", "```", str(org.get("stdout_tail"))[-1500:], "```"]
    elif org:
        L += ["", "## Орган (не LLM)",
              f"- Орган: {org.get('name')} · источник: {org.get('source')}",
              f"- Транскрипт: `{org.get('transcript_path')}`",
              f"- Символов: {org.get('characters')} · длительность: {org.get('duration_sec')} с",
              f"- QA: {org.get('qa')}"]
        if org.get("inbox_path"):
            L.append(f"- Inbox Архивариуса: `{org['inbox_path']}`")
    ft = o.get("fulltext")
    if ft:
        L += ["", "## Indago fulltext",
              f"- op: `{ft.get('op') or '—'}` · статус: {ft.get('status') or '—'} · закрывает долг поиска: {ft.get('closes_debt')}",
              f"- reason_codes: {', '.join(o.get('reason_codes') or []) or '—'}"]
        if ft.get("owner_action"):
            L.append(f"- действие владельца: {ft['owner_action']}")
    elif ev in ("HUNT_PASS", "HUNT_PARTIAL", "HUNT_BLOCKED", "HUNT_DENIED", "NO_DELIVERABLE",
              "EXIT_STATUS_MISMATCH", "LAUNCH_ABNORMAL") or o.get("hunt_id") or o.get("degradations") or o.get("models_used"):
        L += ["", "## Indago hunt",
              f"- hunt_id: `{o.get('hunt_id') or '—'}`",
              f"- degradations: {', '.join(o.get('degradations') or []) or 'none'}",
              f"- reason_codes: {', '.join(o.get('reason_codes') or []) or '—'}",
              "- models_used:"]
        models = o.get("models_used") or []
        if models:
            for m in models:
                if "ok_calls" in m:
                    L.append(f"  - {m.get('model')}: {m['ok_calls']} OK")
                    continue
                L.append(f"  - wave {m.get('wave')}: {m.get('model') or 'UNKNOWN'}"
                         + (f" ({m.get('reason')})" if m.get("reason") else ""))
        else:
            L.append("  - (none recorded)")
    if forest := o.get("forest"):
        stats, counts = forest["stats"], forest["counts"]
        L.append(f"- Forest {forest.get('version')} / {forest.get('stop')} / cards: {counts.get('read', '?')}")
        if usage := stats.get("usage"):
            L.append(f"- Metered calls: {usage['metered']}/{usage['calls']}, invalid lines: {usage['invalid_lines']}")
            L.append(f"- Quotes: {stats.get('quotes')}, dropped: {stats.get('dropped_quotes')}")
            L.append(f"- Outside reading cards: {stats.get('outside_cards')}")
            L.append(f"- Failed attempts: {stats.get('failures')}")
    if receipt.get("effort_requested"):
        L += ["", "## Усилие рассуждения",
              f"- Запрошено: {receipt['effort_requested']} · применено: "
              + (f"да ({receipt.get('effort_applied_value')})" if receipt.get("effort_applied") else "НЕТ")
              + (f" · {receipt['effort_note']}" if receipt.get("effort_note") else "")]
    if receipt.get("required_artifacts") or receipt.get("required_sections"):
        miss = receipt.get("missing_required") or []
        L += ["", "## Обязательные артефакты (проверка хабом, без модели)",
              *[f"- файл: `{x}`" for x in receipt.get("required_artifacts") or []],
              *[f"- раздел: «{x}»" for x in receipt.get("required_sections") or []],
              "**Все на месте.**" if not miss else "**Отсутствуют:** " + ", ".join(f"`{m}`" for m in miss)]
    t = receipt.get("tests")
    if t:
        L += ["", "## Тесты", f"**Запущены ХАБОМ (проверено): {t.get('verdict')}** · источник команд: {t.get('source')} · {t.get('seconds')} с"]
        for r in t.get("commands", []):
            L.append(f"- `{r['name']}`: код выхода {r['exit']}, {r['seconds']} с" + ("" if r["exit"] == 0 else "\n\n```\n" + r["output_tail"][-1200:] + "\n```"))
        for r in t.get("refused", []):
            L.append(f"- `{r['name']}`: ОТКАЗ — {r['refused']}")
        if t.get("error"):
            L.append(f"- ошибка запуска: {t['error']}")
        if t.get("verdict") == "NO_TESTS_DECLARED":
            L.append("- Проект не объявил тесты (`.aiye/pipeline.json`) и хаб ничего подходящего не нашёл: это НЕ проверка.")
        if claimed:
            L += ["", "Что агент сам написал о тестах (заявлено, не проверено):"] + [f"- {c}" for c in claimed]
    elif org and org.get("name") == "procedure":
        pass                                    # the procedure section above is the hub-run test evidence
    else:
        L += ["", "## Тесты",
              "Хаб тесты в этой задаче НЕ запускает. Ниже — только то, что агент написал о тестах (заявлено, не проверено хабом):"]
        L += [f"- {c}" for c in claimed] or ["- в выводе агента упоминаний о тестах нет"]
    salvage = receipt.get("salvage_tests")
    if salvage:
        L += ["", "## Salvage",
              "Автор исчерпал окно (max_turns/timeout). Хаб сохранил снимок незакоммиченной работы и передал исходную цель в executor_plan (один раз на заказ).",
              f"Информационные тесты снимка: **{salvage.get('verdict')}** (не приёмка, только сведения)."]
    snapshot_failure = receipt.get("salvage_snapshot_failed")
    if snapshot_failure:
        L += ["", "## Salvage snapshot failed",
              "Вердикт заказа: **AUTHOR_FAILED_SNAPSHOT_FAILED**.",
              "Автор исчерпал окно (max_turns/timeout), но uncommitted work could not be saved: "
              "снимок пуст, план не создан (это не тратит единственный replan заказа).",
              "Незакоммиченная работа автора не была сохранена, поэтому план не создан и попытка replan не израсходована.",
              f"Worktree с несохранённой работой: `{snapshot_failure.get('worktree')}`.",
              f"Ошибка snapshot: `{snapshot_failure.get('error')}`."]
    L += ["", "## Финальное сообщение агента (конец вывода)", "", "```", (out_tail or "").strip()[-3500:] or "(пусто)", "```", "",
          f"Полные логи: `{receipt.get('stdout')}` · `{receipt.get('stderr')}` · квитанция: `{folder / 'receipt.json'}`", ""]
    path = folder / "report.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path


def write_interrupted_report(folder: Path, spec: dict[str, Any], status: dict[str, Any], git: Callable[..., str] | None) -> Path:
    """A job cut off by a crash/reboot has no receipt. Say what it left in its worktree so nobody has to guess or
    resubmit blindly (a duplicate run would repeat work that may be partly done)."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ws = status.get("worktree") or ""
    status_short, head_end, head_start = "", "", ""
    if git and ws and spec.get("repo") and Path(ws).exists():
        try:
            status_short = git(Path(ws), "status", "--short", raw=True)
            head_end = git(Path(ws), "rev-parse", "HEAD")
            head_start = git(Path(spec["repo"]), "rev-parse", str(spec.get("ref") or "HEAD"))
        except Exception:  # noqa: BLE001
            pass
    out = outcome(spec.get("mode", "audit"), bool(spec.get("allow_edits")), bool(spec.get("repo")), status_short,
                  head_start, head_end, git, ws if ws and Path(ws).exists() else "", 0)
    receipt = {"job_id": spec.get("job_id") or folder.name, "state": "INTERRUPTED", "quality": None, "error_class": "interrupted",
               "agent": spec.get("agent"), "model": spec.get("model"), "role": spec.get("role"), "ticket": spec.get("ticket"),
               "client": spec.get("client"), "decision_id": spec.get("decision_id"),
               "started_at": status.get("started_at") or spec.get("created_at") or now, "ended_at": now,
               "reason": status.get("reason") or "interrupted by a supervisor restart or machine reboot",
               "workspace": ws, "git_branch": status.get("git_branch"), "git_status_short": status_short, "outcome": out,
               "stdout": str(folder / "stdout.log"), "stderr": str(folder / "stderr.log")}
    tail = ""
    log = folder / "stdout.log"
    if log.exists():
        tail = log.read_text(encoding="utf-8", errors="replace")[-3500:]
    path = write_report(folder, spec, receipt, tail)
    text = path.read_text(encoding="utf-8")
    note = ("> ЗАДАЧА ПРЕРВАНА (перезагрузка машины или перезапуск хаба): квитанции нет. Ниже только то, что осталось в рабочей папке. "
            "Не ставь её заново вслепую: часть работы могла быть сделана; сначала посмотри дифф, затем реши "
            "(повтор с `retry_of` = этот id).\n\n")
    path.write_text(note + text, encoding="utf-8")
    return path
