"""Shared health record for every feed and background job.

One small JSON file (data/feed_health.json) that every job writes to and the
watchdog, /api/scan/health and the UI banner read from. Two things live here:

* feeds:  {name: {last_attempt, last_ok, ok, detail, ...extra}} -- a job calls
  record(name, ok, detail) every time it runs, success or failure, so "it
  stopped running" and "it runs but fails" are both visible.
* issues: {key: {message, severity, first_seen, last_seen, notified_at}} --
  a specific problem a person must look at (a PO that would not parse, a held
  count, a stuck PO). raise_issue() is idempotent per key, so a problem that
  is seen on every 6-hour scan alerts ONCE (see new_issues / mark_notified),
  and clear_issue() removes it when it is resolved.

Never raises: a health write must not break the job it is reporting on.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

import inventory_tracker as _it

FEED_HEALTH_FILE = _it.DATA_DIR / "feed_health.json"
_MAX_ISSUES = 300
# Closed issues kept for the alert email's "cleared without you" line.
_RESOLVED_KEEP_DAYS = 35
_MAX_RESOLVED = 500
# An issue that comes back this soon is the same one (keeps its first_seen).
REOPEN_HOURS = 24


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load() -> dict:
    try:
        rec = _it._read_json(FEED_HEALTH_FILE, {})
    except Exception as exc:  # noqa: BLE001
        print(f"[feed_health] unreadable: {type(exc).__name__}", file=sys.stderr)
        rec = {}
    if not isinstance(rec, dict):
        rec = {}
    rec.setdefault("feeds", {})
    rec.setdefault("issues", {})
    return rec


def _save(rec: dict) -> None:
    _it._write_json(FEED_HEALTH_FILE, rec)


def record(feed: str, ok: bool, detail: str = "", **extra) -> None:
    """Note that `feed` just ran. Call on success AND failure."""
    try:
        with _it.data_lock():
            rec = _load()
            cur = dict(rec["feeds"].get(feed) or {})
            now = _now()
            cur["last_attempt"] = now
            cur["ok"] = bool(ok)
            cur["detail"] = str(detail or "")[:500]
            if ok:
                cur["last_ok"] = now
            for k, v in extra.items():
                cur[k] = v
            rec["feeds"][feed] = cur
            _save(rec)
    except Exception as exc:  # noqa: BLE001
        print(f"[feed_health] record({feed}) failed: {type(exc).__name__}",
              file=sys.stderr)


def _reopened_since(rec: dict, key: str) -> str:
    """first_seen of the same issue if it closed within the last day: a
    problem that flaps keeps its age, or it would never look old."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=REOPEN_HOURS)
              ).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in reversed(rec.get("resolved") or []):
        if (r or {}).get("key") == key:
            return (r.get("first_seen") or "") if r.get("closed_at", "") >= cutoff else ""
    return ""


def raise_issue(key: str, message: str, severity: str = "warn") -> bool:
    """Open (or refresh) an issue. Returns True when it is NEW."""
    try:
        with _it.data_lock():
            rec = _load()
            now = _now()
            cur = rec["issues"].get(key)
            is_new = cur is None
            if is_new:
                cur = {"first_seen": _reopened_since(rec, key) or now,
                       "notified_at": ""}
            cur["message"] = str(message or "")[:600]
            cur["severity"] = severity
            cur["last_seen"] = now
            rec["issues"][key] = cur
            if len(rec["issues"]) > _MAX_ISSUES:
                oldest = sorted(rec["issues"].items(),
                                key=lambda kv: kv[1].get("last_seen", ""))
                for k, _ in oldest[: len(rec["issues"]) - _MAX_ISSUES]:
                    rec["issues"].pop(k, None)
            _save(rec)
            return is_new
    except Exception as exc:  # noqa: BLE001
        print(f"[feed_health] raise_issue({key}) failed: {type(exc).__name__}",
              file=sys.stderr)
        return False


def _log_resolved(rec: dict, closed: dict) -> None:
    """Append closed issues to rec["resolved"], pruned by age and count."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=_RESOLVED_KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = [r for r in rec.get("resolved") or []
           if str((r or {}).get("closed_at") or "") >= cutoff]
    log += [{"key": k, "message": str((v or {}).get("message") or "")[:200],
             "first_seen": (v or {}).get("first_seen") or "",
             "closed_at": _now()} for k, v in closed.items()]
    rec["resolved"] = log[-_MAX_RESOLVED:]


def clear_issue(key: str) -> None:
    try:
        with _it.data_lock():
            rec = _load()
            old = rec["issues"].pop(key, None)
            if old is not None:
                _log_resolved(rec, {key: old})
                _save(rec)
    except Exception as exc:  # noqa: BLE001
        print(f"[feed_health] clear_issue({key}) failed: {type(exc).__name__}",
              file=sys.stderr)


def clear_issues_with_prefix(prefix: str, keep: set | None = None) -> None:
    """Drop every issue whose key starts with `prefix` except those in `keep`
    -- for a job that re-derives its whole problem list each run."""
    keep = keep or set()
    try:
        with _it.data_lock():
            rec = _load()
            gone = [k for k in rec["issues"] if k.startswith(prefix) and k not in keep]
            closed = {k: rec["issues"].pop(k) for k in gone}
            if gone:
                _log_resolved(rec, closed)
                _save(rec)
    except Exception as exc:  # noqa: BLE001
        print(f"[feed_health] clear prefix {prefix} failed: {type(exc).__name__}",
              file=sys.stderr)


def snapshot() -> dict:
    """{"feeds": {...}, "issues": {...}} -- a copy, safe to mutate."""
    return _load()


def new_issues() -> dict:
    """Issues nobody has been told about yet."""
    return {k: v for k, v in _load()["issues"].items() if not v.get("notified_at")}


def mark_notified(keys) -> None:
    try:
        with _it.data_lock():
            rec = _load()
            now = _now()
            for k in keys:
                if k in rec["issues"]:
                    rec["issues"][k]["notified_at"] = now
            _save(rec)
    except Exception as exc:  # noqa: BLE001
        print(f"[feed_health] mark_notified failed: {type(exc).__name__}",
              file=sys.stderr)
