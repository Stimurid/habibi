"""MiniMax Token/Coding Plan remaining quota (read-only GET). The key is read in-process from the user
environment (set for opencode) and sent only to MiniMax hosts; it is never printed."""
import json
import os
import sys
import urllib.error
import urllib.request

CANDIDATES = (
    "https://api.minimax.io/v1/token_plan/remains",
    "https://platform.minimax.io/v1/api/openplatform/coding_plan/remains",
    "https://api.minimax.io/v1/api/openplatform/coding_plan/remains",
)


def key() -> str:
    k = os.environ.get("MINIMAX_API_KEY")
    if not k and os.name == "nt":
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
            k = winreg.QueryValueEx(h, "MINIMAX_API_KEY")[0]
    if not k:
        raise RuntimeError("MINIMAX_API_KEY not set")
    return k


def get(url: str) -> tuple[int, object]:
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:300]


if __name__ == "__main__":
    for u in CANDIDATES:
        try:
            code, body = get(u)
        except Exception as e:  # noqa: BLE001
            code, body = -1, f"{type(e).__name__}: {str(e)[:120]}"
        print("==", u, code)
        print(json.dumps(body, ensure_ascii=False, indent=1)[:1800] if not isinstance(body, str) else body)
