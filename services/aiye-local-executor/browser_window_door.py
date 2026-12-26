"""No agent windows in the owner's Chrome, enforced at executor_host_exec (owner 2026-12-26).

Why: 2026-12-26 15:28-16:10 the ChatGPT chat "Swarm v1" started `chrome.exe --new-window chrome-extension://.../swarm_fixture.html`
38 times on aorustim to look at two test chats, reading the answer from the window title. The windows stayed open on every monitor
and kept interrupting the owner. The same check goes through HYDRA into the already open chat tab with no window at all (tab_css).

What it refuses (static scan of the command text, like local_model_door; a tripwire, not a sandbox): a command that starts a browser
on a chrome-extension:// page. Reading or searching files that mention such an address passes, headless runs pass, ordinary web
pages are not touched.

Kill switch: environment AIYE_BROWSER_WINDOW_DOOR=off, or the file C:\\AI\\llm\\aiye-executor\\browser-window-door.off.
Refusals go to browser-window-door.log.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

RULE = "NO_AGENT_WINDOWS_IN_OWNER_BROWSER"
HOSTS = ("aorustim",)
OFF_FILE = Path(r"C:\AI\llm\aiye-executor\browser-window-door.off")
LOG_PATH = Path(r"C:\AI\llm\aiye-executor\browser-window-door.log")

_EXT_PAGE = re.compile(r"chrome-extension://", re.I)
_LAUNCH = re.compile(r"(?:start-process|saps|(?<![\w-])start(?![\w-])|&|cmd(?:\.exe)?\s+/c|subprocess|\.start\()[\s\S]{0,300}?"
                     r"(?:chrome|brave|msedge)(?:\.exe)?(?![\w-])(?!-extension)", re.I)
_HEADLESS = re.compile(r"--headless", re.I)

RIGHT_WAY = (
    "Look at or act on an open chat without any window: executor_computer_use op=tab_css, args {address: \"chatgpt:<conversation id>\", "
    "selector: \"<css>\", action: count | read | scroll(top) | fill(previous,value) | click(appears)}. "
    "Composer: selector \"form [contenteditable=true]\". Generation running: count "
    "\"[data-testid=stop-button]\". The answer comes back in the reply; for PENDING call op=tab_result(delivery_id). It works on background "
    "tabs and on chats in unfocused windows. Send a message: executor_chat_send. For pages that need no login: op=dom (hidden Chromium).")


def enabled() -> bool:
    if os.environ.get("AIYE_BROWSER_WINDOW_DOOR", "on").strip().lower() in ("off", "0", "false", "no"):
        return False
    return not OFF_FILE.exists()


def guarded_host(host: str) -> bool:
    return str(host) in HOSTS


def check(command: str) -> dict[str, Any] | None:
    text = command or ""
    if not (_EXT_PAGE.search(text) and _LAUNCH.search(text)) or _HEADLESS.search(text):
        return None
    why = "opens an extension page as a window in the owner's browser"
    return {"ok": False, "denied": RULE, "rule": RULE, "why": why,
            "error": f"{RULE}: refused, the command {why}. {RIGHT_WAY}", "how_to_proceed": RIGHT_WAY}


def log_refusal(host: str, command: str, verdict: dict[str, Any]) -> None:
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": host, "why": verdict.get("why"),
                                "cmd": command[:600]}, ensure_ascii=False) + "\n")
    except OSError:
        pass
