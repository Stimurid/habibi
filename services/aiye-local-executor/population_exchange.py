"""Local federation between separately provisioned Colony stores. Data only.
Peer names are trusted configuration, not authentication for a network API.
"""
import json
from population_life import Colony, require
from population_pilot import digest, count, oracle, score

class Peer(Colony):
    def __init__(self,root,name):
        super().__init__(root)
        self.name=name
        with self.write() as c:
            c.execute("CREATE TABLE IF NOT EXISTS identity(name TEXT PRIMARY KEY)")
            c.execute("INSERT OR IGNORE INTO identity VALUES(?)",(name,))
            require(c.execute("SELECT name FROM identity").fetchall()==[(name,)],"identity")
            c.execute("CREATE TABLE IF NOT EXISTS mail(id INTEGER PRIMARY KEY, packet TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS inbox(src TEXT, ver INTEGER, fingerprint TEXT, decision TEXT, PRIMARY KEY(src,ver))")
            c.execute("CREATE TABLE IF NOT EXISTS current(src TEXT PRIMARY KEY, ver INTEGER, packet TEXT)")

    def publish(self,method=None,probe=None):
        with self.write() as c:
            version=c.execute("SELECT count(*)+1 FROM mail").fetchone()[0]
            packet=dict(src=self.name,ver=version,scope="completed-jobs-v1",method=method,probe=probe)
            if method is not None:
                require(probe and count(probe,method)==oracle(probe),"bad demonstration")
            c.execute("INSERT INTO mail VALUES(?,?)",(version,json.dumps(packet)))
            return packet

    def sync(self,source,holdout):
        require(self.path.resolve()!=source.path.resolve() and source.name!=self.name,"same peer")
        with source.write() as c:
            packets=[json.loads(r[0]) for r in c.execute("SELECT packet FROM mail ORDER BY id")]
        return [self.import_one(source.name,p,holdout) for p in packets]

    def import_one(self,src,p,holdout):
        require(p["src"]==src and p["scope"]=="completed-jobs-v1","source or scope")
        v=p["ver"]
        fp=digest(p)
        with self.write() as c:
            seen=c.execute("SELECT fingerprint FROM inbox WHERE src=? AND ver=?",(src,v)).fetchone()
            if seen:
                require(seen[0]==fp,"conflicting version")
                return "duplicate"
            prev=c.execute("SELECT coalesce(max(ver),0) FROM inbox WHERE src=?",(src,)).fetchone()[0]
            require(v==prev+1,"gap")
            m=p["method"]
            if m is None:
                c.execute("DELETE FROM current WHERE src=?",(src,))
                decision="revoked"
            elif (holdout and p["probe"] and count(p["probe"],m)==oracle(p["probe"])
                  and score(m,holdout)==1):
                c.execute("INSERT OR REPLACE INTO current VALUES(?,?,?)",(src,v,json.dumps(p)))
                decision="adopted"
            else:
                decision="rejected"
            c.execute("INSERT INTO inbox VALUES(?,?,?,?)",(src,v,fp,decision))
            self.record(c,"@exchange",decision,source=src,version=v,fingerprint=fp)
            return decision

    def apply(self,src,rows):
        with self.write() as c:
            active=c.execute("SELECT packet FROM current WHERE src=?",(src,)).fetchone()
            require(active,"no active method")
            return count(rows,json.loads(active[0])["method"])
