"""On-demand lifecycle of the local llama.cpp server behind the `local` provider.

The server shares RAM and VRAM with the rest of the machine. It uses one set of weights and two 64k slots in a 128k total context.
A `local` job starts it on demand (and waits for it), and a worker unloads it again after a quiet period.

  ensure_up()  - start the server if it does not answer; waits for free VRAM and free RAM first (another heavy process, e.g. transcription,
                 may hold the GPU; browser tabs and agent sessions may hold the RAM). AIYE_LOCAL_LLM_NEED_RAM_MIB overrides the RAM threshold.
  lease()      - a running local job holds the server; the idle worker never unloads while a lease is held
  idle_worker  - supervisor thread: unload after AIYE_LOCAL_LLM_IDLE_SECONDS (default 60) without a lease and without a request in flight
  AIYE_LOCAL_LLM_AUTOSTART=off turns all of this off (the server is then managed by hand, as before).
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

BASE_URL = os.environ.get("AIYE_LOCAL_LLM_URL", "http://127.0.0.1:8089/v1")       # the PUBLIC door every client uses
# ГИМ-46 (2026-12-18): one admission arbiter for both slots and ALL clients. llama-server listens on a private backend port; the
# supervisor's arbiter (qwen4_gateway, transparent mode) owns the public port 8089 and shares one FIFO with the OpenClaw door 8793,
# so direct clients (Hub local jobs, Chiron, Projectc, Kairoskopion...) can no longer overtake a queued request. AIYE_LOCAL_LLM_ARBITER=off
# puts llama-server back on the public port (no arbiter).
ARBITER = os.environ.get("AIYE_LOCAL_LLM_ARBITER", "on").lower() != "off"
BACKEND_URL = os.environ.get("AIYE_LOCAL_LLM_BACKEND_URL") or ("http://127.0.0.1:8090/v1" if ARBITER else BASE_URL)
SERVER = os.environ.get("AIYE_LOCAL_LLM_SERVER", r"C:\AI\llm\llama-b13171-cuda12.4\llama-server.exe")
MODEL = os.environ.get("AIYE_LOCAL_LLM_MODEL",
                       r"C:\AI\llm\models\gguf\OpenUncensored_Qwen4-35B-A3B-Uncensored-IQ3_XXS.gguf")
# Vision projector (2026-11-26, owner's decision): lets the same model read images. Kept on the CPU (--no-mmproj-offload):
# the GPU has <1 GB free beside the model. Empty AIYE_LOCAL_LLM_MMPROJ, or a missing file, starts the server text-only as before.
MMPROJ = os.environ.get("AIYE_LOCAL_LLM_MMPROJ",
                        r"C:\AI\llm\models\gguf\mmproj-Qwen4-35B-A3B-f16.gguf")
LOG_DIR = Path(os.environ.get("AIYE_LOCAL_LLM_LOGS", r"C:\AI\llm\local-llm"))
ALIAS = "qwen4-35b-a3b"
TOTAL_CONTEXT = 131072
PARALLEL = int(os.environ.get("AIYE_LOCAL_LLM_PARALLEL", "2"))
if PARALLEL < 1:
    raise ValueError("AIYE_LOCAL_LLM_PARALLEL must be positive")
# Experts of the first N layers run on the CPU. 40 = all of them (owner 2026-12-12: GPU total must stay <= ~10 GiB so other software does not crash):
# measured at ctx 131072, IQ3_XXS: 31 -> 11.4 GiB total, 36 -> 9.6, 40 -> 8.5 (speed 27-37 tok/s, not separable from noise).
N_CPU_MOE = os.environ.get("AIYE_LOCAL_LLM_N_CPU_MOE", "40")
NEED_FREE_VRAM_MIB = 6500          # n-cpu-moe 40 + ctx 131072 takes ~5.8 GB (measured 2026-12-12); below this it would spill or fail to load
# RAM (2026-11-27): the server holds ~13-16 GB of RAM (Qwen4 IQ3_XXS, mmap pages in on demand; measured 2026-12-12 at n-cpu-moe 30; Qwen3.6 was ~22 GB) plus ~3 GB for the CPU vision projector. Loading it into less pushed
# the 64 GB machine into paging (Chrome tabs no longer opened). Needed free RAM = that footprint + headroom for the rest of the machine.
NEED_FREE_RAM_MIB = int(os.environ.get("AIYE_LOCAL_LLM_NEED_RAM_MIB", "0")) or None
START_TIMEOUT = 600.0              # waiting for the GPU to be free + loading the model
# Owner decision 2026-12-22: unload the resident model about a minute after the last local job (was 900 s) - it holds 13-16 GB of RAM.
IDLE_SECONDS = float(os.environ.get("AIYE_LOCAL_LLM_IDLE_SECONDS", "60"))

_start_lock = threading.Lock()
_state_lock = threading.Lock()
_active = 0
_last_used = time.monotonic()


class LocalLlmError(RuntimeError):
    pass


def autostart_enabled() -> bool:
    return os.environ.get("AIYE_LOCAL_LLM_AUTOSTART", "on").lower() != "off"


def context_per_slot() -> int:
    return TOTAL_CONTEXT // PARALLEL


def _origin(url: str | None = None) -> str:
    """Origin of llama-server itself (the private backend). Health, /slots and the process belong to the backend."""
    u = urlsplit(url or BACKEND_URL)
    return f"{u.scheme}://{u.netloc}"


def _port(url: str | None = None) -> int:
    return urlsplit(url or BACKEND_URL).port or 8089


def public_port() -> int:
    return urlsplit(BASE_URL).port or 8089


def _get(path: str, timeout: float = 4.0, origin: str | None = None) -> bytes:
    with urllib.request.urlopen((origin or _origin()) + path, timeout=timeout) as r:
        return r.read()


def up() -> bool:
    try:
        return json.loads(_get("/health")).get("status") == "ok"
    except Exception:  # noqa: BLE001 — any failure means "not up"
        return False


def request_in_flight() -> bool:
    try:
        return any(s.get("is_processing") for s in json.loads(_get("/slots")))
    except Exception:  # noqa: BLE001 — a server busy encoding an image (mmproj on the CPU) can miss the 4 s; unknown is not idle
        return True


def slot_state(timeout: float = 4.0) -> dict:
    """Occupancy of the server's slots as seen by /slots: {"known": True, "total": n, "processing": k} or {"known": False, "error": ...}.
    Unknown is NOT free: an image being encoded on the CPU or a server still loading can miss the timeout. The caller decides how to
    wait; it must never admit a request on an unknown state (ГИМ-46)."""
    try:
        slots = json.loads(_get("/slots", timeout))
    except Exception as e:  # noqa: BLE001
        return {"known": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
    if not isinstance(slots, list) or not slots:
        return {"known": False, "error": "empty /slots"}
    return {"known": True, "total": len(slots), "processing": sum(1 for s in slots if isinstance(s, dict) and s.get("is_processing"))}


def slots_full() -> bool:
    """Unknown occupancy is busy; one active request need not fill a multi-slot server."""
    st = slot_state()
    return not st["known"] or st["processing"] >= st["total"]


def maintenance_until() -> float:
    """Epoch seconds when the current maintenance window ends, 0 when there is none."""
    try:
        record = json.loads((LOG_DIR / "maintenance.json").read_text(encoding="utf-8"))
        until = float(record.get("expires_at", 0))
    except (OSError, ValueError, TypeError):
        return 0.0
    return until if until > time.time() else 0.0


def maintenance_active() -> bool:
    try:
        record = json.loads((LOG_DIR / "maintenance.json").read_text(encoding="utf-8"))
        return float(record.get("expires_at", 0)) > time.time()
    except (OSError, ValueError, TypeError):
        return False


def free_vram_mib() -> int | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total,memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15).stdout.strip().splitlines()[0]
        total, used = (int(x) for x in out.split(","))
        return total - used
    except Exception:  # noqa: BLE001 — no nvidia-smi: do not block on a check we cannot make
        return None


def free_ram_mib() -> int | None:
    """Available physical RAM (free + standby), as Task Manager's "Available". None where it cannot be read."""
    try:
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = _MemStatus()
        st.dwLength = ctypes.sizeof(st)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return None
        return int(st.ullAvailPhys // (1024 * 1024))
    except Exception:  # noqa: BLE001 — not Windows / no kernel32: do not block on a check we cannot make
        return None


def need_free_ram_mib() -> int:
    if NEED_FREE_RAM_MIB:
        return NEED_FREE_RAM_MIB
    with_vision = bool(MMPROJ and Path(MMPROJ).is_file())
    # Qwen4 IQ3_XXS, n-cpu-moe 40: trial 2026-12-23 loaded in 15 s with 18 GiB available; resident set ~6 GiB after the first answer, growing
    # toward the 13-16 GiB measured on a long run (mmap pages are evictable and count as available). The old 22/25 GiB were the Qwen3.6 figures
    # and refused every start while Chrome held ~22 GiB (gateway answered not_available for hours with the server never started).
    return (16 if with_vision else 13) * 1024 + 3 * 1024      # footprint + 3 GB headroom for the browser and the rest


def touch() -> None:
    global _last_used
    with _state_lock:
        _last_used = time.monotonic()


def _marker(root, jid) -> Path | None:
    return Path(root) / "local-llm-leases" / str(jid) if root is not None and jid else None


@contextlib.contextmanager
def lease(root=None, jid=None):
    """Held for the whole life of a local job: the idle worker leaves the server alone. A marker file per job also tells a successor
    supervisor (handover: the old one drains its jobs) that the server is in use."""
    global _active
    with _state_lock:
        _active += 1
    mk = _marker(root, jid)
    if mk is not None:
        with contextlib.suppress(OSError):
            mk.parent.mkdir(parents=True, exist_ok=True)
            mk.write_text(str(time.time()), encoding="utf-8")
    try:
        yield
    finally:
        with _state_lock:
            _active -= 1
        if mk is not None:
            with contextlib.suppress(OSError):
                mk.unlink()
        touch()


def active_leases(root=None) -> int:
    with _state_lock:
        n = _active
    if root is not None:                    # markers of other processes' jobs; a marker whose job is no longer RUNNING is a crash leftover
        with contextlib.suppress(OSError):
            for f in (Path(root) / "local-llm-leases").iterdir():
                if time.time() - f.stat().st_mtime > 6 * 3600:
                    continue
                try:
                    state = json.loads((Path(root) / "jobs" / f.name / "status.json").read_text(encoding="utf-8")).get("state")
                except (OSError, ValueError):
                    state = None
                if state in ("RUNNING", "QUEUED", None) and not (state is None and (Path(root) / "jobs").exists()):
                    n += 1
    return n


def _spawn(parallel: int | None = None) -> subprocess.Popen:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "LLAMA_ARG_CHAT_TEMPLATE_KWARGS": '{"enable_thinking":false}'}   # thinking off: the hub needs plain answers
    argv = [SERVER, "-m", MODEL, "--host", "127.0.0.1", "--port", str(_port()), "--jinja", "-ngl", "99", "--n-cpu-moe", N_CPU_MOE,
            "-c", str(TOTAL_CONTEXT), "-np", str(parallel if parallel is not None else PARALLEL), "--alias", ALIAS]
    if MMPROJ and Path(MMPROJ).is_file():
        argv += ["--mmproj", MMPROJ, "--no-mmproj-offload"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=open(LOG_DIR / "server.out", "ab"),
                            stderr=open(LOG_DIR / "server.err", "ab"), creationflags=flags, close_fds=True)


