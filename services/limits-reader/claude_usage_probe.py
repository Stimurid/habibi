"""Ask the installed `claude` CLI for its own rate limits (control_request get_usage).

Method taken from md2it/ai-limits (MIT): one read-only control request over stream-json,
no prompt is sent, no transcript is written (--no-session-persistence), no MCP server is started
(--strict-mcp-config with no config: the probe must not spawn the user's npx servers), and we never touch
the OAuth token: the vendor's own binary does the call.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def claude_usage(timeout: float = 40.0) -> dict:
    exe = shutil.which("claude.exe") or shutil.which("claude")
    if not exe:
        raise RuntimeError("claude CLI not found")
    p = subprocess.Popen([exe, "-p", "--verbose", "--input-format", "stream-json", "--output-format",
                          "stream-json", "--no-session-persistence", "--strict-mcp-config"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                         creationflags=NO_WINDOW)
    lines: list[str] = []
    threading.Thread(target=lambda: [lines.append(l) for l in p.stdout], daemon=True).start()
    try:
        p.stdin.write(json.dumps({"type": "control_request", "request_id": "1",
                                  "request": {"subtype": "get_usage"}}) + "\n")
        p.stdin.flush()
        end = time.monotonic() + timeout
        seen = 0
        while time.monotonic() < end:
            while seen < len(lines):
                line, seen = lines[seen], seen + 1
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("type") == "control_response" and msg.get("response", {}).get("request_id") == "1":
                    return msg["response"]
            time.sleep(0.1)
        raise TimeoutError("claude did not answer get_usage")
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        if p.poll() is None or os.name == "nt":
            # taskkill /T takes the whole tree: p.kill() alone orphans any child the CLI started
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, timeout=20, creationflags=NO_WINDOW) if os.name == "nt" else p.kill()


if __name__ == "__main__":
    r = claude_usage()
    # print the structure with identifiers stripped: only numbers/reset times/kinds
    def scrub(o):
        if isinstance(o, dict):
            return {k: scrub(v) for k, v in o.items() if k not in ("email", "account", "organization", "account_id", "org")}
        if isinstance(o, list):
            return [scrub(v) for v in o]
        return o
    json.dump(scrub(r), sys.stdout, ensure_ascii=False, indent=1)
