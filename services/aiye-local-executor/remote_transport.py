"""Process transports for the executor: unchanged local Popen and detached SSH worker."""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Callable

import remote_host
import trace_capture


@dataclass
class LaunchResult:
    pid: int | None
    exit_code: int | None
    status: str
    reason: str


IDLE_CHECK_EVERY = 10      # loop ticks (0.5 s each) between two looks at the logs
CPU_PROGRESS_EPSILON = 0.01   # seconds of CPU time that count as "the process tree is working"


def log_size(*paths: Path) -> int:
    """Total bytes of the job's log files: a job that is working keeps growing them, a hung one does not."""
    total = 0
    for path in paths:
        with contextlib.suppress(OSError):
            total += path.stat().st_size
    return total


def live_work_cpu(pid: int) -> tuple[bool, float]:
    """(measurable, cpu_seconds): cumulative CPU time of the job's process tree (root included).

    The idle kill needs PROOF that the job is not working (K12, owner 2026-12-22): no log growth AND
    no CPU progress. A probe that cannot answer returns measurable=False, and then the job is not killed.
    """
    import diagnose
    return diagnose.live_work_signal(pid)


class LocalTransport:
    host = "local"

    def launch(self, *, argv: list[str], feed: bytes | None, workdir: Path, folder: Path,
               max_seconds: float, env: dict[str, str], on_start: Callable[[int], None],
               stop_tree: Callable[[int], None], stream_json: bool = False,
               max_turns: int | None = None, idle_seconds: float = 0) -> LaunchResult:
        output, errors = folder / "stdout.log", folder / "stderr.log"
        # stream_json (claude -p --output-format stream-json --verbose, HUB-TURN-TRACE-001) is detected
        # by the caller from the actual argv, never guessed from the agent name: a reader thread drains
        # stdout into trace.jsonl (bounded, tool name + truncated arg only) while this thread keeps
        # polling for cancel/deadline exactly as before; stdout.log is reconstructed at the end to the
        # same contract --output-format text used to produce (final answer, or the literal
        # 'Error: Reached max turns (N)' line), so every other caller/test sees no difference at all.
        fo = None if stream_json else output.open("wb")
        capture: trace_capture.StreamCapture | None = None
        reader: threading.Thread | None = None
        try:
            with errors.open("wb") as fe:
                flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
                proc = subprocess.Popen(argv, cwd=str(workdir), stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                                        stdout=subprocess.PIPE if stream_json else fo, stderr=fe,
                                        creationflags=flags, shell=False, env=env)
                if stream_json:
                    capture = trace_capture.StreamCapture(folder / "trace.jsonl", max_turns)
                    reader = threading.Thread(target=capture.consume, args=(proc.stdout,), daemon=True)
                    reader.start()
                on_start(proc.pid)
                if feed is not None:
                    try:
                        proc.stdin.write(feed)
                        proc.stdin.close()
                    except BrokenPipeError:
                        pass
                deadline = time.monotonic() + max_seconds
                reason = status = ""
                last_size, last_move, ticks = -1, time.monotonic(), 0
                last_cpu: float | None = None
                cpu_readable = False
                if idle_seconds:
                    # the baseline is taken at the job's start, so the FIRST comparison already spans the
                    # whole idle window (a job that worked and then went quiet must not be killed early)
                    cpu_readable, last_cpu = live_work_cpu(proc.pid)
                while proc.poll() is None:
                    if (folder / "cancel.request").exists():
                        reason, status = "cancellation requested", "CANCELLED"
                        stop_tree(proc.pid)
                        break
                    if time.monotonic() >= deadline:
                        reason, status = "wall-clock limit reached", "TIMED_OUT"
                        stop_tree(proc.pid)
                        break
                    if (folder / "token-cap.request").exists():     # job_token_cap.py: the job's measured spend hit its ceiling
                        reason, status = "token cap reached", "TIMED_OUT"
                        stop_tree(proc.pid)
                        break
                    if idle_seconds:
                        ticks += 1
                        if ticks % IDLE_CHECK_EVERY == 0:          # look at the logs every ~5 s
                            size = log_size(output, errors, folder / "trace.jsonl")
                            ok, cpu_now = live_work_cpu(proc.pid)
                            if ok:
                                cpu_readable = True
                            cpu_moved = bool(cpu_readable and last_cpu is not None
                                             and (cpu_now - last_cpu) > CPU_PROGRESS_EPSILON)
                            if size != last_size or cpu_moved:
                                # the job is alive: its logs grew, or its process tree burned CPU
                                last_size, last_move = size, time.monotonic()
                                if ok:
                                    last_cpu = cpu_now
                            elif time.monotonic() - last_move >= idle_seconds:
                                if not cpu_readable:
                                    # no CPU signal: the idle kill needs proof, so the job lives on
                                    # (the wall-clock limit stays as the backstop)
                                    last_move = time.monotonic()
                                else:
                                    reason = (f"idle limit: nothing written to the logs and no CPU progress in the "
                                              f"process tree for {int(idle_seconds)} s (a hung connection?)")
                                    status = "TIMED_OUT"
                                    stop_tree(proc.pid)
                                    break
                    time.sleep(0.5)
                exit_code = None
                try:
                    exit_code = proc.wait(timeout=4)
                except Exception:
                    # taskkill can fail in a constrained test/account session; never leave the
                    # child holding the job logs after a terminal cancel/deadline decision.
                    with contextlib.suppress(Exception):
                        proc.kill()
                        exit_code = proc.wait(timeout=2)
                if not reason:
                    status = "SUCCEEDED" if exit_code == 0 else "FAILED"
                    reason = "exit=0" if exit_code == 0 else "agent exited nonzero"
        finally:
            if fo is not None:
                fo.close()
        if capture is not None:
            if reader is not None:
                reader.join(timeout=10)
            output.write_text(capture.resolved_stdout_text(), encoding="utf-8")
            trace_capture.write_summary(folder / "trace_summary.json", capture.summary())
        return LaunchResult(proc.pid, exit_code, status, reason)


