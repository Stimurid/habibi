"""Pick a Codex-sandbox-allowed PowerShell on Windows (not WindowsApps stubs)."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

_WINDOWS_APPS = ("\\windowsapps\\", "/windowsapps/")


def is_windows_app_execution_alias(path: str | os.PathLike[str]) -> bool:
    normalized = os.path.normcase(os.path.normpath(str(path)))
    return any(marker in normalized for marker in _WINDOWS_APPS)


def _pwsh_candidates() -> list[Path]:
    out: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    pf = os.environ.get("ProgramFiles")
    pf86 = os.environ.get("ProgramFiles(x86)")
    if local:
        out.append(Path(local) / "Programs" / "PowerShell" / "7" / "pwsh.exe")
    if pf:
        out.append(Path(pf) / "PowerShell" / "7" / "pwsh.exe")
    if pf86:
        out.append(Path(pf86) / "PowerShell" / "7" / "pwsh.exe")
    windir = os.environ.get("WINDIR", r"C:\Windows")
    out.append(Path(windir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return out


def canonical_windows_shell() -> str | None:
    """Real pwsh/powershell.exe path, never a Microsoft Store execution alias."""
    if os.name != "nt":
        return None
    for candidate in _pwsh_candidates():
        try:
            if candidate.is_file():
                resolved = str(candidate.resolve())
                if not is_windows_app_execution_alias(resolved):
                    return resolved
        except OSError:
            continue
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found and not is_windows_app_execution_alias(found):
            return found
    return None


def _codex_native_candidates(npm_shim: Path) -> list[Path]:
    """npm global shims live in …/npm/codex.cmd → …/npm/node_modules/@openai/codex/…"""
    npm_dir = npm_shim.parent
    tail = Path("vendor") / "x86_64-pc-windows-msvc" / "bin" / "codex.exe"
    roots = (
        npm_dir / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-win32-x64",
        npm_dir / "node_modules" / "@openai" / "codex-win32-x64",
    )
    return [root / tail for root in roots]


def codex_native_binary() -> Path | None:
    for name in ("codex.cmd", "codex"):
        wrapper = shutil.which(name)
        if not wrapper:
            continue
        wr = Path(wrapper)
        if wr.suffix.lower() == ".exe":
            return wr
        for native in _codex_native_candidates(wr):
            if native.is_file():
                return native
    return None


def codex_cli_accepts_shell_flag() -> bool:
    exe = codex_native_binary()
    if not exe:
        return False
    try:
        data = exe.read_bytes()
    except OSError:
        return False
    return b"--shell" in data


def codex_child_shell_env(env: dict[str, str]) -> dict[str, str]:
    """Env overrides for Codex CLI children so exec_command avoids WindowsApps pwsh."""
    shell = canonical_windows_shell()
    if not shell:
        return {}
    patch: dict[str, str] = {}
    for key in ("CODEX_SHELL", "SHELL"):
        current = env.get(key, "")
        if not current or is_windows_app_execution_alias(current):
            patch[key] = shell
    comspec = env.get("COMSPEC", "")
    if comspec and is_windows_app_execution_alias(comspec):
        windir = os.environ.get("WINDIR", r"C:\Windows")
        patch["COMSPEC"] = str(Path(windir) / "System32" / "cmd.exe")
    return patch
