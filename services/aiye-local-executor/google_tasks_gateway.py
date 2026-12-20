"""Habibi Google Tasks. Never delete, clear, move or reopen a task."""
import datetime
import hashlib
import json
import re
from contextlib import contextmanager
from urllib.parse import quote

import tasks_google_auth as auth


class Blocked(Exception):
    pass


def enc(value):
    if not value or value in (".", ".."):
        raise Blocked("INVALID_GOOGLE_ID")
    return quote(value, safe="")


class API:
    def __init__(self):
        if not auth.path().is_file():
            raise Blocked("CONNECT_ON_AORUS")
        self.creds = auth.load()

    def __call__(self, method, route, params=None, body=None, etag=None):
        import requests
        headers = {"Authorization": "Bearer "+self.creds.token}
        if etag:
            headers["If-Match"] = etag
        r = requests.request(method, auth.BASE+route, headers=headers, params=params,
                             json=body, timeout=12, allow_redirects=False)
        if r.status_code != 200 and r.status_code != 201:
            if "SERVICE_DISABLED" in r.text:
                raise Blocked("TASKS_API_DISABLED")
            raise Blocked("HTTP_"+str(r.status_code))
        return r.json()


def pages(api, route, **kwargs):
    args = dict(maxResults=100, **kwargs)
    for _ in range(100):
        obj = api("GET", route, params=args.copy())
        yield from obj.get("items", [])
        token = obj.get("nextPageToken")
        if not token:
            return
        args["pageToken"] = token
    raise Blocked("INCOMPLETE_SCAN")


def row(item):
    return {k:item[k] for k in ("id","title","notes","due","status","updated",
            "completed","webViewLink","etag") if k in item}


def sync(api, action, name, key="", title="", notes="", due="", etag="", pending=None):
    if action not in ("lists","list","get","ensure","edit","complete"):
        raise Blocked("BAD_ACTION")
    lists = list(pages(api, "users/@me/lists"))
    if action == "lists":
        return {"lists":[row(x) for x in lists]}
    match = [x for x in lists if x["title"] == name]
    if len(match) != 1:
        raise Blocked("LIST_MISSING_OR_AMBIGUOUS")
    route = "lists/"+enc(match[0]["id"])+"/tasks"
    if action != "list" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,100}", key):
        raise Blocked("BAD_KEY")
    items = list(pages(api,route,showHidden="true",showCompleted="true",showDeleted="false"))
    if action == "list":
        return {"tasks":[row(i) for i in items]}
    found = [i for i in items if key in (i.get("notes") or "").splitlines()]
    if len(found)>1:
        raise Blocked("DUPLICATE_KEY")
    existing = found[0] if found else None
    if existing and action in ("get","ensure"):
        if pending:
            pending.unlink(missing_ok=True)
        return {"result":"EXISTING","task":row(existing)}
    if not existing and action != "ensure":
        raise Blocked("NOT_FOUND")
    if existing and (not etag or existing.get("etag")!=etag):
        raise Blocked("VERSION_CONFLICT")
    if existing and existing.get("status")=="completed":
        raise Blocked("ALREADY_COMPLETED")
    data = {}
    if action=="complete":
        data["status"]="completed"
    else:
        if title:
            if not title.strip() or len(title)>1024:
                raise Blocked("BAD_TITLE")
            data["title"]=title.strip()
        if notes or not existing:
            data["notes"]=(key+"\n"+notes).strip()
            if len(data["notes"])>8192:
                raise Blocked("BAD_NOTES")
        if due:
            date=datetime.date.fromisoformat(due)
            data["due"]=date.isoformat()+"T00:00:00.000Z"
    if existing:
        if not data:
            raise Blocked("EMPTY_PATCH")
        target=route+"/"+enc(existing["id"])
        api("PATCH",target,body=data,etag=etag)
    else:
        if not data.get("title"):
            raise Blocked("TITLE_REQUIRED")
        if any(i.get("title","").strip().casefold()==data["title"].casefold() for i in items):
            raise Blocked("REVIEW_SAME_TITLE")
        if pending:
            try:
                pending.touch(exist_ok=False)
            except FileExistsError:
                raise Blocked("RECONCILE_UNCERTAIN_CREATE")
        created=api("POST",route,body=data)
        target=route+"/"+enc(created["id"])
    actual=api("GET",target)
    for field,value in data.items():
        got=actual.get(field,"")
        if (got[:10]!=value[:10] if field=="due" else got!=value):
            raise Blocked("READBACK_MISMATCH")
    if key not in actual.get("notes","").splitlines():
        raise Blocked("READBACK_KEY_MISSING")
    if pending:
        pending.unlink(missing_ok=True)
    return {"result":"UPDATED" if existing else "CREATED","task":row(actual)}


@contextmanager
def serial():
    import msvcrt
    folder=auth.path().parent
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/"tasks.lock").open("a+b") as f:
        f.seek(0)
        msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        try:
            yield folder
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)


def run(action, name="Арена", key="", title="", notes="", due="", etag=""):
    try:
        with serial() as folder:
            digest=hashlib.sha256(json.dumps([name,key]).encode()).hexdigest()
            result=sync(API(),action,name,key,title,notes,due,etag,folder/(digest+".pending"))
            return {"ok":True,**result}
    except Blocked as e:
        return {"ok":False,"error":str(e)}
    except Exception as e:
        return {"ok":False,"error":type(e).__name__}
