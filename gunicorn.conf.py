"""Gunicorn configuration for bagel-inventory.

Preserves the previous worker/thread/timeout profile and starts the
in-process scheduler exactly once, as its own process (scheduler.py
--serve), from the arbiter's when_ready hook -- so the web workers do not
each schedule the daily jobs, and the arbiter itself never runs threads.

Why a separate process: the scheduler used to start as APScheduler threads
INSIDE the arbiter, which then forked every worker (and every replacement
worker) with those threads live. A fork while a job thread holds a lock
leaves that lock held forever in the child. subprocess.Popen forks and
execs a fresh interpreter, so no thread is ever forked.

Supervision: the scheduler process restarts its own scheduler (and its own
supervision loop, with backoff) if it stops, and exits when the arbiter goes
away. If the process itself dies, two things bring it back:
  * the arbiter, before it forks the next worker (pre_fork) -- rare;
  * a daemon thread in every web worker (post_fork) that checks every ~60 s
    and, holding a non-blocking supervisor flock so only one worker acts,
    starts a new `scheduler.py --serve --parent-pid <arbiter>`.
Exactly once: the scheduler process holds an flock for its whole life
(core/sched_lock.py); every starter checks it first, and a second copy that
gets started anyway cannot take it and exits at once. The external-watchdog
cron alerts on a stale heartbeat either way.

Used by both the Procfile and render.yaml:
    gunicorn -c gunicorn.conf.py app:app
"""
import os
import random
import subprocess
import sys
import threading
import time

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = int(os.environ.get("GUNICORN_THREADS", "4"))
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "180"))

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from core import sched_lock  # noqa: E402  (stdlib-only module)

_SCHED = {"proc": None}
WORKER_SUPERVISE_EVERY_S = 60
# How long the acting worker keeps the supervisor lock while the process it
# just started takes the scheduler lock.
SPAWN_SETTLE_S = 10


def _scheduler_enabled() -> bool:
    return (os.environ.get("INPROCESS_SCHEDULER", "on").strip().lower()
            not in {"off", "0", "false", "no"})


def _proc_alive(proc) -> bool:
    """True while the scheduler process exists. The arbiter's own SIGCHLD
    reaping (waitpid(-1)) can collect it first, so poll() alone is not
    enough: ask the kernel whether the pid is still there."""
    if proc is None:
        return False
    try:
        if proc.poll() is not None:
            return False
    except Exception:  # noqa: BLE001
        pass
    try:
        os.kill(proc.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _start_scheduler_process(server, why="start"):
    """Start scheduler.py --serve unless it is already running."""
    if not _scheduler_enabled():
        if why == "start":
            server.log.info("in-process scheduler disabled (INPROCESS_SCHEDULER=off)")
        return None
    if _proc_alive(_SCHED["proc"]):
        return _SCHED["proc"]
    if sched_lock.scheduler_running():
        # A worker's supervisor already started one: the lock is the truth.
        return None
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.join(_HERE, "scheduler.py"), "--serve"],
            cwd=os.getcwd(), close_fds=True)
    except Exception as exc:  # noqa: BLE001 - never let a scheduler hiccup stop boot
        server.log.exception("scheduler process failed to start: %s", exc)
        return None
    _SCHED["proc"] = proc
    server.log.info("scheduler process %s (pid %s)",
                    "started" if why == "start" else "restarted", proc.pid)
    return proc


def when_ready(server):
    """Start the scheduler process once the master is up (the localhost
    endpoints the jobs call are reachable shortly after)."""
    _start_scheduler_process(server, "start")


def pre_fork(server, worker):
    """Each time the arbiter forks a worker: bring a dead scheduler process
    back (the only periodic arbiter-side moment gunicorn offers)."""
    if _SCHED["proc"] is not None and not _proc_alive(_SCHED["proc"]):
        _start_scheduler_process(server, "restart")


def _scheduler_cmd(arbiter_pid):
    return [sys.executable, os.path.join(_HERE, "scheduler.py"), "--serve",
            "--parent-pid", str(arbiter_pid)]


def worker_supervise_tick(arbiter_pid, *, popen=None, running=None,
                          sleep=time.sleep, settle_s=None, log=None):
    """One pass of the per-worker supervisor. Returns what it did:
    "disabled", "busy" (another worker holds the supervisor lock), "alive",
    "started" or "failed". Never raises."""
    popen = popen or subprocess.Popen
    running = running or sched_lock.scheduler_running
    settle_s = SPAWN_SETTLE_S if settle_s is None else settle_s
    if not _scheduler_enabled():
        return "disabled"
    fd = sched_lock.acquire(sched_lock.supervisor_lock_path())
    if fd is None:
        return "busy"
    try:
        if running():
            return "alive"
        try:
            proc = popen(_scheduler_cmd(arbiter_pid), cwd=os.getcwd(),
                         close_fds=True)
        except Exception as exc:  # noqa: BLE001
            if log:
                log.exception("worker supervisor: scheduler start failed: %s", exc)
            return "failed"
        _WORKER_CHILDREN.append(proc)
        if log:
            log.warning("worker supervisor: scheduler process was down; "
                        "started pid %s", getattr(proc, "pid", "?"))
        # Hold the supervisor lock until the new process owns the scheduler
        # lock (or exits), so no other worker starts a second one meanwhile.
        waited = 0.0
        while waited < settle_s and not running():
            try:
                if proc.poll() is not None:
                    break
            except Exception:  # noqa: BLE001
                break
            sleep(0.5)
            waited += 0.5
        return "started"
    except Exception as exc:  # noqa: BLE001
        if log:
            log.exception("worker supervisor tick failed: %s", exc)
        return "failed"
    finally:
        sched_lock.release(fd)


_WORKER_CHILDREN = []


def _reap_worker_children():
    for proc in list(_WORKER_CHILDREN):
        try:
            if proc.poll() is not None:
                _WORKER_CHILDREN.remove(proc)
        except Exception:  # noqa: BLE001
            _WORKER_CHILDREN.remove(proc)


def _worker_supervise_loop(arbiter_pid, log, sleep=time.sleep,
                           max_loops=None):
    loops = 0
    while max_loops is None or loops < max_loops:
        loops += 1
        sleep(WORKER_SUPERVISE_EVERY_S + random.uniform(0, 10))
        if os.getppid() != arbiter_pid:
            return                          # this worker is orphaned
        _reap_worker_children()
        worker_supervise_tick(arbiter_pid, log=log)


def post_fork(server, worker):
    """Start the scheduler supervisor thread in each worker: supervision
    that does not depend on the arbiter forking a new worker."""
    if not _scheduler_enabled():
        return
    t = threading.Thread(target=_worker_supervise_loop,
                         args=(os.getppid(), server.log),
                         name="scheduler-supervisor", daemon=True)
    t.start()


def on_exit(server):
    proc = _SCHED["proc"]
    if _proc_alive(proc):
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass
