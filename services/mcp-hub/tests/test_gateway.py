"""Integration: several clients through the gateway share ONE toy server process."""
import asyncio
import http.client
import json
import threading

from helpers import alive_pids, rpc, spawned_pids, text_of, toy_spec, wait_until
from mcphub import procinfo
from mcphub.hub import Hub

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}


def call(port, tok, sid, name, args, mid, token=None):
    params = {"name": name, "arguments": args}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return rpc(port, tok, "toy", {"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": params}, sid)


async def connect(hub, n):
    sids = []
    for _ in range(n):
        st, sid, msgs = await asyncio.to_thread(rpc, hub.gateway.port, hub.token, "toy", INIT)
        assert st == 200 and msgs[0]["result"]["serverInfo"]["name"] == "toy"
        await asyncio.to_thread(rpc, hub.gateway.port, hub.token, "toy",
                                {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        sids.append(sid)
    return sids


def test_three_clients_one_process_no_mixups_cancel_isolated_then_cleanup(tmp_path):
    async def main():
        hub = Hub({"toy": toy_spec(tmp_path, idle_ttl=30)}, home=tmp_path / "home", tick_interval=0.1)
        await hub.start()
        port, tok = hub.gateway.port, hub.token
        try:
            a, b, c = await connect(hub, 3)
            # --- one process serves everybody
            pids = await asyncio.gather(*[asyncio.to_thread(call, port, tok, s, "pid", {}, 10 + i)
                                          for i, s in enumerate((a, b, c))])
            assert len({text_of(m[2][0]) for m in pids}) == 1
            assert len(spawned_pids(tmp_path)) == 1 and hub.runtimes["toy"].starts == 1

            # --- replies are not mixed up: 3 clients x 15 concurrent calls, deliberately colliding client ids
            async def burst(sid, tag):
                rs = await asyncio.gather(*[asyncio.to_thread(call, port, tok, sid, "echo", {"text": f"{tag}-{i}"}, 100 + i)
                                            for i in range(15)])
                for i, (st, _, msgs) in enumerate(rs):
                    assert st == 200 and msgs[0]["id"] == 100 + i and text_of(msgs[0]) == f"{tag}-{i}"
            await asyncio.gather(burst(a, "A"), burst(b, "B"), burst(c, "C"))

            # --- cancellation of A's slow call does not affect B and C
            slow_result = {}

            def slow():
                try:
                    slow_result["r"] = call(port, tok, a, "slow", {"seconds": 5}, 777)
                except Exception as e:  # connection closed without a response is the expected outcome
                    slow_result["e"] = e
            th = threading.Thread(target=slow)
            th.start()
            await asyncio.sleep(0.4)
            assert hub.runtimes["toy"].pending                          # the slow call is in flight upstream
            await asyncio.to_thread(rpc, port, tok, "toy", {"jsonrpc": "2.0", "method": "notifications/cancelled",
                                                           "params": {"requestId": 777, "reason": "test"}}, a)
            st, _, msgs = await asyncio.to_thread(call, port, tok, b, "echo", {"text": "still-alive"}, 5)
            assert text_of(msgs[0]) == "still-alive"
            th.join(10)
            assert not th.is_alive() and "r" not in slow_result or slow_result["r"][2] == []
            await asyncio.sleep(0.3)
            stats = json.loads(text_of((await asyncio.to_thread(call, port, tok, c, "stats", {}, 6))[2][0]))
            assert len(stats["cancelled"]) == 1 and stats["completed"] == 0   # server saw exactly one cancel; nothing else died
            assert not hub.runtimes["toy"].pending

            # --- last client leaves -> process terminated
            child_pid = hub.runtimes["toy"].child.pid
            for sid in (a, b):
                await hub.end_session(hub.gateway.sessions[sid])
            assert hub.runtimes["toy"].child_alive                      # c still holds a lease
            await hub.end_session(hub.gateway.sessions[c])
            assert await asyncio.to_thread(wait_until, lambda: procinfo.create_time(child_pid) is None, 10)
            assert not hub.runtimes["toy"].child_alive
            assert ("stop", "no_leases") in hub.runtimes["toy"].events
        finally:
            await hub.close()
        assert alive_pids(tmp_path) == []
    asyncio.run(main())


def test_idle_ttl_stops_child_and_next_call_restarts_it(tmp_path):
    async def main():
        hub = Hub({"toy": toy_spec(tmp_path, idle_ttl=1.0)}, home=tmp_path / "home", tick_interval=0.1)
        await hub.start()
        try:
            (sid,) = await connect(hub, 1)
            first = text_of((await asyncio.to_thread(call, hub.gateway.port, hub.token, sid, "pid", {}, 2))[2][0])
            assert await asyncio.to_thread(wait_until, lambda: not hub.runtimes["toy"].child_alive, 10)         # idle -> stopped
            assert hub.leases.count("toy") == 1                                         # lease itself survives idleness
            assert procinfo.create_time(int(first)) is None
            second = text_of((await asyncio.to_thread(call, hub.gateway.port, hub.token, sid, "pid", {}, 3))[2][0])
            assert second != first and hub.runtimes["toy"].starts == 2                  # transparent lazy restart
        finally:
            await hub.close()
        assert alive_pids(tmp_path) == []
    asyncio.run(main())


def test_dead_owner_lease_is_swept_and_child_stopped(tmp_path):
    """Owner PID of the lease disappears (agent crashed, no DELETE): hub sweeps it and stops the server."""
    async def main():
        hub = Hub({"toy": toy_spec(tmp_path, idle_ttl=60)}, home=tmp_path / "home", tick_interval=0.1)
        await hub.start()
        try:
            (sid,) = await connect(hub, 1)
            await asyncio.to_thread(call, hub.gateway.port, hub.token, sid, "echo", {"text": "x"}, 2)
            assert hub.runtimes["toy"].child_alive
            hub.leases.get(sid).owner_ctime = 1          # pretend the PID was recycled by another process
            assert await asyncio.to_thread(wait_until, lambda: not hub.runtimes["toy"].child_alive, 10)
            assert hub.leases.count("toy") == 0 and sid not in hub.gateway.sessions
        finally:
            await hub.close()
    asyncio.run(main())


def test_progress_notifications_keep_clients_own_token_and_route_to_right_client(tmp_path):
    async def main():
        hub = Hub({"toy": toy_spec(tmp_path, idle_ttl=30)}, home=tmp_path / "home", tick_interval=0.1)
        await hub.start()
        try:
            a, b = await connect(hub, 2)
            # both clients use the SAME progress token string; each must see only its own stream
            ra, rb = await asyncio.gather(
                asyncio.to_thread(call, hub.gateway.port, hub.token, a, "slow", {"seconds": 0.5}, 1, "tok"),
                asyncio.to_thread(call, hub.gateway.port, hub.token, b, "slow", {"seconds": 0.5}, 1, "tok"))
            for r in (ra, rb):
                msgs = r[2]
                assert msgs[-1]["id"] == 1 and text_of(msgs[-1]) == "slow-done"
                prog = [m for m in msgs if m.get("method") == "notifications/progress"]
                assert prog and all(m["params"]["progressToken"] == "tok" for m in prog)
        finally:
            await hub.close()
    asyncio.run(main())


def test_security_token_origin_host_and_session_rules(tmp_path):
    async def main():
        hub = Hub({"toy": toy_spec(tmp_path)}, home=tmp_path / "home", tick_interval=0.1)
        await hub.start()
        port = hub.gateway.port

        def raw(method, path, headers):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request(method, path, json.dumps(INIT), headers)
            r = c.getresponse(); r.read(); c.close()
            return r.status
        try:
            ok = {"Authorization": f"Bearer {hub.token}"}
            assert await asyncio.to_thread(raw, "POST", "/mcp/toy", {}) == 401
            assert await asyncio.to_thread(raw, "POST", "/mcp/toy", {"Authorization": "Bearer nope"}) == 401
            assert await asyncio.to_thread(raw, "POST", "/mcp/toy", {**ok, "Origin": "http://evil.example"}) == 403
            assert await asyncio.to_thread(raw, "POST", "/mcp/toy", {**ok, "Host": "evil.example"}) == 403
            assert await asyncio.to_thread(raw, "GET", "/mcp/toy", ok) == 405
            assert await asyncio.to_thread(raw, "POST", "/mcp/unknown", ok) == 404
            # non-initialize request without a session id -> 400; with an unknown one -> 404 (client must re-initialize)
            ping = {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}
            assert (await asyncio.to_thread(rpc, port, hub.token, "toy", ping))[0] == 400
            assert (await asyncio.to_thread(rpc, port, hub.token, "toy", ping, "bogus"))[0] == 404
            assert hub.gateway.host == "127.0.0.1"
        finally:
            await hub.close()
    asyncio.run(main())
