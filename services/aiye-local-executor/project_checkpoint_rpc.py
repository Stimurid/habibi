"""Narrow remote checkpoint protocol. No provisioning or release authority.

A custodian installs the server separately from the Hub, with a dedicated
restricted SSH identity and a fixed forced command. The Hub must not have
shell, filesystem, reset or bootstrap access through that identity. This
module does not install that custody boundary or prove its existence.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import stat
import json
import re
import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path

from project_budget_checkpoint import Checkpoint, ReferenceCheckpointStore, _canonical, _record, MAX_PAYLOAD, MAX_RECORDS
from project_token_ledger import Refused, _require, _digest

PROTOCOL="hub.checkpoint.rpc.v1"
MAX_WIRE=2*1024*1024
NONCE=re.compile(r"[0-9a-f]{32}")


def _parse(raw):
    _require(type(raw) is bytes and 0<len(raw)<=MAX_WIRE,"CHECKPOINT_RPC_SIZE")
    def unique(pairs):
        out={}
        for k,v in pairs:
            _require(k not in out,"CHECKPOINT_RPC_DUPLICATE_KEY")
            out[k]=v
        return out
    try:
        obj=json.loads(raw.decode("utf-8"),object_pairs_hook=unique,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError("constant")))
    except (UnicodeError,ValueError,RecursionError) as exc:
        raise Refused("CHECKPOINT_RPC_JSON") from exc
    _require(isinstance(obj,dict),"CHECKPOINT_RPC_SHAPE")
    return obj


def _wire(obj):
    raw=_canonical(obj)
    _require(len(raw)<=MAX_WIRE,"CHECKPOINT_RPC_SIZE")
    return raw


def _encode(payload):
    _require(type(payload) is bytes and 0<len(payload)<=MAX_PAYLOAD,"CHECKPOINT_PAYLOAD_BOUND")
    return base64.b64encode(payload).decode("ascii")


def _decode(value):
    _require(isinstance(value,str) and 0<len(value)<=4*((MAX_PAYLOAD+2)//3),"CHECKPOINT_PAYLOAD_BOUND")
    try:
        raw=base64.b64decode(value,validate=True)
    except (ValueError,binascii.Error) as exc:
        raise Refused("CHECKPOINT_RPC_BASE64") from exc
    _require(_encode(raw)==value,"CHECKPOINT_RPC_NONCANONICAL_BASE64")
    return raw


def _pack(record):
    return {"seq":record.seq,"previous":record.previous,"digest":record.digest,
            "payload":_encode(record.payload)}


def _unpack(identity,obj):
    _require(isinstance(obj,dict) and set(obj)=={"seq","previous","digest","payload"},
             "CHECKPOINT_RPC_RECORD_SHAPE")
    record=_record(identity,obj["seq"],obj["previous"],_decode(obj["payload"]))
    _require(record.digest==obj["digest"],"CHECKPOINT_RPC_RECORD_DIGEST")
    return record


def _snapshot(identity,seq,raw):
    from datetime import datetime, date
    from project_token_ledger import _job, _integer
    obj=_parse(raw)
    _require(_canonical(obj)==raw and set(obj)=={"version","schema","meta","anchor","attempts"},
             "CHECKPOINT_SNAPSHOT_SHAPE")
    _require(obj["version"]==2 and obj["anchor"]==[[1,identity,seq]],"CHECKPOINT_SNAPSHOT_IDENTITY")
    meta=obj["meta"]
    _require(isinstance(meta,list) and len(meta)==1 and isinstance(meta[0],list) and len(meta[0])==4,
             "CHECKPOINT_SNAPSHOT_META")
    ident,policy,stop,clock=meta[0]
    _require(ident==1 and _digest(policy) and type(stop) is int and stop in (0,1) and isinstance(clock,str),
             "CHECKPOINT_SNAPSHOT_META")
    def valid_clock(v):
        if v=="":
            return True
        try:
            t=datetime.fromisoformat(v)
            return t.utcoffset() is not None and t.utcoffset().total_seconds()==0 and t.isoformat(timespec="microseconds")==v
        except (ValueError,TypeError):
            return False
    def valid_day(v):
        try:return isinstance(v,str) and date.fromisoformat(v).isoformat()==v
        except ValueError:return False
    _require(valid_clock(clock),"CHECKPOINT_SNAPSHOT_CLOCK")
    _require(isinstance(obj["schema"],list) and len(obj["schema"])<=100,"CHECKPOINT_SNAPSHOT_SCHEMA")
    attempts=obj["attempts"]
    _require(isinstance(attempts,list) and len(attempts)<=10000,"CHECKPOINT_SNAPSHOT_ATTEMPTS")
    rows={}
    receipts=set()
    for row in attempts:
        _require(isinstance(row,list) and len(row)==10,"CHECKPOINT_SNAPSHOT_ROW")
        jid,lineage,spec,day,depth,amount,state,usage,receipt,settled=row
        _require(_job(jid) and _job(lineage) and _digest(spec) and valid_day(day) and
                 _integer(depth,64) and _integer(amount,minimum=1),"CHECKPOINT_SNAPSHOT_ROW")
        _require(jid not in rows,"CHECKPOINT_SNAPSHOT_DUPLICATE")
        if state in ("RESERVED","CLAIMED","CANCELLED"):
            _require(usage is receipt is settled is None,"CHECKPOINT_SNAPSHOT_UNSETTLED")
        elif state in ("SETTLED","UNKNOWN"):
            _require(_digest(receipt) and receipt not in receipts and valid_day(settled) and settled>=day,
                     "CHECKPOINT_SNAPSHOT_RECEIPT")
            _require((_integer(usage) if state=="SETTLED" else usage is None),"CHECKPOINT_SNAPSHOT_USAGE")
            _require(stop==1 or (state=="SETTLED" and usage<=amount),"CHECKPOINT_SNAPSHOT_UNSAFE_STOP")
            receipts.add(receipt)
        else:
            raise Refused("CHECKPOINT_SNAPSHOT_STATE")
        rows[jid]=row
    _require(list(rows)==sorted(rows),"CHECKPOINT_SNAPSHOT_ROW_ORDER")
    return obj,rows


def validate_successor(identity,head,payload):
    """Preserve already recorded obligations even against a reset-like request.

    This is a monotone evidence check, not an independent budget admission
    engine: actual owner policy, route limit and receipt authority still need
    separate verification. A custodian must protect the store itself.
    """
    before,old=_snapshot(identity,head.seq,head.payload)
    after,new=_snapshot(identity,head.seq+1,payload)
    bm,am=before["meta"][0],after["meta"][0]
    _require(before["schema"]==after["schema"] and bm[:2]==am[:2],"CHECKPOINT_POLICY_OR_SCHEMA_CHANGED")
    _require(am[2]>=bm[2] and am[3]>=bm[3],"CHECKPOINT_STOP_OR_CLOCK_ROLLBACK")
    _require(old.keys()<=new.keys(),"CHECKPOINT_ATTEMPT_REMOVAL")
    changed=0
    for jid,row in new.items():
        if jid not in old:
            _require(row[6]=="RESERVED" and bm[2]==am[2]==0,"CHECKPOINT_BAD_NEW_ATTEMPT")
            changed+=1
            continue
        prior=old[jid]
        if row==prior:
            continue
        changed+=1
        _require(row[:6]==prior[:6],"CHECKPOINT_ATTEMPT_IDENTITY_CHANGED")
        allowed={"RESERVED":{"CLAIMED","CANCELLED"},"CLAIMED":{"SETTLED","UNKNOWN"}}
        _require(row[6] in allowed.get(prior[6],set()),"CHECKPOINT_ILLEGAL_TRANSITION")
        if row[6]=="CLAIMED":
            _require(bm[2]==am[2]==0,"CHECKPOINT_CLAIM_WHILE_STOPPED")
    _require(changed<=1,"CHECKPOINT_MULTIPLE_ATTEMPTS_CHANGED")


def handle_request(store,raw):
    """One request to one fixed authority; no arbitrary paths or commands.

    Transport authenticates client/server. Repeated CAS of an old head refuses.
    Malformed input raises, with no output derived from paths or secret data.
    """
    req=_parse(raw)
    common={"schema","identity","nonce","op"}
    _require(req.get("schema")==PROTOCOL and req.get("identity")==store.identity,
             "CHECKPOINT_RPC_AUTHORITY")
    nonce=req.get("nonce")
    _require(isinstance(nonce,str) and NONCE.fullmatch(nonce) is not None,"CHECKPOINT_RPC_NONCE")
    op=req.get("op")
    _require(op in ("HEAD","CAS"),"CHECKPOINT_RPC_OPERATION")
    _require(set(req)==(common if op=="HEAD" else common|{"expected_seq","expected_digest","payload"}),
             "CHECKPOINT_RPC_FIELDS")
    # Only the explicit fixed store can be read or advanced.
    if op=="HEAD":
        record=store.head()
        _snapshot(store.identity,record.seq,record.payload)
    else:
        seq=req["expected_seq"]
        digest=req["expected_digest"]
        _require(type(seq) is int and 0<=seq<MAX_RECORDS and _digest(digest),"CHECKPOINT_RPC_EXPECTED")
        payload=_decode(req["payload"])
        head=store.head()
        _require((head.seq,head.digest)==(seq,digest),"CHECKPOINT_CAS_CONFLICT")
        validate_successor(store.identity,head,payload)
        record=store.advance(head,payload)
        _require(record==_record(store.identity,seq+1,digest,payload),"CHECKPOINT_RPC_ADVANCE_READBACK")
    return _wire({"schema":PROTOCOL,"identity":store.identity,"nonce":nonce,
                  "op":op,"record":_pack(record)})


def serve_one(store,stdin,stdout):
    """Fixed-command stdio server; EOF-delimited request, one bounded reply.

    There is no initialize/reset/delete/list-files operation. Custodian owns
    store path and identity outside the client request. Transport closes stdin.
    """
    raw=stdin.read(MAX_WIRE+1)
    reply=handle_request(store,raw)
    stdout.write(reply)
    stdout.flush()


class RemoteCheckpointClient:
    """Reference client for an authenticated request/response transport.

    Production may use only an administrator-custodied pinned transport.
    No auto retry; lost/ambiguous acknowledgement is surfaced. A stale head
    response cannot make a failed CAS succeed under a trusted server.
    """
    def __init__(self,identity,transport):
        _require(_digest(identity) and callable(transport),"CHECKPOINT_RPC_IDENTITY")
        self.identity=identity
        self.transport=transport

    def initialize(self,payload):
        raise Refused("CHECKPOINT_REMOTE_BOOTSTRAP_REQUIRED")

    def _call(self,op,**fields):
        nonce=secrets.token_hex(16)
        req={"schema":PROTOCOL,"identity":self.identity,"nonce":nonce,"op":op,**fields}
        try:
            response=self.transport(_wire(req))
        except (OSError,subprocess.SubprocessError) as exc:
            raise Refused("CHECKPOINT_REMOTE_UNAVAILABLE") from exc
        d=_parse(response)
        _require(set(d)=={"schema","identity","nonce","op","record"} and
                 all(d.get(k)==req[k] for k in ("schema","identity","nonce","op")),
                 "CHECKPOINT_RPC_RESPONSE_BINDING")
        return _unpack(self.identity,d["record"])

    def head(self):
        return self._call("HEAD")

    def advance(self,expected,payload):
        _require(isinstance(expected,Checkpoint) and
                 expected==_record(self.identity,expected.seq,expected.previous,expected.payload),
                 "CHECKPOINT_RPC_EXPECTED")
        nxt=_record(self.identity,expected.seq+1,expected.digest,payload)
        got=self._call("CAS",expected_seq=expected.seq,expected_digest=expected.digest,payload=_encode(payload))
        _require(got==nxt,"CHECKPOINT_RPC_ADVANCE_READBACK")
        return got


@dataclass(frozen=True)
class PinnedSshTransport:
    """Configuration supplied only by trusted administrator, not a job spec.

    Uses pre-provisioned dedicated identity and known-hosts files. No key
    creation, reading, trust-on-first-use, generic remote shell, multiplexing,
    forwarding or fallback. The SSH server MUST restrict this identity to the
    fixed checkpoint command and independently protected custody; client
    options alone cannot prove that deployment contract.
    """
    executable: Path
    host: str
    port: int
    user: str
    known_hosts: Path
    identity_file: Path
    known_hosts_sha256: str
    timeout_s: int=15

    def __post_init__(self):
        _require(isinstance(self.host,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}",self.host) is not None,
                 "CHECKPOINT_SSH_HOST")
        _require(isinstance(self.user,str) and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}",self.user) is not None,
                 "CHECKPOINT_SSH_USER")
        _require(type(self.port) is int and 1<=self.port<=65535 and
                 type(self.timeout_s) is int and 1<=self.timeout_s<=60,"CHECKPOINT_SSH_BOUNDS")
        _require(_digest(self.known_hosts_sha256),"CHECKPOINT_SSH_HOST_PIN")
        for path in (self.executable,self.known_hosts,self.identity_file):
            # Deployment paths are explicit and cannot contain SSH config
            # expansion or quoting characters; no caller-defined options.
            _require(isinstance(path,Path) and path.is_absolute() and
                     not re.search(r'''[\s%$"'\x00-\x1f]''',str(path)),
                     "CHECKPOINT_SSH_PATH")

    def argv(self):
        return [str(self.executable),"-F","none","-T",
                "-oBatchMode=yes","-oStrictHostKeyChecking=yes",
                "-oUserKnownHostsFile="+self.known_hosts.as_posix(),
                "-oGlobalKnownHostsFile=none","-oUpdateHostKeys=no",
                "-oVerifyHostKeyDNS=no","-oClearAllForwardings=yes",
                "-oForwardAgent=no","-oForwardX11=no","-oRequestTTY=no",
                "-oPermitLocalCommand=no","-oProxyCommand=none","-oProxyJump=none",
                "-oCanonicalizeHostname=no","-oControlMaster=no","-oControlPath=none",
                "-oConnectionAttempts=1","-oConnectTimeout=5","-oIdentitiesOnly=yes",
                "-oIdentityAgent=none","-oIdentityFile=none","-oPasswordAuthentication=no",
                "-oKbdInteractiveAuthentication=no","-oPreferredAuthentications=publickey",
                "-i",str(self.identity_file),"-p",str(self.port),
                "-l",self.user,"--",self.host,"vazuf-checkpoint-rpc-v1"]

    def __call__(self,raw):
        _require(type(raw) is bytes and 0<len(raw)<=MAX_WIRE,"CHECKPOINT_RPC_SIZE")
        # Do not fall back to ambient user keys if the dedicated identity is
        # absent. OpenSSH IdentityFile=none additionally disables default
        # identities if the file disappears between preflight and execution.
        for path in (self.executable,self.known_hosts,self.identity_file):
            try: st=path.lstat()
            except OSError as exc: raise Refused("CHECKPOINT_SSH_FILE_MISSING") from exc
            _require(stat.S_ISREG(st.st_mode) and not getattr(st,"st_file_attributes",0)&0x400 and
                     st.st_size>0,"CHECKPOINT_SSH_FILE_UNSAFE")
        _require(self.known_hosts.stat().st_size<=65536,"CHECKPOINT_SSH_HOST_PIN")
        with self.known_hosts.open("rb") as f:
            known=f.read(65537)
        _require(len(known)<=65536 and hashlib.sha256(known).hexdigest()==self.known_hosts_sha256,
                 "CHECKPOINT_SSH_HOST_PIN")
        return _bounded_process(self.argv(),raw,self.timeout_s)


def _bounded_process(argv,raw,timeout):
    """Bound both outputs and wall time, including a stalled or noisy peer.
    Only a fixed trusted executable/argv may be supplied by the adapter.
    Refuse on any error; never automatically retry a possible committed CAS.
    """
    import threading
    buffers={}
    failed=threading.Event()
    try:
        with subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              shell=False) as proc:
            def kill():
                failed.set()
                try:proc.kill()
                except OSError:pass
            def read(name,pipe,limit):
                try:
                    data=pipe.read(limit+1)
                    if len(data)>limit:
                        kill()
                    else:
                        buffers[name]=data
                except OSError:
                    kill()
            def write():
                try:
                    proc.stdin.write(raw)
                    proc.stdin.close()
                except OSError:
                    kill()
            threads=[threading.Thread(target=read,args=("out",proc.stdout,MAX_WIRE),daemon=True),
                     threading.Thread(target=read,args=("err",proc.stderr,8192),daemon=True),
                     threading.Thread(target=write,daemon=True)]
            for t in threads:t.start()
            try:proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:kill()
            for t in threads:t.join(timeout=2)
            if any(t.is_alive() for t in threads):kill()
            _require(not failed.is_set() and proc.poll()==0 and "out" in buffers and "err" in buffers,
                     "CHECKPOINT_REMOTE_UNAVAILABLE")
            _require(bool(buffers["out"]),"CHECKPOINT_REMOTE_EMPTY")
            return buffers["out"]
    except (OSError,subprocess.SubprocessError) as exc:
        raise Refused("CHECKPOINT_REMOTE_UNAVAILABLE") from exc


def main(argv=None):
    """Custodian-side invocation by a fixed, administrator-installed command.
    Args set by that command, NOT by SSH_ORIGINAL_COMMAND or request JSON.
    A separate trusted bootstrap is required; RPC cannot create the store.
    """
    import argparse
    import sys
    parser=argparse.ArgumentParser(description="Read/advance one pre-provisioned checkpoint authority")
    parser.add_argument("--store",type=Path,required=True)
    parser.add_argument("--identity",required=True)
    args=parser.parse_args(argv)
    try:
        serve_one(ReferenceCheckpointStore(args.store,args.identity),sys.stdin.buffer,sys.stdout.buffer)
    except (Refused,OSError,ValueError):
        # No source data, arbitrary paths, stack traces or secrets to client.
        print("CHECKPOINT_RPC_REFUSED",file=sys.stderr)
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
