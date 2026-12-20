"""A stdio MCP server process started by us, inside its own Job Object, with a record in the child registry."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable

from . import procinfo
from .config import ServerSpec
from .jobobject import CREATE_SUSPENDED, JobObject

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


class ChildRegistry:
    """One small file per live child we spawned. `clean` uses it to find OUR orphans; foreign PIDs are never listed."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def add(self, name: str, pid: int, ctime: int | None) -> None:
        rec = {"server": name, "pid": pid, "ctime": ctime, "by_pid": os.getpid(),
               "by_ctime": procinfo.create_time(os.getpid()), "at": time.time()}
        (self.dir / f"{pid}.json").write_text(json.dumps(rec), encoding="utf-8")

    def remove(self, pid: int) -> None:
        try:
            (self.dir / f"{pid}.json").unlink()
        except OSError:
            pass

    def records(self) -> list[dict]:
        out = []
        for f in self.dir.glob("*.json"):
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
        return out


class ManagedChild:
    def __init__(self, spec: ServerSpec, on_message: Callable[[dict], Awaitable[None]],
                 on_exit: Callable[["ManagedChild"], Awaitable[None]], log_dir: Path | None = None,
                 registry: ChildRegistry | None = None):
        self.spec, self.on_message, self.on_exit = spec, on_message, on_exit
        self.log_dir, self.registry = log_dir, registry
        self.proc: asyncio.subprocess.Process | None = None
        self.job: JobObject | None = None
        self.pid: int | None = None
        self._stopping = False
        self._tasks: list[asyncio.Task] = []

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        env = self.spec.resolve_env()
        stderr_f = None
        if self.log_dir:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            stderr_f = open(self.log_dir / f"{self.spec.name}.stderr.log", "ab")
        self.job = JobObject()
        try:
            self.proc = await asyncio.create_subprocess_exec(
                self.spec.resolve_command(), *self.spec.args, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=stderr_f or asyncio.subprocess.DEVNULL,
                env=env, cwd=self.spec.cwd, limit=1 << 24,
                creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW if sys.platform == "win32" else 0)
            self.pid = self.proc.pid
            try:
                self.job.assign_and_resume(self.pid)
            except OSError:
                self.proc.kill()
                raise
        except BaseException:
            self.job.close()
            raise
        finally:
            if stderr_f:
                stderr_f.close()
        if self.registry:
            self.registry.add(self.spec.name, self.pid, procinfo.create_time(self.pid))
        self._tasks = [asyncio.create_task(self._read_loop())]

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue  # server wrote a non-protocol line to stdout; ignore
                await self.on_message(msg)
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            if not self._stopping:
                await self._cleanup()
                await self.on_exit(self)

    async def send(self, msg: dict) -> None:
        if not self.alive or not self.proc or not self.proc.stdin:
            raise ConnectionError("server process is not running")
        self.proc.stdin.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def _cleanup(self) -> None:
        if self.job:
            self.job.terminate()  # kill leftover grandchildren (e.g. node behind npx)
            self.job.close()
            self.job = None
        if self.registry and self.pid:
            self.registry.remove(self.pid)

    async def stop(self, grace: float = 2.0) -> None:
        self._stopping = True
        if self.proc and self.proc.stdin and not self.proc.stdin.is_closing():
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        if self.proc and self.proc.returncode is None:
            try:
                await asyncio.wait_for(self.proc.wait(), grace)
            except asyncio.TimeoutError:
                pass
        await self._cleanup()  # TerminateJobObject: whole tree, regardless of the graceful result
        if self.proc:
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                pass
        for t in self._tasks:
            t.cancel()
