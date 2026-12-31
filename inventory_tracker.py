#!/usr/bin/env python3
"""Inventory Tracker with Usage History"""

import contextlib
import copy
import errno
import json
import os
import re
import shutil
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional


DATA_DIR = Path("data")
INVENTORY_FILE = DATA_DIR / "inventory.json"
USAGE_FILE = DATA_DIR / "usage.json"


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

# In-process cache of parsed JSON files, keyed on (mtime_ns, size) so a write
# from this or another worker invalidates it automatically. Callers always get
# a deep copy, so they may mutate freely without disturbing the cache or other
# readers. This turns "parse the whole file on every request" into a stat() on
# the hot path (inventory, usage, freight, production, sales).
_FILE_CACHE: dict = {}
# Files larger than this are NOT kept parsed in the cache. sales.json reached
# 52 MB by 11/2026: parsed, it is several hundred MB of Python objects, held
# per worker AND deep-copied on every read -- the 512 MB web instance ran out
# of memory nightly at 08:20 UTC (Toast pull at :16 + hourly backup at :20).
# A big file is re-parsed per read instead: slower, bounded.
_CACHE_MAX_BYTES = int(os.environ.get("DATA_CACHE_MAX_BYTES", str(8 * 1024 * 1024)))


def _cache_put(key: str, sig: tuple, data, *, copy_in: bool = True) -> None:
    """Store a parsed file in _FILE_CACHE unless it is too big to keep."""
    if sig and sig[1] > _CACHE_MAX_BYTES:
        _FILE_CACHE.pop(key, None)
        return
    _FILE_CACHE[key] = (sig, _copy_out(data) if copy_in else data)


class DataFileCorrupt(RuntimeError):
    """A data file exists on disk but will not parse.

    Raised instead of quietly returning the empty default. On 2026-09-17 a
    torn inventory.json read back here as {}, and the next save wrote that {}
    over the file -- a recoverable read error became real data loss. A file
    that exists but cannot be parsed is now always an error, never an empty
    inventory.
    """


def _backup_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _read_json(path: Path, default):
    try:
        st = path.stat()
    except OSError:
        # Genuinely absent -- a first run. The default is correct here.
        return copy.deepcopy(default)
    sig = (st.st_mtime_ns, st.st_size)
    key = str(path)
    cached = _FILE_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return _copy_out(cached[1])
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception as exc:
        # The file EXISTS but will not parse. Prefer the rolling backup
        # _write_json keeps; only then decide whether this is loss or not.
        bak = _backup_path(path)
        try:
            with open(bak) as bf:
                recovered = json.load(bf)
        except Exception:
            recovered = None
        if recovered:
            print("[data] %s unreadable (%s); recovered from %s"
                  % (path.name, type(exc).__name__, bak.name), file=sys.stderr)
            _quarantine_corrupt(path, bak, exc)
            return copy.deepcopy(recovered)
        if st.st_size == 0:
            # A zero-byte file is not evidence of loss: it is what a
            # create-then-append caller leaves behind before its first write,
            # and no backup contradicts it. Treat it as absent.
            return copy.deepcopy(default)
        raise DataFileCorrupt(
            "%s exists (%d bytes) but is not valid JSON (%s), and %s holds "
            "nothing usable" % (path, st.st_size, type(exc).__name__, bak.name)
        ) from exc
    if st.st_size > _CACHE_MAX_BYTES:
        _FILE_CACHE.pop(key, None)
        return data              # freshly parsed: the caller's own copy
    _cache_put(key, sig, data, copy_in=False)
    return _copy_out(data)


def _copy_out(data):
    """Copy a cached document for a caller.

    The usage ledger is a flat list of scalar-valued dicts, ~20k rows and
    growing ~100/day; copy.deepcopy of it costs 120-350 ms on every read and
    was paid by every ledger / arrived-POs / distributors request. A per-row
    dict copy gives callers the same freedom to mutate rows without touching
    the cache at ~1/20th the cost. Anything else keeps the deep copy."""
    if isinstance(data, list) and data and all(
            isinstance(r, dict) and all(
                not isinstance(v, (dict, list)) for v in r.values())
            for r in data):
        return [dict(r) for r in data]
    return copy.deepcopy(data)


def _load(path: Path) -> "dict | list":
    return _read_json(path, {} if path == INVENTORY_FILE else [])


# Main files known (in this process) to be unparseable while their .bak is
# good. _write_json must not copy such a file over the .bak -- that was the
# one step that turned a recoverable torn file into two bad copies.
_CORRUPT_MAIN: set = set()


def _raise_issue_safely(key: str, message: str, severity: str = "error") -> None:
    """Open a core.feed_health issue from inside the storage layer. Lazy
    import (feed_health imports this module) and guarded against re-entry,
    because raising an issue itself reads and writes a data file."""
    if getattr(_LOCK_STATE, "in_issue", False):
        return
    _LOCK_STATE.in_issue = True
    try:
        from core import feed_health
        feed_health.raise_issue(key, message, severity)
    except Exception as exc:  # noqa: BLE001 -- reporting must never break I/O
        print("[data] could not raise issue %s: %s" % (key, type(exc).__name__),
              file=sys.stderr)
    finally:
        _LOCK_STATE.in_issue = False


