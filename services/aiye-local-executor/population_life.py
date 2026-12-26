"""Durable, event-sourced participants. The DB is local to one trusted population."""
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from population_pilot import MODELS, digest, infer

def require(ok, reason):
    if not ok:
        raise ValueError(reason)

class Colony:
    def __init__(self, root):
        root=Path(root)
        root.mkdir(parents=True,exist_ok=True)
        self.path=root/"life.sqlite"
        with self.write() as c:
            c.execute("CREATE TABLE IF NOT EXISTS life(seq INTEGER PRIMARY KEY, at REAL, who TEXT, kind TEXT, body TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS calls(ticket TEXT PRIMARY KEY, who TEXT, fingerprint TEXT, model TEXT, reserved INTEGER, receipt TEXT)")

    @contextmanager
    def write(self):
        c=sqlite3.connect(self.path,timeout=15)
        try:
            c.execute("PRAGMA synchronous=FULL")
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        finally:
            c.close()

    def record(self,c,who,kind,**patch):
        c.execute("INSERT INTO life(at,who,kind,body) VALUES(?,?,?,?)",
                  (time.time(),who,kind,json.dumps(patch,allow_nan=False)))

    def state(self,who,c=None):
        if c is None:
            with self.write() as db:
                return self.state(who,db)
        state={}
        for (body,) in c.execute("SELECT body FROM life WHERE who=? ORDER BY seq",(who,)):
            state.update(json.loads(body))
        return state

    def birth(self,who,models,limit,skills,parents=(),method=None):
        with self.write() as c:
            require(who and not self.state(who,c),"duplicate")
            require(models and set(models)<=set(MODELS) and type(limit)==int and limit>0,"rights")
            for parent in parents:
                p=self.state(parent,c)
                require(p.get("status")=="awake" and set(models)<=set(p["models"])
                        and set(skills)<=set(p["skills"]),"parent rights")
            self.record(c,who,"birth",status="awake",models=models,model=models[0],
                        limit=limit,spent=0,skills=skills,parents=parents,method=method,pending=None)

    def change(self,who,action,value=None):
        with self.write() as c:
            s=self.state(who,c)
            require(s and not s["pending"],"missing or unresolved")
            if action=="switch":
                require(s["status"]=="awake" and value in s["models"],"model denied")
                self.record(c,who,action,model=value)
            else:
                target={("awake","sleep"):"sleeping",("sleeping","wake"):"awake",
                        ("awake","retire"):"dead",("sleeping","retire"):"dead"}
                require((s["status"],action) in target,"transition denied")
                self.record(c,who,action,status=target[s["status"],action])

    def settle(self,ticket,model,result,tokens):
        # Trusted local receipt importer. A crash leaves the ticket reserved until reconciled.
        require(type(tokens)==int and tokens>0 and isinstance(result,dict),"receipt")
        with self.write() as c:
            row=c.execute("SELECT who,model,receipt FROM calls WHERE ticket=?",(ticket,)).fetchone()
            require(row and model==row[1],"receipt identity")
            payload=json.dumps([result,tokens],sort_keys=True,allow_nan=False)
            if row[2]:
                require(row[2]==payload,"receipt conflict")
                return
            who=row[0]
            s=self.state(who,c)
            require(s["pending"]==ticket,"stale")
            c.execute("UPDATE calls SET receipt=? WHERE ticket=?",(payload,ticket))
            self.record(c,who,"receipt",pending=None,spent=s["spent"]+tokens,last=ticket)

    def ask(self,who,ticket,prompt,transport=infer):
        require(isinstance(ticket,str) and ticket and isinstance(prompt,str) and prompt,"empty")
        fp=digest(prompt)
        with self.write() as c:
            old=c.execute("SELECT who,fingerprint,receipt FROM calls WHERE ticket=?",(ticket,)).fetchone()
            if old:
                require(old[:2]==(who,fp),"ticket conflict")
                require(old[2],"uncertain delivery: reconcile")
                return tuple(json.loads(old[2]))
            s=self.state(who,c)
            require(s.get("status")=="awake" and not s["pending"],"unavailable")
            reserve=len(prompt.encode())+4096+1024
            require(s["spent"]+reserve<=s["limit"],"budget")
            model=s["model"]
            c.execute("INSERT INTO calls VALUES(?,?,?,?,?,NULL)",(ticket,who,fp,model,reserve))
            self.record(c,who,"intent",pending=ticket)
        result,tokens=transport(model,prompt,ticket)
        self.settle(ticket,model,result,tokens)
        return result,tokens
