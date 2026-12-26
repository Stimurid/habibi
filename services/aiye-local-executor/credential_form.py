"""Widget form «Добавить пароль» (owner 2026-12-25, HUB-WIDGET-CREDENTIAL-FORM-20261225): resource + login + password -> Windows Credential Manager,
target Proteus/secret/web/<host>.<login>, the shape services/login-broker already reads.

The password is typed once into a visible field of the widget process and goes straight to CredWrite in THIS process: it is not posted to the hub,
not put in a command line / log / /data.json / chat, and the field is cleared after saving. The result dicts never carry it.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "login-broker"))
from login_broker import credentials as cm  # noqa: E402

_LOGIN_OK = re.compile(r"^[^\s/\\:\"<>|]{1,64}$")


def target_for(resource: str, login: str) -> tuple[str | None, str]:
    """(target, error). error == '' when the input is usable."""
    try:
        host = cm.host_of(resource.strip()) if resource.strip() else ""
    except ValueError:      # e.g. an unbalanced "[" in a pasted address
        host = ""
    if not host or "." not in host and host != "localhost":
        return None, "Укажи ресурс: адрес или хост"
    login = login.strip()
    if not _LOGIN_OK.match(login):
        return None, "Укажи логин (без пробелов и / \\ :)"
    return f"{cm.SECRET_PREFIX}web/{host}.{login}", ""


def save(resource: str, login: str, password: str, replace: bool = False, store: Any = cm) -> dict[str, Any]:
    """status: ok | exists | bad_input | error. Never contains the password."""
    target, err = target_for(resource, login)
    if err:
        return {"status": "bad_input", "message": err}
    if not password:
        return {"status": "bad_input", "message": "Введи пароль"}
    try:
        if store.exists(target) and not replace:
            return {"status": "exists", "target": target, "message": "Для этого ресурса и логина пароль уже сохранён"}
        store.write(target, password, user=login.strip())      # UserName = login: the broker would otherwise guess it from the target's last dot
        back = store.read(target)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "target": target, "message": f"Не сохранилось: {type(exc).__name__}"}
    if not back or back[2] != password:
        return {"status": "error", "target": target, "message": "Записано, но проверка чтением не совпала"}
    return {"status": "ok", "target": target, "message": "Сохранено и проверено чтением"}


def _clipboard_keys(e: Any) -> str | None:
    """Tk binds Ctrl+C/V/X/A to Latin keysyms only: with the Russian layout on, paste silently does nothing. Match the physical key instead."""
    name = {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 65: "<<SelectAll>>"}.get(e.keycode)
    if name and e.keysym.lower() not in ("v", "c", "x", "a"):
        e.widget.event_generate(name)
        return "break"
    return None