def _fsync_dir(dirpath: Path) -> None:
    """Flush a directory entry (the rename itself) to disk. Best-effort: not
    every platform lets a directory be opened."""
    try:
        fd = os.open(str(dirpath), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _has_nonfinite(obj) -> bool:
    if isinstance(obj, float):
        return obj != obj or obj in (float("inf"), float("-inf"))
    if isinstance(obj, dict):
        return any(_has_nonfinite(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_nonfinite(v) for v in obj)
    return False


def _dump_to_temp(path: Path, data):
    """Write `data` to a fresh temp file beside `path`, fsync it, and return
    (temp path, cache signature). The signature is taken with fstat on the
    temp file itself: os.replace keeps the inode, so it is exactly what
    path.stat() will report once the file is in place -- a stat AFTER the
    replace could instead see a newer file written by the other worker and
    pair its signature with this (older) data in the cache.

    NaN / Infinity are refused (allow_nan=False): they are not JSON, the
    browser's JSON.parse rejects the whole document, and one bad number made
    every page blank. The single exception is a file that ALREADY holds such
    a value on disk -- refusing then would block every later write of that
    file, so it is written as before and an issue is raised instead.
    """
    DATA_DIR.mkdir(exist_ok=True)
    # One temp file PER CALL. The name used to be <file>.tmp.<pid>, which the
    # 4 threads of a gunicorn worker share: two concurrent load_inventory()
    # calls on a rollover day both opened the same temp file, one os.replace
    # won and the other raised FileNotFoundError (a 500), and the two writers
    # could interleave into one inode -- the torn write this path exists to
    # prevent.
    try:
        text = json.dumps(data, indent=2, allow_nan=False)
    except ValueError:
        if not _has_nonfinite(data):
            raise
        already_bad = False
        try:
            with open(path) as f:
                already_bad = _has_nonfinite(json.load(f))
        except Exception:  # noqa: BLE001
            already_bad = False
        if not already_bad:
            raise ValueError(
                "refusing to write NaN/Infinity into %s" % path.name) from None
        _raise_issue_safely(
            "data-nonfinite:%s" % path.name,
            "%s holds a NaN/Infinity number; find and correct it" % path.name)
        text = json.dumps(data, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".tmp.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            st = os.fstat(f.fileno())
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return tmp, (st.st_mtime_ns, st.st_size)


def _keep_backup(path: Path) -> None:
    """Copy the current file to <name>.bak (fsynced) before it is replaced.
    Skipped when the current file is known to be corrupt: the .bak is then
    the only good copy and must survive."""
    if str(path) in _CORRUPT_MAIN or not path.exists():
        return
    bak = _backup_path(path)
    try:
        shutil.copyfile(path, bak)
        with open(bak, "rb") as bf:
            os.fsync(bf.fileno())
    except OSError:
        pass


def _write_json(path: Path, data):
    """Write JSON atomically and refresh the cache entry, so any reader in this
    process sees the new data immediately regardless of filesystem mtime
    granularity.

    The payload goes to a temp file in the same directory and is moved into
    place with os.replace(), which is atomic: a concurrent reader sees either
    the whole old file or the whole new one, never a half-written one. The
    previous contents are kept beside it as <name>.bak so a bad write is one
    step from recovery. The temp file, the .bak and the directory entry are
    all fsynced, so a power cut cannot leave a renamed-but-empty file.

    This used to be a plain open(path, "w") -- truncate, then write. With
    gunicorn running 2 workers x 4 threads, two scans landing at the same
    second both did a full read-modify-write of inventory.json; on 2026-09-17
    they interleaved and left the file unparseable, which then read back as {}
    and was saved over. Atomicity removes the torn-file half of that.
    """
    tmp, sig = _dump_to_temp(path, data)
    try:
        _keep_backup(path)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    _CORRUPT_MAIN.discard(str(path))
    _fsync_dir(path.parent)
    _cache_put(str(path), sig, data)


def _quarantine_corrupt(path: Path, bak: Path, exc: Exception) -> None:
    """A main file would not parse and its .bak did. Move the bad file aside
    as <name>.corrupt-<UTC ts> (kept for diagnosis), put the .bak's contents
    in its place, and raise an issue. Only done while holding data_lock and
    after re-checking under it, so a file another worker has just rewritten
    is never moved away; if the lock is busy the file is only remembered as
    corrupt so the next write here will not copy it over the .bak."""
    _CORRUPT_MAIN.add(str(path))
    moved = ""
    try:
        with data_lock(blocking=False) as held:
            if held:
                try:
                    with open(path) as f:
                        json.load(f)
                    still_bad = False
                except FileNotFoundError:
                    still_bad = False
                except Exception:  # noqa: BLE001
                    still_bad = True
                if still_bad:
                    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    dest = path.with_name("%s.corrupt-%s" % (path.name, ts))
                    fd, tmp_name = tempfile.mkstemp(
                        dir=path.parent, prefix=path.name + ".tmp.")
                    with os.fdopen(fd, "wb") as out, open(bak, "rb") as src:
                        shutil.copyfileobj(src, out)
                        out.flush()
                        os.fsync(out.fileno())
                    # Keep the bad bytes as a COPY, then swap the good
                    # contents in with one rename: moving the bad file
                    # away first left a moment with no inventory.json at
                    # all, which a concurrent reader takes for a first run.
                    shutil.copyfile(path, dest)
                    os.replace(tmp_name, path)
                    _fsync_dir(path.parent)
                    moved = dest.name
                _CORRUPT_MAIN.discard(str(path))
    except Exception as exc2:  # noqa: BLE001 -- recovery already succeeded
        print("[data] could not quarantine %s: %s"
              % (path.name, type(exc2).__name__), file=sys.stderr)
    _raise_issue_safely(
        "data-corrupt:%s" % path.name,
        "%s was unreadable (%s) and was recovered from its backup copy%s. "
        "Check the most recent changes are still there."
        % (path.name, type(exc).__name__,
           "; the bad file was kept as %s" % moved if moved else ""))


# ---------------------------------------------------------------------------
# Multi-file commit
# ---------------------------------------------------------------------------
# inventory.json (on-hand) and usage.json (the ledger that explains it) used
# to be saved as two independent writes. A crash, a deploy or a worker timeout
# between them left stock that had moved with no ledger row -- or a ledger row
# for stock that never moved. commit_state() stages every file, records the
# set in a small journal (data/.txn), then renames them into place; a journal
# found later (the process died mid-commit) is rolled forward under the lock.

def _journal_path() -> Path:
    return DATA_DIR / ".txn"


def commit_state(files: dict) -> None:
    """Persist several data files as one unit: {path: data, ...}.

    All temp files are written and fsynced first, so by the time the journal
    exists every new file is complete on disk; from then on the commit can
    only go forward. Runs inside data_lock (re-entrant)."""
    if not files:
        return
    with data_lock():
        staged = []
        try:
            for path, data in files.items():
                tmp, sig = _dump_to_temp(Path(path), data)
                staged.append((Path(path), data, tmp, sig))
            journal = _journal_path()
            jtmp = journal.with_name(".txn.tmp")
            with open(jtmp, "w") as jf:
                json.dump({"at": datetime.now(timezone.utc).isoformat(),
                           "files": [{"dest": p.name, "tmp": t.name,
                                      "size": sig[1]}
                                     for p, _d, t, sig in staged]}, jf)
                jf.flush()
                os.fsync(jf.fileno())
            os.replace(jtmp, journal)
            _fsync_dir(DATA_DIR)
        except BaseException:
            for _p, _d, tmp, _s in staged:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise
        for path, data, tmp, sig in staged:
            _keep_backup(path)
            os.replace(tmp, path)
            _CORRUPT_MAIN.discard(str(path))
            _cache_put(str(path), sig, data)
        _fsync_dir(DATA_DIR)
        try:
            journal.unlink()
        except OSError:
            pass
        _fsync_dir(DATA_DIR)


def _restore_from_backup(dest: Path) -> None:
    """Atomically put ``dest``'s .bak back in its place (journal roll-back of
    a file that was already renamed). No .bak -> left as is, logged."""
    bak = _backup_path(dest)
    if not bak.exists():
        print("[data] journal recovery: no %s to roll %s back to"
              % (bak.name, dest.name), file=sys.stderr)
        return
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=dest.name + ".tmp.")
    try:
        with os.fdopen(fd, "wb") as out, open(bak, "rb") as src:
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_name, dest)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _FILE_CACHE.pop(str(dest), None)


def _recover_journal() -> str:
    """Finish (or abandon) a commit a dead process left behind. Called with
    data_lock held, so a journal seen here cannot belong to a live commit.
    Returns "", "forward" or "back"."""
    journal = _journal_path()
    try:
        with open(journal) as jf:
            rec = json.load(jf)
        entries = [(DATA_DIR / e["dest"], DATA_DIR / e["tmp"], int(e["size"]))
                   for e in rec["files"]]
    except FileNotFoundError:
        return ""
    except Exception:  # noqa: BLE001 -- a torn journal names nothing usable
        entries = None
    outcome = "forward"
    if entries is None:
        outcome = "back"
        entries = []
    else:
        # A temp that is gone was already renamed into place. One that is
        # still here must be the complete file the journal recorded.
        for _dest, tmp, size in entries:
            if not tmp.exists():
                continue
            try:
                if tmp.stat().st_size != size:
                    raise ValueError("size")
                with open(tmp) as tf:
                    json.load(tf)
            except Exception:  # noqa: BLE001
                outcome = "back"
                break
    for dest, tmp, _size in entries:
        try:
            if not tmp.exists():
                if outcome == "back":
                    # Already renamed into place before the crash, but a
                    # sibling's temp is unusable: rolling only the sibling
                    # "back" left a split (new inventory, old ledger). Put
                    # this file back too -- commit_state copied the previous
                    # version to .bak just before the rename.
                    _restore_from_backup(dest)
                continue
            if outcome == "forward":
                _keep_backup(dest)
                os.replace(tmp, dest)
                _FILE_CACHE.pop(str(dest), None)
            else:
                tmp.unlink()
        except OSError as exc:
            print("[data] journal recovery: %s: %s" % (dest.name, exc),
                  file=sys.stderr)
    try:
        journal.unlink()
    except OSError:
        pass
    _fsync_dir(DATA_DIR)
    print("[data] unfinished commit found at start-up; rolled %s" % outcome,
          file=sys.stderr)
    if outcome == "back":
        _raise_issue_safely(
            "data-commit-rolled-back",
            "A save was interrupted and could not be completed; the previous "
            "data was kept. Check the last change made before the restart.")
    return outcome


_BOOT_SWEPT = False
_ORPHAN_TEMP_MAX_AGE_S = 3600


def _reset_boot_state() -> None:
    """Tests: make the next lock acquisition run the boot-time sweep again."""
    global _BOOT_SWEPT
    _BOOT_SWEPT = False


def _sweep_orphan_temps(max_age_s: int = _ORPHAN_TEMP_MAX_AGE_S) -> int:
    """Delete <file>.tmp.* leftovers older than an hour (a writer that was
    killed between mkstemp and os.replace). Returns how many were removed."""
    import time as _time
    cutoff = _time.time() - max_age_s
    removed = 0
    try:
        candidates = list(DATA_DIR.glob("*.tmp.*"))
    except OSError:
        return 0
    for p in candidates:
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    if removed:
        print("[data] removed %d orphaned temp file(s)" % removed,
              file=sys.stderr)
    return removed


def _on_lock_acquired() -> None:
    """Housekeeping run each time a thread takes the lock from outside: finish
    an interrupted commit (one stat when there is none) and, once per
    process, sweep orphaned temp files. Never raises."""
    global _BOOT_SWEPT
    try:
        if _journal_path().exists():
            _recover_journal()
        if not _BOOT_SWEPT:
            _BOOT_SWEPT = True
            _sweep_orphan_temps()
    except Exception as exc:  # noqa: BLE001
        print("[data] lock housekeeping failed: %s: %s"
              % (type(exc).__name__, exc), file=sys.stderr)


def _save(path: Path, data):
    _write_json(path, data)


_LOCK_STATE = threading.local()


@contextlib.contextmanager
def data_lock(blocking: bool = True):
    """Serialise read-modify-write cycles on the data files across gunicorn
    workers and threads. Re-entrant per thread, so an endpoint that takes it
    and then calls load_inventory() (which takes it again) does not deadlock.

    os.replace() already keeps each file whole, but it does nothing for LOST
    updates: the rollover pass inside load_inventory() runs on every GET, and
    two threads promoting the same PO at once left one of them with a promoted
    quantity and no ledger row (the receipt then vanished from Arrived and the
    next count erased it). Writers that load, change and save should run
    inside this.

    Yields True when held. With blocking=False yields False instead of waiting
    (for the long scans, which answer 409 rather than queue)."""
    depth = getattr(_LOCK_STATE, "depth", 0)
    if depth:
        _LOCK_STATE.depth = depth + 1
        try:
            yield True
        finally:
            _LOCK_STATE.depth -= 1
        return
    try:
        import fcntl
    except ImportError:          # Windows desktop GUI -- single process
        _LOCK_STATE.depth = 1
        try:
            _on_lock_acquired()
            yield True
        finally:
            _LOCK_STATE.depth = 0
        return
    DATA_DIR.mkdir(exist_ok=True)
    fh = open(DATA_DIR / ".data.lock", "w")
    try:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(fh, flags)
        except OSError as exc:
            if not blocking and exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                yield False          # busy: the caller answers 409
                return
            # A blocking wait that FAILED (EINTR, ENOLCK, EBADF ...) used to
            # yield False too -- and every `with data_lock():` caller ignores
            # the value, so it ran its read-modify-write unlocked. Fail loud.
            print("[data] data_lock: flock failed: %s: %s"
                  % (type(exc).__name__, exc), file=sys.stderr)
            raise
        _LOCK_STATE.depth = 1
        try:
            _on_lock_acquired()
            yield True
        finally:
            _LOCK_STATE.depth = 0
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        fh.close()


def reconcile_inventory() -> dict:
    """Run the on_order normalization + rollover passes and persist any change.
    Idempotent. load_inventory() calls this on every read (the dedup/rollover
    on read is an intentional safety net), and it is exposed so a write path or
    cron can invoke it explicitly too.

    The order of these passes matters:
      1. Rebase ordered_at on legacy entries (uses the email subject as a proxy
         for the PO date when the parser didn't supply one).
      2. Collapse cross-revision dupes — keep only the highest po_revision per
         (SKU, po_number).
      3. Dedup identical (po, rev, qty) entries on the same SKU.
      4. Rollover entries whose eta is in the past into the SKU's quantity.
         Must run AFTER rebase.

    Reads do NOT queue on data_lock: the passes first run unlocked on this
    caller's own copy (dry run -- nothing is written), and only when one of
    them would change something is the lock taken, the file RE-READ and the
    passes re-applied and saved under it. Every GET used to block behind a
    long mailbox scan holding the lock. Serialisation and idempotence of the
    write are unchanged: the write half is exactly the old locked pass.
    A leftover commit journal (.txn) or a caller already holding the lock
    goes straight to the locked path.
    """
    if (not getattr(_LOCK_STATE, "depth", 0)
            and not _journal_path().exists()):
        inv = _load(INVENTORY_FILE)
        if not _reconcile_passes(inv, dry_run=True):
            return inv
    with data_lock():
        inv = _load(INVENTORY_FILE)
        rebased, rev_collapsed, deduped, rolled = _reconcile_passes(inv)
        if rebased or rev_collapsed or deduped or rolled:
            usage = _load(USAGE_FILE) if rolled else None
            if rolled:
                _append_rollover_usage(inv, usage)
            if rolled:
                # On-hand and the ledger rows that explain it land together.
                commit_state({INVENTORY_FILE: inv, USAGE_FILE: usage})
            else:
                _save(INVENTORY_FILE, inv)
    return inv


def _reconcile_passes(inv: dict, dry_run: bool = False):
    """Run the reconcile passes on ``inv`` in place, in their required order.
    Returns the four "changed" flags. With dry_run nothing outside ``inv``
    is written (the stale-status cleanup in _rollover_on_order is skipped);
    the result is only used to decide whether the locked pass is needed."""
    rebased = _rebase_ordered_at_from_subject(inv)
    rev_collapsed = _collapse_revision_dupes(inv)
    deduped = _dedup_on_order(inv)
    rolled = _rollover_on_order(inv, dry_run=dry_run)
    if dry_run:
        return bool(rebased or rev_collapsed or deduped or rolled)
    return rebased, rev_collapsed, deduped, rolled


def load_inventory() -> dict:
    """Current inventory state, reconciled (dedup/rollover) on read. Reads are
    now backed by the in-process file cache (_read_json), so the hot path is a
    stat() + cheap in-memory passes instead of re-parsing the whole file on
    every request; a write only happens when a pass actually changes data."""
    return reconcile_inventory()


# Overwrite guards. Every writer reads the whole file, changes it and saves
# the whole file back, so a caller holding a stale or partial copy can wipe
# rows it never meant to touch. A save that would drop more than these
# fractions is refused unless the caller says the shrink is deliberate.
INVENTORY_SHRINK_MAX_FRACTION = 0.10      # ...and more than 3 SKUs
INVENTORY_SHRINK_MIN_SKUS = 3
USAGE_SHRINK_MAX_FRACTION = 0.02          # ...and more than 20 rows
USAGE_SHRINK_MIN_ROWS = 20


class ShrinkRefused(ValueError):
    """A save would have dropped far more rows than any normal change does."""


def _stored_len(path: Path, default):
    """How many entries the stored file holds, or None when it cannot be
    read. Served from the parsed-file cache when the file has not changed."""
    try:
        st = path.stat()
    except OSError:
        return 0
    cached = _FILE_CACHE.get(str(path))
    if cached is not None and cached[0] == (st.st_mtime_ns, st.st_size):
        return len(cached[1])
    try:
        return len(_read_json(path, default))
    except DataFileCorrupt:
        return None


def _check_inventory_write(inv: dict, *, allow_empty: bool = False,
                           allow_shrink: bool = False) -> None:
    """Raise ValueError when `inv` must not replace the stored inventory."""
    if not inv and not allow_empty:
        try:
            existing = _read_json(INVENTORY_FILE, {})
        except DataFileCorrupt:
            raise ValueError(
                "refusing to write an empty inventory while inventory.json is "
                "unreadable -- recover the file first"
            ) from None
        if existing:
            raise ValueError(
                "refusing to overwrite %d SKUs with an empty inventory; pass "
                "allow_empty=True for a deliberate reset" % len(existing)
            )
    if allow_empty or allow_shrink:
        return
    before = _stored_len(INVENTORY_FILE, {})
    if not before:
        return
    dropped = before - len(inv)
    if (dropped > INVENTORY_SHRINK_MIN_SKUS
            and dropped > before * INVENTORY_SHRINK_MAX_FRACTION):
        _raise_issue_safely(
            "save-refused:inventory",
            "A save that would have removed %d of %d SKUs was blocked. "
            "Nothing was lost; whatever was running did not finish."
            % (dropped, before))
        raise ShrinkRefused(
            "refusing to save %d SKUs over %d (%d would disappear); pass "
            "allow_shrink=True if that is intended" % (len(inv), before, dropped))


def _check_usage_write(usage: list, *, allow_shrink: bool = False) -> None:
    """Raise ShrinkRefused when `usage` would drop a chunk of the ledger."""
    if allow_shrink:
        return
    before = _stored_len(USAGE_FILE, [])
    if not before:
        return
    dropped = before - len(usage)
    if (dropped > USAGE_SHRINK_MIN_ROWS
            and dropped > before * USAGE_SHRINK_MAX_FRACTION):
        _raise_issue_safely(
            "save-refused:usage",
            "A save that would have removed %d of %d ledger rows was blocked. "
            "Nothing was lost; whatever was running did not finish."
            % (dropped, before))
        raise ShrinkRefused(
            "refusing to save %d ledger rows over %d (%d would disappear); "
            "pass allow_shrink=True if that is intended"
            % (len(usage), before, dropped))


def save_inventory(inv: dict, *, allow_empty: bool = False,
                   allow_shrink: bool = False):
    """Persist inventory, refusing to replace a populated file with an empty
    one unless the caller explicitly opts in (seeding, a deliberate reset),
    and refusing to drop more than 10% of the SKUs (and more than 3) unless
    called with allow_shrink=True (deleting SKUs, a restore).

    save_inventory() is where every scan and every ingest ends, so it is what
    amplified the 2026-09-17 read failure into data loss: once a corrupt read
    had handed the caller {}, the next scan wrote {} back and the SKUs were
    gone. An empty inventory is now something a caller has to ask for -- and
    so is a much smaller one.
    """
    _check_inventory_write(inv, allow_empty=allow_empty,
                           allow_shrink=allow_shrink)
    _save(INVENTORY_FILE, inv)


def save_inventory_and_usage(inv: dict, usage: list, *,
                             allow_empty: bool = False,
                             allow_shrink: bool = False):
    """Persist on-hand and the ledger as ONE commit (see commit_state).

    Use this wherever a change moves stock and writes the ledger row that
    explains it; save_inventory() followed by save_usage() could be cut in
    half by a crash or a deploy. Applies the same refusals as the two
    single-file savers."""
    _check_inventory_write(inv, allow_empty=allow_empty,
                           allow_shrink=allow_shrink)
    _check_usage_write(usage, allow_shrink=allow_shrink)
    commit_state({INVENTORY_FILE: inv, USAGE_FILE: usage})


def load_usage() -> list:
    return _load(USAGE_FILE)


def save_usage(usage: list, *, allow_shrink: bool = False):
    """Persist the ledger, refusing to drop more than 2% of its rows (and
    more than 20) unless called with allow_shrink=True. The ledger only ever
    grows in normal use -- rows are reversed or superseded, never removed --
    so a much shorter list means the caller is holding a stale copy."""
    _check_usage_write(usage, allow_shrink=allow_shrink)
    _save(USAGE_FILE, usage)


# Daily production sheets — separate from inventory because they are a
# log of what was BAKED for a given PO, not a state of on-hand stock.
PRODUCTION_FILE = DATA_DIR / "production.json"
QC_LOG_FILE = DATA_DIR / "qc_log.json"          # integrations/quality_log.py


def load_production() -> list:
    return _read_json(PRODUCTION_FILE, [])


def save_production(records: list):
    _write_json(PRODUCTION_FILE, records)


# ---------------------------------------------------------------------------
# Scan health & observability (roadmap #2/#5/#6)
# ---------------------------------------------------------------------------
SCAN_HEALTH_FILE = DATA_DIR / "scan_health.json"
UNPARSED_REPORTS_FILE = DATA_DIR / "unparsed_reports.json"
INVENTORY_AUDIT_FILE = DATA_DIR / "inventory_audit.json"

# A warehouse whose most-recent count is older than this many days is "stale"
# and should be chased. Mirrors the weekly report cadence + 0 slack.
STALE_COUNT_DAYS = 7

# How long an unparsed-report queue entry stays actionable. The queue is a
# to-do list of "a rep sent something we couldn't read"; past this window the
# report is history (the count it carried is long superseded), so keeping it
# only buries the entries that still matter.
UNPARSED_MAX_AGE_DAYS = 21

# A count stamped from a message's own send time (the Date header -- JD's rule
# when a report carries no date) lands a few seconds BEFORE that message's
# Graph receivedDateTime (Tom Foley 10/13: sent 14:26:49, received 14:27:10).
# Queue entries recorded before the scanner kept the send time only have the
# receive time, so allow this much transit lag when judging them self-healed.
UNPARSED_SELF_HEAL_SLACK = timedelta(minutes=5)


def load_scan_health() -> dict:
    """Last real email-scan summary (heartbeat). {} if never recorded."""
    return _read_json(SCAN_HEALTH_FILE, {})


def save_scan_health(rec: dict):
    _write_json(SCAN_HEALTH_FILE, rec)


def _parse_iso_utc(value: str) -> Optional[datetime]:
    """Tolerant ISO-8601 -> tz-aware UTC datetime; None if unparseable.

    Timestamps in play come from three places with three shapes: Graph
    receivedDateTime ("...Z"), a report's stamped count date (offset-aware, or
    a bare "YYYY-MM-DD"), and locally-written naive timestamps. Naive values are
    read as UTC so comparisons never raise on mixed awareness.
    """
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None \
        else dt.astimezone(timezone.utc)


def load_unparsed_reports() -> list:
    return _read_json(UNPARSED_REPORTS_FILE, [])


def record_unparsed_reports(new_items: list, *, cap: int = 50) -> list:
    """Merge newly-seen unparsed distributor messages (deduped by id),
    newest-first, capped. Returns the stored list."""
    existing = load_unparsed_reports()
    if not new_items:
        return existing
    seen = {r.get("id") for r in existing if r.get("id")}
    merged = list(existing)
    for it in new_items:
        if it.get("id") and it["id"] in seen:
            continue
        merged.insert(0, it)
        if it.get("id"):
            seen.add(it["id"])
    merged = merged[:cap]
    _write_json(UNPARSED_REPORTS_FILE, merged)
    return merged


def _unparsed_sender_warehouse(sender: str):
    """(distributor, warehouse) for a queue entry's sender, or (None, None).

    Lazy import so this data-layer module never hard-depends on integrations/.
    """
    try:
        from integrations.usfoods_inventory_report import (
            warehouse_for_sender as _usf_wh,
        )
        from integrations.bagel_inventory_worksheet import (
            warehouse_for_sender as _ws_wh,
        )
    except Exception:  # noqa: BLE001 -- pruning is best-effort
        return None, None
    for resolve in (_usf_wh, _ws_wh):
        try:
            dist, wh = resolve(sender or "")
        except Exception:  # noqa: BLE001
            continue
        if wh:
            return dist, wh
    return None, None


def _all_counted_since(sender: str, entry: dict, latest_count: dict) -> bool:
    """A rep who covers SEVERAL warehouses (Michael Ross: one Cheney workbook
    for all three FL facilities) has no single warehouse to self-heal on, so
    his entries never cleared -- two chit-chat replies from 1-2 Nov were still
    in the queue on 13 Nov although every facility had counted on 9 Nov.
    True when each covered warehouse has a count at/after the message."""
    try:
        from integrations.rep_registry import warehouses_for_address
        from integrations.rep_map import sender_address
        whs = warehouses_for_address(sender_address(sender))
    except Exception:  # noqa: BLE001 -- best-effort
        return False
    if len(whs) < 2:
        return False
    sent_dt = _parse_iso_utc(entry.get("sent") or "")
    recv_dt = _parse_iso_utc(entry.get("received") or "")
    heal_at = sent_dt if sent_dt is not None else (
        recv_dt - UNPARSED_SELF_HEAL_SLACK if recv_dt is not None else None)
    if heal_at is None:
        return False
    for wh in whs:
        c_dt = _parse_iso_utc(latest_count.get(wh) or "")
        if c_dt is None or c_dt < heal_at:
            return False
    return True


def prune_unparsed_reports(now: Optional[datetime] = None,
                           max_age_days: int = UNPARSED_MAX_AGE_DAYS,
                           freshness: Optional[list] = None) -> list:
    """Drop queue entries that no longer represent an open ingest gap.

    Three ways an entry stops being actionable:

    * **Not a report** -- transactional distributor mail (PO or order
      confirmations, vendor-portal invoices, statement reminders,
      delivery-appointment threads) and out-of-office auto-replies. These were
      queued before the scanner learned to classify them, and their parse
      failures already surface as scan errors. Re-judged from the stored
      sender + subject so the historical backlog clears itself.
    * **Self-healed** -- the sender's warehouse has since recorded a count at
      or after the message we couldn't read. Either that very message applied
      (the count is stamped with its own send time) or a readable copy followed,
      so there is nothing left to wire up.
    * **Aged out** -- older than ``max_age_days``. The count it carried is
      superseded; leaving it in place only hides live gaps.

    Without this the queue was append-only: entries from resolved parser gaps
    and from ordinary rep chatter accumulated to the 50-entry cap and every
    health check re-reported them as work to do. Returns the stored list.
    """
    entries = load_unparsed_reports()
    if not entries:
        return entries
    now = now or datetime.now(timezone.utc)
    if freshness is None:
        freshness = warehouse_freshness()
    latest_count = {
        (r.get("warehouse") or ""): (r.get("last_count_at") or "")
        for r in freshness
    }
    try:
        from integrations.email_scanner import (
            _is_report_shaped, _AUTO_REPLY_SUBJECT_RE,
        )
    except Exception:  # noqa: BLE001 -- reclassification is best-effort
        _is_report_shaped = None
        _AUTO_REPLY_SUBJECT_RE = None

    kept = []
    for e in entries:
        sender, subject = e.get("sender") or "", e.get("subject") or ""
        if _AUTO_REPLY_SUBJECT_RE is not None and \
                _AUTO_REPLY_SUBJECT_RE.match(subject):
            continue  # out-of-office / bounce: never a report
        # Re-judge with the attachment names the scanner admitted it on: a
        # report recognised only by its filename ("FW: numbers" + "Customer
        # Metric Source.xlsx") was otherwise pruned in the scan that queued it.
        if _is_report_shaped is not None and not _is_report_shaped(
                sender, subject, e.get("filenames") or ()):
            continue  # PO / invoice / statement / admin mail, not a report
        received = e.get("received") or ""
        recv_dt = _parse_iso_utc(received)
        if recv_dt is not None and (now - recv_dt).days > max_age_days:
            continue  # aged out
        _dist, wh = _unparsed_sender_warehouse(sender)
        if not wh and received and _all_counted_since(sender, e, latest_count):
            continue  # self-healed: every warehouse this rep covers counted since
        if wh and received:
            c_dt = _parse_iso_utc(latest_count.get(wh) or "")
            # Compare against when the message was SENT: that is the instant a
            # count taken from this very message is stamped with. Older entries
            # carry only the receive time, which trails the send by transit lag.
            sent_dt = _parse_iso_utc(e.get("sent") or "")
            heal_at = sent_dt if sent_dt is not None else (
                recv_dt - UNPARSED_SELF_HEAL_SLACK if recv_dt is not None else None)
            if c_dt is not None and heal_at is not None and c_dt >= heal_at:
                continue  # self-healed: counted at/after this message
        kept.append(e)
    if len(kept) != len(entries):
        _write_json(UNPARSED_REPORTS_FILE, kept)
    return kept


def load_inventory_audit(limit: int = 200) -> list:
    """Recent inventory change audit entries, newest-first (roadmap #9)."""
    rows = _read_json(INVENTORY_AUDIT_FILE, [])
    return rows[:limit] if limit else rows


def append_inventory_audit(entries: list, *, cap: int = 5000):
    """Prepend applied-change entries (newest-first), capped. Best-effort."""
    entries = [e for e in (entries or []) if e]
    if not entries:
        return
    existing = _read_json(INVENTORY_AUDIT_FILE, [])
    merged = entries + existing
    if len(merged) > cap:
        merged = merged[:cap]
    # Copy the counts out before the cap can drop them (see COUNT_HISTORY_FILE).
    try:
        with data_lock():
            hist = load_count_history()
            add_count_history(entries if hist["rows"] else entries + existing)
    except Exception as exc:  # noqa: BLE001 -- the audit row must still be saved
        from core.util import note_audit_failure
        note_audit_failure("count-history", exc)
    _write_json(INVENTORY_AUDIT_FILE, merged)


# The audit trail above is a rolling 5,000 rows (about 15 weeks), so the
# week-over-week counts our own usage is built from used to fall off the end.
# Every on-hand count is also kept here, for good:
#   {"rows": {sku name (lower): [[ts, counted, on-hand before], ...]},
#    "count_usage_since": {warehouse: first ts its weekly_usage came from
#                          our counts instead of the rep}}
COUNT_HISTORY_FILE = DATA_DIR / "count_history.json"


def load_count_history() -> dict:
    h = _read_json(COUNT_HISTORY_FILE, {})
    h = h if isinstance(h, dict) else {}
    return {"rows": h.get("rows") or {},
            "count_usage_since": h.get("count_usage_since") or {}}


def merge_count_rows(hist: dict, entries: list) -> int:
    """Fold audit-trail rows into ``hist`` in place; returns how many counts
    were new. The same row twice (same SKU and timestamp) is kept once."""
    added, touched = 0, {}
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        ts, kind = str(e.get("ts") or ""), e.get("event_type")
        if not ts:
            continue
        if kind == "weekly_usage" and e.get("source") == "count-usage":
            wh, since = e.get("warehouse") or "", hist["count_usage_since"]
            if wh and (wh not in since or ts < since[wh]):
                since[wh] = ts
            continue
        name = str(e.get("name") or "").strip().lower()
        if kind != "on_hand" or not name:
            continue
        try:
            new = round(float(e.get("new_quantity")), 2)
        except (TypeError, ValueError):
            continue
        try:
            before = round(float(e.get("old_quantity")), 2)
        except (TypeError, ValueError):
            before = None
        rows = hist["rows"].setdefault(name, [])
        seen = touched.setdefault(name, {r[0] for r in rows})
        if ts in seen:
            continue
        seen.add(ts)
        rows.append([ts, new, before])
        added += 1
    for name in touched:
        hist["rows"][name].sort(key=lambda r: r[0])
    return added


def add_count_history(entries: list) -> int:
    """Append counts to the permanent history (call inside data_lock)."""
    hist = load_count_history()
    before = dict(hist["count_usage_since"])
    added = merge_count_rows(hist, entries)
    if added or before != hist["count_usage_since"]:
        _write_json(COUNT_HISTORY_FILE, hist)
    return added


def reconcile_po_list(expected: list, present_set: set) -> tuple:
    """Split an EXPECTED PO list into (present, missing) against the set of PO
    numbers already on the dashboard. Pure / order-preserving. `expected` is a
    list of dicts with at least 'po_number'; `present_set` is stripped strings.
    Powers the missing-PO reconciliation check (so a slipped-through PO is
    flagged instead of silently absent)."""
    present, missing = [], []
    for po in expected:
        num = str((po or {}).get("po_number") or "").strip()
        rec = dict(po or {}); rec["po_number"] = num
        (present if (num and num in present_set) else missing).append(rec)
    return present, missing


def warehouse_freshness(now: Optional[datetime] = None,
                        stale_days: int = STALE_COUNT_DAYS,
                        inv: Optional[dict] = None) -> list:
    """Per-warehouse count freshness for alerting / dashboards.

    One row per (distributor, warehouse): the most recent ``last_count_at``
    across its SKUs, days since that count, and a ``stale`` flag (older than
    ``stale_days`` or never counted). Pure read; pass ``inv`` to test without
    touching disk.
    """
    from collections import defaultdict
    if inv is None:
        inv = load_inventory()
    now = now or datetime.now()
    latest: dict = defaultdict(str)
    latest_dt: dict = {}
    for item in inv.values():
        wh = (item.get("distributor") or "", item.get("warehouse") or "")
        lc = item.get("last_count_at") or ""
        latest[wh]                     # every warehouse gets a row
        if not lc:
            continue
        # Compare INSTANTS: stamps come as "...Z", "+00:00", "-05:00", naive
        # and bare dates, and a string compare ranked "2026-11-10" above
        # "2026-11-10T09:00:00-05:00" (and an offset stamp by its wall time).
        dt = _parse_iso_utc(lc)
        if dt is None:
            if not latest[wh]:
                latest[wh] = lc        # unparseable: keep it only if alone
            continue
        if wh not in latest_dt or dt > latest_dt[wh]:
            latest_dt[wh] = dt
            latest[wh] = lc
    rows = []
    for (dist, wh), lc in sorted(latest.items()):
        days = None
        if lc:
            try:
                dt = datetime.fromisoformat(lc.replace("Z", "+00:00"))
                ref = now if dt.tzinfo is None else datetime.now(dt.tzinfo)
                days = round((ref - dt).total_seconds() / 86400.0, 1)
            except ValueError:
                days = None
        rows.append({
            "distributor": dist,
            "warehouse": wh,
            "last_count_at": lc or None,
            "days_since_count": days,
            "stale": (not lc) or (days is not None and days > stale_days),
        })
    return rows


# Bakery labor — feeds the $PLH report on the Report page. One entry per
# date {date: YYYY-MM-DD, hours: float, dollars: float, source: str}.
# `source` is informational (e.g. "toast:mvt-dc", "manual-upload") so we
# can re-seed from a different source later without losing audit trail.
LABOR_FILE = DATA_DIR / "labor.json"


def load_labor() -> list:
    # Through _read_json / _write_json like every other data file: this used
    # to be a raw json.load and a truncate-then-write, so a crash mid-save
    # left a torn labor.json that then failed every Report page load.
    return _read_json(LABOR_FILE, [])


def save_labor(entries: list):
    _write_json(LABOR_FILE, entries)


# Canceled POs — when a distributor cancels an order, we record the PO
# number here so the email scanner skips it on future runs (instead of
# re-ingesting from a still-sitting source email and re-creating
# on_order entries we just removed).
CANCELED_POS_FILE = DATA_DIR / "canceled_pos.json"

# Chefs Warehouse POs live in their own file so they never touch the
# Inventory tab. The Pending POs tab merges them in for display, but
# inventory.json never carries a "Chefs Warehouse" item. One entry
# per PO; the scanner replaces by po_number on re-ingest.
CHEFS_WAREHOUSE_POS_FILE = DATA_DIR / "chefs_warehouse_pos.json"


def load_chefs_warehouse_pos() -> list:
    """Return the list of Chefs Warehouse POs (empty list if none).

    Schema (one dict per PO):
        po_number, po_revision, distributor (always "Chefs Warehouse"),
        warehouse ("<City>, <ST>"), dc_code (NY/MD/FLA/CHI),
        ship_to_id, ship_to_name, ship_to_city, ship_to_state,
        ship_to_zip, order_date, delivery_date, buyer_id, buyer_name,
        total_usd, total_cs,
        lines: [{line_no, vendor_item, cw_item, description, variety,
                 sliced, pack, pack_um, case_size, qty, unit,
                 unit_cost, ext_cost}],
        ordered_at, eta, ship_date, arrival_date,    # PO lifecycle
        source, source_subject, source_message_id,    # provenance
        ingested_at,
        canceled (optional bool), canceled_at, canceled_reason
    """
    # Through _read_json so a torn file raises DataFileCorrupt (or recovers
    # from .bak) instead of reading as [] and being saved back empty -- the
    # 2026-09-17 failure mode, which these side tables still had.
    return _read_json(CHEFS_WAREHOUSE_POS_FILE, [])


def save_chefs_warehouse_pos(records: list) -> None:
    _write_json(CHEFS_WAREHOUSE_POS_FILE, records)


# Lineage freight invoices — one record per outbound shipment from H&H
# to a distributor DC. Sourced from "Billable Invoice(s) from LINEAGE
# FREIGHT MANAGEMENT LLC" emails (sender:
# noreply@tms.blujaysolutions.net), whose .zip attachments unpack to
# one or more PDF invoices. Each PDF is one shipment.
#
# These records DO NOT touch inventory.json or the on_order pipeline.
# The Freight Costs tab reads them directly and groups by destination
# DC and ship date.
#
# Dedup key: invoice_number (unique within Lineage's TMS). Re-ingesting
# the same PDF replaces the existing record in place.
FREIGHT_INVOICES_FILE = DATA_DIR / "freight_invoices.json"


def load_freight_invoices() -> list:
    """Return the list of Lineage freight invoices (empty list if none).

    Schema (one dict per invoice — mirrors FreightInvoice dataclass):
        invoice_number, invoice_date, ship_date, shipment_id, carrier,
        origin_name/city/state/zip,
        consignee_name/city/state/zip,
        dest_dc ("<City>, <ST>"), distributor,
        po_number, shipper_ref, order_number,
        total_due, currency, weight_lb, pallets, cases, distance_mi,
        line_items: [{description, basis, qty, rate, total}],
        cost_per_pallet, cost_per_case,
        source, source_message_id, source_subject, pdf_filename, ingested_at
    """
    return _read_json(FREIGHT_INVOICES_FILE, [])


def save_freight_invoices(records: list) -> None:
    _write_json(FREIGHT_INVOICES_FILE, records)

# Toast POS sales — per-location, per-day, per-item product mix.
# One entry per (restaurant_guid, business_date, item_guid).
# Used by the Report page Top Consumed section.
SALES_FILE = DATA_DIR / "sales.json"       # legacy; imported once, see below
# Since 11/2026 the rows live in SQLite (integrations/sales_store.py): the JSON
# list had grown to 52 MB and every reader parsed all of it.
SALES_DB_FILE = DATA_DIR / "sales.sqlite3"
# Day-by-day history for the History tab (integrations/history_store.py).
HISTORY_DB_FILE = DATA_DIR / "history.sqlite3"

# Retail location registry — every Toast restaurant the integration is
# approved on, excluding DCs and disabled locations. Surfaces in the
# Top Consumed location dropdown even before sales rows have been
# ingested for a location, so the user can pick any location for
# comparison. Source: `toast_list_restaurants` (snapshot 2026-05-15).
# status values:
#   "active"           — has retrievable per-day product mix
#   "pre_launch"       — $0 lifetime sales (location not yet operating)
#   "data_unavailable" — chain rollup shows revenue but ordersBulk returns
#                        0 orders across all sampled dates. Verified
#                        2026-05-15 via toast_list_orders (returned 0
#                        for Chapel Hill across Q1 2025) and via
#                        toast_backfill_cache --force (claimed cached
#                        in 0.1s, but product_mix still 0). Conclusion:
#                        the chain_revenue aggregate is a phantom cache
#                        entry from a prior Toast partner integration;
#                        the current credentials have no order-level
#                        access to these locations. Action: ask Toast
#                        support whether the current partner_id covers
#                        these GUIDs, or migrate the cache via a fresh
#                        integration that does.
TOAST_RETAIL_LOCATIONS: list[dict] = [
    {"restaurant_guid": "0d5af5fb-c12a-4f47-ac4e-fd1110b91dcb", "location": "Palm Beach Gardens - Avenir Center", "state": "FL", "status": "pre_launch"},
    {"restaurant_guid": "12b6706d-bf0f-4405-a493-51929a4e9dcd", "location": "Pinecrest",                            "state": "FL", "status": "active"},
    {"restaurant_guid": "13339585-284c-40cd-8a9b-01789ea875e6", "location": "UES",                                  "state": "NY", "status": "active"},
    {"restaurant_guid": "25192c92-06ef-4c13-8805-e434a9cd7fa8", "location": "Penn Station",                         "state": "NY", "status": "active"},
    {"restaurant_guid": "26642447-d72b-4ea2-8811-1da88cc463d0", "location": "Knoxville",                            "state": "TN", "status": "active"},
    {"restaurant_guid": "386b0bcc-869a-4b29-8837-14d14b4c65c7", "location": "Altamonte Springs",                    "state": "FL", "status": "active"},
    {"restaurant_guid": "5167cd50-baaa-4bd4-8cda-8c9b52724b61", "location": "UWS",                                  "state": "NY", "status": "active"},
    {"restaurant_guid": "51e1cd33-2102-4795-8557-004f41c5d9c9", "location": "West Palm Beach - Nora District",      "state": "FL", "status": "active"},
    {"restaurant_guid": "6775f38e-0dda-4edd-b2ff-926783059edc", "location": "Santa Monica",                         "state": "CA", "status": "active"},
    {"restaurant_guid": "69c78fdf-e35c-403a-931f-e29568fefa83", "location": "Westlake",                             "state": "CA", "status": "pre_launch"},
    {"restaurant_guid": "83239e6c-3d1b-44b9-8ad3-124492636812", "location": "Palm Desert",                          "state": "CA", "status": "active"},
    {"restaurant_guid": "990a7e59-34f9-406f-bbc1-bd8594174000", "location": "Mandarin",                             "state": "FL", "status": "active"},
    {"restaurant_guid": "99e38e88-9268-4e29-9c9e-05b99cad8e23", "location": "Irvine",                               "state": "CA", "status": "pre_launch"},
    {"restaurant_guid": "9a5f428b-16db-43ab-9237-6dff70516a74", "location": "River Oaks",                           "state": "TX", "status": "pre_launch"},
    {"restaurant_guid": "9da7193b-1720-4f83-949a-4124a544a92a", "location": "Fulton Market",                        "state": "IL", "status": "pre_launch"},
    {"restaurant_guid": "ab100b40-c9e0-4831-9f94-31020a66e6bc", "location": "St Johns Jacksonville",                "state": "FL", "status": "active"},
    {"restaurant_guid": "bfd2363b-47b9-4299-b150-720c81ff65f4", "location": "Fort Lauderdale - Flagler Village",    "state": "FL", "status": "pre_launch"},
    {"restaurant_guid": "c1432aac-3a03-4693-acf2-55b8d116a80a", "location": "South Tampa",                          "state": "FL", "status": "active"},
    {"restaurant_guid": "d725bcfd-8cd5-4800-a3ab-31a50b29173a", "location": "Kips Bay",                             "state": "NY", "status": "active"},
    {"restaurant_guid": "dc9a30b0-6ebb-4c8c-9578-16a23cee2e99", "location": "Boca Raton - Glades Plaza",            "state": "FL", "status": "active"},
    {"restaurant_guid": "dd987834-83cf-4960-b161-5482ee99e8e1", "location": "MTH",                                  "state": "NY", "status": "active"},
    {"restaurant_guid": "fba3457a-1b45-4b81-af83-7b5674fd0d8f", "location": "Echo Park",                            "state": "CA", "status": "active"},
    {"restaurant_guid": "fc57f65c-7746-44c4-b1e9-15a022e34dfc", "location": "Chapel Hill",                          "state": "NC", "status": "active"},
]



def load_sales(since: str = "", until: str = "", restaurant_guid: str = "") -> list:
    """Toast sales rows, optionally limited to since <= business_date <= until
    (YYYY-MM-DD) and one store. Ask for the window you need: the whole
    store is ~170k rows and growing."""
    from integrations import sales_store
    return sales_store.load(since, until, restaurant_guid)


def save_sales(entries: list):
    """Replace the whole sales store with ``entries`` (tests / restores).
    Normal writers use sales_store.replace_days / upsert."""
    from integrations import sales_store
    sales_store.replace_all(entries)


# Bakery weekly sales -- fed from the weekly "Bakery Model - Sales v. Labor"
# spreadsheet while the production bakery is not yet wired up to Toast.
# One entry per ISO week (Mon-Sun) carrying the weekly channel split and
# the total. Daily granularity is intentionally NOT stored here because
# the source spreadsheet only carries weekly truth for sales (daily cells
# are weekly_total / 7).
BAKERY_SALES_FILE = DATA_DIR / "bakery_sales.json"


def load_bakery_sales() -> list:
    return _read_json(BAKERY_SALES_FILE, [])


def save_bakery_sales(entries: list):
    _write_json(BAKERY_SALES_FILE, entries)



def load_canceled_pos() -> dict:
    """Return {po_number: {canceled_at, reason, note}}."""
    return _read_json(CANCELED_POS_FILE, {})


def save_canceled_pos(data: dict):
    _write_json(CANCELED_POS_FILE, data)


def is_po_canceled(po_number: str) -> bool:
    if not po_number:
        return False
    return po_number.strip() in load_canceled_pos()


STATUS_OVERRIDES_FILE = DATA_DIR / "po_status_overrides.json"


def load_status_overrides() -> dict:
    """Return {normalized_po_key: status} manual Pending-PO status overrides.

    Forces the tag shown on the Pending POs tab, winning over the
    date-computed status and any freight inference. Since 2026-10-23 a
    not-arrived status (core.util.NOT_ARRIVED_STATUSES) also keeps the PO on
    order: _rollover_on_order will not roll it on the bare 30-day ETA, and
    /api/pending/set-status moves an already-rolled PO back on order.
    """
    return _read_json(STATUS_OVERRIDES_FILE, {})


def save_status_overrides(data: dict):
    _write_json(STATUS_OVERRIDES_FILE, data)


PO_DELIVERY_FILE = DATA_DIR / "po_delivery.json"


def load_po_delivery() -> dict:
    """{normalized_po_key: record} -- Lineage delivery tracking per PO
    (integrations/po_delivery.py): requested / scheduled appointment /
    confirmed delivery, with the evidence for each change."""
    return _read_json(PO_DELIVERY_FILE, {})


def save_po_delivery(data: dict):
    _write_json(PO_DELIVERY_FILE, data)


PO_DELIVERY_THREADS_FILE = DATA_DIR / "po_delivery_threads.json"


def load_po_delivery_threads() -> dict:
    """What the last /api/pos/delivery/sync-threads read from the mailbox:
    {synced_at, messages: {internetMessageId: {from, sent, text, ...}},
    threads: {conversationId: {reply_to_graph_id, last_sent, po_numbers, ...}}}.
    The events route checks evidence against it; send-followups replies off it."""
    return _read_json(PO_DELIVERY_THREADS_FILE, {})


def save_po_delivery_threads(data: dict):
    _write_json(PO_DELIVERY_THREADS_FILE, data)


PO_DELIVERY_LABELS_FILE = DATA_DIR / "po_delivery_labels.json"


def load_po_delivery_labels() -> dict:
    """Outlook PO labels already put on Quote and Schedule messages in JD's
    mailbox: {labeled: {internetMessageId: [labels]}} (each added once)."""
    return _read_json(PO_DELIVERY_LABELS_FILE, {})


def save_po_delivery_labels(data: dict):
    _write_json(PO_DELIVERY_LABELS_FILE, data)


def _delivery_gate(entry: dict, tracking: dict, warehouse: str = ""):
    """How Lineage tracking changes one pending entry's rollover.

    Returns ("hold", None) while the PO is tracked and NOT yet confirmed
    delivered -- it stays in Pending POs even after its appointment passes
    (JD 2026-10-15: arrival is confirmation-driven). Returns ("delivered",
    dt) once confirmed, so the entry rolls over dated to the actual delivery.
    ("none", None) when untracked, or when an operator marked the PO
    Arrived with a date on the Pending tab (arrival_confirmed), which wins.

    An operator's EXPECTED arrival date (ship-date editor, a future arrival
    carried through an un-roll) is an estimate, not a receipt, and does NOT
    release a tracked PO (JD 2026-11-10: "shouldn't be counted in inventory
    until we get the arrival confirmation"). La Mirada 7135734C: an 11/6
    estimate typed on 10/23 rolled 336 cs into on-hand on 11/6 while Lineage
    still had it awaiting delivery -- it had not even left on the truck.

    ``warehouse`` (the SKU's) fixes the DAY of a date-only confirmation: see
    below.
    """
    if not tracking:
        return "none", None
    if ((entry.get("arrival_source") or "") == "operator"
            and entry.get("arrival_confirmed")):
        return "none", None
    from integrations.po_delivery import HOLD_STATUSES, norm_po
    rec = tracking.get(norm_po(entry.get("po_number") or ""))
    if not rec:
        return "none", None
    st = rec.get("status") or ""
    if st in HOLD_STATUSES:
        return "hold", None
    if st == "delivered":
        from integrations.po_delivery import delivered_time_known, wall_time
        raw = rec.get("delivered_at") or ""
        if not delivered_time_known(rec):
            # Lineage gave a date only ("This shows it delivered 10/21."): the
            # delivery DAY at 00:00, never the 12:00 the task filled in -- a
            # made-up time must not out-rank a same-day count (review 10/22).
            # The day is the DOCK's: delivered_at is often stored in UTC, and
            # an 8:19 pm EST delivery (2026-12-02T01:19:00+00:00) read "as
            # written" became a 12/02 trigger -- the PO stayed pending all
            # evening. A naive stamp is already the dock's wall time.
            # A stamp at exactly 00:00:00 -- at ANY offset -- is a bare date
            # dressed as an instant ("2026-10-21T00:00:00Z" for "delivered
            # 10/21"): converting it put the delivery on 10/20 at a Central
            # or Eastern dock, a 10/20 count absorbed it and 168 cs vanished.
            # apply_event checks the quote against the WRITTEN day, so that
            # day is the delivery day. Only a real non-midnight instant is
            # moved to the dock's day.
            from core.util import dock_local_day
            _aware = bool(re.search(r"(?:[zZ]|[+-]\d{2}:?\d{2})$", raw.strip()))
            _midnight = wall_time(raw)[11:19] in ("", "00:00:00")
            raw = ((dock_local_day(raw, warehouse)
                    if _aware and warehouse and not _midnight
                    else "") or wall_time(raw)[:10])
        return "delivered", _parse_sane_dt(raw)
    return "none", None


def _lineage_hold_check(entry: dict, tracking: dict, tracking_ok: bool) -> str:
    """Keep the ``lineage_hold`` stamp on a pending entry honest, and say
    whether the entry must stay pending because its hold can't be verified.

    "stamp" -- tracked and held, not yet stamped;  "clear" -- stamped but
    Lineage tracking released the PO;  "hold" -- stamped (or carrying an
    arrival Lineage wrote) and its tracking record is unavailable;  "" -- no
    action. An operator-confirmed arrival always wins (see _delivery_gate).
    """
    if ((entry.get("arrival_source") or "") == "operator"
            and entry.get("arrival_confirmed")):
        return ""
    from integrations.po_delivery import HOLD_STATUSES, norm_po
    flagged = bool(entry.get("lineage_hold")) or str(
        entry.get("arrival_source") or "").startswith("lineage")
    rec = tracking.get(norm_po(entry.get("po_number") or "")) if tracking_ok else None
    if rec is None:
        return "hold" if flagged else ""
    st = rec.get("status") or ""
    if st in HOLD_STATUSES:
        return "" if entry.get("lineage_hold") else "stamp"
    if st == "released" and entry.get("lineage_hold"):
        return "clear"
    return ""


def _delivery_time_known(entry: dict, tracking: dict) -> bool:
    """Did Lineage / the DC state the delivery TIME of this entry's PO?"""
    from integrations.po_delivery import delivered_time_known, norm_po
    rec = (tracking or {}).get(norm_po(entry.get("po_number") or ""))
    return bool(rec) and delivered_time_known(rec)



# ---------------------------------------------------------------------------
# On-order rollover
# ---------------------------------------------------------------------------
# PO-tagged restock events from email scans are parked in item["on_order"]
# with an ETA = ordered_at + lead time. When the ETA passes we promote them
# into item["quantity"] and append a matching usage entry so history stays
# consistent. This runs on every load_inventory() so readers always see
# current state without needing a separate scheduler.

# Staged arrivals that have been promoted are handed from the
# _rollover_on_order pass (which mutates the inventory dict) to the
# _append_rollover_usage pass (which mutates the usage list) through a
# THREAD-LOCAL. They were module globals, reset at the start of every pass;
# with 4 threads per gunicorn worker two concurrent load_inventory() calls on
# a rollover day could reset each other's list, and the receipt was promoted
# into quantity with no ledger row -- invisible to _receipts_after_count,
# Reopen and the Arrived tab, so the next count erased it.
_ROLLOVER_STAGE = threading.local()


def _rollover_stage() -> dict:
    st = getattr(_ROLLOVER_STAGE, "stage", None)
    if st is None:
        st = {"audit": [], "absorbed": []}
        _ROLLOVER_STAGE.stage = st
    return st


# A PO date parsed off a PDF can come out with a nonsense year (PO 8513015G
# carried eta "0002-07-17"). datetime.fromisoformat happily accepts it, so it
# became a rollover trigger in the year 2 -- forever in the past, i.e. an
# instant promotion -- and then surfaced as the PO's ETA on the dashboard. Bound
# year to a sane window so a bad parse is treated as "no usable date" and the
# entry stays pending for an operator instead.
_MIN_SANE_YEAR = 2020
_MAX_SANE_YEAR = 2100


def _parse_sane_dt(raw: str) -> "datetime | None":
    """Parse an ISO date/datetime, rejecting out-of-range years."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"          # Python < 3.11 rejects a bare Z
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        # One "...Z" / "+00:00" arrival_date persisted by an API caller made
        # `trigger > now` raise TypeError inside every load_inventory() --
        # every endpoint 500'd until the JSON was hand-edited. Compare in
        # naive local time like everything else here.
        dt = dt.astimezone().replace(tzinfo=None)
    if not (_MIN_SANE_YEAR <= dt.year <= _MAX_SANE_YEAR):
        return None
    return dt


def _po_doc_identity(entry: dict, item: dict) -> dict:
    """Fields a rollover / absorbed usage row must inherit from its on_order
    entry so the PO's DOCUMENT identity survives arrival.

    sync_inventory._highest_applied_rev orders a re-scanned PO copy against
    the stored rows by `source_received_at` + `source_sender`, and
    _booked_skus_for_po matches on `warehouse`. Rows written without these
    (every rollover row before 2026-10-08) looked undated and warehouse-less,
    so the same email re-read on the next 6-hour scan always counted as a
    newer document that "gained" every SKU -- reverse, re-book, roll over,
    repeat (Houston 393072B2: 276 reversal rows in two weeks)."""
    return {
        "source_received_at": entry.get("source_received_at", "") or "",
        "source_sender": entry.get("source_sender", "") or "",
        "warehouse": item.get("warehouse", "") or "",
        "variety": (item.get("name", "") or "").split(" Bagel")[0].strip(),
    }


def _rollover_trigger(entry: dict) -> "datetime | None":
    """Resolve the effective rollover trigger for a pending on_order entry.

    Rule of precedence (per the dashboard's ship-date feature):
      1. ``arrival_date`` if set — set to ship_date + 7 days when an
         operator records a ship date on the PO. Supersedes the 30-day
         ETA rule.
      2. ``eta`` otherwise — the default ordered_at + lead_days date.

    Returns the parsed datetime, or None if neither field is parseable or
    either carries an implausible year (see _parse_sane_dt).
    """
    return (_parse_sane_dt(entry.get("arrival_date") or "")
            or _parse_sane_dt(entry.get("eta") or ""))


def _counts_that_missed_deliveries(inv: dict, tracking: dict, now) -> dict:
    """Pending lines of CONFIRMED deliveries that the SKU's last count did not
    contain, though the calendar-day rule would call them absorbed.

    Returns {(po_number, item_key): (count_at, reason)}. Two cases:
      * the count is stamped BEFORE the confirmed delivery time (same day);
      * the count landed within CONFIRMED_DELIVERY_WINDOW_HOURS after it but
        its figures, summed over the PO's lines at that warehouse, are too
        low to contain the delivery (core.util.count_missed_delivery).
    Houston 393072B2 (2026-10-19): delivered 08:00 CT, Tom's 11:20 CT screen
    still showed all 1,120 cs on order and 404 cs on hand; the day rule
    zeroed the receipt and the PO vanished from the ledger.
    """
    from core.util import (CONFIRMED_DELIVERY_WINDOW_HOURS, count_missed_delivery,
                           dock_local_day as _dock_local_day)
    missed: dict = {}
    groups: dict = {}
    op_groups: dict = {}
    for key, item in inv.items():
        count_at = item.get("last_count_at") or ""
        if not count_at:
            continue
        cdt = _parse_sane_dt(count_at)
        if cdt is None:
            continue
        for entry in (item.get("on_order") or []):
            _wh = item.get("warehouse") or ""
            gate, delivered_at = _delivery_gate(entry, tracking, _wh)
            if (gate != "delivered"
                    and (entry.get("arrival_source") or "") == "operator"
                    and entry.get("arrival_confirmed")):
                _operator_arrival_line(op_groups, key, item, entry, count_at,
                                       _wh, now, _dock_local_day)
                continue
            if gate != "delivered" or delivered_at is None or delivered_at > now:
                continue
            _d_day = (_dock_local_day(delivered_at, _wh)
                      if _delivery_time_known(entry, tracking)
                      else delivered_at.date().isoformat())
            if _d_day > _dock_local_day(count_at, _wh):
                continue            # arrives after the count by day anyway
            po = entry.get("po_number") or ""
            # Exact-time rule only for a REAL delivery time; a date-only
            # confirmation goes to the quantity check below.
            if ("T" in count_at and cdt < delivered_at
                    and _delivery_time_known(entry, tracking)):
                missed[(po, key)] = (count_at, "count stamped before the "
                                     "confirmed delivery time")
                continue
            hrs = (cdt - delivered_at).total_seconds() / 3600.0
            if hrs > CONFIRMED_DELIVERY_WINDOW_HOURS:
                continue
            if item.get("last_count_qty") is None:
                continue            # no counted figure to test against
            g = groups.setdefault((po, item.get("warehouse") or "", count_at),
                                  {"hrs": 0.0, "by_key": {}})
            g["hrs"] = max(g["hrs"], hrs)
            line = g["by_key"].setdefault(key, {
                "receipt": 0.0,
                "counted": float(item.get("last_count_qty") or 0),
                "weekly_usage": float(item.get("weekly_usage") or 0)})
            line["receipt"] += float(entry.get("qty") or 0)
    for (po, _wh, count_at), g in groups.items():
        is_missed, why = count_missed_delivery(list(g["by_key"].values()), g["hrs"])
        if is_missed:
            for k in g["by_key"]:
                missed[(po, k)] = (count_at, why)
    # Operator-marked arrivals: judged ONLY by the projection test, and only
    # when every line of the PO at that warehouse has a projection recorded
    # for the same count (a partial group could misjudge the whole PO).
    for (po, _wh, count_at), g in op_groups.items():
        lines = list(g["by_key"].values())
        if g["incomplete"] or not lines:
            continue
        is_missed, why = count_missed_delivery(lines, 0.0, projection_only=True)
        if is_missed:
            for k in g["by_key"]:
                missed[(po, k)] = (count_at, why)
    return missed


def _operator_arrival_line(op_groups: dict, key: str, item: dict, entry: dict,
                           count_at: str, wh: str, now, dock_day) -> None:
    """Collect one pending line of a PO an operator marked Arrived (with a
    date) for the projection test in _counts_that_missed_deliveries.

    The calendar-day rule absorbs such a line into any count taken the same
    dock day. That is wrong when the count was taken before the truck: the
    mirror of Punta Gorda PO 064511790048 (12/7), where Cheney's stock sheet
    counted 110 cs across the PO's SKUs against ~106 projected without the
    112 cs delivery and ~218 with it. Only a SAME-day count is tested --
    a later day's count genuinely contains the delivery.

    ``before`` for count_missed_delivery is the on-hand the count would show
    WITH the delivery: the projection recorded for that count
    (item["count_check"], which excludes this still-pending line) plus the
    line's cases.
    """
    trigger = _rollover_trigger(entry)
    if trigger is None or trigger > now:
        return
    if trigger.date().isoformat() != dock_day(count_at, wh):
        return
    po = entry.get("po_number") or ""
    g = op_groups.setdefault((po, wh, count_at),
                             {"by_key": {}, "incomplete": False})
    chk = item.get("count_check") or {}
    projected = chk.get("projected")
    if (item.get("last_count_qty") is None or projected is None
            or (chk.get("count_at") or "") != count_at):
        g["incomplete"] = True
        return
    qty = float(entry.get("qty") or 0)
    line = g["by_key"].setdefault(key, {
        "receipt": 0.0, "counted": float(item.get("last_count_qty") or 0),
        "weekly_usage": float(item.get("weekly_usage") or 0),
        "before": float(projected)})
    line["receipt"] += qty
    line["before"] += qty


def _rollover_on_order(inv: dict, dry_run: bool = False) -> bool:
    """Promote on_order entries whose effective trigger has passed into
    quantity. Mutates ``inv`` in place. Returns True if any entry was
    promoted.

    The trigger is normally the entry's ``eta`` (ordered_at + 30 days).
    If an operator sets a ship_date via /api/on-order/ship-date,
    arrival_date = ship_date + 7 days is stored on the entry and used
    INSTEAD of eta as the trigger. Promotion is idempotent: once an
    entry has been added to quantity and the entry removed from
    on_order it cannot be added again.

    dry_run: only report whether anything would change; touch no file (see
    reconcile_inventory)."""
    stage = _rollover_stage()
    stage["audit"] = []
    stage["absorbed"] = []
    _PENDING_ROLLOVER_AUDIT = stage["audit"]
    _PENDING_ROLLOVER_ABSORBED = stage["absorbed"]
    now = datetime.now()
    changed = False
    # tracking_ok False = the Lineage tracking file could not be read. The
    # hold used to FAIL OPEN: tracking became {} and every held PO fell back
    # to its date trigger and rolled into stock. Rows known to be under a
    # Lineage hold (lineage_hold, stamped below / at registration, or an
    # arrival_source Lineage wrote) now stay pending until it reads again.
    tracking_ok = True
    try:
        tracking = load_po_delivery()
        if not isinstance(tracking, dict):
            raise TypeError("po_delivery.json is not an object")
    except Exception:  # noqa: BLE001 -- a bad tracking file must not stop reads
        tracking = {}
        tracking_ok = False
    try:
        # Always: operator-marked arrivals are tested without Lineage too.
        missed = _counts_that_missed_deliveries(inv, tracking, now)
    except Exception:  # noqa: BLE001 -- fall back to the plain day rule
        missed = {}
    try:
        overrides = load_status_overrides() or {}
    except Exception:  # noqa: BLE001 -- a bad overrides file must not stop reads
        overrides = {}
    from core.util import (NOT_ARRIVED_STATUSES, _norm_po_key, dock_local_day,
                           dock_midnight_naive)
    rolled_pos: set = set()
    for key, item in inv.items():
        pending = item.get("on_order") or []
        if not pending:
            continue
        kept = []
        for entry in pending:
            trigger = _rollover_trigger(entry)
            gate, delivered_at = _delivery_gate(entry, tracking,
                                                item.get("warehouse") or "")
            _hold = _lineage_hold_check(entry, tracking, tracking_ok)
            if _hold == "stamp":
                entry["lineage_hold"] = True
                changed = True
            elif _hold == "clear":
                entry.pop("lineage_hold", None)
                changed = True
            elif _hold == "hold":
                # Under a Lineage hold but its tracking record can't be read
                # (file unreadable, or the record is gone): stay pending.
                # integrations.po_health raises the issue.
                kept.append(entry)
                continue
            if gate == "hold":
                # Sent to Lineage, not yet confirmed delivered: stays pending
                # whatever its dates say.
                kept.append(entry)
                continue
            if (gate != "delivered"
                    and not (entry.get("arrival_date") or "").strip()
                    and overrides.get(_norm_po_key(entry.get("po_number") or ""))
                    in NOT_ARRIVED_STATUSES):
                # An operator marked the PO Open / In Production / In Transit /
                # Overdue and its only trigger is the automatic 30-day ETA -- a
                # guess. The operator's word beats the guess: it stays on order
                # until a real date exists (ship date -> arrival, an explicit
                # arrival, or a Lineage-confirmed delivery).
                kept.append(entry)
                continue
            if entry.get("rebooked_after_count") and gate != "delivered":
                # Re-sent after a count already absorbed this PO's earlier
                # delivery (sync_inventory._apply_events). A genuine new
                # shipment (Houston 393072B2) and a duplicate copy look the
                # same, so it waits for an operator ship / arrival date
                # (/api/on-order/ship-date clears the flag) or a Lineage
                # delivery confirmation. The flag used to be write-only and
                # the copy rolled in a second time on its ETA.
                kept.append(entry)
                continue
            if gate == "delivered" and delivered_at is not None:
                trigger = delivered_at
            if trigger is None:
                # No usable trigger date — leave pending so an operator
                # can correct it (typically via /api/on-order/ship-date).
                kept.append(entry)
                continue
            # The day the dock means, and the moment it starts there. A
            # date-only trigger (an ETA, a ship-date arrival, a date-only
            # Lineage confirmation) used to fire at 00:00 SERVER time (UTC):
            # 6-8 pm the evening before at the dock.
            _wh = item.get("warehouse") or ""
            _exact = (gate == "delivered" and delivered_at is not None
                      and _delivery_time_known(entry, tracking))
            _date_only = (not _exact and (trigger.hour, trigger.minute,
                                          trigger.second) == (0, 0, 0))
            fire_at = dock_midnight_naive(trigger, _wh) if _date_only else trigger
            if fire_at > now:
                kept.append(entry)
                continue
            qty = float(entry.get("qty") or 0)
            if qty <= 0:
                changed = True
                continue

            # A delivery dated on or before this SKU's last physical count is
            # already inside that counted figure -- promoting it would add
            # cases the counter has already walked past and tallied. Drop it
            # out of on_order without touching quantity.
            #
            # This is the receiving-side mirror of
            # sync_inventory._receipts_after_count(). It matters when a PO is
            # re-booked with a back-dated ETA: the 2026-08-28 Alcoa re-apply
            # of PO 2055126H posted an ETA of 08-14 that promoted instantly,
            # on top of a count taken 08-24 that already contained it.
            # Both days are the DOCK's: a count's stamp is UTC, so a Monday
            # 6:15 pm CST count reads "Tuesday" and used to absorb a PO that
            # arrived Tuesday (Houston, 168 cs).
            count_date = dock_local_day(item.get("last_count_at") or "", _wh)
            arrival_day = (dock_local_day(trigger, _wh) if _exact
                           else trigger.date().isoformat())
            miss = missed.get((entry.get("po_number") or "", key))
            if (count_date and arrival_day <= count_date
                    and miss is None):
                rolled_pos.add(_norm_po_key(entry.get("po_number") or ""))
                _PENDING_ROLLOVER_ABSORBED.append({
                    "item_key": key,
                    "item_name": item.get("name", key),
                    "unit": item.get("unit", ""),
                    "qty": qty,
                    "po_number": entry.get("po_number", ""),
                    "po_revision": entry.get("po_revision", ""),
                    "eta": trigger.isoformat(),
                    "count_date": count_date,
                    "timestamp": now.isoformat(),
                    **_po_doc_identity(entry, item),
                })
                changed = True
                continue

            item["quantity"] = float(item.get("quantity", 0)) + qty
            item["updated"] = now.isoformat()
            rolled_pos.add(_norm_po_key(entry.get("po_number") or ""))
            _PENDING_ROLLOVER_AUDIT.append({
                "item_key": key,
                "item_name": item.get("name", key),
                "unit": item.get("unit", ""),
                "qty": qty,
                "po_number": entry.get("po_number", ""),
                "po_revision": entry.get("po_revision", ""),
                "ordered_at": entry.get("ordered_at", ""),
                "ship_date": entry.get("ship_date", ""),
                "eta": trigger.isoformat(),
                "timestamp": now.isoformat(),
                **_po_doc_identity(entry, item),
                **({"delivery_confirmed": True}
                   if gate == "delivered" and delivered_at is not None else {}),
                # An operator marked it Arrived (a dated, real arrival, not an
                # ETA guess): sync_inventory tests it against a same-day count.
                **({"arrival_confirmed": True}
                   if (entry.get("arrival_source") or "") == "operator"
                   and entry.get("arrival_confirmed") else {}),
                **({"delivery_time_known": False}
                   if gate == "delivered" and delivered_at is not None
                   and not _delivery_time_known(entry, tracking) else {}),
                **({"not_in_count_at": miss[0], "count_missed_reason": miss[1]}
                   if miss else {}),
            })
            changed = True
        item["on_order"] = kept
    # A pinned not-arrived status on a PO that has now arrived in full (a
    # dated arrival passed, or Lineage confirmed it) is stale: clear it, or
    # the Pending POs tab keeps saying "In Production" about stock that is in
    # on-hand -- the split La Mirada 7135734C showed on 10/22.
    stale = {po for po in rolled_pos
             if po and overrides.get(po) in NOT_ARRIVED_STATUSES}
    if stale and not dry_run:
        still = {_norm_po_key(o.get("po_number") or "")
                 for it in inv.values() for o in (it.get("on_order") or [])}
        stale -= still
        if stale:
            try:
                fresh = load_status_overrides() or {}
                for po in stale:
                    fresh.pop(po, None)
                save_status_overrides(fresh)
            except Exception:  # noqa: BLE001 -- never block a read on it
                pass
    return changed


_USF_DATE_RE = __import__("re").compile(r"\b(\d{2})/(\d{2})/(\d{2})\b")
_LEAD_DAYS_DEFAULT = 30


def _po_lead_days_local() -> int:
    """Mirror sync_inventory._po_lead_days() without the circular import."""
    import os
    try:
        return int(os.environ.get("PO_LEAD_DAYS", _LEAD_DAYS_DEFAULT))
    except (TypeError, ValueError):
        return _LEAD_DAYS_DEFAULT


def _rebase_ordered_at_from_subject(inv: dict) -> bool:
    """Backfill ``ordered_at`` from the PO date embedded in source_subject.

    Historical on_order entries store ``ordered_at`` = ingestion time,
    but the real PO order date sits in the email subject for US Foods
    POs (e.g. ``USF PO 533457 4C/4120 04/28/26 ...``). When we can
    parse a date out of the subject, rewrite ordered_at + eta so the
    rollover into quantity tracks real lead time. Cheney subjects
    don't carry the date, so those entries are left alone (future
    ingests will populate ``po_order_date`` directly via the parser).

    Returns True if anything changed.
    """
    lead = _po_lead_days_local()
    changed = False
    for key, item in inv.items():
        for entry in (item.get("on_order") or []):
            # Entries with a known provenance are not legacy: the parser
            # supplied the PO date (lead_days is stamped alongside it) or an
            # operator set it via /api/admin/po-order-date. Rewriting those on
            # every read silently undid both -- including the received-date
            # ETA floor, since a re-cut USF PO carries its ORIGINAL date in
            # the subject too.
            if entry.get("ordered_at_source") or entry.get("lead_days"):
                continue
            subj = entry.get("source_subject") or ""
            m = _USF_DATE_RE.search(subj)
            if not m:
                continue
            mm, dd, yy = m.groups()
            year = 2000 + int(yy) if int(yy) < 70 else 1900 + int(yy)
            iso = f"{year:04d}-{int(mm):02d}-{int(dd):02d}T00:00:00"
            try:
                dt = datetime.fromisoformat(iso)
            except ValueError:
                continue
            new_ordered_at = dt.isoformat()
            if entry.get("ordered_at") == new_ordered_at:
                continue
            entry["ordered_at"] = new_ordered_at
            anchor = dt
            rcv = _parse_sane_dt(entry.get("source_received_at") or "")
            if rcv is not None and rcv.date() > dt.date():
                anchor = datetime.combine(rcv.date(), datetime.min.time())
            entry["eta"] = (anchor + timedelta(days=lead)).isoformat()
            changed = True
    return changed


def _collapse_revision_dupes(inv: dict) -> bool:
    """When the same SKU has multiple pending entries for the same
    ``po_number`` but different ``po_revision``, keep only the NEWEST
    document's. The supersede logic in sync_inventory normally handles
    this at apply time, but legacy data can still carry pre-supersede
    entries (e.g. revision 0000001 + 0000002 of the same line both
    sitting pending). Returns True if anything changed.

    "Newest" is decided by integrations.po_revision.is_newer -- the source
    email's received time, an internal forward never beating the vendor's
    copy, the numeric revision only as a tie-break -- the same rule the
    apply path uses. This used to be "highest revision number, any
    non-numeric token (REPRINT) highest of all": exactly the ordering
    po_revision was written to replace (US Foods re-numbers DOWNWARD when a
    buyer re-cuts a PO, and a REPRINT can be a stale snapshot).

    Same SKU + same PO + same revision but different qty (legit
    separate lines on a single PO with repeats) are preserved.
    """
    from integrations.po_revision import is_newer
    _REPRINT_SENTINEL = 10_000_000

    def _legacy_rev(e):
        s = str(e.get("po_revision") or "").strip()
        if not s:
            return 0
        try:
            return int(s.lstrip("0") or "0")
        except (TypeError, ValueError):
            return _REPRINT_SENTINEL

    def _newer_doc(e, best):
        # Rows from before source_received_at existed carry no date at all;
        # between two of those the old rule stands (numeric revision, a
        # non-numeric token such as REPRINT last) -- there is nothing better
        # to order them by, and it is how such rows have always collapsed.
        if not (e.get("source_received_at") or best.get("source_received_at")):
            return _legacy_rev(e) > _legacy_rev(best)
        return is_newer(e.get("po_revision"), e.get("source_received_at"),
                        best.get("po_revision"), best.get("source_received_at"),
                        e.get("source_sender") or "",
                        best.get("source_sender") or "")

    changed = False
    for key, item in inv.items():
        pending = item.get("on_order") or []
        if len(pending) < 2:
            continue
        by_po: dict = {}
        for entry in pending:
            by_po.setdefault(entry.get("po_number") or "", []).append(entry)
        kept = []
        item_changed = False
        for po, entries in by_po.items():
            if len(entries) < 2 or not po:
                kept.extend(entries)
                continue
            revs = {str(e.get("po_revision") or "").strip() for e in entries}
            if len(revs) < 2:
                kept.extend(entries)
                continue
            best = entries[0]
            for e in entries[1:]:
                if _newer_doc(e, best):
                    best = e
            win = str(best.get("po_revision") or "").strip()
            survivors = [e for e in entries
                         if str(e.get("po_revision") or "").strip() == win]
            if len(survivors) != len(entries):
                item_changed = True
            kept.extend(survivors)
        # Per ITEM: one SKU's collapse used to make every later SKU's
        # on_order list get re-sorted and rewritten too.
        if item_changed:
            kept.sort(key=lambda e: (e.get("ordered_at") or ""))
            item["on_order"] = kept
            changed = True
    return changed


def _dedup_on_order(inv: dict) -> bool:
    """Collapse duplicate pending on_order entries within each item.

    A duplicate is two or more entries with the same
    (po_number, po_revision, qty) on the same SKU. Keeps the entry with
    the earliest ``ordered_at`` so downstream ETAs stay anchored to the
    first booking. Mutates ``inv`` in place. Returns True if anything was
    changed.

    This is belt-and-suspenders to the dedup that already runs in
    ``sync_inventory._apply_events``: that one prevents new duplicates
    from being booked. This one cleans up duplicates that slipped
    through in the past (historical data, manual API posts, replays
    before the apply-path dedup landed) every time the inventory is
    loaded, so the on_order column self-heals.
    """
    changed = False
    for key, item in inv.items():
        pending = item.get("on_order") or []
        if len(pending) < 2:
            continue
        groups: dict = {}
        for entry in pending:
            line_key = (
                str(entry.get("po_number") or ""),
                str(entry.get("po_revision") or ""),
                round(float(entry.get("qty") or 0), 4),
            )
            groups.setdefault(line_key, []).append(entry)
        if all(len(v) == 1 for v in groups.values()):
            continue
        kept = []
        for entries in groups.values():
            if len(entries) == 1:
                kept.append(entries[0])
                continue
            # Two or more identical-line entries: keep the earliest by
            # ordered_at; the timestamps are usually identical when this
            # came from a single scan, in which case the sort is a no-op.
            entries.sort(key=lambda e: (e.get("ordered_at") or ""))
            kept.append(entries[0])
            changed = True
        # Preserve a stable order so the UI doesn't shuffle on every load.
        kept.sort(key=lambda e: (e.get("ordered_at") or ""))
        item["on_order"] = kept
    return changed


def _append_rollover_usage(inv: dict, usage: list) -> None:
    """Append a usage-log entry for each promoted on_order entry."""
    stage = _rollover_stage()
    _PENDING_ROLLOVER_AUDIT = stage["audit"]
    _PENDING_ROLLOVER_ABSORBED = stage["absorbed"]
    for audit in _PENDING_ROLLOVER_AUDIT:
        usage.append({
            "item_key": audit["item_key"],
            "item_name": audit["item_name"],
            "amount": -audit["qty"],  # negative = restock in the log convention
            "unit": audit["unit"],
            "note": (f"PO {audit['po_number']} arrived (ETA {audit['eta'][:10]})"
                     if audit["po_number"] else "On-order arrival"),
            "timestamp": audit["timestamp"],
            "po_number": audit["po_number"],
            "po_revision": audit["po_revision"],
            "ordered_at": audit.get("ordered_at", ""),
            "ship_date": audit.get("ship_date", ""),
            "arrival_date": audit.get("eta", ""),
            "source": "on_order_rollover",
            "source_received_at": audit.get("source_received_at", ""),
            "source_sender": audit.get("source_sender", ""),
            "warehouse": audit.get("warehouse", ""),
            "variety": audit.get("variety", ""),
            # Confirmed delivery (Lineage/DC): arrival_date is a real time.
            # not_in_count_at: the count stamped then did NOT contain this
            # receipt, so re-reads of it keep the cases on top.
            **{k: audit[k] for k in ("delivery_confirmed", "arrival_confirmed",
                                     "not_in_count_at",
                                     "count_missed_reason") if audit.get(k)},
            # Date-only confirmation: arrival_date is the delivery DAY, not a
            # time (core.util.receipt_inside_count skips the exact rule).
            **({"delivery_time_known": False}
               if audit.get("delivery_time_known") is False else {}),
        })
        if audit.get("not_in_count_at"):
            usage[-1]["note"] += (f" - not in the {audit['not_in_count_at']} "
                                  f"count ({audit.get('count_missed_reason', '')})")
    _PENDING_ROLLOVER_AUDIT.clear()

    # Absorbed arrivals get a zero-amount audit row under their own source so
    # the PO's disappearance from on_order is traceable, while never counting
    # as a receipt (_receipts_after_count filters on "on_order_rollover").
    for absorbed in _PENDING_ROLLOVER_ABSORBED:
        usage.append({
            "item_key": absorbed["item_key"],
            "item_name": absorbed["item_name"],
            "amount": 0,
            "unit": absorbed["unit"],
            "note": (f"PO {absorbed['po_number']} arrival "
                     f"(ETA {absorbed['eta'][:10]}) absorbed by the "
                     f"{absorbed['count_date']} count - "
                     f"{absorbed['qty']:g} cs already on hand, not re-added"),
            "timestamp": absorbed["timestamp"],
            "po_number": absorbed["po_number"],
            "po_revision": absorbed["po_revision"],
            "arrival_date": absorbed["eta"],
            "source": "on_order_absorbed",
            # amount stays 0 (on-hand never moved); the PO line's size is
            # kept so a re-read of the PO can still be compared line for line.
            "absorbed_qty": absorbed.get("qty", 0),
            "source_received_at": absorbed.get("source_received_at", ""),
            "source_sender": absorbed.get("source_sender", ""),
            "warehouse": absorbed.get("warehouse", ""),
            "variety": absorbed.get("variety", ""),
        })
    _PENDING_ROLLOVER_ABSORBED.clear()


# ---------------------------------------------------------------------------
# Unit migration: each -> cs
# ---------------------------------------------------------------------------
# Original seed stored quantities, thresholds, weekly_usage in individual
# bagels (unit="each"). PO parsers always emit case quantities, which meant
# applied restocks were 60x undercount-as-stock. This converts in place; the
# units_migrated flag makes it idempotent.

def migrate_units_to_case(inv: dict) -> dict:
    converted = 0
    rounded = 0
    skipped_no_case_size = 0
    already_migrated = 0
    for item in inv.values():
        case_size = float(item.get("case_size") or 0)
        if item.get("units_migrated") or item.get("unit") == "cs":
            # Already in cases: leave it alone. Rounding it again rewrote
            # fractional on-hand (forecast burn leaves fractions), threshold
            # and pending PO quantities on every repeat run, untraced.
            already_migrated += 1
            continue

        if case_size <= 0:
            skipped_no_case_size += 1
            continue
        case_cost = float(item.get("case_cost") or 0)
        item["quantity"] = float(item.get("quantity") or 0) / case_size
        item["low_stock_threshold"] = (
            float(item.get("low_stock_threshold") or 0) / case_size)
        item["weekly_usage"] = (
            float(item.get("weekly_usage") or 0) / case_size)
        if case_cost > 0:
            item["price"] = round(case_cost, 2)
        item["unit"] = "cs"
        # on_order qty is already in cases (PO parser unit); just relabel.
        for o in (item.get("on_order") or []):
            o["unit"] = "cs"
        item["units_migrated"] = True
        converted += 1

        # Cases are whole numbers. Round on-hand, threshold, and pending
        # on-order qty to integers; weekly_usage stays a float (it's a rate).
        before_qty = float(item.get("quantity") or 0)
        before_thr = float(item.get("low_stock_threshold") or 0)
        item["quantity"] = int(round(before_qty))
        item["low_stock_threshold"] = int(round(before_thr))
        item["weekly_usage"] = round(float(item.get("weekly_usage") or 0), 1)
        for o in (item.get("on_order") or []):
            o["qty"] = int(round(float(o.get("qty") or 0)))
        if (item["quantity"] != before_qty
                or item["low_stock_threshold"] != before_thr):
            rounded += 1

    return {
        "converted": converted,
        "rounded": rounded,
        "skipped_no_case_size": skipped_no_case_size,
        "already_migrated": already_migrated,
        "total": len(inv),
    }


# ---------------------------------------------------------------------------
# Manual changes (the Add / Edit / Use / Restock / Delete buttons, the CLI)
# ---------------------------------------------------------------------------
# Each helper RETURNS what happened: {"ok": True, ...} or
# {"ok": False, "code": "not_found" | "exists" | "insufficient" | "changed" |
#  "invalid", "error": "<plain sentence>"}. They used to print a message and
# return None either way, so the API answered {"ok": true} for a Use larger
# than the stock, a Restock of a SKU that does not exist, a duplicate Add --
# and the page said "Done" for a change that never happened.

def _fail(code: str, error: str, **extra) -> dict:
    print(f"  {error}")
    return {"ok": False, "code": code, "error": error, **extra}


def _finite(value) -> bool:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return f == f and f not in (float("inf"), float("-inf"))


def _usage_row_for_request(usage: list, request_id: str):
    """The ledger row a previous call with this request_id wrote, if any."""
    if not request_id:
        return None
    for row in reversed(usage):
        if row.get("request_id") == request_id:
            return row
    return None


def add_item(name: str, quantity: float, unit: str, category: str = "general",
             low_stock_threshold: float = 5.0, price: float = 0.0,
             distributor: str = "", warehouse: str = "",
             case_cost: float = 0.0, case_size: int = 0,
             weekly_usage: float = 0.0):
    with data_lock():
        inv = load_inventory()
        key = name.lower().strip()
        if not key:
            return _fail("invalid", "A SKU needs a name.")
        if key in inv:
            return _fail("exists",
                         f"Item '{name}' already exists. Use 'update' to modify it.")
        inv[key] = {
            "name": name,
            "quantity": quantity,
            "unit": unit,
            "category": category,
            "low_stock_threshold": low_stock_threshold,
            "price": price,
            "distributor": distributor,
            "warehouse": warehouse,
            "case_cost": case_cost,
            "case_size": case_size,
            "weekly_usage": weekly_usage,
            "added": datetime.now().isoformat(),
        }
        save_inventory(inv)
    print(f"  Added '{name}': {quantity} {unit}")
    return {"ok": True, "name": name, "quantity": quantity}


def update_item(name: str, quantity: Optional[float] = None,
                unit: Optional[str] = None, category: Optional[str] = None,
                low_stock_threshold: Optional[float] = None,
                price: Optional[float] = None,
                distributor: Optional[str] = None,
                warehouse: Optional[str] = None,
                case_cost: Optional[float] = None,
                case_size: Optional[int] = None,
                weekly_usage: Optional[float] = None,
                hidden: Optional[bool] = None,
                expected_updated: Optional[str] = None):
    """Edit a SKU. Only the fields passed are touched: with ``quantity`` left
    as None on-hand is not changed and no correction row is written.

    ``expected_updated``: the item's ``updated`` stamp as the caller last saw
    it. When given and the stored stamp differs, nothing is written and the
    result is {"ok": False, "code": "changed", "current": <item>} -- someone
    (or a scan) changed the SKU while the edit form was open."""
    with data_lock():
        inv = load_inventory()
        key = name.lower().strip()
        if key not in inv:
            return _fail("not_found", f"Item '{name}' not found.")
        item = inv[key]
        if expected_updated is not None and \
                str(expected_updated) != str(item.get("updated") or ""):
            return _fail("changed",
                         f"'{item.get('name', name)}' was changed by someone "
                         "else while you were editing it.",
                         current=copy.deepcopy(item))
        qty_delta_row = None
        if quantity is not None:
            old_qty = float(item.get("quantity") or 0)
            if abs(float(quantity) - old_qty) >= 1e-9:
                # A hand edit of on-hand used to leave no trace in the ledger,
                # so nothing could tell a later re-read of the week's count
                # report that the figure had been corrected after it -- the
                # count won.
                qty_delta_row = (old_qty - float(quantity))  # positive = consumed
            item["quantity"] = quantity
        if unit is not None:
            item["unit"] = unit
        if category is not None:
            item["category"] = category
        if low_stock_threshold is not None:
            item["low_stock_threshold"] = low_stock_threshold
        if price is not None:
            item["price"] = price
        if distributor is not None:
            item["distributor"] = distributor
        if warehouse is not None:
            item["warehouse"] = warehouse
        if case_cost is not None:
            item["case_cost"] = case_cost
        if case_size is not None:
            item["case_size"] = case_size
        if weekly_usage is not None:
            item["weekly_usage"] = weekly_usage
        if hidden is not None:
            # Hidden = off the Inventory tab (a finished LTO, JD 2026-11-12).
            # The SKU keeps ingesting counts/POs; only the display skips it.
            if hidden:
                item["hidden"] = True
            else:
                item.pop("hidden", None)
        item["updated"] = datetime.now().isoformat()
        if qty_delta_row is None:
            save_inventory(inv)
        else:
            # On-hand and the correction row that explains it: one commit.
            usage = load_usage()
            usage.append(_usage_entry(
                key, item.get("name", key), round(qty_delta_row, 4),
                item.get("unit", "cs"),
                f"Manual on-hand correction -> {float(quantity):g}",
                warehouse=item.get("warehouse", ""),
                variety=_variety_from_name(item.get("name", "")),
                source="manual-correction"))
            save_inventory_and_usage(inv, usage)
    print(f"  Updated '{name}'.")
    return {"ok": True, "name": item.get("name", name),
            "quantity": item.get("quantity"), "updated": item["updated"],
            "correction": round(qty_delta_row, 4) if qty_delta_row is not None else None}


def restock(name: str, amount: float, note: str = "",
            request_id: Optional[str] = None):
    """Add ``amount`` to on-hand. ``request_id`` makes a retry harmless: a
    second call with the same id changes nothing and returns the first
    call's result with "duplicate": True."""
    if not _finite(amount) or float(amount) <= 0:
        return _fail("invalid", "The amount must be a number greater than 0.")
    with data_lock():
        inv = load_inventory()
        key = name.lower().strip()
        if key not in inv:
            return _fail("not_found", f"Item '{name}' not found.")
        usage = load_usage()
        prior = _usage_row_for_request(usage, request_id or "")
        if prior is not None:
            return {"ok": True, "duplicate": True, "name": inv[key]["name"],
                    "amount": -float(prior.get("amount") or 0),
                    "quantity": prior.get("quantity_after",
                                          inv[key].get("quantity"))}
        inv[key]["quantity"] += amount
        inv[key]["updated"] = datetime.now().isoformat()
        row = _usage_entry(key, inv[key]["name"], -amount, inv[key]["unit"],
                           note or f"Restocked +{amount}",
                           warehouse=inv[key].get("warehouse", ""),
                           variety=_variety_from_name(inv[key].get("name", "")),
                           source="manual-restock")
        row["quantity_after"] = inv[key]["quantity"]
        if request_id:
            row["request_id"] = request_id
        usage.append(row)
        save_inventory_and_usage(inv, usage)
    print(f"  Restocked '{name}' by {amount} {inv[key]['unit']}. "
          f"New total: {inv[key]['quantity']}")
    return {"ok": True, "name": inv[key]["name"], "amount": amount,
            "quantity": inv[key]["quantity"]}


def record_usage(name: str, amount: float, note: str = "",
                 request_id: Optional[str] = None):
    """Take ``amount`` off on-hand. Refused (nothing written) when the SKU
    does not exist or holds less than ``amount``. ``request_id`` as restock."""
    if not _finite(amount) or float(amount) <= 0:
        return _fail("invalid", "The amount must be a number greater than 0.")
    with data_lock():
        inv = load_inventory()
        key = name.lower().strip()
        if key not in inv:
            return _fail("not_found", f"Item '{name}' not found.")
        item = inv[key]
        usage = load_usage()
        prior = _usage_row_for_request(usage, request_id or "")
        if prior is not None:
            return {"ok": True, "duplicate": True, "name": item["name"],
                    "amount": float(prior.get("amount") or 0),
                    "quantity": prior.get("quantity_after", item.get("quantity"))}
        if item["quantity"] < amount:
            return _fail(
                "insufficient",
                f"Only {item['quantity']:g} {item['unit']} of '{item['name']}' "
                f"on hand (tried to use {amount:g}).",
                quantity=item["quantity"])
        item["quantity"] -= amount
        item["updated"] = datetime.now().isoformat()
        row = _usage_entry(key, item["name"], amount, item["unit"], note,
                           warehouse=item.get("warehouse", ""),
                           variety=_variety_from_name(item.get("name", "")),
                           source="manual-use")
        row["quantity_after"] = item["quantity"]
        if request_id:
            row["request_id"] = request_id
        usage.append(row)
        save_inventory_and_usage(inv, usage)
    print(f"  Used {amount} {item['unit']} of '{name}'. "
          f"Remaining: {item['quantity']}")
    low = item["quantity"] <= float(item.get("low_stock_threshold") or 0)
    if low:
        print(f"  *** LOW STOCK ALERT: '{name}' is at or below threshold "
              f"({item.get('low_stock_threshold', 0)} {item['unit']}) ***")
    return {"ok": True, "name": item["name"], "amount": amount,
            "quantity": item["quantity"], "low_stock": low}


def _variety_from_name(name: str) -> str:
    """Pull the variety prefix out of a SKU name.

    SKU names look like ``"Plain Bagel 4oz [CB - Ocala]"`` — the variety is
    the chunk before the literal ``" Bagel"``. Mirrors the front-end split
    in ``templates/index.html`` so the lot-map pair keys line up.
    """
    if not name:
        return ""
    return name.split(" Bagel")[0].strip()


def _usage_entry(key: str, display_name: str, amount: float,
                 unit: str, note: str,
                 warehouse: str = "", variety: str = "",
                 source: str = "") -> dict:
    """Build (do not save) one usage-ledger row.

    ``warehouse`` and ``variety`` are stamped onto the row (when the caller
    supplies them) so FIFO lot accounting can attribute the consumption to a
    (warehouse, variety) pair without parsing the display name; older rows
    fall back to a lookup on the inventory item (compute_lot_fifo_state)."""
    entry = {
        "item_key": key,
        "item_name": display_name,
        "amount": amount,      # positive = consumed, negative = restocked
        "unit": unit,
        "note": note,
        "timestamp": datetime.now().isoformat(),
    }
    if warehouse:
        entry["warehouse"] = warehouse
    if variety:
        entry["variety"] = variety
    if source:
        # Lets sync_inventory._movement_after_count keep a manual Use /
        # Restock when the week's count report is re-read.
        entry["source"] = source
    return entry


_REVERSE_PO_ROW_SOURCES = ("on_order_rollover", "on_order_absorbed",
                           "arrived-po-adjust")
_REVERSE_PO_ROW_ERROR = (
    "This entry is a PO receipt. Use Reopen (it hasn't arrived) or tick the "
    "PO's row and Adjust it (wrong arrival date or quantity) on the Pending "
    "POs tab -- those keep the PO, the count and on-hand consistent.")
_REVERSE_COUNT_ROW_ERROR = (
    "This entry is a distributor count. A count is corrected by the next "
    "report, or by editing the SKU's quantity (recorded as a manual "
    "correction) -- reversing it would leave the count stamped as applied.")


def reverse_usage(timestamp: str, item_key: Optional[str] = None,
                  amount=None, po_number: Optional[str] = None) -> dict:
    """Reverse a usage/restock entry identified by its ISO timestamp, plus its
    item_key / amount / po_number.

    Effects:
      - Inverts the original entry's effect on item quantity (clamped at 0).
      - Marks the original entry as `reversed: true` (kept for audit).
      - Appends a new usage record with `source: "reversal"` so the action
        shows up in the activity log.
      - Refuses to double-reverse, reverse a reversal record, or operate on
        a missing item.

    The timestamp alone does NOT identify a row: every scan, rollover pass and
    daily burn stamps one `now` on all the rows it writes (live 2026-10-22:
    21,461 rows over 424 timestamps), and taking the first match reversed
    Riviera Beach Plain when the operator clicked Zebulon Onion. The match must
    now be unique, or nothing is reversed.

    PO rows (rollover / absorbed / adjust / PO reversal audit) and count rows
    are refused: undoing one here skips the count-absorption rule and leaves
    the PO and count records inconsistent -- Reopen / Adjust handle those.
    """
    inv = load_inventory()
    usage = load_usage()

    cands = [e for e in usage if e.get("timestamp") == timestamp]
    if item_key:
        cands = [e for e in cands if (e.get("item_key") or "") == item_key]
    if amount is not None:
        try:
            amt_f = float(amount)
            cands = [e for e in cands
                     if abs(float(e.get("amount") or 0) - amt_f) < 1e-6]
        except (TypeError, ValueError):
            return {"ok": False, "error": "amount must be a number."}
    if po_number:
        cands = [e for e in cands if (e.get("po_number") or "") == po_number]
    if not cands:
        return {"ok": False, "error": "Activity entry not found."}
    if len(cands) > 1:
        # Identical twins (same SKU, amount, PO): only a live one can be undone.
        live = [e for e in cands if not e.get("reversed")]
        if len(live) == 1:
            cands = live
        elif not live:
            return {"ok": False, "error": "This entry has already been reversed."}
        else:
            return {"ok": False,
                    "error": (f"{len(cands)} activity entries match that "
                              "timestamp -- refusing to guess which one to "
                              "reverse. Reload the Activity log and try again.")}
    target = cands[0]
    if target.get("reversed"):
        return {"ok": False, "error": "This entry has already been reversed."}
    if target.get("source") == "reversal":
        return {"ok": False, "error": "Cannot reverse a reversal record."}
    if (target.get("source") in _REVERSE_PO_ROW_SOURCES
            or target.get("po_number") or "reversal_of_revision" in target):
        return {"ok": False, "error": _REVERSE_PO_ROW_ERROR}
    _note = str(target.get("note") or "")
    if (target.get("source") == "vendor-truth"
            or _note.startswith("Email on-hand sync")
            or _note.startswith("Synced from ")):
        return {"ok": False, "error": _REVERSE_COUNT_ROW_ERROR}

    key = target.get("item_key", "")
    if key not in inv:
        return {"ok": False,
                "error": f"Item '{target.get('item_name', key)}' "
                         f"is no longer in inventory."}

    item = inv[key]
    amount = float(target.get("amount") or 0)
    # The log convention: amount > 0 = use (qty was decreased by `amount`);
    # amount < 0 = restock (qty was increased by `abs(amount)`). The original
    # effect on inventory is therefore -amount, so the reversal effect is
    # +amount. Clamp at 0 to keep on-hand non-negative.
    old_qty = float(item.get("quantity", 0))
    new_qty = old_qty + amount
    item["quantity"] = max(0, new_qty)
    # What the reversal ACTUALLY moved: reversing a 50 cs restock with 20 on
    # hand takes on-hand to 0, i.e. -20, not -50. The ledger row records the
    # applied amount so it keeps explaining on-hand; the clamp is noted.
    applied = float(item["quantity"]) - old_qty          # = +amount unclamped
    clamped = abs(applied - amount) > 1e-9
    now_iso = datetime.now().isoformat()
    item["updated"] = now_iso

    target["reversed"] = True
    target["reversed_at"] = now_iso

    original_note = (target.get("note") or "").strip()
    short_ts = target["timestamp"][:19].replace("T", " ")
    if original_note:
        reversal_note = f"Reversed [{short_ts}]: {original_note}"
    else:
        reversal_note = f"Reversed entry from {short_ts}"
    if clamped:
        reversal_note += (f" (only {abs(applied):g} of {abs(amount):g} "
                          f"applied: on-hand stopped at 0)")

    # Reversal log entry — sign flipped from the original so the running
    # "Top Consumed/Restocked" totals stay correct.
    usage.append({
        "item_key": key,
        "item_name": target.get("item_name", item.get("name", key)),
        "amount": -applied,
        "unit": target.get("unit", item.get("unit", "")),
        "note": reversal_note,
        "timestamp": now_iso,
        "source": "reversal",
        "reverses_timestamp": target["timestamp"],
        **({"clamped_at_zero": True, "requested_amount": -amount}
           if clamped else {}),
    })

    # One commit: the on-hand change and the reversal row that explains it.
    save_inventory_and_usage(inv, usage)
    return {
        "ok": True,
        "item_name": target.get("item_name", ""),
        "new_quantity": item["quantity"],
        "reversed_amount": amount,
    }


def _pair_on_hand_cs(warehouse: str, variety: str,
                     inventory_snapshot: Optional[dict] = None) -> Optional[float]:
    """Current on-hand quantity (cases) for a ``(warehouse, variety)`` pair.

    Sums ``quantity`` across every inventory SKU whose warehouse matches and
    whose name-derived variety matches. Returns ``None`` when no SKU matches
    so the caller can fall back to the usage ledger rather than assume zero.
    """
    snap = inventory_snapshot if inventory_snapshot is not None else load_inventory()
    total = 0.0
    found = False
    for it in (snap or {}).values():
        if (it.get("warehouse") or "") != warehouse:
            continue
        if _variety_from_name(it.get("name") or "") != variety:
            continue
        total += float(it.get("quantity") or 0)
        found = True
    return total if found else None


def compute_lot_fifo_state(warehouse: str, variety: str,
                           production_records: Optional[list] = None,
                           usage_records: Optional[list] = None,
                           inventory_snapshot: Optional[dict] = None,
                           canceled_pos: Optional[set] = None) -> list:
    """Compute FIFO lot state for a single ``(warehouse, variety)`` pair.

    Rule (system-wide): **consume oldest first**. Cumulative consumption for
    the pair is drawn down against the lots ordered by ``production_date``
    ascending, ties broken by ``received_at`` then ``lot``. The oldest lot
    is exhausted before any newer lot contributes anything.

    Returns a list of dicts ordered oldest-first::

        [{
          "lot":              "...",
          "po_number":        "...",
          "production_date":  "YYYY-MM-DD",
          "received_at":      "YYYY-MM-DDTHH:MM:SS",
          "cs_produced":      56,
          "cs_consumed":      56,
          "cs_remaining":     0,
          "is_active":        False,   # True when cs_remaining > 0
          "is_next_out":      False,   # True only on the oldest active lot
        }, ...]

    Restock entries (``amount < 0``) and reversal entries are skipped —
    restocks come in as fresh production lots, not as add-backs to existing
    lots. Older usage entries that don't carry ``warehouse``/``variety``
    fall back to a lookup on the inventory item via ``item_key``.
    """
    if production_records is None:
        production_records = load_production()
    if usage_records is None:
        usage_records = load_usage()
    from core.util import _norm_po_key
    from integrations.production_pdf_parser import (
        is_plausible_production_date, lot_date_iso,
    )
    if canceled_pos is None:
        try:
            from integrations.production_store import canceled_po_keys
            canceled_pos = canceled_po_keys()
        except Exception:  # noqa: BLE001 -- best-effort filter
            canceled_pos = set()

    # 1. Collect every lot for this (warehouse, variety) pair. Lots on a
    #    canceled PO never reached a warehouse, so they are left out.
    lots: list = []
    for r in production_records:
        if (r.get("warehouse") or "") != warehouse:
            continue
        if canceled_pos and _norm_po_key(r.get("po_number") or "") in canceled_pos:
            continue
        for L in r.get("lines", []):
            if (L.get("variety") or "") != variety:
                continue
            lot = (L.get("lot_number") or "").strip()
            if not lot:
                continue
            # Order by the date encoded IN the lot when it is plausible for
            # this sheet's email; a sheet's own date can be a typo (Riviera
            # 014511751616 was filed under 2026-03-10, so its September lots
            # drained first and a July lot showed as "Next out").
            ld = lot_date_iso(lot)
            if not is_plausible_production_date(ld, r.get("received_at") or ""):
                ld = ""
            lots.append({
                "lot":             lot,
                "cs_produced":     int(L.get("cs_count") or 0),
                "production_date": r.get("production_date") or "",
                "lot_date":        ld,
                "received_at":     r.get("received_at") or "",
                "po_number":       r.get("po_number") or "",
            })

    # 2. Oldest-first sort. Empty production_date sinks to the top (treated
    #    as "unknown/early") so we don't accidentally hold those lots back.
    lots.sort(key=lambda L: (L["lot_date"] or L["production_date"] or "0000-00-00",
                             L["received_at"] or "",
                             L["lot"]))

    # 3. Sum positive consumption for this pair from the usage ledger.
    #    Retained only as a fallback for when on-hand can't be resolved.
    inv_for_lookup = None
    usage_consumed = 0.0
    for e in usage_records:
        if e.get("reversed"):
            continue
        if e.get("source") == "reversal":
            continue
        amt = float(e.get("amount") or 0)
        if amt <= 0:
            continue  # restocks come in as their own lots, not draw-downs.
        e_wh = e.get("warehouse") or ""
        e_var = e.get("variety") or ""
        if not e_wh or not e_var:
            # Legacy entry without stamped pair: derive from inventory.
            if inv_for_lookup is None:
                inv_for_lookup = (inventory_snapshot
                                  if inventory_snapshot is not None
                                  else load_inventory())
            it = inv_for_lookup.get(e.get("item_key") or "") or {}
            e_wh = e_wh or it.get("warehouse", "")
            e_var = e_var or _variety_from_name(
                it.get("name") or e.get("item_name") or "")
        if e_wh != warehouse or e_var != variety:
            continue
        usage_consumed += amt

    # 3b. Reconcile to CURRENT ON-HAND. The lot ledger must total the cases
    #     actually sitting in the warehouse. Physical recounts, vendor-truth
    #     snapshots and distributor syncs adjust on-hand WITHOUT emitting a
    #     per-lot usage event, so draining purely by the usage ledger lets
    #     lot remaining drift far above reality (e.g. Ocala Asiago: 280 cs
    #     produced, ~3 cs of usage logged, but only ~137 cs on hand). Anchor
    #     the FIFO drain to on-hand -- consume (produced - on_hand) from the
    #     OLDEST lots so the NEWEST cases are what remain. Fall back to the
    #     usage-ledger sum only when the SKU can't be matched.
    # 3c. In-transit lots: a PO still sitting in on_order has NOT arrived, so
    #     its produced lots are en route (baked at origin, tagged to the
    #     destination warehouse) and must NOT count toward on-hand -- else a
    #     not-yet-arrived lot displaces a real one in the FIFO remaining.
    #     Only THIS pair's pending lines count: a PO number still pending on
    #     another SKU or at another warehouse (a split PO whose other lines
    #     have not landed, or a PO re-used across DCs) said nothing about
    #     this pair's lot, which arrived. Both sides are normalised
    #     (_norm_po_key) so "hhb-123 " on a sheet matches "123" on the PO.
    snap = inventory_snapshot if inventory_snapshot is not None else load_inventory()
    pending_pos = set()
    for _it in (snap or {}).values():
        if (_it.get("warehouse") or "") != warehouse:
            continue
        if _variety_from_name(_it.get("name") or "") != variety:
            continue
        for _e in (_it.get("on_order") or []):
            _po = _norm_po_key(_e.get("po_number") or "")
            if _po:
                pending_pos.add(_po)
    for L in lots:
        _lpo = _norm_po_key(L.get("po_number") or "")
        L["is_in_transit"] = bool(_lpo and _lpo in pending_pos)

    # Reconcile on-hand against the ARRIVED lots only.
    total_produced = sum(L["cs_produced"] for L in lots if not L["is_in_transit"])
    on_hand = _pair_on_hand_cs(warehouse, variety, inventory_snapshot)
    if on_hand is None:
        total_consumed = usage_consumed
    else:
        total_consumed = max(0.0, total_produced - on_hand)

    # 4. Walk oldest-first, drain FIFO over arrived lots. In-transit lots pass
    #    through at full count, flagged + inactive, so they still appear in the
    #    lot list (status "In Transit") without counting toward on-hand.
    remaining = total_consumed
    next_out_marked = False
    for L in lots:
        if L["is_in_transit"]:
            L["cs_consumed"] = 0
            L["cs_remaining"] = L["cs_produced"]
            L["is_active"] = False
            L["is_next_out"] = False
            continue
        if remaining <= 0:
            L["cs_consumed"] = 0
        elif remaining >= L["cs_produced"]:
            L["cs_consumed"] = L["cs_produced"]
            remaining -= L["cs_produced"]
        else:
            L["cs_consumed"] = remaining
            remaining = 0
        L["cs_remaining"] = L["cs_produced"] - L["cs_consumed"]
        L["is_active"] = L["cs_remaining"] > 0
        L["is_next_out"] = bool(L["is_active"] and not next_out_marked)
        if L["is_next_out"]:
            next_out_marked = True
    return lots


def remove_item(name: str):
    with data_lock():
        inv = load_inventory()
        key = name.lower().strip()
        if key not in inv:
            return _fail("not_found", f"Item '{name}' not found.")
        removed = inv[key]
        del inv[key]
        # Deleting a SKU is a deliberate shrink.
        save_inventory(inv, allow_shrink=True)
    print(f"  Removed '{name}' from inventory.")
    return {"ok": True, "name": removed.get("name", name),
            "quantity": removed.get("quantity")}


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def _bar(value: float, maximum: float, width: int = 20) -> str:
    if maximum == 0:
        return " " * width
    filled = int(round(value / maximum * width))
    filled = max(0, min(filled, width))
    return "#" * filled + "-" * (width - filled)


def show_inventory(category: Optional[str] = None):
    inv = load_inventory()
    if not inv:
        print("  Inventory is empty. Use 'add' to add items.")
        return

    # Filter
    items = list(inv.values())
    if category:
        items = [i for i in items if i["category"].lower() == category.lower()]
        if not items:
            print(f"  No items in category '{category}'.")
            return

    # Group by category
    cats: dict[str, list] = {}
    for item in items:
        cats.setdefault(item["category"], []).append(item)

    max_qty = max((i["quantity"] for i in items), default=1) or 1

    print()
    print("=" * 72)
    print(f"  {'INVENTORY':^68}")
    print("=" * 72)
    for cat, cat_items in sorted(cats.items()):
        print(f"\n  [{cat.upper()}]")
        print(f"  {'Name':<40} {'Qty':>6} {'Distributor':<18} {'Warehouse':<20} {'Price':>7}  Alert")
        print("  " + "-" * 100)
        for item in sorted(cat_items, key=lambda x: (x.get("distributor", ""), x.get("warehouse", ""), x["name"])):
            alert = "(!)" if item["quantity"] <= item["low_stock_threshold"] else "   "
            price = f"${item['price']:.2f}" if item["price"] else "  -   "
            dist = (item.get("distributor") or "—")[:18]
            wh = (item.get("warehouse") or "—")[:20]
            name = item["name"][:40]
            print(f"  {name:<40} {item['quantity']:>6.1f} {dist:<18} {wh:<20} {price:>7}  {alert}")
    print()
    print("=" * 72)
    low = [i["name"] for i in items if i["quantity"] <= i["low_stock_threshold"]]
    if low:
        print(f"  LOW STOCK: {', '.join(low)}")
    print(f"  Total items: {len(items)}")
    print()


def show_usage(name: Optional[str] = None, limit: int = 20):
    usage = load_usage()
    if not usage:
        print("  No usage records yet.")
        return

    entries = usage
    if name:
        key = name.lower().strip()
        entries = [e for e in entries if e["item_key"] == key]
        if not entries:
            print(f"  No usage records for '{name}'.")
            return

    # Show most recent first
    entries = list(reversed(entries))[:limit]

    print()
    print("=" * 72)
    print(f"  {'USAGE HISTORY':^68}")
    print("=" * 72)
    print(f"  {'Timestamp':<22} {'Item':<20} {'Amount':>8} {'Unit':<8} Note")
    print("  " + "-" * 68)
    for e in entries:
        ts = e["timestamp"][:19].replace("T", " ")
        amount_str = f"+{e['amount']:.2f}" if e["amount"] < 0 else f"-{e['amount']:.2f}"
        note = e.get("note", "")[:20]
        print(f"  {ts:<22} {e['item_name']:<20} {amount_str:>8} "
              f"{e['unit']:<8} {note}")
    print()
    print(f"  Showing {len(entries)} record(s).")
    print()


def show_report():
    inv = load_inventory()
    usage = load_usage()

    print()
    print("=" * 72)
    print(f"  {'USAGE REPORT':^68}")
    print("=" * 72)

    # Total value
    total_value = sum(i["quantity"] * i["price"] for i in inv.values())
    print(f"\n  Total inventory value: ${total_value:.2f}")

    # Per-item usage summary
    consumed: dict[str, float] = {}
    restocked: dict[str, float] = {}
    for e in usage:
        key = e["item_key"]
        if e["amount"] < 0:  # restock
            restocked[key] = restocked.get(key, 0) + abs(e["amount"])
        else:
            consumed[key] = consumed.get(key, 0) + e["amount"]

    if consumed:
        print(f"\n  {'Top Consumed Items':}")
        print(f"  {'Item':<25} {'Total Used':>12} {'Unit':<8}")
        print("  " + "-" * 48)
        sorted_consumed = sorted(consumed.items(), key=lambda x: x[1], reverse=True)
        for key, total in sorted_consumed[:10]:
            item = inv.get(key, {})
            unit = item.get("unit", "")
            display = item.get("name", key)
            print(f"  {display:<25} {total:>12.2f} {unit:<8}")

    if restocked:
        print(f"\n  {'Top Restocked Items':}")
        print(f"  {'Item':<25} {'Total Added':>12} {'Unit':<8}")
        print("  " + "-" * 48)
        for key, total in sorted(restocked.items(), key=lambda x: x[1], reverse=True)[:10]:
            item = inv.get(key, {})
            unit = item.get("unit", "")
            display = item.get("name", key)
            print(f"  {display:<25} {total:>12.2f} {unit:<8}")

    low = [i for i in inv.values() if i["quantity"] <= i["low_stock_threshold"]]
    if low:
        print(f"\n  Low Stock Items ({len(low)}):")
        for item in low:
            print(f"    - {item['name']}: {item['quantity']} {item['unit']} "
                  f"(threshold: {item['low_stock_threshold']})")
    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

USAGE_TEXT = """
Inventory Tracker with Usage

Usage:
  inventory_tracker.py add <name> <qty> <unit> [category] [threshold] [price] [distributor] [warehouse]
  inventory_tracker.py update <name> [--qty=N] [--unit=U] [--cat=C] [--threshold=T] [--price=P] [--distributor=D] [--warehouse=W]
  inventory_tracker.py use <name> <amount> [note]
  inventory_tracker.py restock <name> <amount> [note]
  inventory_tracker.py remove <name>
  inventory_tracker.py list [category]
  inventory_tracker.py history [name] [--limit=N]
  inventory_tracker.py report

Examples:
  python inventory_tracker.py add "Coffee Beans" 500 grams beverages 100 12.99
  python inventory_tracker.py use "Coffee Beans" 30 "Morning brew"
  python inventory_tracker.py restock "Coffee Beans" 250 "New bag"
  python inventory_tracker.py list
  python inventory_tracker.py history "Coffee Beans"
  python inventory_tracker.py report
"""


def parse_kwarg(args: list[str], flag: str) -> Optional[str]:
    prefix = f"--{flag}="
    for a in args:
        if a.startswith(prefix):
            return a[len(prefix):]
    return None


def main():
    args = sys.argv[1:]
    if not args:
        print(USAGE_TEXT)
        return

    cmd = args[0].lower()

    if cmd == "add":
        if len(args) < 4:
            print("  Usage: add <name> <qty> <unit> [category] [threshold] [price] [distributor] [warehouse]")
            return
        name = args[1]
        qty = float(args[2])
        unit = args[3]
        category = args[4] if len(args) > 4 else "general"
        threshold = float(args[5]) if len(args) > 5 else 5.0
        price = float(args[6]) if len(args) > 6 else 0.0
        distributor = args[7] if len(args) > 7 else ""
        warehouse = args[8] if len(args) > 8 else ""
        add_item(name, qty, unit, category, threshold, price, distributor, warehouse)

    elif cmd == "update":
        if len(args) < 2:
            print("  Usage: update <name> [--qty=N] [--unit=U] [--cat=C] [--threshold=T] [--price=P] [--distributor=D] [--warehouse=W]")
            return
        name = args[1]
        qty_s = parse_kwarg(args[2:], "qty")
        unit_s = parse_kwarg(args[2:], "unit")
        cat_s = parse_kwarg(args[2:], "cat")
        thr_s = parse_kwarg(args[2:], "threshold")
        price_s = parse_kwarg(args[2:], "price")
        dist_s = parse_kwarg(args[2:], "distributor")
        wh_s = parse_kwarg(args[2:], "warehouse")
        update_item(
            name,
            quantity=float(qty_s) if qty_s else None,
            unit=unit_s,
            category=cat_s,
            low_stock_threshold=float(thr_s) if thr_s else None,
            price=float(price_s) if price_s else None,
            distributor=dist_s,
            warehouse=wh_s,
        )

    elif cmd == "use":
        if len(args) < 3:
            print("  Usage: use <name> <amount> [note]")
            return
        name = args[1]
        amount = float(args[2])
        note = args[3] if len(args) > 3 else ""
        record_usage(name, amount, note)

    elif cmd == "restock":
        if len(args) < 3:
            print("  Usage: restock <name> <amount> [note]")
            return
        name = args[1]
        amount = float(args[2])
        note = args[3] if len(args) > 3 else ""
        restock(name, amount, note)

    elif cmd == "remove":
        if len(args) < 2:
            print("  Usage: remove <name>")
            return
        remove_item(args[1])

    elif cmd in ("list", "ls"):
        category = args[1] if len(args) > 1 else None
        show_inventory(category)

    elif cmd in ("history", "log"):
        name = None
        limit = 20
        remaining = args[1:]
        limit_s = parse_kwarg(remaining, "limit")
        if limit_s:
            limit = int(limit_s)
            remaining = [a for a in remaining if not a.startswith("--limit=")]
        if remaining:
            name = remaining[0]
        show_usage(name, limit)

    elif cmd == "report":
        show_report()

    elif cmd in ("help", "--help", "-h"):
        print(USAGE_TEXT)

    else:
        print(f"  Unknown command: '{cmd}'")
        print(USAGE_TEXT)


if __name__ == "__main__":
    main()
