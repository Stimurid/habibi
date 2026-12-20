"""Hub: owns runtimes for shared servers, the lease table, the gateway and the reaper loop."""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from pathlib import Path
from typing import Callable

from . import procinfo
from .child import ChildRegistry
from .config import ServerSpec, state_dir
from .gateway import Gateway, HttpSession
from .leases import LeaseTable
from .manifest import ManifestStore
from .mux import ServerRuntime


class Hub:
    def __init__(self, specs: dict[str, ServerSpec], home: Path | None = None, port: int = 0,
                 clock: Callable[[], float] = time.monotonic, tick_interval: float = 5.0,
                 exit_when_idle: float | None = None, owned_ttl: float = 120.0):
        self.home = Path(home) if home else state_dir()
        self.specs = {n: s for n, s in specs.items() if s.mode == "shared"}
        self.clock, self.tick_interval, self.exit_when_idle = clock, tick_interval, exit_when_idle
        self.manifests = ManifestStore(self.home / "manifests")
        self.registry = ChildRegistry(self.home / "children")
        self.leases = LeaseTable(clock=clock, owned_ttl=owned_ttl)
        self.token = secrets.token_urlsafe(32)
        self.runtimes = {n: ServerRuntime(s, self.manifests, clock, self.home / "logs", self.registry,
                                          on_activity=self._activity) for n, s in self.specs.items()}
        self.gateway = Gateway(self, self.token, port=port)
        self.stopped = asyncio.Event()
        self._reaper: asyncio.Task | None = None
        self._empty_since: float | None = None

    # ---- sessions = leases -------------------------------------------------------------------------------
    def start_session(self, sess: HttpSession, owner_pid: int | None, owner_ctime: int | None) -> None:
        self.leases.acquire(sess.server, sess.id, owner_pid, owner_ctime)
        self.runtimes[sess.server].attach(sess)

    async def end_session(self, sess: HttpSession) -> None:
        self.leases.release(sess.id)
        rt = self.runtimes[sess.server]
        await rt.detach(sess)
        self.gateway.sessions.pop(sess.id, None)
        await self._enforce(sess.server)

    def _activity(self, client) -> None:
        self.leases.touch_call(client.id)

    async def _enforce(self, name: str) -> None:
        rt = self.runtimes[name]
        why = self.leases.decide(name, self.specs[name].idle_ttl, rt.child_alive)
        if why == "idle" and rt.pending:
            return  # a request is still running: not idle
        if why:
            await rt._stop_child(why)

    async def sweep(self) -> None:
        for lease in self.leases.reap():
            sess = self.gateway.sessions.pop(lease.lease_id, None)
            if sess:
                await self.runtimes[lease.server].detach(sess)
        for name in self.runtimes:
            await self._enforce(name)

    # ---- lifecycle ---------------------------------------------------------------------------------------
    def status(self) -> dict:
        return {"pid": os.getpid(), "servers": {
            n: {"mode": "shared", "child_alive": rt.child_alive, "child_pid": rt.child.pid if rt.child else None,
                "starts": rt.starts, "leases": self.leases.count(n), "pending": len(rt.pending)}
            for n, rt in self.runtimes.items()}}

    async def start(self) -> int:
        port = await self.gateway.start()
        info = {"port": port, "token": self.token, "pid": os.getpid(), "ctime": procinfo.create_time(os.getpid())}
        (self.home / "hub.json").write_text(json.dumps(info), encoding="utf-8")
        self._reaper = asyncio.create_task(self._reap_loop())
        return port

    async def _reap_loop(self) -> None:
        while not self.stopped.is_set():
            await asyncio.sleep(self.tick_interval)
            await self.sweep()
            if self.exit_when_idle is not None:
                if self.leases.leases():
                    self._empty_since = None
                else:
                    self._empty_since = self._empty_since or self.clock()
                    if self.clock() - self._empty_since >= self.exit_when_idle:
                        self.stopped.set()

    async def close(self) -> None:
        self.stopped.set()
        if self._reaper:
            self._reaper.cancel()
        await self.gateway.close()
        for rt in self.runtimes.values():
            await rt.stop("hub_shutdown")
        try:
            (self.home / "hub.json").unlink()
        except OSError:
            pass
