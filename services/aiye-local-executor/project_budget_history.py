"""Explicit, non-admitting import of retained Hub history.

Historical rows are evidence, NOT invented reserve/claim/settle transitions.
The destination is the existing project ledger format with stopped=1 and
HISTORY_ONLY_NO_POLICY. No owner approval or nonzero budget is created.
A trusted operator must supply the independently pinned audit digest and
the canonical project checkout; this does not prove all historical usage,
provider invoices, source custody or protection against DB rollback.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from project_budget_dispatch import _native_json, _canonical_path
from project_token_ledger import ProjectTokenLedger, Refused, _require, _digest, _integer, _job

MAX_ROWS = 10_000
MAX_LINKS = 100_000
AREAS = ("jobs", "jobs-archive")
LINKS = ("parent", "after", "also_after", "retry_of", "artifact_parent",
         "fix_for", "supersedes", "loop_source", "loop_review_of")
MARKER = "HISTORY_ONLY_NO_POLICY"
SCHEMA = "hub.project-budget-history.v1"


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _instant(value):
    _require(isinstance(value, str), "HISTORY_TIMESTAMP_INVALID")
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(t.utcoffset() is not None, "HISTORY_TIMESTAMP_NAIVE")
    return t.astimezone(timezone.utc)


def _oid(value):
    return isinstance(value, str) and bool(re.fullmatch(r"(?:od|pl)-[0-9a-f]{12}", value))


def _same_repo(value, canonical):
    return _canonical_path(value) == canonical


def _read_if_present(root, path):
    # lstat distinguishes a missing artifact from a dangling link.
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return _native_json(root, path)


def _job_spec(root, jid):
    rows = [_read_if_present(root, root / area / jid / "spec.json") for area in AREAS]
    rows = [x for x in rows if x is not None]
    if not rows:
        return None
    _require(all(x[0] == rows[0][0] for x in rows), "HISTORY_SPEC_DUPLICATE_CONFLICT")
    _require(rows[0][1].get("job_id") in (None, jid), "HISTORY_SPEC_ID_MISMATCH")
    return rows[0]


def _links(spec):
    for k in LINKS:
        v = spec.get(k)
        if v is None or v == "":
            continue
        vs = v if k == "also_after" else [v]
        _require(isinstance(vs, list) and len(vs) <= 64, "HISTORY_LINK_BOUND")
        for target in sorted(set(vs)):
            _require(_job(target), "HISTORY_LINK_ID_INVALID")
            yield k, target


def collect_history(root: Path, audit_path: Path, expected_audit_sha: str, repo: str):
    root = Path(root).resolve(strict=True)
    audit_path = Path(audit_path)
    audit_root = audit_path.parent.resolve(strict=True)
    raw, audit = _native_json(audit_root, audit_root / audit_path.name)
    _require(_digest(expected_audit_sha) and _sha(raw) == expected_audit_sha, "HISTORY_AUDIT_HASH_MISMATCH")
    _require(audit.get("schema") == "vazuf.hub-retained-receipt-audit.v1", "HISTORY_AUDIT_SCHEMA")
    canonical = _canonical_path(repo)
    index = audit.get("receipt_index")
    _require(isinstance(index, list) and 0 < len(index) <= MAX_ROWS, "HISTORY_INDEX_BOUND")
    _require(type(audit.get("jobs")) is int and audit["jobs"] == len(index), "HISTORY_COUNT_MISMATCH")
    _require(all(isinstance(x, dict) and _job(x.get("job_id")) for x in index), "HISTORY_INDEX_ID_INVALID")
    ids = {x["job_id"] for x in index}
    _require(len(ids) == len(index), "HISTORY_DUPLICATE_JOB")
    window = audit.get("window_utc")
    _require(isinstance(window, list) and len(window) == 2, "HISTORY_WINDOW")
    start, end = map(_instant, window)
    _require(start < end, "HISTORY_WINDOW")
    receipts = []
    order_records = {}
    link_records = []
    all_prov = set()
    seen_hashes = set()

    for row in sorted(index, key=lambda x: x["job_id"]):
        jid = row["job_id"]
        area = row.get("archive_area")
        _require(area in AREAS, "HISTORY_AREA_INVALID")
        folder = root / area / jid
        rr, r = _native_json(root, folder / "receipt.json")
        rh = _sha(rr)
        _require(_digest(row.get("receipt_sha256")) and rh == row["receipt_sha256"], "HISTORY_RECEIPT_HASH_MISMATCH")
        _require(rh not in seen_hashes, "HISTORY_RECEIPT_REUSE")
        seen_hashes.add(rh)
        for other in AREAS:
            if other != area:
                copy = _read_if_present(root, root / other / jid / "receipt.json")
                _require(copy is None or copy[0] == rr, "HISTORY_RECEIPT_DUPLICATE_CONFLICT")
        ss, spec = _native_json(root, folder / "spec.json")
        _require(_job_spec(root, jid)[0] == ss, "HISTORY_SPEC_DUPLICATE_CONFLICT")
        _require(r.get("job_id") == jid and spec.get("job_id") in (None, jid), "HISTORY_JOB_ID_MISMATCH")
        _require(_same_repo(r.get("repo"), canonical) and _same_repo(spec.get("repo"), canonical), "HISTORY_PROJECT_MISMATCH")
        for key in ("agent", "model", "prompt_sha256", "client", "order_id", "retry_of"):
            _require(spec.get(key) == r.get(key), "HISTORY_SPEC_RECEIPT_IDENTITY_MISMATCH:" + key)
        _require(_digest(spec.get("prompt_sha256")), "HISTORY_PROMPT_DIGEST_MISSING")
        _require(r.get("state") in ("SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"), "HISTORY_NONTERMINAL_RECEIPT")
        for key in ("state", "agent", "model"):
            _require(row.get(key) == r.get(key), "HISTORY_INDEX_IDENTITY_MISMATCH:" + key)
        begun, ended = _instant(r.get("started_at")), _instant(r.get("ended_at"))
        _require(start <= begun < end and ended >= begun and row.get("date_utc_start") == begun.date().isoformat(), "HISTORY_TIME_MISMATCH")
        tokens = r.get("tokens")
        _require(isinstance(tokens, dict), "HISTORY_METER_SHAPE")
        source = tokens.get("source", "unknown")
        _require(isinstance(source, str) and 0 < len(source) <= 80 and row.get("source") == source, "HISTORY_METER_SOURCE")
        reported = {k: tokens.get(k) for k in ("input", "output", "cache")}
        for key, value in reported.items():
            _require(value is None or _integer(value), "HISTORY_METER_VALUE")
            index_key = "cache_reported" if key == "cache" else key
            _require(row.get(index_key) == value, "HISTORY_INDEX_METER_MISMATCH")
        measured = source == "measured"
        prov = tokens.get("provenance", [])
        _require(isinstance(prov, list) and len(prov) <= 100_000 and all(isinstance(v,str) and 0 < len(v) <= 4096 for v in prov), "HISTORY_PROVENANCE_SHAPE")
        if measured:
            _require(all(_integer(reported[k]) for k in ("input","output")), "HISTORY_MEASURED_VALUE")
            _require(len(set(prov)) == len(prov) and not all_prov.intersection(prov), "HISTORY_PROVENANCE_REUSE")
            all_prov.update(prov)
        legacy = r.get("usage_tokens")
        _require(legacy is None or _integer(legacy), "HISTORY_LEGACY_METER_VALUE")
        if measured and legacy is not None:
            _require(legacy == reported["input"] + reported["output"], "HISTORY_LEGACY_METER_CONFLICT")
        oid = spec.get("order_id")
        if oid:
            _require(_oid(oid), "HISTORY_ORDER_ID_INVALID")
            if oid not in order_records:
                kind = "PLAN" if oid.startswith("pl-") else "ORDER"
                area_name, id_key = ("plans","plan_id") if kind=="PLAN" else ("orders","order_id")
                order = _read_if_present(root, root / area_name / (oid + ".json"))
                if order is None:
                    order_records[oid] = {"order_id":oid,"kind":kind,"state":"MISSING","sha256":None}
                else:
                    content, obj = order
                    _require(obj.get(id_key) == oid and _same_repo(obj.get("repo"), canonical), "HISTORY_ORDER_IDENTITY_MISMATCH")
                    order_records[oid] = {"order_id":oid,"kind":kind,"state":"RETAINED","sha256":_sha(content)}
        for kind, target in _links(spec):
            _require(len(link_records) < MAX_LINKS, "HISTORY_LINK_BOUND")
            linked = _job_spec(root, target)
            link_records.append({"job_id":jid,"kind":kind,"target":target,
                "state":"INDEXED" if target in ids else "RETAINED_OUTSIDE_INDEX" if linked else "MISSING",
                "spec_sha256":_sha(linked[0]) if linked else None})
        receipts.append({"job_id":jid,"archive_area":area,"receipt_sha256":rh,
            "spec_sha256":_sha(ss),"prompt_sha256":spec["prompt_sha256"],
            "state":r["state"],"agent":r["agent"],"model":r["model"],
            "started_utc":begun.isoformat(),"ended_utc":ended.isoformat(),
            "order_id":oid or None,"usage_source":source,
            "usage_state":"MEASURED_RETAINED" if measured else "UNKNOWN",
            "measured_input":reported["input"] if measured else None,
            "measured_output":reported["output"] if measured else None,
            "reported_input":reported["input"],"reported_output":reported["output"],
            "reported_cache":reported["cache"],"legacy_usage_tokens":legacy,
            "provenance_count":len(prov),"provenance_sha256":_sha(_canonical(sorted(prov)))})

    measured = [r for r in receipts if r["usage_state"] == "MEASURED_RETAINED"]
    totals = {"jobs":len(receipts),"measured_jobs":len(measured),
              "unknown_jobs":len(receipts)-len(measured),
              "input":sum(r["measured_input"] for r in measured),
              "output":sum(r["measured_output"] for r in measured),
              "cache_reported_separately":sum(r["reported_cache"] or 0 for r in measured),
              "provenance_ids":len(all_prov),
              "workflow_refs":len(order_records),
              "orders":sum(o["kind"]=="ORDER" for o in order_records.values()),
              "plans":sum(o["kind"]=="PLAN" for o in order_records.values()),
              "missing_orders":sum(o["kind"]=="ORDER" and o["state"]=="MISSING" for o in order_records.values()),
              "missing_plans":sum(o["kind"]=="PLAN" and o["state"]=="MISSING" for o in order_records.values()),
              "jobs_with_missing_workflow":sum(bool(r["order_id"]) and order_records[r["order_id"]]["state"]=="MISSING" for r in receipts),
              "links":len(link_records),
              "missing_links":sum(l["state"]=="MISSING" for l in link_records)}
    for k, source_key in (("measured_jobs","measured_jobs"),("unknown_jobs","unknown_or_other_jobs"),
                          ("input","input"),("output","output"),("cache_reported_separately","cache_reported_separate"),
                          ("provenance_ids","provenance_ids_seen")):
        _require(type(audit.get(source_key)) is int and totals[k]==audit[source_key], "HISTORY_AGGREGATE_MISMATCH:"+k)
    _require(audit.get("provenance_ids_shared_between_jobs")==0, "HISTORY_PROVENANCE_CONFLICT")
    errors = audit.get("metadata_errors")
    _require(isinstance(errors,dict) and all(isinstance(k,str) and _integer(v) for k,v in errors.items()), "HISTORY_COVERAGE_METADATA")
    manifest = {"schema":SCHEMA,"project_repo":canonical,"source_audit_sha256":expected_audit_sha,
                "window_utc":window,"state":"QUARANTINED","policy":MARKER,
                "coverage_complete":False,"provider_billing_reconciled":False,
                "source_scope":audit.get("scope"),"source_bounded_stop":audit.get("bounded_stop"),
                "source_metadata_errors":errors,"source_directories_seen":audit.get("directories_seen"),
                "source_receipts_examined":audit.get("receipts_examined"),
                "source_mtime_excluded":audit.get("receipts_skipped_by_mtime"),"totals":totals}
    return {"manifest":manifest,"receipts":receipts,
            "orders":sorted(order_records.values(),key=lambda o:o["order_id"]),
            "links":sorted(link_records,key=lambda l:(l["job_id"],l["kind"],l["target"]))}


def import_history(root: Path, audit_path: Path, expected_audit_sha: str, repo: str, destination: Path):
    """Build a fresh stopped ledger after all indexed sources pass validation.
    Failures before validation create no file; failed exclusive bootstrap
    cannot become a valid policy. Does not open or update an existing DB.
    """
    payload = collect_history(root, audit_path, expected_audit_sha, repo)
    digest = _sha(_canonical(payload))
    def populate(db):
        db.execute("CREATE TABLE history_manifest(id INTEGER PRIMARY KEY CHECK(id=1), payload_sha256 TEXT NOT NULL, row_json TEXT NOT NULL)")
        db.execute("""CREATE TABLE historical_receipts(
            jid TEXT PRIMARY KEY, receipt_sha256 TEXT NOT NULL UNIQUE,
            usage_state TEXT NOT NULL CHECK(usage_state IN ('MEASURED_RETAINED','UNKNOWN')),
            measured_input INTEGER, measured_output INTEGER, row_json TEXT NOT NULL,
            CHECK((usage_state='UNKNOWN' AND measured_input IS NULL AND measured_output IS NULL)
                OR (usage_state='MEASURED_RETAINED' AND measured_input IS NOT NULL AND measured_output IS NOT NULL
                AND measured_input>=0 AND measured_output>=0)))""")
        db.execute("CREATE TABLE historical_orders(oid TEXT PRIMARY KEY,row_json TEXT NOT NULL)")
        db.execute("CREATE TABLE historical_links(jid TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,row_json TEXT NOT NULL, PRIMARY KEY(jid,kind,target))")
        db.execute("INSERT INTO history_manifest VALUES(1,?,?)",(digest,_canonical(payload["manifest"]).decode()))
        db.executemany("INSERT INTO historical_receipts VALUES(?,?,?,?,?,?)",[
            (r["job_id"],r["receipt_sha256"],r["usage_state"],r["measured_input"],r["measured_output"],_canonical(r).decode())
            for r in payload["receipts"]])
        db.executemany("INSERT INTO historical_orders VALUES(?,?)",[(r["order_id"],_canonical(r).decode()) for r in payload["orders"]])
        db.executemany("INSERT INTO historical_links VALUES(?,?,?,?)",[(r["job_id"],r["kind"],r["target"],_canonical(r).decode()) for r in payload["links"]])
    ProjectTokenLedger._initialize_database(destination, MARKER, stopped=True, populate=populate)
    observed = verify_history(destination, digest)
    _require(observed == payload["manifest"], "HISTORY_READBACK_MISMATCH")
    return {"payload_sha256":digest,"manifest":observed}


def verify_history(path: Path, expected_payload_sha: str):
    """Read-only consistency check against an independently retained digest.
    A hash stored solely in the same DB is not external rollback protection.
    """
    path=Path(path)
    _require(_digest(expected_payload_sha) and path.is_file() and not path.is_symlink(), "HISTORY_DB_MISSING")
    _require(not any(path.with_name(path.name+s).exists() for s in ("-wal","-journal","-shm")), "HISTORY_DB_UNQUIESCED")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        _require(db.execute("PRAGMA integrity_check").fetchall()==[("ok",)], "HISTORY_DB_CORRUPT")
        _require(db.execute("SELECT policy,stopped FROM meta WHERE id=1").fetchone()==(MARKER,1), "HISTORY_NOT_QUARANTINED")
        _require(db.execute("SELECT COUNT(*) FROM attempts").fetchone()==(0,), "HISTORY_HAS_LIVE_ATTEMPTS")
        stored, raw=db.execute("SELECT payload_sha256,row_json FROM history_manifest WHERE id=1").fetchone()
        manifest=json.loads(raw)
        receipts=[]
        for jid,rh,state,inp,out,row_json in db.execute("SELECT * FROM historical_receipts ORDER BY jid"):
            r=json.loads(row_json)
            _require((jid,rh,state,inp,out)==(r["job_id"],r["receipt_sha256"],r["usage_state"],r["measured_input"],r["measured_output"]), "HISTORY_ROW_MISMATCH")
            receipts.append(r)
        orders=[]
        for oid,row_json in db.execute("SELECT * FROM historical_orders ORDER BY oid"):
            r=json.loads(row_json);_require(oid==r["order_id"],"HISTORY_ORDER_ROW_MISMATCH");orders.append(r)
        links=[]
        for jid,kind,target,row_json in db.execute("SELECT * FROM historical_links ORDER BY jid,kind,target"):
            r=json.loads(row_json);_require((jid,kind,target)==(r["job_id"],r["kind"],r["target"]),"HISTORY_LINK_ROW_MISMATCH");links.append(r)
        actual=_sha(_canonical({"manifest":manifest,"receipts":receipts,"orders":orders,"links":links}))
        _require(actual==stored==expected_payload_sha,"HISTORY_PAYLOAD_HASH_MISMATCH")
        return manifest


def verify_anchored_history(path: Path, *, expected_db_sha256: str, expected_payload_sha256: str):
    """Verify the quarantined snapshot against digests from a separate trusted
    record, not values retrieved from the database itself. This is a static
    snapshot check: it is NOT a monotonic checkpoint or mutable-ledger
    rollback protection, and supplies no release authorization.
    """
    import stat
    path=Path(path)
    _require(_digest(expected_db_sha256) and _digest(expected_payload_sha256),"HISTORY_ANCHOR_DIGEST_INVALID")
    st=path.lstat()
    _require(stat.S_ISREG(st.st_mode) and not getattr(st,"st_file_attributes",0)&0x400 and
             0<st.st_size<=128*1024*1024,"HISTORY_ANCHOR_FILE_INVALID")
    def hash_file():
        h=hashlib.sha256()
        with path.open("rb") as f:
            total=0
            while chunk:=f.read(1024*1024):
                total+=len(chunk)
                _require(total<=128*1024*1024,"HISTORY_ANCHOR_FILE_INVALID")
                h.update(chunk)
        return h.hexdigest()
    _require(hash_file()==expected_db_sha256,"HISTORY_ANCHOR_DB_MISMATCH")
    observed=verify_history(path,expected_payload_sha256)
    _require(hash_file()==expected_db_sha256,"HISTORY_ANCHOR_DB_MISMATCH")
    return observed
