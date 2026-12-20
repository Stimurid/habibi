"""Read-only Nisaba state and DPAPI-backed local credential intake for the Xiaomi Hub.
Never return credentials to HTTP clients, or include them in hub JSON/logs.
"""
from __future__ import annotations
import base64
import ctypes
import json
import os
import subprocess
import time
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OPS=Path(r"C:\AI\llm\archive-ops")
ARCHIVES={
 "primary":Path(r"C:\Users\<user>\Downloads\ChatGPT_Archive_2026-09-30"),
 "secondary":Path(r"C:\Users\<user>\Downloads\ChatGPT_Archive_account2"),
}
RECEIPTS={
 "primary":[OPS/"last-bearer-incremental-status.json",OPS/"last-incremental-status.json"],
 "secondary":[OPS/"last-bearer-incremental-account2-status.json",OPS/"last-incremental-status-account2.json"],
}
VAULT=OPS/"nisaba-credential-vault"
BROWSER_REFRESH_SCRIPT=Path(r"D:\projects\thoth\repo\scripts\nisaba\nisaba_browser_refresh.ps1")
TASKS={"primary":"ChatGPTIncrementalDaily","secondary":"ChatGPTIncrementalDailyAccount2"}
LABELS={"primary":"Аккаунт A","secondary":"Аккаунт B"}
def _read(path):
 try:return json.loads(path.read_text(encoding="utf-8-sig"))
 except (OSError,ValueError,TypeError):return {}
def _epoch(value):
 if not value:return 0.0
 try:return datetime.fromisoformat(str(value).replace("Z","+00:00")).timestamp()
 except (ValueError,TypeError):return 0.0
def _now():return datetime.now(timezone.utc).isoformat()
def _latest(account):
 candidates=[_read(p) for p in RECEIPTS[account]]
 return max(candidates,key=lambda x:_epoch(x.get("completed_at")),default={})

def _last_healthy_run_at(account: str) -> str | None:
 """A completed provider pass, never a heartbeat or partial discovery stamp.

 Scheduled --no-files passes with run_ok=True count as a healthy *run*,
 not as a complete attachment archive.
 """
 records=[_read(p) for p in RECEIPTS[account]]
 eligible=[r for r in records if r.get("exit_code")==0 and
           (r.get("run_ok") is True or r.get("success") is True)
           and _epoch(r.get("completed_at"))>0]
 if not eligible:return None
 return max(eligible,key=lambda r:_epoch(r["completed_at"]))["completed_at"]
def _safe_meta(account):
 value=_read(VAULT/(account+".meta.json"))
 return {k:value.get(k) for k in ("kind","saved_at","expires_at","validation") if value.get(k) is not None}
def status()->dict[str,Any]:
 now=time.time()
 rows=[]
 for account,label in (("primary","Нисаба · Аккаунт A"),("secondary","Нисаба · Аккаунт B")):
  progress=_read(ARCHIVES[account]/"progress.json")
  receipt=_latest(account)
  verified=_read(ARCHIVES[account]/"reports"/"final_verify.json")
  last_healthy_run_at=_last_healthy_run_at(account)
  meta=_safe_meta(account)
  heartbeat=_epoch(progress.get("heartbeat_at"))
  completed=_epoch(receipt.get("completed_at"))
  success=bool(receipt.get("success")) and receipt.get("exit_code")==0
  is_live=progress.get("status")=="RUNNING" and heartbeat>now-600
  newer_failure=not success and completed>0
  auth=progress.get("auth_status") or "UNKNOWN"
  if is_live:
   state,reason="RUNNING","Идёт проход архива"
  elif receipt.get("run_ok") and receipt.get("archive_state")=="CONVERSATIONS_COMPLETE":
   state,reason="PARTIAL","Диалоги выгружены; вложения в отдельном проходе"
  elif receipt.get("run_ok") and receipt.get("archive_state")=="BACKFILL_PENDING":
   fresh=int(receipt.get("body_refresh_pending") or 0)
   missing=int(receipt.get("body_missing_pending") or 0)
   state,reason="PARTIAL",f"Ожидается довыгрузка: {fresh} расхождений времени, {missing} тел диалогов"
  elif newer_failure and receipt.get("archive_state")=="BLOCKED_RATE_LIMIT":
   state,reason="BLOCKED_RATE_LIMIT","Сервер ограничил запросы (HTTP 429); проход остановлен, следующая попытка по расписанию"
  elif newer_failure:
   state,reason="FAILED","Последний запуск завершился ошибкой"
  elif success and completed>now-36*3600:
   state,reason="COMPLETE","Последний проход завершён"
  elif auth=="BLOCKED_AUTH":
   state,reason="BLOCKED_AUTH","Требуется восстановление авторизации"
  else:
   state,reason="STALE","Нет свежей успешной квитанции"
  if not is_live and progress.get("status")=="BLOCKED_AUTH" and (not success or completed<_epoch(progress.get("last_checkpoint"))):
   state,reason="BLOCKED_AUTH","Архивирование заблокировано"
  # Do not mislabel a WAF challenge as an invalid login.
  if not is_live and progress.get("status")=="BLOCKED_WAF":
   state,reason="BLOCKED_WAF","Cloudflare отклонил API-запрос, но вход не признан неверным"
  elif not is_live and progress.get("project_listing_blocked_waf"):
   state,reason="PARTIAL","Диалоги сохраняются; часть проектов заблокирована Cloudflare"
  # The Chrome account currently lacks a runnable, DPAPI-protected bearer.
  # Legacy token_account2.txt was invalid and is deliberately not a fallback.
  if not is_live and account=="secondary" and not (VAULT/"secondary.dpapi").exists():
   state,reason="NEEDS_TOKEN","Нужен свежий JWT из Chrome; старый токен больше не используется"
  rows.append({
   "account":account,"label":label,"state":state,"reason":reason,
   "auth_status":auth,"auth_reason":progress.get("auth_block_reason"),
   "archive_state":progress.get("status"),"last_run_at":receipt.get("completed_at"),
   "last_healthy_run_at":last_healthy_run_at,
   "pending_count":int(verified.get("pending_count") or 0),
   "last_run_success":success,"run_ok":bool(receipt.get("run_ok")),
   "body_refresh_pending":int(verified.get("body_refresh_pending") or receipt.get("body_refresh_pending") or 0),
   "body_missing_pending":int(verified.get("body_missing_pending") or receipt.get("body_missing_pending") or 0),
   "last_success_at":progress.get("last_success_at"),
   "heartbeat_at":progress.get("heartbeat_at"),"watermark":progress.get("last_remote_watermark"),
   "conversation_json_done":int(progress.get("conversation_json_done") or 0),
   "projects":int(progress.get("projects_discovered") or 0),
   "attachments_partial":progress.get("attachment_discovery_status")=="ATTACHMENT_PASS_PARTIAL",
   "credential":meta,"input_url":"/nisaba?account="+account,
  })
 return {"at":_now(),"accounts":rows}

