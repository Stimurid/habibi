"""Hub-native Avito MCP operations backed by AORUS browser and SQLite."""
from __future__ import annotations
import json
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

STACK = Path(r"C:\Users\<user>\avito-mcp-stack")
PY = STACK / ".venv-monitor" / "Scripts" / "python.exe"
GATEWAY = STACK / "avito_gateway.py"
JOBS = Path(r"C:\AI\llm\aiye-executor") / "avito-orders"
TICKET = re.compile(r"^[A-Z][A-Z0-9]+(?:-[A-Z0-9]+)+-[0-9]{3,4}$")

def _utc():
    return datetime.now(timezone.utc).isoformat()

def _save(path: Path, obj: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)

def avito_order(query: str, *, max_price_rub: int | None = None, limit: int = 20,
                only_new: bool = False, ticket: str = "AVITO-SEARCH-001",
                requester: str = "HUB") -> dict:
    if not isinstance(query, str) or not query.strip() or len(query) > 300:
        return {"ok":False, "error":"invalid_search_query"}
    if max_price_rub is not None and (type(max_price_rub) is not int or max_price_rub < 0):
        return {"ok":False, "error":"invalid_max_price"}
    if type(limit) is not int or not 1 <= limit <= 50:
        return {"ok":False, "error":"invalid_limit"}
    if not TICKET.fullmatch(ticket):
        return {"ok":False, "error":"invalid_ticket"}
    job_id = "av-" + uuid.uuid4().hex[:12]
    folder = JOBS / job_id
    spec = {"job_id":job_id, "ticket":ticket, "query":query, "max_price_rub":max_price_rub,
            "only_new":only_new, "limit":limit, "requester":requester, "created_at":_utc(),
            "origin":"AIYE-HUB", "service_entity":"entity.service.avito-mcp.aorustim"}
    _save(folder/"spec.json", spec)
    _save(folder/"status.json", {"job_id":job_id,"state":"RUNNING","started_at":_utc()})
    command=[str(PY),str(GATEWAY),"watch" if only_new else "search",query,"--limit",str(limit)]
    if max_price_rub is not None:
        command += ["--max-price-rub",str(max_price_rub)]
    try:
        proc=subprocess.run(command, capture_output=True, timeout=115,
                            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        data=json.loads(proc.stdout.decode("utf-8-sig"))
        if proc.returncode != 0 or data.get("status")!="ok":
            raise RuntimeError(str(data.get("message") or data.get("status") or "backend_error")[:200])
        _save(folder/"receipt.json",data)
        _save(folder/"status.json", {"job_id":job_id, "state":"SUCCEEDED", "finished_at":_utc(),
             "eligible_count":data["eligible_count"],"new_count":data["new_count"]})
        return {"ok":True,"job_id":job_id,"ticket":ticket,"state":"SUCCEEDED",
                "result":data}
    except (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError) as exc:
        reason=type(exc).__name__ + ": " + str(exc)[:220]
        _save(folder/"status.json",{"job_id":job_id,"state":"FAILED","finished_at":_utc(),"error":reason})
        return {"ok":False,"job_id":job_id,"ticket":ticket,"state":"FAILED","error":reason}

def avito_order_status(job_id: str) -> dict:
    if not re.fullmatch(r"av-[0-9a-f]{12}",job_id):
        return {"ok":False,"error":"invalid_job_id"}
    folder=JOBS/job_id
    if not (folder/"status.json").exists():
        return {"ok":False,"error":"unknown_job_id"}
    status=json.loads((folder/"status.json").read_text(encoding="utf-8"))
    receipt=(folder/"receipt.json")
    return {"ok":True,"job_id":job_id,"status":status,
            "result":json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else None}

# Durable Avito messenger operations. Each operation uses the same outbox across Hub processes.
def _messenger_call(action: str, arguments: dict | None = None, timeout: int = 85) -> dict:
    worker = STACK / "avito_messenger.py"
    try:
        p = subprocess.run(
            [str(PY), str(worker)],
            input=json.dumps({"action":action, "args":arguments or {}}, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        response=json.loads(p.stdout.decode("utf-8-sig"))
        if not response.get("ok"):
            return {"ok":False,"error":response.get("error"),"message":response.get("message")}
        return {"ok":True,"result":response["result"]}
    except subprocess.TimeoutExpired:
        return {"ok":False,"error":"worker_timeout","message":"For send, inspect outbox; never retry an unknown send automatically"}
    except (OSError,ValueError,UnicodeError) as e:
        return {"ok":False,"error":type(e).__name__,"message":str(e)[:180]}

def avito_chats(limit: int = 30) -> dict:
    result=_messenger_call("chats")
    if result.get("ok") and isinstance(result.get("result"),dict):
        rows=result["result"].get("chats")
        if isinstance(rows,list):result["result"]["chats"]=rows[:max(1,min(int(limit),100))]
    return result

def avito_messages(chat_id: str, limit: int = 40) -> dict:
    return _messenger_call("messages",{"chat_id":chat_id,"limit":limit})

def avito_open_conversation(listing_url: str) -> dict:
    return _messenger_call("open",{"listing_url":listing_url})

def avito_prepare_message(text: str, chat_id: str = "", listing_url: str = "",
                          purpose: str = "inquiry", campaign: str = "default",
                          max_price_rub: int | None = None) -> dict:
    return _messenger_call("prepare",{"text":text,"chat_id":chat_id,"listing_url":listing_url,
        "purpose":purpose,"campaign":campaign,"max_price_rub":max_price_rub},timeout=30)

def avito_send_prepared(message_id: str) -> dict:
    return _messenger_call("dispatch",{"message_id":message_id},timeout=105)

def avito_message_status(message_id: str) -> dict:
    return _messenger_call("status",{"message_id":message_id},timeout=15)

def avito_recent_messages(limit: int = 20) -> dict:
    return _messenger_call("recent",{"limit":limit},timeout=15)
