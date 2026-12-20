"""Hub-native Ozon operations over the Ozon MCP service (reads + cart quantities only).

The Ozon service (scheduled task OzonMcp, http://127.0.0.1:8084/mcp) is a separate
stack with its own venv, so the hub talks to it through ozon_mcp_client.py: one
short-lived session per call. Every call leaves a receipt under
C:\\AI\\llm\\aiye-executor\\ozon-orders\\<id> (spec/status/receipt), like the Avito orders.

Scope: the session state, the search, a product card, the cart, and the quantity of a
cart item. Ordering, paying, cancelling, the money views and the order history stay
with the service - the hub does not expose them.

Env overrides (tests and a moved stack): AIYE_OZON_MCP_URL, AIYE_OZON_MCP_PYTHON,
AIYE_OZON_ORDERS.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

STACK = Path(r"C:\Users\<user>\ozon-mcp-stack")
PY = STACK / ".venv" / "Scripts" / "python.exe"
CLIENT = Path(__file__).resolve().parent / "ozon_mcp_client.py"
ORDERS = Path(r"C:\AI\llm\aiye-executor") / "ozon-orders"
ENDPOINT = "http://127.0.0.1:8084/mcp"
TICKET = re.compile(r"^[A-Z][A-Z0-9]+(?:-[A-Z0-9]+)+-[0-9]{3,4}$")
SKU = re.compile(r"^[0-9]{1,20}$")
TIMEOUT = 60
SERVICE = "ozon-mcp"
SERVICE_ENTITY = "entity.service.ozon-mcp.aorustim"


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _save(path: Path, obj: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _orders_root() -> Path:
    return Path(os.environ.get("AIYE_OZON_ORDERS") or ORDERS)


def _endpoint() -> str:
    return os.environ.get("AIYE_OZON_MCP_URL") or ENDPOINT


def _client_call(tool: str, arguments: dict) -> dict:
    """One MCP tool call, run by the Ozon stack's own python (it owns the `mcp` package)."""
    python = Path(os.environ.get("AIYE_OZON_MCP_PYTHON") or PY)
    if not python.exists():
        return {"ok": False, "error": "ozon_client_missing",
                "message": f"the Ozon client python is not there: {python}"}
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [str(python), str(CLIENT), "--tool", tool, "--url", _endpoint(),
             "--arguments", json.dumps(arguments, ensure_ascii=True)],
            capture_output=True, timeout=TIMEOUT + 15, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "ozon_service_timeout",
                "message": f"the Ozon service did not answer within {TIMEOUT}s"}
    except OSError as exc:
        return {"ok": False, "error": "ozon_client_error",
                "message": f"{type(exc).__name__}: {exc}"[:300]}
    stdout = (proc.stdout or b"").decode("utf-8-sig", errors="replace").strip()
    try:
        payload = json.loads(stdout)
    except ValueError:
        tail = (proc.stderr or b"").decode("utf-8", errors="replace")[-300:]
        return {"ok": False, "error": "ozon_client_error",
                "message": f"the Ozon client returned no JSON (exit {proc.returncode}): {tail}"}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "ozon_client_error",
                "message": "the Ozon client returned an unexpected document"}
    payload.setdefault("ok", False)
    return payload


def _cart_count(data) -> int:
    """How many items a cart payload holds (get_cart)."""
    if not isinstance(data, dict):
        return 0
    holders = [data]
    for key in ("cart", "result", "data"):
        nested = data.get(key)
        if isinstance(nested, dict):
            holders.append(nested)
    for holder in holders:
        items = holder.get("items")
        if isinstance(items, list):
            return len(items)
        for key in ("item_count", "items_count", "total_items", "positions_count", "count"):
            value = holder.get(key)
            if isinstance(value, int):
                return value
    return 0


