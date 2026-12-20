"""Local interactive setup only. The MCP surface cannot invoke consent."""
from pathlib import Path
import json
import os

SCOPE = "https://www.googleapis.com/auth/tasks"
BASE = "https://tasks.googleapis.com/tasks/v1/"


def path():
    return Path(os.environ["LOCALAPPDATA"]) / "Habibi" / "tasks.dpapi"


def save(creds):
    import win32crypt
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    data = win32crypt.CryptProtectData(creds.to_json().encode(), "Habibi Tasks", None, None, None, 1)
    tmp = target.with_suffix(".new")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def load():
    import win32crypt
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    raw = win32crypt.CryptUnprotectData(path().read_bytes(), None, None, None, 1)[1]
    creds = Credentials.from_authorized_user_info(json.loads(raw), [SCOPE])
    if not creds.valid:
        creds.refresh(Request())
        save(creds)
    return creds


def authorize(browser=None):
    from google_auth_oauthlib.flow import InstalledAppFlow
    import requests
    client = Path(__file__).resolve().parents[1] / "drive-fetch" / "client-secret.json"
    flow = InstalledAppFlow.from_client_secrets_file(str(client), [SCOPE], autogenerate_code_verifier=True)
    creds = flow.run_local_server(host="127.0.0.1", port=0, timeout_seconds=600, browser=browser,
        prompt="select_account consent", access_type="offline",
        authorization_prompt_message="Choose the Calendar account in your browser.",
        success_message="Return to Habibi for the Google Tasks API check.")
    if not creds.refresh_token or not creds.has_scopes([SCOPE]):
        return "NO_OFFLINE_GRANT"
    resp = requests.get(BASE+"users/@me/lists", params={"maxResults":100},
        headers={"Authorization":"Bearer "+creds.token}, timeout=15, allow_redirects=False)
    if resp.status_code != 200:
        if "SERVICE_DISABLED" in resp.text:
            return "ENABLE_TASKS_API_IN_DRIVE_CLIENT_PROJECT"
        return "API_ERROR_"+str(resp.status_code)
    if sum(i["title"] == "Арена" for i in resp.json().get("items", [])) != 1:
        return "EXPECTED_ARENA_LIST_MISSING_OR_AMBIGUOUS"
    save(creds)
    return "CONNECTED"


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["--connect"]:
        raise SystemExit("Use --connect locally")
    try:
        result = authorize()
    except Exception as exc:
        result = "AUTH_FAILED_"+type(exc).__name__
    print(result)
    raise SystemExit(0 if result == "CONNECTED" else 1)
