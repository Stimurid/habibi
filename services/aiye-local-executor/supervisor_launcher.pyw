"""WMI starts this hidden process; it runs the supervisor in the same PID."""
import sys
from pathlib import Path

import hidden_console

hidden_console.hide_console()          # before anything can spawn a child: see hidden_console.py (the window storm of 2026-10-14)
sys.executable = hidden_console.console_python(sys.executable)   # children (hub test runs ...) must be python.exe, not a console-less pythonw

import executor  # noqa: E402


if __name__ == "__main__":
    root = Path(sys.argv[1])
    log = root / "logs" / "supervisor-output.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8", buffering=1) as output:
        sys.stdout = output
        sys.stderr = output
        executor.main(["--root", str(root), "daemon", *sys.argv[2:]])