def ensure_up(timeout: float = START_TIMEOUT, sleep=time.sleep, *, fail_fast_ram: bool = False) -> bool:
    """True if this call started the server, False if it was already up. Raises LocalLlmError when it cannot be brought up in time."""
    touch()
    if up():
        return False
    with _start_lock:
        if up():
            return False
        deadline = time.monotonic() + timeout
        while True:                      # never two copies: a pre-arbiter server on the public port is stopped once idle, not doubled
            legacy = legacy_public_server_idle()
            if legacy is None:
                break
            if legacy:
                stop(public_port())
                break
            if time.monotonic() > deadline:
                raise LocalLlmError(f"a pre-arbiter llama-server on :{public_port()} is still processing; not starting a second copy")
            sleep(5)
        while True:                      # another heavy process (transcription) may hold the GPU or the RAM: wait for it, do not fight it
            free = free_vram_mib()
            ram, need_ram = free_ram_mib(), need_free_ram_mib()
            gpu_ok = free is None or free >= NEED_FREE_VRAM_MIB
            ram_ok = ram is None or ram >= need_ram
            if gpu_ok and ram_ok:
                break
            # The OpenClaw fallback chain can use another provider immediately.
            # Check under the same start lock so an in-progress load is not rejected.
            if fail_fast_ram and not ram_ok:
                raise LocalLlmError(f"RAM busy: {ram} MiB available, the local model needs {need_ram} MiB")
            if time.monotonic() > deadline:
                if not gpu_ok:
                    raise LocalLlmError(f"GPU busy: {free} MiB free, the local model needs {NEED_FREE_VRAM_MIB} MiB (another heavy process, e.g. transcription)")
                raise LocalLlmError(f"RAM busy: {ram} MiB available, the local model needs {need_ram} MiB (close browser tabs or other sessions)")
            sleep(15)
        proc = _spawn()
        while time.monotonic() < deadline:
            if up():
                touch()
                return True
            if proc.poll() is not None:
                raise LocalLlmError(f"llama-server exited with code {proc.returncode} while loading (see {LOG_DIR / 'server.err'})")
            sleep(5)
        raise LocalLlmError(f"llama-server did not become healthy in {int(timeout)} s")


