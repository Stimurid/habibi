from mcphub.leases import LeaseTable


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeProcs:
    """pid -> creation time of the live process."""

    def __init__(self, **live):
        self.live = {int(k[1:]): v for k, v in live.items()}

    def __call__(self, pid):
        return self.live.get(pid)


def table(procs, clock, **kw):
    return LeaseTable(clock=clock, probe=procs, **kw)


def test_counter_counts_per_server():
    c, p = Clock(), FakeProcs(p10=111, p11=222)
    t = table(p, c)
    t.acquire("scihub", "a", 10)
    t.acquire("scihub", "b", 11)
    t.acquire("plaud", "c", 10)
    assert (t.count("scihub"), t.count("plaud"), t.count("none")) == (2, 1, 0)
    t.release("a")
    assert t.count("scihub") == 1


def test_owner_death_reaps_lease_and_last_lease_stops_server():
    c, p = Clock(), FakeProcs(p10=111, p11=222)
    t = table(p, c)
    t.acquire("s", "a", 10)
    t.acquire("s", "b", 11)
    assert t.decide("s", idle_ttl=300, child_alive=True) is None
    del p.live[10]
    assert [l.end_reason for l in t.reap()] == ["owner_dead"]
    assert t.count("s") == 1 and t.decide("s", 300, True) is None      # one session left: keep serving
    del p.live[11]
    assert [l.lease_id for l in t.reap()] == ["b"]
    assert t.decide("s", 300, True) == "no_leases"                       # last lease gone: stop the server
    assert t.decide("s", 300, False) is None                             # nothing to stop


def test_pid_reuse_is_not_mistaken_for_live_owner():
    c, p = Clock(), FakeProcs(p10=111)
    t = table(p, c)
    t.acquire("s", "a", 10)                       # ctime 111 recorded at acquire
    p.live[10] = 999                              # same PID, different process (reused)
    dead = t.reap()
    assert [l.end_reason for l in dead] == ["pid_reused"] and t.count("s") == 0


def test_explicit_ctime_beats_probe_at_acquire():
    c, p = Clock(), FakeProcs(p10=999)
    t = table(p, c)
    t.acquire("s", "a", 10, owner_ctime=111)      # owner told us its real ctime; PID now belongs to someone else
    assert [l.end_reason for l in t.reap()] == ["pid_reused"]


def test_owner_already_gone_at_acquire_is_reaped():
    c, p = Clock(), FakeProcs()
    t = table(p, c)
    t.acquire("s", "a", 10)
    assert [l.end_reason for l in t.reap()] == ["owner_dead"]


def test_heartbeat_keeps_lease_alive_and_timeout_kills_it():
    c, p = Clock(), FakeProcs(p10=111)
    t = table(p, c, owned_ttl=120)
    t.acquire("s", "a", 10)
    c.t += 100
    t.heartbeat("a")
    c.t += 100                                    # 200s since acquire, 100s since heartbeat
    assert t.reap() == []
    c.t += 30                                     # 130s since heartbeat > 120
    assert [l.end_reason for l in t.reap()] == ["heartbeat_timeout"]


def test_ownerless_lease_uses_longer_ttl():
    c, p = Clock(), FakeProcs()
    t = table(p, c, owned_ttl=120, ownerless_ttl=900)
    t.acquire("s", "a")
    c.t += 500
    assert t.reap() == []
    c.t += 401
    assert [l.end_reason for l in t.reap()] == ["heartbeat_timeout"]


def test_idle_ttl_counts_from_last_call_not_from_heartbeat():
    c, p = Clock(), FakeProcs(p10=111)
    t = table(p, c)
    t.acquire("s", "a", 10)
    t.touch_call("a")
    c.t += 299
    assert t.decide("s", 300, True) is None
    t.heartbeat("a")                              # heartbeat alone must not reset idleness
    c.t += 2
    assert t.decide("s", 300, True) == "idle"
    t.touch_call("a")
    assert t.decide("s", 300, True) is None


def test_idle_uses_most_recent_call_across_leases():
    c, p = Clock(), FakeProcs(p10=1, p11=2)
    t = table(p, c)
    t.acquire("s", "a", 10)
    t.acquire("s", "b", 11)
    c.t += 250
    t.touch_call("b")
    c.t += 100                                    # a idle 350s, b idle 100s -> server not idle
    assert t.decide("s", 300, True) is None


def test_released_and_unknown_leases_do_not_resurrect():
    c, p = Clock(), FakeProcs(p10=1)
    t = table(p, c)
    t.acquire("s", "a", 10)
    t.release("a")
    assert t.heartbeat("a") is False and t.touch_call("a") is False and t.reap() == []
