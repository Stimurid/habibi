"""Mint-only, owner-granted, one-person Telegram invitation handoff.

No secrets or invitation codes appear on stdout, stderr, arguments or Hub receipts.
Writes one private 0600 owner file with a one-time 60-minute URL; does not contact
participant, change research plan or graph, or require AORUS during interview.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

ACCOUNT = "guest_savelyeva"
ANCHOR = "C2-ORG-SAS"
GRANT = "owner-conversation-2026-11-26:guest-invite-only"
BOT = "sas_agros_bot"

def main():
    required = ("SAS2_GUEST_INVITE_GRANT","SAS2_AUTH_FILE","SAS2_USERS_FILE",
                "SAS2_PROJECTB_MINT_ENDPOINT","SAS2_PROJECTB_MINT_CONTROL_KEY",
                "SAS2_TELEGRAM_INVITATIONS_ENABLED","SAS2_TELEGRAM_BOT_USERNAME",
                "SAS2_GUEST_PROVISION_RECEIPT","SAS2_GUEST_RESEARCH_DB",
                "SAS2_GUEST_INVITE_FILE")
    if any(not os.environ.get(k) for k in required):
        raise RuntimeError("MISSING_EXPLICIT_RUNTIME_CONFIG")
    if os.environ["SAS2_GUEST_INVITE_GRANT"] != GRANT:
        raise PermissionError("MISSING_EXACT_OWNER_GRANT")
    from sas_knowledge import identity, projectb_study
    from sas_knowledge.projectb_mint_control import _invoke
    name = identity._legacy_username()
    if not isinstance(name,str) or not identity.USERNAME.fullmatch(name) or name==ACCOUNT:
        raise PermissionError("OWNER_NOT_IDENTIFIED")
    owner=identity.Identity(name,"owner","original-basic")
    if not owner.can("study_manage"):
        raise PermissionError("OWNER_PERMISSION_MISSING")
    user=identity.load_users().get(ACCOUNT)
    if not isinstance(user,dict) or user.get("role")!="participant":
        raise RuntimeError("ACCOUNT_NOT_PROVISIONED")
    receipt_path=Path(os.environ["SAS2_GUEST_PROVISION_RECEIPT"])
    receipt=json.loads(receipt_path.read_text(encoding="utf-8"))
    if (receipt.get("account")!=ACCOUNT or receipt.get("state")!="PROVISIONED"
            or receipt.get("anchor")!=ANCHOR or receipt.get("invitation_issued") is not False):
        raise RuntimeError("PROVISION_RECEIPT_INCONSISTENT")
    db=Path(os.environ["SAS2_GUEST_RESEARCH_DB"])
    if not db.is_file():
        raise RuntimeError("RESEARCH_DB_MISSING")
    with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=6) as conn:
        rows=conn.execute("SELECT plan FROM interview_assignments WHERE username=? AND assigned_by=?",
                          (ACCOUNT,name)).fetchall()
    if len(rows)!=1:
        raise RuntimeError("ASSIGNMENT_NOT_UNIQUE")
    plan=json.loads(rows[0][0])
    digest=hashlib.sha256(json.dumps(plan.get("source_refs",[]),ensure_ascii=False,
                                     sort_keys=True,separators=(",",":")).encode("utf-8")).hexdigest()
    if (plan.get("project_id")!="PALLADA_SAS" or plan.get("node_ref")!=ANCHOR
        or plan.get("c2_head")!=receipt.get("c2_head")
        or plan.get("corpus_revision")!=receipt.get("corpus_revision")
        or digest!=receipt.get("source_refs_sha256")):
        raise RuntimeError("STUDY_PIN_MISMATCH")
    if projectb_study.telegram_invitation_username()!=BOT:
        raise RuntimeError("INVITATION_GATE_DISABLED")
    check=subprocess.run(["systemctl","--user","is-active","--quiet","pallada-sas-agros-bot.service"],
                         capture_output=True,timeout=7)
    if check.returncode!=0:
        raise RuntimeError("TELEGRAM_POLLER_NOT_RUNNING")
    http, rows=_invoke("POST","study-telegram-status",owner,{})
    if http!=200 or not isinstance(rows,list):
        raise RuntimeError("TELEGRAM_STATUS_UNAVAILABLE")
    matches=[r for r in rows if isinstance(r,dict) and r.get("username")==ACCOUNT]
    if len(matches)!=1 or matches[0].get("telegram")!="UNBOUND":
        raise RuntimeError("INVITATION_NOT_UNBOUND")
    store=Path(os.environ["SAS2_GUEST_INVITE_FILE"])
    if not store.parent.is_dir() or store.exists() or store.is_symlink():
        raise RuntimeError("PRIVATE_INVITE_FILE_UNSAFE_OR_ALREADY_EXISTS")
    if os.name=="posix":
        pst=store.parent.stat()
        if pst.st_uid!=os.geteuid() or pst.st_mode & 0o007:
            raise RuntimeError("PRIVATE_INVITE_DIR_UNSAFE")
    fd=os.open(store,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        json.dump({"state":"PREPARING","account":ACCOUNT},f)
        f.flush();os.fsync(f.fileno())
    # The code is returned only by the native HMAC-authenticated bridge over localhost/tailnet.
    # On uncertain HTTP failure leave PREPARING file and refuse reissue.
    http,res=_invoke("POST","study-telegram-invite",owner,{"username":ACCOUNT,"ttl_minutes":60})
    if http!=200 or not isinstance(res,dict):
        raise RuntimeError("INVITE_ISSUANCE_UNKNOWN")
    code=res.get("code","")
    if (not isinstance(code,str) or not re.fullmatch(r"PAL-[A-Z2-9]{5}-[A-Z2-9]{5}",code)
        or res.get("username")!=ACCOUNT or res.get("status")!="INVITE_ISSUED_NOT_CONTACTED"
        or res.get("single_use") is not True or res.get("ttl_minutes")!=60):
        raise RuntimeError("INVALID_INVITATION_RESPONSE")
    url="https://t.me/"+BOT+"?start="+code
    tmp=store.with_suffix(store.suffix+".tmp")
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump({"state":"READY","account":ACCOUNT,"bot":BOT,
                       "url":url,"expires_at":res.get("expires_at"),
                       "single_use":True},f,ensure_ascii=False)
            f.flush();os.fsync(f.fileno())
        os.replace(tmp,store)
    finally:
        if tmp.exists():tmp.unlink()
    print(json.dumps({"state":"INVITATION_PRIVATE_READY","account":ACCOUNT,
                      "expires_at":res.get("expires_at"),
                      "single_use":True,"ttl_minutes":60},sort_keys=True))
    return 0

if __name__=="__main__":
    try:
        if len(sys.argv)!=1:
            raise RuntimeError("ARGS_NOT_ACCEPTED")
        sys.exit(main())
    except BaseException as err:
        # Neither exception text nor private URLs reach Hub logs.
        print("INVITATION_HOLD "+type(err).__name__,file=sys.stderr)
        sys.exit(2)