class _Blob(ctypes.Structure):
 _fields_=[("cbData",wintypes.DWORD),("pbData",ctypes.POINTER(ctypes.c_byte))]
def _encrypt_secret(raw:bytes)->bytes:
 if os.name!="nt":raise RuntimeError("WINDOWS_DPAPI_REQUIRED")
 inp=ctypes.create_string_buffer(raw)
 original=_Blob(len(raw),ctypes.cast(inp,ctypes.POINTER(ctypes.c_byte)))
 output=_Blob()
 if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(original),
          "Nisaba user vault",None,None,None,0,ctypes.byref(output)):
  raise ctypes.WinError()
 try:return ctypes.string_at(output.pbData,output.cbData)
 finally:
  ctypes.windll.kernel32.LocalFree.argtypes=[ctypes.c_void_p]
  ctypes.windll.kernel32.LocalFree(ctypes.cast(output.pbData,ctypes.c_void_p))
def _jwt_claims(value:str)->dict:
 try:
  pieces=value.split(".")
  if len(pieces)!=3:raise ValueError("NOT_A_JWT")
  b=pieces[1]
  return json.loads(base64.urlsafe_b64decode(b+"="*(-len(b)%4)))
 except (ValueError,IndexError,TypeError):raise ValueError("INVALID_JWT")
def save(account:str,payload:str,part1:str="")->dict:
 if account not in ARCHIVES:raise ValueError("UNKNOWN_ACCOUNT")
 if not isinstance(payload,str) or len(payload)>80000 or len(payload.strip())<30:
  raise ValueError("EMPTY_OR_OVERSIZE_INPUT")
 raw=payload.strip()
 kind="";expires=0
 if raw.startswith("{"):
  try:obj=json.loads(raw)
  except ValueError:raise ValueError("INVALID_SESSION_JSON")
  browser_email=str((obj.get("user") or {}).get("email") or "").lower()
  raw=str(obj.get("accessToken") or "")
  if len(raw)<100:raise ValueError("SESSION_HAS_NO_ACCESS_TOKEN")
  if account=="primary" and browser_email!="owner@example.com":
   raise ValueError("WRONG_PRIMARY_ACCOUNT")
  if account=="secondary" and (not browser_email or browser_email=="owner@example.com"):
   raise ValueError("WRONG_SECONDARY_ACCOUNT")
 if part1.strip():
  raw=raw+"|||"+part1.strip()
 if "|||" in raw:
  a,b=raw.split("|||",1)
  if not a.startswith("eyJhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0") or (a+b).count(".")!=4:
   raise ValueError("COOKIE_PARTS_NOT_VALID")
  kind="SPLIT_COOKIE_UNVERIFIED"
 elif raw.count(".")==4 and raw.startswith("eyJhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0"):
  kind="SESSION_JWE_UNVERIFIED"
 else:
  claims=_jwt_claims(raw)
  email=str((claims.get("https://api.openai.com/profile") or {}).get("email") or "").lower()
  if account=="primary" and email!="owner@example.com":raise ValueError("WRONG_PRIMARY_ACCOUNT")
  if account=="secondary" and (not email or email=="owner@example.com"):
   raise ValueError("WRONG_SECONDARY_ACCOUNT")
  expires=int(claims.get("exp") or 0)
  if expires<time.time()+300:raise ValueError("EXPIRED_ACCESS_TOKEN")
  kind="BEARER_JWT"
 VAULT.mkdir(parents=True,exist_ok=True)
 binary=_encrypt_secret(raw.encode("utf-8"))
 temp=VAULT/(account+".dpapi.tmp")
 target=VAULT/(account+".dpapi")
 temp.write_bytes(binary)
 os.replace(temp,target)
 meta={"saved_at":_now(),"kind":kind,
       "expires_at":datetime.fromtimestamp(expires,timezone.utc).isoformat() if expires else None,
       "validation":"NOT_YET_PROBED","schema":"NISABA_VAULT_META_V1"}
 target_meta=VAULT/(account+".meta.json")
 scratch=VAULT/(account+".meta.json.tmp")
 scratch.write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding="utf-8")
 os.replace(scratch,target_meta)
 return {"stored":True,"account":account,"kind":kind,
         "verified":False,"expires_at":meta["expires_at"],
         "note":"Stored locally with Windows DPAPI; server access not yet tested"}
