"""Addressed desktop and isolated web operations. No global input."""
import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


def desktop(q):
    try:
        job = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
             str(Path(__file__).with_name("desktop.ps1"))],
            input=json.dumps(q).encode(), capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=18)
        if job.returncode:
            return dict(ok=False, error=job.stderr.decode(errors="replace")[:500])
        return json.loads(job.stdout.decode("utf-8-sig"))
    except (ValueError, subprocess.TimeoutExpired, OSError) as exc:
        return dict(ok=False, error=type(exc).__name__, outcome="unknown")


def web(url, steps):
    from playwright.sync_api import sync_playwright
    origin = urlsplit(url)
    if origin.scheme not in ("http", "https") or not origin.hostname or len(steps) > 10:
        return dict(ok=False, error="invalid URL or step count")
    results = []
    with sync_playwright() as api:
        browser = api.chromium.launch(headless=True, timeout=8000)
        try:
            page = browser.new_page(accept_downloads=False, service_workers="block")
            page.set_default_timeout(2000)
            page.goto(url, wait_until="domcontentloaded", timeout=8000)
            for step in steps:
                el = page.locator(step["selector"])
                op = step["op"]
                if op == "read":
                    results.append(el.inner_text()[:2000])
                elif op == "fill":
                    el.fill(step["value"])
                    if el.input_value() != step["value"]:
                        return dict(ok=False, error="value mismatch")
                    results.append("verified")
                elif op == "click":
                    expected = page.locator(step["appears"])
                    if expected.is_visible():
                        return dict(ok=False, error="already visible")
                    el.click()
                    expected.wait_for(state="visible")
                    results.append("verified")
                else:
                    return dict(ok=False, error="unsupported operation")
            return dict(ok=True, title=page.title(), results=results)
        finally:
            browser.close()


def isolated(q):
    import win32service, win32process, win32event, win32gui
    import uuid, tempfile, re, os
    before = win32gui.GetForegroundWindow()
    start = q["op"] == "isolated_start"
    name = "CU_" + uuid.uuid4().hex if start else q["session"]
    if not re.fullmatch("CU_[a-f0-9]{32}", name):
        raise ValueError("unknown session")
    desk = (win32service.CreateDesktop(name, 0, 0x1ff, None) if start
            else win32service.OpenDesktop(name, 0, False, 0x1ff))
    si = win32process.STARTUPINFO()
    si.lpDesktop = name
    def launch(argv):
        return win32process.CreateProcess(argv[0], subprocess.list2cmdline(argv), None,
            None, False, subprocess.CREATE_NO_WINDOW, None, None, si)
    try:
        if start:
            exe = Path(q["exe"])
            if not exe.is_absolute() or not exe.is_file() or exe.suffix.lower() != ".exe":
                raise ValueError("absolute local executable required")
            proc, thread, pid, tid = launch([str(exe), *q.get("argv", [])])
            import time
            time.sleep(0.6)
            if win32event.WaitForSingleObject(proc, 0) == 0:
                return dict(ok=False, error="process exited", exit=win32process.GetExitCodeProcess(proc))
            return dict(ok=True, session=name, pid=pid, app=exe.stem)
        with tempfile.TemporaryDirectory() as folder:
            src, dst = Path(folder)/"in.json", Path(folder)/"out.json"
            src.write_text(json.dumps(q), encoding="utf8")
            ps = Path(os.environ["SystemRoot"])/"System32/WindowsPowerShell/v1.0/powershell.exe"
            if q["op"] in ("visual_windows", "visual", "visual_click"):
                import sys
                argv = [sys.executable, str(Path(__file__).with_name("visual.py").resolve())]
            else:
                argv = [str(ps), "-NoProfile", "-NonInteractive", "-File",
                        str(Path(__file__).with_name("desktop.ps1").resolve())]
            proc, thread, pid, tid = launch([*argv, str(src), str(dst)])
            if win32event.WaitForSingleObject(proc, 18000):
                win32process.TerminateProcess(proc, 1)
                return dict(ok=False, outcome="unknown")
            if not dst.exists():
                return dict(ok=False, error="desktop worker failed", exit=win32process.GetExitCodeProcess(proc))
            result = json.loads(dst.read_text(encoding="utf8"))
            result["interactive_unchanged"] = before == win32gui.GetForegroundWindow()
            # The worker and target are on a different desktop. A foreground
            # change on the interactive desktop cannot establish causation.
            result["interactive_event"] = ("unchanged" if result["interactive_unchanged"]
                                           else "external_change")
            return result
    finally:
        desk.CloseDesktop()


def run(op, args):
    if op == "isolated_start" or args.get("session"):
        import os
        runtime = Path(os.environ["LOCALAPPDATA"]) / "Programs/Python/Python314/python.exe"
        worker = subprocess.run([str(runtime), str(Path(__file__).resolve()), "isolated"],
            input=json.dumps(dict(args, op=op)).encode(), capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=23)
        if worker.returncode:
            return dict(ok=False, error=worker.stderr.decode(errors="replace")[-350:])
        return json.loads(worker.stdout)
    if op in ("windows", "inspect", "bounds", "place", "set", "range", "scroll", "expand", "toggle", "invoke"):
        if op == "set" and not isinstance(args.get("value"), str):
            return dict(ok=False, error="string value required")
        return desktop(dict(args, op=op))
    if op == "hydra":
        import tab_registry
        data = tab_registry.fetch_local()
        if not data.get("ok"):
            return data
        return dict(ok=True, clients=len(data["clients"]), coverage=data["limitations"],
                    lookup="executor_tabs_list", detail="executor_tabs_get")
    if op == "dom":
        import os
        runtime = Path(os.environ["LOCALAPPDATA"]) / "Programs/Python/Python314/python.exe"
        try:
            worker = subprocess.run([str(runtime), str(Path(__file__).resolve())],
                                    input=json.dumps(args).encode(), capture_output=True,
                                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=24)
            if worker.returncode:
                return dict(ok=False, error=worker.stderr.decode(errors="replace")[-500:])
            return json.loads(worker.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return dict(ok=False, error=type(exc).__name__, outcome="unknown")
    return dict(ok=False, error="unknown operation")


if __name__ == "__main__":
    import sys
    request = json.load(sys.stdin)
    if sys.argv[1:] == ["isolated"]:
        print(json.dumps(isolated(request)))
    else:
        print(json.dumps(web(request["url"], request.get("steps", []))))
