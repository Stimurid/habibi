"""Read-only window measurements for CLI workers. No contents, input or screenshots."""
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from computer_use.live import run

server = MCPServer("computer-use")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def executor_computer_use(app: str) -> dict:
    """Measure live Windows application windows by exact process name, without .exe.
    Returns client-independent window bounds, control role counts and foreground events."""
    app = re.sub(r"(?i)\.exe$", "", app.strip())
    if not re.fullmatch(r"[\w .-]+", app):
        return {"ok": False, "error": "exact process name required"}
    found = run("windows", {"app": app})
    fallback = not found.get("ok")
    if fallback:
        import subprocess
        ps = "Get-Process -Name '" + app + "' -ErrorAction SilentlyContinue | ForEach-Object {if ($_.MainWindowHandle -ne 0) {Write-Output \"$($_.Id) $($_.MainWindowHandle.ToInt64())\"}}"
        proc = subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",ps],
                              capture_output=True, text=True, timeout=10,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        if proc.returncode:
            return found
        found = dict(ok=True, scope="main windows only", windows=[
            dict(app=app,pid=int(row.split()[0]),hwnd=int(row.split()[1]))
            for row in proc.stdout.splitlines() if re.fullmatch(r"\d+ \d+", row)])
    from ctypes import windll, c_void_p, Structure, sizeof, byref
    from ctypes.wintypes import UINT, POINT, RECT, HWND
    class Placement(Structure):
        _fields_ = [("length", UINT), ("flags", UINT), ("show", UINT),
                    ("minimum", POINT), ("maximum", POINT), ("normal", RECT)]
    user = windll.user32
    user.SetThreadDpiAwarenessContext.restype = c_void_p
    for target in found["windows"]:
        box = {} if fallback else run("bounds", target)
        old = user.SetThreadDpiAwarenessContext(c_void_p(-4))
        if old:
            try:
                p = Placement()
                p.length = sizeof(p)
                h = HWND(target["hwnd"])
                if user.GetWindowPlacement(h, byref(p)):
                    rect = p.normal
                    target.update(minimized=bool(user.IsIconic(h)), dpi=user.GetDpiForWindow(h),
                                  restore_bounds_px=[rect.left, rect.top, rect.right-rect.left,
                                                     rect.bottom-rect.top])
            finally:
                user.SetThreadDpiAwarenessContext(c_void_p(old))
        if fallback:
            target["roles_available"] = False
            continue
        ui = run("inspect", target)
        target.update(bounds=box.get("bounds"), roles=dict(Counter(
            e["role"] for e in ui.get("elements", []))),
            limit=ui.get("limit"), foreground_events=ui.get("foreground_events"),
            focus_event=ui.get("focus_event"), error=ui.get("error") or box.get("error"))
    return found


if __name__ == "__main__":
    server.run()
