"""Internal durable project-budget accounting for daily_token_cap.

Not provider authorization: SESHAT's signed dispatch claim remains separate.
No production policy, release command or automatic history migration.
Only a trusted Hub adapter may construct a policy and supply authenticated
project/lineage/spec/receipt identity and verified route upper bounds. The
ledger is not a substitute for filesystem custody or a provider hard stop.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from tzutil import zone as ZoneInfo

MAX_TOKENS = 10**12
SCHEMA = 1


class Refused(RuntimeError):
    pass


def _require(ok, reason):
    if not ok:
        raise Refused(reason)


def _integer(n, maximum=MAX_TOKENS, minimum=0):
    return type(n) is int and minimum <= n <= maximum


def _digest(s):
    return isinstance(s, str) and bool(re.fullmatch(r"[0-9a-f]{64}", s))


def _job(s):
    return isinstance(s, str) and bool(re.fullmatch(r"jx-[0-9a-f]{12}", s))


@dataclass(frozen=True)
class ProjectPolicy:
    project: str
    epoch: str
    timezone: str
    daily_limit: int
    max_reservation: int
    max_parallel: int
    max_attempts: int
    max_lineage_tokens: int
    max_depth: int

    def __post_init__(self):
        _require(isinstance(self.project, str) and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", self.project)), "BAD_PROJECT")
        _require(_digest(self.epoch), "BAD_POLICY_EPOCH")
        ZoneInfo(self.timezone)
        for n in (self.daily_limit, self.max_reservation, self.max_lineage_tokens):
            _require(_integer(n, minimum=1), "BAD_TOKEN_LIMIT")
        _require(self.max_reservation <= self.daily_limit and self.max_reservation <= self.max_lineage_tokens, "BAD_RESERVATION_LIMIT")
        _require(_integer(self.max_parallel, 100, 1) and _integer(self.max_attempts, 100, 1)
                 and _integer(self.max_depth, 64), "BAD_CHAIN_LIMIT")

    @property
    def digest(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ProjectTokenLedger:
    """One explicit policy epoch, one database under the trusted Hub root.

    SQLite BEGIN IMMEDIATE serializes all mutating/read-check transitions across
    processes. No lease expiry releases uncertain usage. A missing database is
    never recreated by opening it. No implicit migration or unstop is allowed.
    A restored old database is NOT detected without external custody/checkpoint.
    """

    _schema_version = SCHEMA

    def _before_change(self, db):
        return None

    def _before_commit(self, db, checkpoint):
        pass

    @classmethod
    def initialize_empty(cls, path: Path, policy: ProjectPolicy):
        """Explicit bootstrap ONLY after an external history/custody decision.

        This deliberately does not certify that historical usage is zero.
        In stage 2 this entry point is used only by synthetic tests.
        """
        cls._initialize_database(path, policy.digest, stopped=False)
        return cls(path, policy)

    @staticmethod
    def _initialize_database(path: Path, policy_digest: str, *, stopped: bool, populate=None):
        """Internal exclusive bootstrap. History-only import supplies the
        non-policy marker and writes evidence in the same transaction.
        No existing database may be overwritten or implicitly migrated.
        """
        path = Path(path)
        _require(path.parent.is_dir(), "MISSING_LEDGER_PARENT")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        with contextlib.closing(sqlite3.connect(path, timeout=5)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE meta (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    policy TEXT NOT NULL,
                    stopped INTEGER NOT NULL CHECK(stopped IN (0,1)),
                    highwater TEXT NOT NULL
                );
                CREATE TABLE attempts (
                    jid TEXT PRIMARY KEY,
                    lineage TEXT NOT NULL,
                    spec TEXT NOT NULL,
                    reserve_day TEXT NOT NULL,
                    depth INTEGER NOT NULL,
                    reserved INTEGER NOT NULL CHECK(reserved>0),
                    state TEXT NOT NULL CHECK(state IN ('RESERVED','CLAIMED','SETTLED','UNKNOWN','CANCELLED')),
                    usage INTEGER CHECK(usage>=0),
                    receipt TEXT,
                    settled_day TEXT
                );
                CREATE INDEX lineage_idx ON attempts(lineage);
                CREATE INDEX state_idx ON attempts(state);
                CREATE UNIQUE INDEX receipt_idx ON attempts(receipt) WHERE receipt IS NOT NULL;
                PRAGMA user_version=1;
            """)
            db.execute("INSERT INTO meta VALUES(1,?,?,'')", (policy_digest, int(stopped)))
            if populate is not None:
                populate(db)
            db.commit()

    def __init__(self, path: Path, policy: ProjectPolicy):
        self.path = Path(path)
        self.policy = policy

    @contextlib.contextmanager
    def _transaction(self, now=None):
        _require(self.path.is_file() and not self.path.is_symlink(), "LEDGER_MISSING_OR_LINK")
        instant = now or datetime.now(timezone.utc)
        _require(isinstance(instant, datetime) and instant.utcoffset() is not None, "CLOCK_INVALID")
        utc = instant.astimezone(timezone.utc).isoformat(timespec="microseconds")
        day = instant.astimezone(ZoneInfo(self.policy.timezone)).date().isoformat()
        try:
            with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                _require(version == self._schema_version, "LEDGER_SCHEMA_MISMATCH")
                meta = db.execute("SELECT * FROM meta WHERE id=1").fetchone()
                _require(meta is not None, "LEDGER_META_MISSING")
                _require(meta["policy"] != "HISTORY_ONLY_NO_POLICY", "HISTORY_QUARANTINED")
                _require(meta["policy"] == self.policy.digest, "POLICY_MISMATCH")
                _require(not meta["highwater"] or utc >= meta["highwater"], "CLOCK_ROLLBACK")
                checkpoint = self._before_change(db)
                db.execute("UPDATE meta SET highwater=? WHERE id=1", (utc,))
                yield db, day
                self._before_commit(db, checkpoint)
                db.commit()
        except sqlite3.Error as e:
            raise Refused("LEDGER_UNAVAILABLE") from e

    @staticmethod
    def _open(db):
        _require(db.execute("SELECT stopped FROM meta WHERE id=1").fetchone()[0] == 0, "PROJECT_STOPPED")
        _require(not db.execute("SELECT 1 FROM attempts WHERE state='UNKNOWN' LIMIT 1").fetchone(),
                 "UNKNOWN_USAGE")

    def reserve(self, jid, lineage, spec, amount, depth, *, now=None):
        _require(_job(jid) and _job(lineage) and _digest(spec), "BAD_IDENTITY")
        _require(_integer(amount, self.policy.max_reservation, 1), "RESERVATION_BOUND")
        _require(_integer(depth, self.policy.max_depth), "DEPTH_BOUND")
        with self._transaction(now) as (db, day):
            self._open(db)
            _require(not db.execute("SELECT 1 FROM attempts WHERE jid=?", (jid,)).fetchone(), "ATTEMPT_ALREADY_RECORDED")
            active = db.execute("SELECT reserve_day,reserved FROM attempts WHERE state IN ('RESERVED','CLAIMED')").fetchall()
            # Never let a day boundary reset an unresolved previous-day reservation.
            _require(all(r["reserve_day"] == day for r in active), "PREVIOUS_DAY_UNRESOLVED")
            _require(len(active) < self.policy.max_parallel, "PARALLEL_BOUND")
            spent = db.execute("SELECT COALESCE(SUM(usage),0) FROM attempts WHERE state='SETTLED' AND reserve_day<=? AND settled_day>=?",
                               (day, day)).fetchone()[0]
            reserved = sum(r["reserved"] for r in active)
            _require(spent + reserved + amount <= self.policy.daily_limit, "DAILY_BOUND")
            count, consumed = db.execute("""SELECT COUNT(*),COALESCE(SUM(CASE
                   WHEN state='CANCELLED' THEN 0 WHEN state='SETTLED' THEN usage
                   ELSE reserved END),0) FROM attempts WHERE lineage=?""", (lineage,)).fetchone()
            _require(count < self.policy.max_attempts, "ATTEMPT_BOUND")
            _require(consumed + amount <= self.policy.max_lineage_tokens, "LINEAGE_BOUND")
            db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,'RESERVED',NULL,NULL,NULL)",
                       (jid, lineage, spec, day, depth, amount))

    @staticmethod
    def _row(db, jid, spec):
        _require(_job(jid) and _digest(spec), "BAD_IDENTITY")
        row = db.execute("SELECT * FROM attempts WHERE jid=?", (jid,)).fetchone()
        _require(row is not None and row["spec"] == spec, "ATTEMPT_IDENTITY_MISMATCH")
        return row

    def claim(self, jid, spec, *, now=None):
        """One-shot accounting transition, NOT permission to call a provider."""
        with self._transaction(now) as (db, day):
            self._open(db)
            row = self._row(db, jid, spec)
            _require(row["state"] == "RESERVED", "NOT_UNCLAIMED")
            _require(row["reserve_day"] == day, "STALE_RESERVATION")
            db.execute("UPDATE attempts SET state='CLAIMED' WHERE jid=?", (jid,))

    def cancel_unclaimed(self, jid, spec, *, now=None):
        """Only trusted proof of NO dispatch permits release; never after claim."""
        with self._transaction(now) as (db, day):
            row = self._row(db, jid, spec)
            _require(row["state"] in ("RESERVED", "CANCELLED"), "POSSIBLE_DISPATCH")
            db.execute("UPDATE attempts SET state='CANCELLED' WHERE jid=?", (jid,))

    def settle(self, jid, spec, receipt, usage, *, now=None):
        """Usage None means unknown, not zero. Caller must authenticate receipt.
        A conflicting repeat permanently stops this epoch; no automatic repair.
        Cross-midnight usage is conservatively charged to every touched day.
        """
        _require(_digest(receipt) and (usage is None or _integer(usage)), "BAD_RECEIPT")
        with self._transaction(now) as (db, day):
            row = self._row(db, jid, spec)
            if row["state"] in ("SETTLED", "UNKNOWN"):
                if row["receipt"] == receipt and row["usage"] == usage:
                    return "IDEMPOTENT"
                db.execute("UPDATE meta SET stopped=1 WHERE id=1")
                return "RECEIPT_CONFLICT_STOPPED"
            _require(row["state"] == "CLAIMED", "NOT_CLAIMED")
            if db.execute("SELECT 1 FROM attempts WHERE receipt=? AND jid<>?", (receipt,jid)).fetchone():
                db.execute("UPDATE meta SET stopped=1 WHERE id=1")
                return "RECEIPT_REUSE_STOPPED"
            state = "UNKNOWN" if usage is None else "SETTLED"
            db.execute("UPDATE attempts SET state=?,usage=?,receipt=?,settled_day=? WHERE jid=?",
                       (state, usage, receipt, day, jid))
            if usage is None or usage > row["reserved"]:
                db.execute("UPDATE meta SET stopped=1 WHERE id=1")
                return "UNKNOWN_STOPPED" if usage is None else "OVERSHOOT_STOPPED"
            return "SETTLED"

    def stop(self, *, now=None):
        with self._transaction(now) as (db, day):
            db.execute("UPDATE meta SET stopped=1 WHERE id=1")

    def snapshot(self, *, now=None):
        with self._transaction(now) as (db, day):
            return {"project": self.policy.project, "day": day,
                    "stopped": bool(db.execute("SELECT stopped FROM meta WHERE id=1").fetchone()[0]),
                    "attempts": [dict(r) for r in db.execute("SELECT * FROM attempts ORDER BY jid")]}