def _decrypt_secret(encrypted:bytes)->bytes:
 """Only local same-Windows-user runners may call this; never export it via HTTP."""
 if os.name!="nt":raise RuntimeError("WINDOWS_DPAPI_REQUIRED")
 inp=ctypes.create_string_buffer(encrypted)
 original=_Blob(len(encrypted),ctypes.cast(inp,ctypes.POINTER(ctypes.c_byte)))
 output=_Blob()
 if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(original),
          None,None,None,None,0,ctypes.byref(output)):
  raise ctypes.WinError()
 try:return ctypes.string_at(output.pbData,output.cbData)
 finally:
  ctypes.windll.kernel32.LocalFree.argtypes=[ctypes.c_void_p]
  ctypes.windll.kernel32.LocalFree(ctypes.cast(output.pbData,ctypes.c_void_p))
def load_secret(account:str)->str:
 if account not in ARCHIVES:raise ValueError("UNKNOWN_ACCOUNT")
 return _decrypt_secret((VAULT/(account+".dpapi")).read_bytes()).decode("utf-8")

def _run_local(args:list[str],timeout:int)->subprocess.CompletedProcess[str]:
 kwargs:dict[str,Any]={
  "capture_output":True,"text":True,"encoding":"utf-8","errors":"replace",
  "timeout":timeout,"check":False,
 }
 if os.name=="nt":
  kwargs["creationflags"]=getattr(subprocess,"CREATE_NO_WINDOW",0)
 return subprocess.run(args,**kwargs)

def _refresh_record(stdout:str,account:str)->dict[str,Any]:
 record={}
 for line in (stdout or "").splitlines():
  try:value=json.loads(line.lstrip("\ufeff"))
  except (ValueError,TypeError):continue
  if (isinstance(value,dict) and value.get("account")==LABELS[account]
      and "success" in value and value.get("completed_at")):
   record=value
 return record

def recover_from_browser(account:str)->dict[str,Any]:
 """Acquire the selected account from its existing browser profile, then run it.

 The browser helper transports session JSON directly to the DPAPI importer over
 stdin.  This process sees only the helper's safe receipt and never the token.
 """
 if account not in ARCHIVES:raise ValueError("UNKNOWN_ACCOUNT")
 if not BROWSER_REFRESH_SCRIPT.is_file():
  return {"stored":False,"started":False,"account":account,
          "reason":"BROWSER_REFRESH_HELPER_MISSING"}
 try:
  refreshed=_run_local([
   "powershell.exe","-NoProfile","-STA","-ExecutionPolicy","Bypass",
   "-File",str(BROWSER_REFRESH_SCRIPT),"-Account",account,"-Force",
   "-WaitSeconds","5","-SessionWaitSeconds","25",
  ],timeout=45)
 except subprocess.TimeoutExpired:
  return {"stored":False,"started":False,"account":account,
          "reason":"BROWSER_REFRESH_TIMEOUT"}
 record=_refresh_record(refreshed.stdout,account)
 if refreshed.returncode!=0 or not record.get("success"):
  return {"stored":False,"started":False,"account":account,
          "browser_open":record.get("reason")=="SESSION_PAGE_NOT_ACCESSIBLE",
          "reason":record.get("reason") or "BROWSER_REFRESH_FAILED"}
 try:
  started=_run_local(["schtasks.exe","/Run","/TN",TASKS[account]],timeout=15)
 except subprocess.TimeoutExpired:
  return {"stored":True,"started":False,"account":account,
          "reason":"SCHEDULER_START_TIMEOUT"}
 return {"stored":True,"started":started.returncode==0,"account":account,
         "reason":None if started.returncode==0 else "SCHEDULER_START_FAILED",
         "credential_kind":record.get("action")}
