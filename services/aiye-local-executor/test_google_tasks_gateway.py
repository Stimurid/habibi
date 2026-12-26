import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
from pathlib import Path
import pytest
import google_tasks_gateway as gt


class Fake:
    def __init__(self):
        self.items=[]
        self.writes=[]

    def __call__(self,method,route,params=None,body=None,etag=None):
        if route=="users/@me/lists":
            return {"items":[{"id":"x","title":"Арена"}]}
        if method=="GET":
            if route.endswith("/tasks"):
                assert params["showHidden"]=="true" and params["showCompleted"]=="true"
                if "pageToken" not in params:
                    return {"nextPageToken":"p2"}
                return {"items":self.items}
            return self.items[0]
        self.writes.append(method)
        if method=="POST":
            self.items.append(dict(body,id="a",etag="1"))
        else:
            assert etag=="1"
            self.items[0].update(body)
        return self.items[0]


def test_roundtrip(tmp_path):
    f=Fake()
    def call(action,**kw):
        return gt.sync(f,action,"Арена","test-001",pending=tmp_path/"p",**kw)
    assert call("ensure",title="A",due="2026-12-21")["result"]=="CREATED"
    assert call("get")["task"]["due"].startswith("2026-12-21")
    assert call("edit",title="B",etag="1")["task"]["title"]=="B"
    assert call("complete",etag="1")["task"]["status"]=="completed"
    assert call("ensure",title="A")["result"]=="EXISTING"
    assert f.writes==["POST","PATCH","PATCH"]


@pytest.mark.parametrize("action,key,reason",[
    ("edit","key","VERSION_CONFLICT"),("complete","key","VERSION_CONFLICT"),
    ("ensure","new","REVIEW_SAME_TITLE"),("ensure","duplicate","DUPLICATE_KEY"),
    ("delete","key","BAD_ACTION"),("ensure","x","BAD_KEY")])
def test_guards(action,key,reason):
    f=Fake()
    f.items=[dict(title="A",notes=x,etag="v") for x in ("key","duplicate","duplicate")]
    with pytest.raises(gt.Blocked,match=reason):
        gt.sync(f,action,"Арена",key,title="A")
    assert not f.writes


def test_lost_response(tmp_path):
    f=Fake()
    marker=tmp_path/"pending"
    marker.touch()
    with pytest.raises(gt.Blocked,match="RECONCILE"):
        gt.sync(f,"ensure","Арена","key",title="A",pending=marker)
    assert not f.writes


def test_no_sensitive_errors(monkeypatch):
    def broken():
        raise ValueError("sensitive")
    monkeypatch.setattr(gt,"serial",broken)
    assert gt.run("get")=={"ok":False,"error":"ValueError"}
