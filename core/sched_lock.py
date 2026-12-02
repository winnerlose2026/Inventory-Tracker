"""Exactly-once guard for the scheduler process (scheduler.py --serve).

The scheduler process holds an exclusive, non-blocking ``fcntl.flock`` on
``<lock dir>/inventory-scheduler.lock`` for its whole life. The kernel drops
the lock the moment the process dies (crash, SIGKILL, OOM) -- a zombie holds
no file descriptors -- so "can I take this lock?" is a reliable liveness test
that does not depend on who started the process or who reaps it:

* a second ``scheduler.py --serve`` that cannot take the lock exits at once,
  so there is never more than one scheduler, whoever starts it;
* the arbiter (when_ready / pre_fork) and the per-worker supervisor thread
  (gunicorn.conf.py post_fork) ask :func:`scheduler_running` before starting
  one, and the workers serialise on a second lock
  (``inventory-scheduler-supervisor.lock``) so only one of them acts.

Stdlib only (imported by gunicorn.conf.py in the arbiter).
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX dev boxes
    fcntl = None

SCHED_LOCK_NAME = "inventory-scheduler.lock"
SUPERVISOR_LOCK_NAME = "inventory-scheduler-supervisor.lock"
PID_NAME = "inventory-scheduler.pid"


def lock_dir() -> Path:
    """Per-container directory for the locks (resolved at call time so tests
    can point SCHEDULER_LOCK_DIR at a tmp dir)."""
    return Path(os.environ.get("SCHEDULER_LOCK_DIR") or tempfile.gettempdir())


def sched_lock_path() -> Path:
    return lock_dir() / SCHED_LOCK_NAME


def supervisor_lock_path() -> Path:
    return lock_dir() / SUPERVISOR_LOCK_NAME


def pid_path() -> Path:
    return lock_dir() / PID_NAME


def acquire(path: Path):
    """Take an exclusive non-blocking flock on ``path``. Returns the open fd
    (keep it open to keep the lock) or None when someone else holds it."""
    if fcntl is None:  # pragma: no cover
        return os.open(os.devnull, os.O_RDONLY)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def release(fd) -> None:
    if fd is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def scheduler_running() -> bool:
    """True while some process holds the scheduler lock."""
    fd = acquire(sched_lock_path())
    if fd is None:
        return True
    release(fd)
    return False


def write_pid(pid: int | None = None) -> None:
    try:
        pid_path().write_text(str(pid or os.getpid()))
    except OSError:
        pass


def read_pid() -> int | None:
    try:
        return int(pid_path().read_text().strip())
    except (OSError, ValueError):
        return None