def remote_command(agent: str, model: str, remote_dir: str) -> tuple[list[str], bool, dict[str, str]]:
    """Remote CLI contract. The worker adds %APPDATA%\npm to PATH itself."""
    if agent == "codex":
        args = ["codex", "exec", "-C", remote_dir, "--sandbox", "read-only",
                "--skip-git-repo-check", "-"]
        if model:
            args[2:2] = ["-m", model]
        return args, True, {}
    if agent == "claude":
        args = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "plan",
                "--no-session-persistence", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--tools", "Read,Glob,Grep"]
        if model:
            args += ["--model", model]
        return args, True, {}
    if agent == "opencode":
        cfg = {"permission": {"edit": "deny", "bash": "deny", "webfetch": "deny", "task": "deny"}}
        return ["opencode", "run", "Read prompt.txt and answer its bounded task.", "--dir", remote_dir,
                "--file", remote_dir + r"\prompt.txt"], False, {
                    "OPENCODE_CONFIG_CONTENT": json.dumps(cfg, separators=(",", ":")),
                    "OPENCODE_DISABLE_CLAUDE_CODE": "1"}
    raise ValueError(f"agent {agent} is not supported on a remote host")


class SshTransport:
    def __init__(self, root: Path, host: str, *, ssh: remote_host.Ssh | None = None,
                 reconnect_seconds: float = remote_host.RECONNECT_SECONDS, poll_seconds: float = 2.5):
        self.root, self.host = Path(root), host
        self.ssh = ssh or remote_host.Ssh()
        self.reconnect_seconds, self.poll_seconds = reconnect_seconds, poll_seconds

    def launch(self, *, argv: list[str], feed: bytes | None, workdir: Path, folder: Path,
               max_seconds: float, env: dict[str, str], on_start: Callable[[int], None],
               stop_tree: Callable[[int], None], agent: str, model: str = "",
               stream_json: bool = False, max_turns: int | None = None, idle_seconds: float = 0) -> LaunchResult:
        del argv, env, stop_tree  # remote argv/env are deliberately rebuilt: no local secret inheritance
        del idle_seconds  # the idle kill watches local log files; the remote worker keeps its own wall-clock limit
        del stream_json, max_turns  # HUB-TURN-TRACE-001 is a local-transport feature; the remote worker still runs --output-format text
        cfg = remote_host.load_hosts(self.root)[self.host]
        found = remote_host.status(self.root, self.host, ssh=self.ssh)
        if not found["ready"]:
            return LaunchResult(None, None, "INTERRUPTED", "remote host not ready: " + found["reason"])
        ip = found["ip"]
        jid = folder.name
        remote_dir = cfg["workdir"].rstrip("\\/") + "\\jobs\\" + jid
        command, stdin_prompt, remote_env = remote_command(agent, model, remote_dir)
        body = (feed.decode("utf-8", errors="replace") if feed is not None else
                (workdir / "AIYE_EXECUTOR_TASK.md").read_text(encoding="utf-8"))
        # The remote machine has no AORUS bootstrap. All observed ecology context is already embedded by the hub.
        body = ("REMOTE AUDIT NOTE: Do not open AORUS-only absolute paths or ~/.aiye/world/bootstrap. "
                "Use the embedded cold-entry evidence below and report unavailable sources as UNKNOWN.\n\n" + body)
        local_prompt = folder / "remote-prompt.txt"
        local_prompt.write_text(body, encoding="utf-8")
        worker = Path(__file__).with_name("worker.ps1")
        self.ssh.run(cfg, ip, f"New-Item -ItemType Directory -Force -LiteralPath '{remote_dir}' | Out-Null", timeout=5)
        self.ssh.copy_to(cfg, ip, worker, remote_dir + r"\worker.ps1")
        self.ssh.copy_to(cfg, ip, local_prompt, remote_dir + r"\prompt.txt")
        launch = {"argv": command, "env": remote_env, "stdin_prompt": stdin_prompt,
                  "max_seconds": int(max_seconds), "job_dir": remote_dir}
        encoded = base64.b64encode(json.dumps(launch).encode("utf-8")).decode("ascii")
        start = (f"$a=@('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',"
                 f"'{remote_dir}\\worker.ps1','-ConfigBase64','{encoded}'); "
                 "Start-Process powershell.exe -WindowStyle Hidden -ArgumentList $a; "
                 f"1..20|ForEach-Object{{if(Test-Path -LiteralPath '{remote_dir}\\pid'){{return}};Start-Sleep -Milliseconds 100}}; "
                 f"if(Test-Path -LiteralPath '{remote_dir}\\pid'){{Get-Content -Raw -LiteralPath '{remote_dir}\\pid'}}")
        started = self.ssh.run(cfg, ip, start, timeout=8)
        with contextlib.suppress(ValueError):
            remote_pid = int(started.stdout.strip())
        on_start(locals().get("remote_pid", 0))
        deadline = time.monotonic() + max_seconds
        disconnected_at: float | None = None
        cancelled = False
        while True:
            try:
                if (folder / "cancel.request").exists() and not cancelled:
                    self.ssh.run(cfg, ip, f"New-Item -ItemType File -Force -LiteralPath '{remote_dir}\\cancel.request' | Out-Null", timeout=4)
                    cancelled = True
                p = self.ssh.run(cfg, ip,
                    f"if(Test-Path -LiteralPath '{remote_dir}\\status.json'){{Get-Content -Raw -LiteralPath '{remote_dir}\\status.json'}}",
                    timeout=5)
                disconnected_at = None
                text = p.stdout.strip()
                for name in ("stdout.log", "stderr.log"):
                    with contextlib.suppress(Exception):
                        self.ssh.copy_from(cfg, ip, remote_dir + "\\" + name, folder / name)
                if text:
                    state = json.loads(text)
                    if state.get("state") in {"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"}:
                        return LaunchResult(state.get("pid"), state.get("exit_code"), state["state"], state.get("reason", ""))
            except (OSError, subprocess.SubprocessError, ConnectionError, ValueError, json.JSONDecodeError):
                disconnected_at = disconnected_at or time.monotonic()
                if time.monotonic() - disconnected_at >= self.reconnect_seconds:
                    return LaunchResult(None, None, "INTERRUPTED", "remote connection lost beyond reconnect window")
            if time.monotonic() >= deadline + 15:
                return LaunchResult(None, None, "TIMED_OUT", "remote worker did not report deadline completion")
            time.sleep(self.poll_seconds)


def launch_process(transport: LocalTransport | SshTransport, **kwargs: Any) -> LaunchResult:
    return transport.launch(**kwargs)
