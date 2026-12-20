"""Stage 6 reference protocol, not a provisioned external authority.

A separate custodian must protect the checkpoint store against rollback and
unauthorized writes. The reference SQLite backend is synthetic; another local
file is NOT independent production custody. Publish the next logical snapshot
by CAS before committing the local ledger. Ambiguous failure blocks subsequent
operations. Offline recovery creates a NEW stopped ledger; no release path.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

from project_token_ledger import ProjectTokenLedger, Refused, _require, _digest

MAX_RECORDS = 4096
MAX_PAYLOAD = 1024 * 1024
ANCHOR_SCHEMA = 1
LEDGER_SCHEMA = 2
GENESIS = "0" * 64


def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode("utf-8")


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _file(path):
    try:
        st=Path(path).lstat()
    except OSError as exc:
        raise Refused("CHECKPOINT_FILE_MISSING") from exc
    _require(stat.S_ISREG(st.st_mode) and not getattr(st,"st_file_attributes",0)&0x400,
             "CHECKPOINT_FILE_UNSAFE")


def _fresh(path):
    path=Path(path)
    _require(path.parent.is_dir(),"CHECKPOINT_PARENT_MISSING")
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    os.close(fd)


@dataclass(frozen=True)
class Checkpoint:
    seq: int
    previous: str
    payload: bytes
    digest: str


def _record(identity,seq,previous,payload):
    _require(_digest(identity) and type(seq) is int and 0<=seq<MAX_RECORDS and _digest(previous),
             "CHECKPOINT_RECORD_BOUND")
    _require(type(payload) is bytes and 0<len(payload)<=MAX_PAYLOAD,"CHECKPOINT_PAYLOAD_BOUND")
    return Checkpoint(seq,previous,payload,_hash(_canonical([identity,seq,previous,_hash(payload)])))


class ReferenceCheckpointStore:
    """Append-only CAS reference backend under assumed independent custody.
    Missing or malformed storage is never recreated on read/advance.
    """
    def __init__(self,path: Path,identity: str):
        _require(_digest(identity),"CHECKPOINT_IDENTITY_INVALID")
        self.path=Path(path)
        self.identity=identity

    @contextlib.contextmanager
    def _connect(self,write):
        _file(self.path)
        try:
            with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri()+("?mode=rw" if write else "?mode=ro"),
                                                   uri=True,timeout=5)) as db:
                if write:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                else:
                    db.execute("PRAGMA query_only=ON")
                    db.execute("BEGIN")
                yield db
                db.commit()
        except sqlite3.Error as exc:
            raise Refused("CHECKPOINT_UNAVAILABLE") from exc

    def initialize(self,payload):
        first=_record(self.identity,0,GENESIS,payload)
        _fresh(self.path)
        try:
            with contextlib.closing(sqlite3.connect(self.path,timeout=5)) as db:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript("""BEGIN IMMEDIATE;
                    CREATE TABLE authority(id INTEGER PRIMARY KEY CHECK(id=1),identity TEXT NOT NULL);
                    CREATE TABLE checkpoints(seq INTEGER PRIMARY KEY,previous TEXT NOT NULL,payload BLOB NOT NULL,digest TEXT NOT NULL);
                    PRAGMA user_version=1;""")
                db.execute("INSERT INTO authority VALUES(1,?)",(self.identity,))
                db.execute("INSERT INTO checkpoints VALUES(?,?,?,?)",(first.seq,first.previous,first.payload,first.digest))
                db.commit()
        except sqlite3.Error as exc:
            raise Refused("CHECKPOINT_BOOTSTRAP_FAILED") from exc
        _require(self.head()==first,"CHECKPOINT_BOOTSTRAP_READBACK")
        return first

    def _head(self,db):
        _require(db.execute("PRAGMA user_version").fetchone()==(ANCHOR_SCHEMA,) and
                 db.execute("SELECT identity FROM authority WHERE id=1").fetchone()==(self.identity,),
                 "CHECKPOINT_AUTHORITY_MISMATCH")
        count,total=db.execute("SELECT COUNT(*),COALESCE(SUM(length(payload)),0) FROM checkpoints").fetchone()
        _require(0<count<=MAX_RECORDS and total<=128*1024*1024,"CHECKPOINT_HISTORY_BOUND")
        prev=GENESIS
        last=None
        for i,(seq,previous,payload,digest) in enumerate(db.execute(
                "SELECT seq,previous,payload,digest FROM checkpoints ORDER BY seq")):
            _require(seq==i and previous==prev,"CHECKPOINT_CHAIN_GAP")
            last=_record(self.identity,seq,previous,payload)
            _require(last.digest==digest,"CHECKPOINT_CHAIN_DIGEST")
            prev=digest
        return last

    def head(self):
        with self._connect(False) as db:
            return self._head(db)

    def advance(self,expected,payload):
        _require(isinstance(expected,Checkpoint),"CHECKPOINT_EXPECTED_INVALID")
        nxt=_record(self.identity,expected.seq+1,expected.digest,payload)
        with self._connect(True) as db:
            _require(self._head(db)==expected,"CHECKPOINT_CAS_CONFLICT")
            db.execute("INSERT INTO checkpoints VALUES(?,?,?,?)",(nxt.seq,nxt.previous,nxt.payload,nxt.digest))
            _require(self._head(db)==nxt,"CHECKPOINT_ADVANCE_READBACK")
        return nxt


def _logical(db):
    """Exact logical rows AND schema; never hash a live SQLite byte image."""
    schema=[list(row) for row in db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name LIMIT 101")]
    _require(len(schema)<=100,"CHECKPOINT_SCHEMA_BOUND")
    meta=[list(row) for row in db.execute("SELECT id,policy,stopped,highwater FROM meta ORDER BY id")]
    anchor=[list(row) for row in db.execute("SELECT id,identity,seq FROM budget_checkpoint ORDER BY id")]
    attempts=[list(row) for row in db.execute("SELECT jid,lineage,spec,reserve_day,depth,reserved,state,usage,receipt,settled_day FROM attempts ORDER BY jid LIMIT 10001")]
    _require(len(attempts)<=10000,"CHECKPOINT_ATTEMPT_BOUND")
    _require(len(meta)==len(anchor)==1,"CHECKPOINT_META_SHAPE")
    data={"version":db.execute("PRAGMA user_version").fetchone()[0],"schema":schema,
          "meta":meta,"anchor":anchor,"attempts":attempts}
    payload=_canonical(data)
    _require(len(payload)<=MAX_PAYLOAD,"CHECKPOINT_PAYLOAD_BOUND")
    return payload


def _create_checkpoint_table(db,identity,seq):
    db.execute("""CREATE TABLE budget_checkpoint(id INTEGER PRIMARY KEY CHECK(id=1),
               identity TEXT NOT NULL,seq INTEGER NOT NULL CHECK(seq>=0))""")
    db.execute("INSERT INTO budget_checkpoint VALUES(1,?,?)",(identity,seq))
    db.execute("PRAGMA user_version=2")


class AnchoredProjectTokenLedger(ProjectTokenLedger):
    """Uses external CAS under the local SQLite writer lock. No fallback to
    unanchored schema v1 via ordinary opening of this v2 database.
    The anchor must be authoritative and independently custodied in production.
    """
    _schema_version=LEDGER_SCHEMA

    def __init__(self,path: Path,policy: ProjectPolicy,*,anchor):
        super().__init__(path,policy)
        _require(_digest(anchor.identity),"CHECKPOINT_IDENTITY_INVALID")
        if hasattr(anchor,"path"):
            ap=Path(anchor.path)
            _require(self.path.resolve()!=ap.resolve(),"CHECKPOINT_NOT_SEPARATE")
            if self.path.exists() and ap.exists():
                _require(not os.path.samefile(self.path,ap),"CHECKPOINT_NOT_SEPARATE")
        self.anchor=anchor

    @classmethod
    def initialize_empty(cls,path,policy,*,anchor):
        """Explicit SYNTHETIC bootstrap only, not history migration or release."""
        ledger=cls(path,policy,anchor=anchor)
        cls._initialize_database(path,policy.digest,stopped=False,
                  populate=lambda db:_create_checkpoint_table(db,anchor.identity,0))
        payload=ledger._read_payload()
        head=anchor.initialize(payload)
        _require(head.seq==0 and head.payload==payload,"CHECKPOINT_BOOTSTRAP_READBACK")
        return ledger

    @contextlib.contextmanager
    def _transaction(self,now=None):
        _file(self.path)
        with super()._transaction(now) as transaction:
            yield transaction

    def _read_payload(self):
        _file(self.path)
        try:
            with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                return _logical(db)
        except sqlite3.Error as exc:
            raise Refused("LEDGER_UNAVAILABLE") from exc

    def _before_change(self,db):
        head=self.anchor.head()
        row=db.execute("SELECT identity,seq FROM budget_checkpoint WHERE id=1").fetchone()
        _require(row is not None and tuple(row)==(self.anchor.identity,head.seq),"CHECKPOINT_SEQUENCE_MISMATCH")
        _require(_logical(db)==head.payload,"CHECKPOINT_STATE_MISMATCH")
        return head

    def _before_commit(self,db,checkpoint):
        # An unchanged transaction does not consume an external sequence.
        if _logical(db)==checkpoint.payload:
            return
        db.execute("UPDATE budget_checkpoint SET seq=? WHERE id=1",(checkpoint.seq+1,))
        payload=_logical(db)
        nxt=self.anchor.advance(checkpoint,payload)
        _require(nxt==_record(self.anchor.identity,checkpoint.seq+1,checkpoint.digest,payload),
                 "CHECKPOINT_ADVANCE_READBACK")
        # Outer transaction commits ONLY after the external CAS is durable.
        # If the outcome is ambiguous, do not auto-replay or release.

    def inspect_alignment(self):
        """Read-only diagnosis, not permission to spend; races may yield refusal."""
        head=self.anchor.head()
        data=self._read_payload()
        obj=json.loads(data)
        row=obj["anchor"]
        local_seq=row[0][2] if len(row)==1 else None
        state="ALIGNED" if data==head.payload else "BLOCKED_DIVERGENCE"
        return {"state":state,"local_seq":local_seq,"external_seq":head.seq,
                "external_digest":head.digest,"local_payload_sha256":_hash(data)}

    @classmethod
    def recover_stopped(cls,new_path,policy,*,anchor,expected_head_digest):
        """Operator-only offline recovery from authoritative latest snapshot.
        Requires external quiescence/custody decision. Does NOT overwrite old
        DB, accept its state, or authorize a provider. New file is created
        stopped, then CAS-published. Failure leaves a non-admitting file and
        retains evidence; no automatic release of uncertain reservations.
        """
        ledger=cls(new_path,policy,anchor=anchor)
        head=anchor.head()
        _require(_digest(expected_head_digest) and head.digest==expected_head_digest,
                 "CHECKPOINT_RECOVERY_HEAD_CHANGED")
        data=json.loads(head.payload)
        _require(data["version"]==LEDGER_SCHEMA and data["anchor"]==[[1,anchor.identity,head.seq]]
                 and len(data["meta"])==1 and data["meta"][0][:2]==[1,policy.digest],
                 "CHECKPOINT_RECOVERY_IDENTITY")
        _require(head.seq+1<MAX_RECORDS,"CHECKPOINT_RECORD_BOUND")
        def populate(db):
            _create_checkpoint_table(db,anchor.identity,head.seq)
            db.execute("UPDATE meta SET stopped=?,highwater=? WHERE id=1",
                       (data["meta"][0][2],data["meta"][0][3]))
            db.executemany("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?)",data["attempts"])
            _require(_logical(db)==head.payload,"CHECKPOINT_RECOVERY_SNAPSHOT_MISMATCH")
            db.execute("UPDATE meta SET stopped=1 WHERE id=1")
            db.execute("UPDATE budget_checkpoint SET seq=? WHERE id=1",(head.seq+1,))
        cls._initialize_database(new_path,policy.digest,stopped=True,populate=populate)
        payload=ledger._read_payload()
        nxt=anchor.advance(head,payload)
        _require(nxt==_record(anchor.identity,head.seq+1,head.digest,payload),
                 "CHECKPOINT_RECOVERY_READBACK")
        _require(ledger.inspect_alignment()["state"]=="ALIGNED","CHECKPOINT_RECOVERY_DIVERGENCE")
        return ledger
