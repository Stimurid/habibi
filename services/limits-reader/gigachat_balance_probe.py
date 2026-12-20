"""One-off probe: GigaChat remaining-token balance (GET /api/v1/balance). Run ONLY while the owner has opened the
`gigachat` gate. The authorization key is read in-process from the Projectf .env (by name) and never printed."""
import base64, json, re, ssl, sys, urllib.error, urllib.parse, urllib.request, uuid

ENV = r"C:\projects\Projectf\code\projectf-app\.env"
CA = r"C:\AI\llm\certs\aorus-llm-gigachat-ca-bundle.pem"
OAUTH = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
BASES = ("https://gigachat.devices.sberbank.ru/api/v1", "https://api.giga.chat/api/v1")


def auth_key() -> str:
    for line in open(ENV, encoding="utf-8"):
        m = re.match(r"\s*GIGACHAT_AUTHORIZATION_KEY\s*=\s*(.+?)\s*$", line)
        if m:
            return m.group(1).strip("'\"")
    raise RuntimeError("GIGACHAT_AUTHORIZATION_KEY not found")


def req(url, data=None, headers=None, method=None):
    ctx = ssl.create_default_context(cafile=CA)
    r = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=30, context=ctx) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:400]


def token(scope="GIGACHAT_API_PERS"):
    s, b = req(OAUTH, urllib.parse.urlencode({"scope": scope}).encode(),
               {"Authorization": "Basic " + auth_key(), "RqUID": str(uuid.uuid4()),
                "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, "POST")
    if s != 200:
        raise RuntimeError(f"oauth {s}: {b[:200]}")
    return json.loads(b)["access_token"]


if __name__ == "__main__":
    t = token()
    for base in BASES:
        s, b = req(base + "/balance", headers={"Authorization": "Bearer " + t, "Accept": "application/json"})
        print("==", base, s); print(b[:1200])
