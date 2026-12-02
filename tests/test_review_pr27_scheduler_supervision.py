"""Scheduler supervision that does not depend on worker forks, and never
more than one scheduler process (finding f-b71d6299)."""
import importlib.util
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("apscheduler")

import scheduler  # noqa: E402
from core import sched_lock  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def lockdir(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("INPROCESS_SCHEDULER", "on")
    return tmp_path


@pytest.fixture
def gconf(lockdir):
    spec = importlib.util.spec_from_file_location("gunicorn_conf_pr27",
                                                  ROOT / "gunicorn.conf.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Proc:
    def __init__(self, pid=999):
        self.pid, self.rc = pid, None

    def poll(self):
        return self.rc


class _FakeSched:
    def __init__(self):
        self.running = True

    def shutdown(self, wait=False):
        self.running = False


# --- scheduler.py: failed restart no longer ends the process -------------

def test_run_forever_survives_a_failed_restart(monkeypatch):
    dead = _FakeSched()
    dead.running = False
    good = _FakeSched()
    seq = [dead, RuntimeError("boom"), good]
    calls = []

    def start():
        calls.append(1)
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
    monkeypatch.setattr(scheduler, "start_scheduler", start)
    monkeypatch.setattr(scheduler, "_record", lambda *a, **k: None)
    assert scheduler.run_forever(1, sleep=lambda s: None, getppid=lambda: 1,
                                 max_loops=4) == 0
    assert len(calls) == 3 and seq == []        # retried after the failure


def test_serve_restarts_crashed_loop_with_backoff(lockdir, monkeypatch):
    monkeypatch.setattr(scheduler, "_record", lambda *a, **k: None)
    runs, sleeps = [], []

    def run(parent_pid, **kw):
        runs.append(parent_pid)
        if len(runs) < 3:
            raise RuntimeError("loop crashed")
        return 0
    assert scheduler.serve(None, sleep=sleeps.append, getppid=lambda: 77,
                           run=run) == 0
    assert runs == [77, 77, 77]
    assert sleeps == [5, 10]
    assert sched_lock.read_pid() is not None
    assert sched_lock.scheduler_running() is False   # lock released on exit


def test_serve_exits_when_another_scheduler_holds_the_lock(lockdir):
    fd = sched_lock.acquire(sched_lock.sched_lock_path())
    try:
        assert scheduler.serve(None, run=lambda *a, **k: pytest.fail("ran")) == 0
    finally:
        sched_lock.release(fd)


def test_serve_with_parent_pid_follows_the_arbiter_not_the_spawner(lockdir):
    seen = {}

    def run(parent_pid, *, parent_alive, **kw):
        seen["pid"], seen["alive"] = parent_pid, parent_alive()
        return 0
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    assert scheduler.serve(p.pid, run=run) == 0
    assert seen == {"pid": p.pid, "alive": False}
    assert scheduler._parse_parent_pid(["--serve", "--parent-pid", "12"]) == 12


def test_second_real_scheduler_process_exits_immediately(lockdir):
    """Two real `scheduler.py --serve` processes: the second exits at once."""
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys,time; sys.path.insert(0, %r); from core import sched_lock;"
         "fd=sched_lock.acquire(sched_lock.sched_lock_path());"
         "print('ok', flush=True); time.sleep(30)" % str(ROOT)],
        stdout=subprocess.PIPE, env=dict(os.environ))
    try:
        assert holder.stdout.readline().strip() == b"ok"
        assert sched_lock.scheduler_running() is True
        t0 = time.time()
        rc = subprocess.run([sys.executable, str(ROOT / "scheduler.py"), "--serve"],
                            cwd=str(ROOT), timeout=60).returncode
        assert rc == 0 and time.time() - t0 < 30
    finally:
        holder.kill()
        holder.wait()
    assert sched_lock.scheduler_running() is False


# --- gunicorn.conf.py: per-worker supervisor --------------------------------

def test_worker_tick_starts_dead_scheduler_once(gconf):
    started = []
    state = {"running": False}

    def popen(cmd, **kw):
        started.append(cmd)
        state["running"] = True               # child takes the lock
        return _Proc()
    log = logging.getLogger("t")
    assert gconf.worker_supervise_tick(4321, popen=popen,
                                       running=lambda: state["running"],
                                       sleep=lambda s: None, log=log) == "started"
    assert started[0][-3:] == ["--serve", "--parent-pid", "4321"]
    # next tick (any worker): alive -> nothing started
    assert gconf.worker_supervise_tick(4321, popen=popen,
                                       running=lambda: state["running"],
                                       sleep=lambda s: None) == "alive"
    assert len(started) == 1


def test_only_one_worker_acts_while_supervisor_lock_held(gconf):
    fd = sched_lock.acquire(sched_lock.supervisor_lock_path())
    try:
        assert gconf.worker_supervise_tick(
            1, popen=lambda *a, **k: pytest.fail("must not start"),
            running=lambda: False) == "busy"
    finally:
        sched_lock.release(fd)


def test_worker_tick_sees_real_lock_holder_as_alive(gconf):
    fd = sched_lock.acquire(sched_lock.sched_lock_path())
    try:
        assert gconf.worker_supervise_tick(
            1, popen=lambda *a, **k: pytest.fail("must not start")) == "alive"
    finally:
        sched_lock.release(fd)


def test_worker_tick_disabled_and_popen_failure(gconf, monkeypatch):
    def boom(*a, **k):
        raise OSError("no fork")
    assert gconf.worker_supervise_tick(1, popen=boom, running=lambda: False,
                                       log=logging.getLogger("t")) == "failed"
    monkeypatch.setenv("INPROCESS_SCHEDULER", "off")
    assert gconf.worker_supervise_tick(1, popen=boom) == "disabled"


def test_arbiter_does_not_start_when_worker_started_one_holds_lock(gconf, monkeypatch):
    monkeypatch.setattr(gconf.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("second scheduler"))
    fd = sched_lock.acquire(sched_lock.sched_lock_path())
    try:
        class S:
            log = logging.getLogger("t")
        gconf._SCHED["proc"] = _Proc()
        gconf._SCHED["proc"].rc = -9
        monkeypatch.setattr(gconf, "_proc_alive", lambda p: False)
        gconf.pre_fork(S(), None)
    finally:
        sched_lock.release(fd)


def test_post_fork_starts_daemon_supervisor_thread(gconf, monkeypatch):
    started = []

    class T:
        def __init__(self, target, args, name, daemon):
            started.append((name, daemon))

        def start(self):
            pass
    monkeypatch.setattr(gconf.threading, "Thread", T)

    class S:
        log = logging.getLogger("t")
    gconf.post_fork(S(), None)
    assert started == [("scheduler-supervisor", True)]
