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

Supervision: the scheduler process restarts its own scheduler if it stops
and exits when the arbiter goes away. If the process itself dies, the
arbiter starts a new one before it forks the next worker (pre_fork) -- and
the external-watchdog cron alerts on a stale heartbeat either way.

Used by both the Procfile and render.yaml:
    gunicorn -c gunicorn.conf.py app:app
"""
import os
import subprocess
import sys

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = int(os.environ.get("GUNICORN_THREADS", "4"))
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "180"))

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCHED = {"proc": None}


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


def on_exit(server):
    proc = _SCHED["proc"]
    if _proc_alive(proc):
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass
