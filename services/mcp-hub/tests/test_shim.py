"""Lazy shim: initialize / tools/list never start the server; the first tools/call does; idle stops it."""
import subprocess
import sys
import os

from helpers import (ROOT, StdioProc, alive_pids, spawned_pids, text_of, toy_spec, wait_until, write_config)


def warm(home, cfg, name="toy"):
    env = {**os.environ, "MCP_HUB_HOME": str(home), "PYTHONPATH": str(ROOT)}
    r = subprocess.run([sys.executable, "-m", "mcphub", "warm", name, "--config", str(cfg)], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_lazy_lifecycle(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    spec = toy_spec(tmp_path, mode="per-session", idle_ttl=1.0)
    cfg = write_config(tmp_path, spec)
    assert "echo" in warm(home, cfg)                           # builds the manifest, then stops the server
    assert len(spawned_pids(tmp_path)) == 1 and alive_pids(tmp_path) == []

    sh = StdioProc(home, "toy", mode="direct", config=cfg)
    try:
        init = sh.handshake()
        assert init["result"]["serverInfo"]["name"] == "toy" and init["result"]["protocolVersion"] == "2025-06-18"
        tools = sh.call("tools/list")["result"]["tools"]
        assert {t["name"] for t in tools} == {"echo", "pid", "slow", "stats"}
        assert sh.call("ping")["result"] == {}
        assert len(spawned_pids(tmp_path)) == 1 and alive_pids(tmp_path) == []     # 0 children after init + list + ping

        r1 = sh.call("tools/call", {"name": "pid", "arguments": {}})
        assert len(alive_pids(tmp_path)) == 1 and len(spawned_pids(tmp_path)) == 2  # first call started it
        assert str(alive_pids(tmp_path)[0]) == text_of(r1)

        assert wait_until(lambda: alive_pids(tmp_path) == [], 10)                   # idle ttl 1s -> child gone
        r2 = sh.call("tools/call", {"name": "echo", "arguments": {"text": "again"}})
        assert text_of(r2) == "again" and len(spawned_pids(tmp_path)) == 3          # started again on demand
        assert len(alive_pids(tmp_path)) == 1
    finally:
        sh.close()
    assert wait_until(lambda: alive_pids(tmp_path) == [], 10)                       # session ended -> child gone


def test_manifest_invalidated_when_command_changes(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    cfg = write_config(tmp_path, toy_spec(tmp_path, mode="per-session", idle_ttl=1.0, version="1.0"))
    warm(home, cfg)
    base = len(spawned_pids(tmp_path))
    sh = StdioProc(home, "toy", mode="direct", config=cfg)
    try:
        assert sh.handshake()["result"]["serverInfo"]["version"] == "1.0"
        assert len(spawned_pids(tmp_path)) == base          # cache hit: no start
    finally:
        sh.close()
    cfg = write_config(tmp_path, toy_spec(tmp_path, mode="per-session", idle_ttl=1.0, version="2.0"))  # new env -> new key
    sh = StdioProc(home, "toy", mode="direct", config=cfg)
    try:
        assert sh.handshake()["result"]["serverInfo"]["version"] == "2.0"
        assert len(spawned_pids(tmp_path)) == base + 1      # cache miss: server had to be started to learn the manifest
    finally:
        sh.close()


def test_shim_exit_kills_its_child_even_without_goodbye(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    cfg = write_config(tmp_path, toy_spec(tmp_path, mode="per-session", idle_ttl=60))
    sh = StdioProc(home, "toy", mode="direct", config=cfg)
    sh.handshake()
    sh.call("tools/call", {"name": "echo", "arguments": {"text": "x"}})
    assert len(alive_pids(tmp_path)) == 1
    subprocess.run(["taskkill", "/PID", str(sh.p.pid), "/F"], capture_output=True)   # agent-side crash of the shim: no cleanup code runs
    assert wait_until(lambda: alive_pids(tmp_path) == [], 10)                          # Job Object closed -> child dies