def stop(port: int | None = None) -> bool:
    """Stop the server bound to our backend port, or to `port` (works for one started by hand too). True if a process was found and stopped."""
    script = ("$p = Get-CimInstance Win32_Process -Filter \"Name='llama-server.exe'\" | "
              f"Where-Object {{ $_.CommandLine -match '--port {int(port or _port())}( |$)' }}; "
              "if ($p) { $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; 'stopped' }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60).stdout
    except Exception:  # noqa: BLE001
        return False
    return "stopped" in out


def idle_seconds() -> float:
    with _state_lock:
        return time.monotonic() - _last_used


def legacy_public_server_idle() -> bool | None:
    """A llama-server started before the arbiter still holds the public port: True when it answers and processes nothing,
    False when it is busy, None when there is none (or the arbiter is off)."""
    if not ARBITER or public_port() == _port():
        return None
    origin = f"http://127.0.0.1:{public_port()}"
    try:
        with urllib.request.urlopen(origin + "/slots", timeout=4.0) as r:
            if r.headers.get("X-Qwen4-Arbiter"):
                return None                   # the arbiter is already on the public port
            slots = json.loads(r.read())
    except Exception:  # noqa: BLE001 — nothing there
        return None
    if not isinstance(slots, list):
        return None
    return not any(isinstance(s, dict) and s.get("is_processing") for s in slots)


def unload_if_idle(emit=None, root=None) -> bool:
    if maintenance_active():
        return False
    if legacy_public_server_idle() and not active_leases(root):
        # migration to the arbiter layout: free the public port; the next request starts the server on the backend port
        if stop(public_port()) and emit:
            emit("LOCAL_LLM_LEGACY_PORT_FREED", port=public_port())
    if not autostart_enabled() or active_leases(root) or idle_seconds() < IDLE_SECONDS or not up() or request_in_flight():
        return False
    stopped = stop()
    if stopped and emit:
        emit("LOCAL_LLM_UNLOADED", idle_seconds=int(idle_seconds()))
    return stopped


def idle_worker(root, stop_event: threading.Event, emit=None, interval: float = 15.0) -> None:
    touch()                              # a server found already running at supervisor start gets a full idle window
    while not stop_event.is_set():
        with contextlib.suppress(Exception):
            unload_if_idle(emit, root)
        stop_event.wait(interval)