def _ozon_operation(steps: list[tuple[str, dict]], *, ticket: str, requester: str = "HUB",
                     summarize=None) -> dict:
    """The one way the hub talks to Ozon: ticket -> job folder -> service call -> receipt."""
    if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
        return {"ok": False, "error": "invalid_ticket"}
    job_id = "oz-" + uuid.uuid4().hex[:12]
    folder = _orders_root() / job_id
    spec = {"job_id": job_id, "ticket": ticket, "requester": requester, "created_at": _utc(),
            "origin": "AIYE-HUB", "service": SERVICE, "service_entity": SERVICE_ENTITY,
            "endpoint": _endpoint(),
            "steps": [{"tool": tool, "arguments": arguments} for tool, arguments in steps]}
    _save(folder / "spec.json", spec)
    _save(folder / "status.json", {"job_id": job_id, "state": "RUNNING", "started_at": _utc()})
    records: list[dict] = []
    failure: dict | None = None
    for tool, arguments in steps:
        call = _client_call(tool, arguments)
        record = {"tool": tool, "arguments": arguments, "ok": bool(call.get("ok")),
                  "data": call.get("data"), "texts": call.get("texts") or []}
        if not call.get("ok"):
            record["error"] = call.get("error") or "ozon_client_error"
            record["message"] = call.get("message") or ""
            failure = record
        records.append(record)
        if failure:
            break
    summary = None
    if failure is None and summarize is not None:
        summary = summarize(records)
    _save(folder / "receipt.json", {
        "job_id": job_id, "ticket": ticket, "service": SERVICE, "endpoint": _endpoint(),
        "created_at": spec["created_at"], "finished_at": _utc(),
        "state": "FAILED" if failure else "SUCCEEDED",
        "steps": records, "summary": summary})
    if failure:
        _save(folder / "status.json", {"job_id": job_id, "state": "FAILED", "finished_at": _utc(),
                                       "error": failure.get("error"), "message": failure.get("message")})
        return {"ok": False, "job_id": job_id, "ticket": ticket, "state": "FAILED",
                "error": failure.get("error"), "message": failure.get("message")}
    _save(folder / "status.json", {"job_id": job_id, "state": "SUCCEEDED", "finished_at": _utc()})
    out = {"ok": True, "job_id": job_id, "ticket": ticket, "state": "SUCCEEDED",
           "result": records[-1]["data"] if records else None}
    if summary:
        out["summary"] = summary
    return out


def ozon_status(*, ticket: str = "OZON-STATUS-001", requester: str = "HUB") -> dict:
    """Whether the Ozon session still acts as the account, and what the service may do."""
    return _ozon_operation([("session_status", {})], ticket=ticket, requester=requester)


def ozon_search(query: str, limit: int = 20, *, ticket: str = "OZON-SEARCH-001",
                requester: str = "HUB") -> dict:
    """Search the storefront: product tiles with sku, title, price and link."""
    if not isinstance(query, str) or not query.strip() or len(query) > 300:
        return {"ok": False, "error": "invalid_search_query"}
    if type(limit) is not int or not 1 <= limit <= 100:
        return {"ok": False, "error": "invalid_limit"}
    return _ozon_operation([("search", {"query": query.strip(), "limit": limit})],
                            ticket=ticket, requester=requester)


def ozon_product(sku: str, *, ticket: str = "OZON-PRODUCT-001", requester: str = "HUB") -> dict:
    """Read one product card: title, prices, variants, stock."""
    if not isinstance(sku, str) or not SKU.fullmatch(sku.strip()):
        return {"ok": False, "error": "invalid_sku"}
    return _ozon_operation([("product_details", {"sku_or_url": sku.strip()})],
                            ticket=ticket, requester=requester)


def ozon_cart(*, ticket: str = "OZON-CART-001", requester: str = "HUB") -> dict:
    """Read the cart: every item with its title, price, quantity and tick."""
    return _ozon_operation([("get_cart", {})], ticket=ticket, requester=requester)


def ozon_cart_set(sku: str, quantity: int, *, ticket: str = "OZON-CART-001",
                   requester: str = "HUB") -> dict:
    """Set how many of a product sit in the cart (0 removes it). The cart is read back,
    so the answer carries the item count before and after the change."""
    if not isinstance(sku, str) or not SKU.fullmatch(sku.strip()):
        return {"ok": False, "error": "invalid_sku"}
    if type(quantity) is not int or not 0 <= quantity <= 999:
        return {"ok": False, "error": "invalid_quantity"}
    out = _ozon_operation(
        [("get_cart", {}),
         ("set_cart_quantity", {"sku": sku.strip(), "quantity": quantity}),
         ("get_cart", {})],
        ticket=ticket, requester=requester,
        summarize=lambda records: {"cart_items_before": _cart_count(records[0]["data"]),
                                   "cart_items_after": _cart_count(records[-1]["data"])})
    summary = out.get("summary") or {}
    if out.get("ok"):
        out["cart_items_before"] = summary.get("cart_items_before")
        out["cart_items_after"] = summary.get("cart_items_after")
    return out
