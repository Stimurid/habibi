"""Lease registry: which agent sessions rent which server. Pure logic with injectable clock and process probe."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

from . import procinfo


@dataclass
class Lease:
    server: str
    lease_id: str
    owner_pid: int | None
    owner_ctime: int | None
    acquired: float
    last_heartbeat: float
    last_call: float
    end_reason: str | None = None


class LeaseTable:
    """Counts leases per server; a lease dies when its owner process is gone, the PID was reused
    (creation time differs), or its heartbeat is too old.

    probe(pid) -> creation time of the live process, or None when it is gone.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 probe: Callable[[int], int | None] = procinfo.create_time,
                 owned_ttl: float = 120.0, ownerless_ttl: float = 900.0):
        self.clock, self.probe = clock, probe
        self.owned_ttl, self.ownerless_ttl = owned_ttl, ownerless_ttl
        self._leases: dict[str, Lease] = {}

    def acquire(self, server: str, lease_id: str, owner_pid: int | None = None,
                owner_ctime: int | None = None) -> Lease:
        now = self.clock()
        if owner_pid is not None and owner_ctime is None:
            owner_ctime = self.probe(owner_pid)  # None -> owner already gone, reaped on the next sweep
        lease = Lease(server, lease_id, owner_pid, owner_ctime, now, now, now)
        self._leases[lease_id] = lease
        return lease

    def get(self, lease_id: str) -> Lease | None:
        return self._leases.get(lease_id)

    def heartbeat(self, lease_id: str) -> bool:
        lease = self._leases.get(lease_id)
        if lease:
            lease.last_heartbeat = self.clock()
        return lease is not None

    def touch_call(self, lease_id: str) -> bool:
        lease = self._leases.get(lease_id)
        if lease:
            lease.last_call = lease.last_heartbeat = self.clock()
        return lease is not None

    def release(self, lease_id: str) -> Lease | None:
        lease = self._leases.pop(lease_id, None)
        if lease:
            lease.end_reason = "released"
        return lease

    def count(self, server: str) -> int:
        return sum(1 for l in self._leases.values() if l.server == server)

    def leases(self, server: str | None = None) -> list[Lease]:
        return [l for l in self._leases.values() if server in (None, l.server)]

    def last_call(self, server: str) -> float | None:
        ts = [l.last_call for l in self._leases.values() if l.server == server]
        return max(ts) if ts else None

    def reap(self) -> list[Lease]:
        """Remove dead leases; returns them (with end_reason) so the caller can detach their sessions."""
        now, dead = self.clock(), []
        for lease in list(self._leases.values()):
            reason = None
            if lease.owner_pid is not None:
                cur = self.probe(lease.owner_pid)
                if cur is None:
                    reason = "owner_dead"
                elif lease.owner_ctime not in (None, 0) and cur != lease.owner_ctime:
                    reason = "pid_reused"
            ttl = self.owned_ttl if lease.owner_pid is not None else self.ownerless_ttl
            if reason is None and now - lease.last_heartbeat > ttl:
                reason = "heartbeat_timeout"
            if reason:
                lease.end_reason = reason
                dead.append(self._leases.pop(lease.lease_id))
        return dead

    def decide(self, server: str, idle_ttl: float, child_alive: bool) -> str | None:
        """What to do with a running server child: 'no_leases' | 'idle' | None (keep)."""
        if not child_alive:
            return None
        if self.count(server) == 0:
            return "no_leases"
        last = self.last_call(server)
        if last is not None and self.clock() - last >= idle_ttl:
            return "idle"
        return None
