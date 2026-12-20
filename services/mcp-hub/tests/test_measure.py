"""Measurement: 21 idle sessions -> 0 server processes; 1 active client -> 1."""
import asyncio

from helpers import StdioProc, alive_pids, spawned_pids, text_of, toy_spec, wait_until, write_config
from mcphub.hub import Hub

N = 21


def test_21_idle_sessions_zero_children_one_active_one_child_per_session_mode(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    cfg = write_config(tmp_path, toy_spec(tmp_path, mode="per-session", idle_ttl=60))
    first = StdioProc(home, "toy", mode="direct", config=cfg)
    first.handshake()
    first.call("tools/call", {"name": "echo", "arguments": {"text": "warm manifest"}})   # one-time manifest build
    first.close()
    wait_until(lambda: alive_pids(tmp_path) == [], 10)
    base = len(spawned_pids(tmp_path))

    shims = [StdioProc(home, "toy", mode="direct", config=cfg) for _ in range(N)]
    try:
        for s in shims:
            s.handshake()
            assert len(s.call("tools/list")["result"]["tools"]) == 4
        idle_children = len(alive_pids(tmp_path))
        print(f"MEASURE per-session: {N} idle sessions -> {idle_children} server processes "
              f"(spawned since baseline: {len(spawned_pids(tmp_path)) - base})")
        assert idle_children == 0 and len(spawned_pids(tmp_path)) == base

        shims[0].call("tools/call", {"name": "echo", "arguments": {"text": "x"}})
        active = len(alive_pids(tmp_path))
        print(f"MEASURE per-session: 1 active session -> {active} server process")
        assert active == 1
    finally:
        for s in shims:
            s.close()
    assert wait_until(lambda: alive_pids(tmp_path) == [], 15)


def test_21_sessions_through_hub_share_one_child(tmp_path):
    home = tmp_path / "home"
    home.mkdir()

    async def main():
        spec = toy_spec(tmp_path, mode="shared", idle_ttl=60)
        cfg = write_config(tmp_path, spec)
        hub = Hub({"toy": spec}, home=home, tick_interval=0.2)
        await hub.start()
        shims = []
        try:
            shims = await asyncio.to_thread(lambda: [StdioProc(home, "toy", mode="hub", config=cfg) for _ in range(N)])
            await asyncio.gather(*[asyncio.to_thread(s.handshake) for s in shims])
            await asyncio.to_thread(shims[0].call, "tools/call", {"name": "echo", "arguments": {"text": "build"}})
            assert hub.leases.count("toy") == N
            rs = await asyncio.gather(*[asyncio.to_thread(s.call, "tools/call", {"name": "pid", "arguments": {}})
                                        for s in shims[:5]])
            pids = {text_of(r) for r in rs}
            print(f"MEASURE hub: {N} sessions, 5 calling concurrently -> {len(alive_pids(tmp_path))} server process, "
                  f"distinct pids seen: {len(pids)}")
            assert len(pids) == 1 and len(alive_pids(tmp_path)) == 1 and hub.runtimes["toy"].starts == 1
            for s in shims:                       # all sessions end (stdin EOF -> DELETE) -> last lease gone
                await asyncio.to_thread(s.close)
            await asyncio.to_thread(wait_until, lambda: hub.leases.count("toy") == 0, 15)
            assert await asyncio.to_thread(wait_until, lambda: alive_pids(tmp_path) == [], 10)
        finally:
            for s in shims:
                s.p.kill()
            await hub.close()
    asyncio.run(main())
