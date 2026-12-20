"""Give a console-less process (pythonw) a HIDDEN console, so every child inherits it instead of opening its own window.

2026-10-14: the supervisor moved from python.exe (hidden console, every child inherited it) to pythonw.exe (no console) to outlive its launcher.
Every child that did not carry CREATE_NO_WINDOW itself (git, cmd, the agents' own shells) then got a NEW visible console: ~2.4 windows a second
for the owner. Measured with titled children: 9 of 12 visible without this, 0 of 12 with it. One place, covers every present and future call site.
"""
import ctypes


def hide_console() -> bool:
    """True when a hidden console is in place (already had one, or created and hidden now)."""
    try:
        k32 = ctypes.windll.kernel32
        if k32.GetConsoleWindow():
            return True
        if not k32.AllocConsole():
            return False
        hwnd = k32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)       # SW_HIDE
        return True
    except (OSError, AttributeError):
        return False


def console_python(executable: str) -> str:
    """The console interpreter next to a pythonw.exe (or the same path when there is none).

    Everything the hub starts with `sys.executable` (its own unit-test runner for orders, the evolution cycle's tests, ...) must be python.exe: a
    pythonw child has NO console to inherit, so each of the hundreds of git calls inside such a test run opened its own window (2026-10-14, second
    wave after the hidden console was added to the supervisor: titles 'git.exe', parent `pythonw -m unittest`). Measured: 6 of 10 titled windows
    with a pythonw child, 0 of 10 with a python.exe child started the way the hub starts it (CREATE_NO_WINDOW)."""
    from pathlib import Path
    exe = Path(executable)
    if exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.is_file():
            return str(console)
    return executable
