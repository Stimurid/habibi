"""Task Scheduler launcher: run a console command with no visible window and return
its exit code, so a scheduled task never steals keyboard focus and LastTaskResult
still reflects failures (conhost --headless was rejected: it drops the exit code).

Why this hides the window AND keeps the child's exit code: pythonw.exe itself has
no console (Task Scheduler launches it without one), so the launcher inherits NULL
handles for stdin/stdout/stderr. We MUST give the child valid output handles too:
stdout/stderr default to subprocess.DEVNULL or, when AIYE_RUN_HIDDEN_LOG names a
file, append to that file as utf-8. stdin stays DEVNULL. Without this, any child
that calls print(), --help, or logging dies with exit code 120 because Python
flushes to an inherited NULL handle and aborts. Silent children (cmd /c exit 7,
python -c sys.exit(3)) reach their own exit code, which is why powershell-based
tasks under the same launcher survive.

Usage (task action): pythonw.exe run-hidden.pyw <program> [args...]
"""
import os
import subprocess
import sys

CREATE_NO_WINDOW = 0x08000000
LOG_ENV = "AIYE_RUN_HIDDEN_LOG"
LOG_MAX_BYTES = 5 * 1024 * 1024


def _rotate_log(path: str):
    """Keep one previous log and cap the active file near 5 MiB."""
    try:
        if os.path.getsize(path) >= LOG_MAX_BYTES:
            previous = path + ".1"
            try:
                os.remove(previous)
            except FileNotFoundError:
                pass
            os.replace(path, previous)
    except FileNotFoundError:
        pass


def _output_handles():
    """Return safe output handles when logging is disabled."""
    return subprocess.DEVNULL, subprocess.DEVNULL


def main(argv: list[str]) -> int:
    if not argv:
        sys.exit(2)
    path = os.environ.get(LOG_ENV, "").strip()
    if path:
        _rotate_log(path)
        with open(path, "ab", buffering=0) as fh:
            proc = subprocess.Popen(argv, creationflags=CREATE_NO_WINDOW,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            remaining = max(0, LOG_MAX_BYTES - os.path.getsize(path))
            try:
                while True:
                    chunk = proc.stdout.read(8192)
                    if not chunk:
                        break
                    if remaining:
                        written = chunk[:remaining]
                        fh.write(written)
                        remaining -= len(written)
            finally:
                proc.stdout.close()
            return proc.wait()
    out, err = _output_handles()
    try:
        return subprocess.run(argv, creationflags=CREATE_NO_WINDOW,
                              stdin=subprocess.DEVNULL, stdout=out, stderr=err).returncode
    finally:
        if out is not subprocess.DEVNULL:
            out.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
