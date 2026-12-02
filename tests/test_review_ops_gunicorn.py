"""gunicorn.conf.py runs the scheduler as its own process (the arbiter stays
single-threaded), started once and brought back if it dies; scheduler.py
--serve keeps its scheduler running and exits with the arbiter."""
import importlib.util
import logging
from pathlib import Path

import pytest

pytest.importorskip("apscheduler")

import scheduler  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def gconf(monkeypatch):
    spec = importlib.util.spec_from_file_location("gunicorn_conf_ut",
                                                  ROOT / "gunicorn.conf.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("INPROCESS_SCHEDULER", "on")
    return mod


class _Server:
    log = logging.getLogger("gconf-test")


class _Proc:
    def __init__(self, pid):
        self.pid, self.rc = pid, None

    def poll(self):
        return self.rc


def test_when_ready_starts_one_process_and_no_threads(gconf, monkeypatch):
    started = []
    monkeypatch.setattr(gconf.subprocess, "Popen",
                        lambda args, **k: started.append(args) or _Proc(4242))
    monkeypatch.setattr(gconf, "_proc_alive", lambda p: p is not None and p.rc is None)
    called = []
    monkeypatch.setattr(scheduler, "start_scheduler", lambda: called.append(1))
    gconf.when_ready(_Server())
    assert len(started) == 1 and started[0][-2:] == [
        str(ROOT / "scheduler.py"), "--serve"]
    assert called == []                     # nothing scheduled in the arbiter
    gconf.pre_fork(_Server(), None)         # alive -> not started again
    assert len(started) == 1
    gconf._SCHED["proc"].rc = -9            # it died
    gconf.pre_fork(_Server(), None)
    assert len(started) == 2


def test_disabled_scheduler_starts_nothing(gconf, monkeypatch):
    monkeypatch.setenv("INPROCESS_SCHEDULER", "off")
    monkeypatch.setattr(gconf.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("must not start"))
    gconf.when_ready(_Server())
    gconf.pre_fork(_Server(), None)


def test_proc_alive_survives_the_arbiter_reaping_first(gconf):
    import subprocess
    import sys
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    assert gconf._proc_alive(p) is False
    q = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        assert gconf._proc_alive(q) is True
    finally:
        q.kill()
        q.wait()


class _FakeSched:
    def __init__(self):
        self.running, self.stopped = True, False

    def shutdown(self, wait=False):
        self.stopped, self.running = True, False


def test_run_forever_restarts_a_stopped_scheduler_and_exits_with_parent(monkeypatch):
    made = []

    def start():
        s = _FakeSched()
        made.append(s)
        return s
    monkeypatch.setattr(scheduler, "start_scheduler", start)
    monkeypatch.setattr(scheduler, "_record", lambda *a, **k: None)
    ppids = iter([100, 100, 100, 1])        # parent goes away on loop 3

    def sleep(_s):
        if len(made) == 1:
            made[0].running = False         # scheduler died after loop 1
    assert scheduler.run_forever(100, sleep=sleep, getppid=lambda: next(ppids),
                                 max_loops=10) == 0
    assert len(made) == 2 and made[1].stopped


def test_run_forever_off_switch(monkeypatch):
    monkeypatch.setattr(scheduler, "start_scheduler", lambda: None)
    assert scheduler.run_forever(1, sleep=lambda s: None, getppid=lambda: 1) == 0
