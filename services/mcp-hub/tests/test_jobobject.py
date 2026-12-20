"""Job Object: a dispatcher that dies hard must not leave its children (nor grandchildren) behind."""
import subprocess
import sys
import textwrap

import pytest

from helpers import ROOT, wait_until
from mcphub import procinfo

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")

# Child = python that spawns a grandchild python and sleeps. Parent assigns child to a job, prints pids, sleeps.
PARENT = textwrap.dedent("""
    import subprocess, sys, time
    sys.path.insert(0, {root!r})
    from mcphub.jobobject import JobObject, CREATE_SUSPENDED
    code = "import subprocess,sys,time; g=subprocess.Popen([sys.executable,'-c','import time; time.sleep(300)']); print(g.pid, flush=True); time.sleep(300)"
    job = JobObject()
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, creationflags=CREATE_SUSPENDED)
    job.assign_and_resume(p.pid)
    gpid = int(p.stdout.readline())
    print(p.pid, gpid, job.active_processes(), flush=True)
    time.sleep(300)
""")


def test_hard_kill_of_dispatcher_kills_child_and_grandchild():
    parent = subprocess.Popen([sys.executable, "-c", PARENT.format(root=str(ROOT))], stdout=subprocess.PIPE, text=True)
    try:
        child, grandchild, active = map(int, parent.stdout.readline().split())
        assert procinfo.create_time(child) is not None and procinfo.create_time(grandchild) is not None
        assert active >= 2                                     # child + grandchild are inside the job
        subprocess.run(["taskkill", "/PID", str(parent.pid), "/F"], capture_output=True)   # hard kill, no cleanup runs
        parent.wait(10)
        assert wait_until(lambda: procinfo.create_time(child) is None, 10), "child leaked"
        assert wait_until(lambda: procinfo.create_time(grandchild) is None, 10), "grandchild leaked"
    finally:
        parent.kill()


def test_terminate_kills_only_its_own_job():
    from mcphub.jobobject import CREATE_SUSPENDED, JobObject
    sleeper = [sys.executable, "-c", "import time; time.sleep(300)"]
    j1, j2 = JobObject(), JobObject()
    p1 = subprocess.Popen(sleeper, creationflags=CREATE_SUSPENDED)
    p2 = subprocess.Popen(sleeper, creationflags=CREATE_SUSPENDED)
    try:
        j1.assign_and_resume(p1.pid)
        j2.assign_and_resume(p2.pid)
        j1.terminate()
        assert wait_until(lambda: p1.poll() is not None, 10)
        assert p2.poll() is None                               # the other server is untouched
    finally:
        j1.close(); j2.close()
        p1.kill(); p2.kill()
