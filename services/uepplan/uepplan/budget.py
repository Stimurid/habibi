from __future__ import annotations

import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any


class BudgetExceeded(RuntimeError):
    pass


class BudgetStore:
    """Small local reservation ledger. Reservations are idempotent across restarts."""

    def __init__(self, path: Path, *, lock_timeout: float = 2.0, stale_after: float = 30.0):
        self.path = path
        self.lock_path = path.with_suffix(path.suffix + ".lock")
        self.lock_timeout = lock_timeout
        self.stale_after = stale_after
        self.owner_token = f"{os.getpid()}-{uuid.uuid4().hex}"

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            process_query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True  # fail closed when liveness cannot be established
                return exit_code.value == still_active
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def _recover_stale_lock(self) -> bool:
        try:
            info = json.loads(self.lock_path.read_text(encoding="utf-8"))
            age = time.time() - float(info["created_epoch"])
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return False
        if age < self.stale_after or self._pid_alive(pid):
            return False
        try:
            self.lock_path.unlink()
            return True
        except FileNotFoundError:
            return True

    def _acquire(self) -> None:
        deadline = time.monotonic() + self.lock_timeout
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                payload = json.dumps({"pid": os.getpid(), "owner_token": self.owner_token,
                                      "created_epoch": time.time()}).encode("utf-8")
                os.write(fd, payload)
                os.fsync(fd)
                os.close(fd)
                return
            except FileExistsError:
                if self._recover_stale_lock():
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError("budget reservation lock timeout")
                time.sleep(0.01)

    def _release(self) -> None:
        try:
            info = json.loads(self.lock_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if info.get("owner_token") == self.owner_token:
            self.lock_path.unlink(missing_ok=True)

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": "UEP_BUDGET_RESERVATIONS_v0.1", "scopes": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, state: dict[str, Any]) -> None:
        temp = self.path.with_suffix(self.path.suffix + f".{self.owner_token}.tmp")
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)
        # POSIX can fsync a directory. Windows stdlib cannot provide equivalent
        # directory-handle durability, so the prototype does not claim crash durability there.
        if os.name != "nt":
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

    def reserve(self, *, scope_id: str, reservation_id: str, original: dict[str, float],
                fraction: float, cost: dict[str, float]) -> dict[str, Any]:
        if (not scope_id or not reservation_id or not isinstance(fraction, (int, float))
                or isinstance(fraction, bool) or not math.isfinite(float(fraction)) or not 0 <= fraction <= 1):
            raise ValueError("invalid reservation identity or fraction")
        for values in (original, cost):
            if any(not isinstance(v, (int, float)) or isinstance(v, bool)
                   or not math.isfinite(float(v)) or float(v) < 0 for v in values.values()):
                raise ValueError("budget values must be finite and non-negative")
        self._acquire()
        try:
            state = self._read()
            scope = state["scopes"].setdefault(scope_id, {"original": original, "fraction": fraction,
                                                           "reservations": {}})
            if scope["original"] != original or float(scope["fraction"]) != float(fraction):
                raise ValueError("budget scope definition changed")
            existing = scope["reservations"].get(reservation_id)
            if existing:
                if existing["cost"] != cost:
                    raise ValueError("reservation id reused with different cost")
                status = "ALREADY_CONSUMED" if existing["state"] == "CONSUMED" else "ALREADY_RESERVED"
                return {"status": status, "reservation_id": reservation_id, "cost": cost}
            used: dict[str, float] = {}
            for reservation in scope["reservations"].values():
                if reservation["state"] in ("RESERVED", "CONSUMED"):
                    for unit, amount in reservation["cost"].items():
                        used[unit] = used.get(unit, 0) + float(amount)
            for unit, amount in cost.items():
                cap = float(original.get(unit, 0)) * fraction
                if used.get(unit, 0) + float(amount) > cap:
                    raise BudgetExceeded(f"shared research reserve exceeded for {unit}")
            scope["reservations"][reservation_id] = {"cost": cost, "state": "RESERVED"}
            self._write(state)
            return {"status": "RESERVED", "reservation_id": reservation_id, "cost": cost}
        finally:
            self._release()

    def consume(self, *, scope_id: str, reservation_id: str) -> dict[str, Any]:
        self._acquire()
        try:
            state = self._read()
            reservation = state["scopes"][scope_id]["reservations"][reservation_id]
            reservation["state"] = "CONSUMED"
            self._write(state)
            return {"status": "CONSUMED", "reservation_id": reservation_id, "cost": reservation["cost"]}
        finally:
            self._release()

