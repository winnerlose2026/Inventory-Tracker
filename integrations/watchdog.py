"""Watchdog: notices when a feed has stopped or the books stop adding up, and
tells a person once.

Runs hourly (scheduler.py -> POST /api/watchdog/run). Each run:

  1. works out which feeds are stale (feeds_view -- also what the UI banner
     reads through GET /api/feeds/health);
  2. calls the optional checks other modules provide
     (integrations.ingest_health.run_checks, integrations.po_health.run_checks);
  3. runs its own checks and opens / clears issues in core.feed_health;
  4. at the first run at or after 07:00 UTC each day, checks each SKU's
     on-hand against last count + receipts since - burns since;
  5. emails JD only what HE has to do (_notify; the wording and who each
     issue is for live in integrations/alert_text): urgent items at once, the
     rest at the first run at or after 13:00 UTC. Problems the software can
     clear itself never cause an email unless they last 3 days.

Only one run at a time (a non-blocking file lock across gunicorn workers):
a second concurrent call returns {"ok": True, "skipped": "already running"}
instead of sending the same email twice.

Never raises: a monitoring failure is itself recorded (feed "watchdog").
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import sys
import threading
from datetime import datetime, timedelta, timezone

import inventory_tracker as it
from core import feed_health

# Hours a feed may go without a successful run before it is "stale".
FEED_MAX_AGE_HOURS = {
    "mailbox-scan": 13,        # 6-hourly cron: two missed runs
    "production-scan": 26,
    "forecast-burn": 26,
    "graph-renew": 26,
    "delivery-sync": 1.5,      # only inside its 10:00-03:59 UTC window
    "toast-nightly": 26,
    "history": 50,             # nightly; one missed night catches itself up
    "backup": 26,
    "backup-offsite": 30,
    "bakery-workbook": 240,    # 10 days
    "watchdog": 2,
    "scheduler": 0.25,         # 5-minute heartbeat
}
# Feeds that count as stale even when they have NEVER reported. Kept small so
# a first deploy is not a wall of red: everything else only goes stale after
# it has run at least once.
REQUIRED_FEEDS = ("mailbox-scan", "forecast-burn", "backup")
# Required once there is something to copy off-site: when the oldest backup
# snapshot on disk is older than this feed's max age and no off-site copy
# has ever been confirmed, that is an alert too (it used to stay silent
# forever if the off-box task was never set up).
OFFSITE_FEED = "backup-offsite"

FRIENDLY = {
    "mailbox-scan": "The mailbox scan (reads PO and count emails)",
    "production-scan": "The Daily Production sheet scan",
    "forecast-burn": "The daily usage burn-down",
    "graph-renew": "The mailbox subscription renewal",
    "delivery-sync": "The Lineage delivery-confirmation check",
    "toast-nightly": "The nightly Toast sales pull",
    "history": "The nightly history update",
    "backup": "The hourly backup",
    "backup-offsite": "The daily off-site copy of the backup",
    "bakery-workbook": "The Bakery Model workbook import",
    "watchdog": "The watchdog itself",
    "scheduler": "The in-app scheduler",
}

UNPARSED_MAX_AGE_HOURS = 6
WAREHOUSE_STALE_DAYS = 8
DISK_MIN_FREE_FRACTION = 0.20
BOOKS_TOLERANCE_CS = 0.5
BOOKS_MAX_ISSUES = 20
RENOTIFY_HOURS = 24
REMIND_DAYS = 3              # re-list a "this week" item this often
BOOKS_HOUR_UTC = 7
DIGEST_HOUR_UTC = 13


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts: str):
    """ISO string -> aware UTC datetime. A naive value is LOCAL server time
    (scan_health.json is written with datetime.now())."""
    raw = (ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc)


def _hash(text: str) -> str:
    return hashlib.sha1(str(text).encode("utf-8")).hexdigest()[:10]


def _app_url() -> str:
    return (os.environ.get("APP_URL") or os.environ.get("RENDER_EXTERNAL_URL")
            or "https://bagel-inventory.onrender.com").rstrip("/")


# ---------------------------------------------------------------------------
# Feed view (GET /api/feeds/health)
# ---------------------------------------------------------------------------

def _mailbox_scan_from_scan_health(existing: dict | None):
    """The 6-hourly scan has always written data/scan_health.json. Use it for
    the "mailbox-scan" feed whenever it is newer than what feed_health holds,
    so the feed is right even before the scan itself reports here."""
    try:
        rec = it.load_scan_health() or {}
    except Exception:  # noqa: BLE001
        return existing
    ts = _parse(rec.get("ts") or "")
    if ts is None:
        return existing
    cur_attempt = _parse((existing or {}).get("last_attempt") or "")
    if cur_attempt is not None and cur_attempt >= ts:
        return existing
    failed = bool(rec.get("mailbox_failures")) or (
        str(rec.get("status") or "").lower() in ("error", "failed"))
    out = dict(existing or {})
    out["last_attempt"] = _iso(ts)
    out["ok"] = not failed
    if not failed:
        out["last_ok"] = _iso(ts)
    out["detail"] = ("mailbox could not be read: %s"
                     % "; ".join(str(x) for x in rec.get("mailbox_failures")[:2])
                     if rec.get("mailbox_failures") else
                     "%s message(s) seen, %s parsed"
                     % (rec.get("messages_seen"), rec.get("messages_parsed")))[:500]
    return out


def _max_age(name: str, now: datetime):
    """Allowed hours since last_ok for `name` right now; None = no limit."""
    limit = FEED_MAX_AGE_HOURS.get(name)
    if limit is None:
        return None
    if name == "delivery-sync":
        # Runs every 20 min from 10:00 to 03:59 UTC and is idle 04:00-09:59.
        if 4 <= now.hour < 10:
            return None
        if now.hour == 10 or (now.hour == 11 and now.minute < 30):
            return limit + 6           # the idle gap has only just ended
    return limit


def _snapshot_rows() -> list:
    try:
        from integrations import backups
        return backups.list_snapshots()
    except Exception:  # noqa: BLE001
        return []


def _required_feeds(now: datetime, rows: list | None = None) -> set:
    """REQUIRED_FEEDS, plus backup-offsite once the oldest snapshot is older
    than its allowed age (an off-site copy is overdue by then)."""
    req = set(REQUIRED_FEEDS)
    rows = _snapshot_rows() if rows is None else rows
    limit = FEED_MAX_AGE_HOURS.get(OFFSITE_FEED) or 30
    oldest = min((_parse(r.get("ts") or "") for r in rows
                  if _parse(r.get("ts") or "")), default=None)
    if oldest is not None and now - oldest > timedelta(hours=limit):
        req.add(OFFSITE_FEED)
    return req


def _offsite_copy_too_old(rec: dict, now: datetime) -> bool:
    """The last acknowledged off-site copy is of a snapshot older than the
    allowed age (the task keeps re-sending an old file)."""
    name = (rec or {}).get("last_name") or ""
    if not name:
        return False
    try:
        from integrations import backups
        parsed = backups._parse_name(name)
    except Exception:  # noqa: BLE001
        parsed = None
    if not parsed:
        return False
    limit = FEED_MAX_AGE_HOURS.get(OFFSITE_FEED) or 30
    return now - parsed[0] > timedelta(hours=limit)


def feeds_view(now: datetime | None = None) -> dict:
    """The contract the UI banner and the off-box tasks read:

    {"ok", "generated_at", "feeds": {name: {"ok", "last_ok", "last_attempt",
     "detail", "stale", "max_age_hours"}}, "issues": [{"key", "message",
     "severity", "first_seen", "last_seen"}]}
    """
    now = now or _utcnow()
    snap = feed_health.snapshot()
    raw = dict(snap.get("feeds") or {})
    ms = _mailbox_scan_from_scan_health(raw.get("mailbox-scan"))
    if ms:
        raw["mailbox-scan"] = ms
    feeds = {}
    for name in sorted(set(raw) | _required_feeds(now)):
        rec = raw.get(name)
        limit = _max_age(name, now)
        if rec is None:                      # required, never reported
            feeds[name] = {"ok": False, "last_ok": "", "last_attempt": "",
                           "detail": "has not run yet", "stale": True,
                           "max_age_hours": FEED_MAX_AGE_HOURS.get(name)}
            continue
        last_ok = _parse(rec.get("last_ok") or "")
        stale = False
        if limit is not None:
            stale = last_ok is None or (now - last_ok) > timedelta(hours=limit)
        if name == OFFSITE_FEED and not stale:
            stale = _offsite_copy_too_old(rec, now)
        feeds[name] = {
            "ok": bool(rec.get("ok")),
            "last_ok": rec.get("last_ok") or "",
            "last_attempt": rec.get("last_attempt") or "",
            "detail": str(rec.get("detail") or ""),
            "stale": bool(stale),
            "max_age_hours": FEED_MAX_AGE_HOURS.get(name),
        }
    from integrations.alert_text import describe
    said = {k: describe(k, v, now) for k, v in (snap.get("issues") or {}).items()}
    issues = [{"key": k, "message": v.get("message") or "",
               "severity": v.get("severity") or "warn",
               "first_seen": v.get("first_seen") or "",
               "last_seen": v.get("last_seen") or "",
               # who it is for (now / soon / tracker) and what to do about it
               "tier": said[k]["tier"], "group": said[k]["group"],
               "title": said[k]["title"], "why": said[k]["why"],
               "action": said[k]["do"]}
              for k, v in sorted((snap.get("issues") or {}).items(),
                                 key=lambda kv: kv[1].get("first_seen") or "")]
    ok = (not issues
          and not any(f["stale"] or not f["ok"] for f in feeds.values()))
    return {"ok": ok, "generated_at": _iso(now), "feeds": feeds,
            "issues": issues}


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def _when(ts: str) -> str:
    dt = _parse(ts)
    return dt.strftime("%b %d %H:%M UTC") if dt else "never"


# A feed whose last run failed is only worth an alert once it has gone this
# long without a success: the 20-minute jobs hit the odd busy lock or Graph
# timeout and recover on the next run.
FAILING_GRACE_HOURS = 3


# Feeds whose job raises its own issue for the same failure; the generic
# stale/failing alert would only say it again (the 2026-11-13 digest listed
# one Microsoft 503 three times).
_OWN_ISSUE_FEEDS = {
    "graph-renew": "graph-subscriptions:renew",
    "graph-subscriptions": "graph-subscriptions:renew",
}


def _has_issue(view: dict, prefix: str) -> bool:
    issues = view.get("issues")
    if issues is None:
        try:
            issues = feed_health.snapshot().get("issues") or {}
        except Exception:  # noqa: BLE001
            return False
    keys = issues.keys() if isinstance(issues, dict) else [
        (i or {}).get("key", "") for i in issues]
    return any(str(k).startswith(prefix) for k in keys)


def _check_feeds(view: dict, now: datetime | None = None) -> None:
    now = now or _utcnow()
    required = _required_feeds(now)
    stale_keep, fail_keep = set(), set()
    for name, f in view["feeds"].items():
        label = FRIENDLY.get(name, "Feed '%s'" % name)
        if name == "watchdog":
            # It is running right now. If it STOPS, nothing here can say so:
            # the page banner (feeds view) and the off-box task do.
            continue
        if name in _OWN_ISSUE_FEEDS and _has_issue(view, _OWN_ISSUE_FEEDS[name]):
            continue   # the job already raised its own, more specific issue
        if f["stale"]:
            key = "feed-stale:" + name
            stale_keep.add(key)
            limit = f.get("max_age_hours")
            feed_health.raise_issue(
                key,
                "%s has not %s (expected at least every %s hours)."
                % (label,
                   ("completed since " + _when(f["last_ok"])) if f["last_ok"]
                   else "completed successfully yet",
                   ("%g" % limit) if limit else "few"),
                "error" if name in required or name == "scheduler" else "warn")
        elif not f["ok"]:
            last_ok = _parse(f["last_ok"])
            if last_ok is not None and (
                    now - last_ok) < timedelta(hours=FAILING_GRACE_HOURS):
                continue
            key = "feed-failing:" + name
            fail_keep.add(key)
            feed_health.raise_issue(
                key, "%s ran %s but did not succeed%s."
                % (label, _when(f["last_attempt"]),
                   (": " + f["detail"][:160]) if f["detail"] else ""), "warn")
    feed_health.clear_issues_with_prefix("feed-stale:", stale_keep)
    feed_health.clear_issues_with_prefix("feed-failing:", fail_keep)


def _check_unparsed(now: datetime) -> None:
    keep = set()
    already = [k for k in feed_health.snapshot()["issues"]
               if k.startswith(("po-parse:", "report-held:", "fetch-failed:"))]
    for e in it.load_unparsed_reports() or []:
        recv = _parse(e.get("received") or "")
        if recv is None or now - recv < timedelta(hours=UNPARSED_MAX_AGE_HOURS):
            continue
        if e.get("id") and any(str(e["id"]) in k for k in already):
            continue          # the scan already raised this very message
        # The scan's own key for this message (blueprints/email.py), so the two
        # keep ONE issue open instead of closing each other's and resetting
        # its age.
        key = ("unparsed:" + str(e["id"]) if e.get("id") else
               "unparsed:" + _hash(e.get("sender", "") + e.get("subject", "")))[:200]
        keep.add(key)
        feed_health.raise_issue(
            key, "A report email could not be read: \"%s\" from %s, received "
            "%s. Its count is not in the app."
            % (str(e.get("subject") or "(no subject)")[:80],
               e.get("sender") or "unknown sender", _when(e.get("received"))),
            "warn")
    feed_health.clear_issues_with_prefix("unparsed:", keep)


def _check_scan_po_failures() -> None:
    keep = set()
    rec = it.load_scan_health() or {}
    already = " ".join(
        str(v.get("message") or "") for k, v in feed_health.snapshot()["issues"].items()
        if k.startswith(("po-parse:", "po-failure:")))
    for err in (rec.get("po_failures") or [])[:15]:
        if str(err)[:150] in already:
            continue          # the scan raised it with the sender's name
        key = "scan-po-failure:" + _hash(err)
        keep.add(key)
        feed_health.raise_issue(
            key, "A purchase order email could not be read by the last scan: "
            "%s" % str(err)[:220], "error")
    feed_health.clear_issues_with_prefix("scan-po-failure:", keep)


def _check_warehouses(now: datetime, inv: dict) -> None:
    keep = set()
    visible = {k: v for k, v in inv.items() if not v.get("hidden")}
    rows = it.warehouse_freshness(now=datetime.now(), stale_days=WAREHOUSE_STALE_DAYS,
                                  inv=visible)
    for r in rows:
        # Only a warehouse that HAS reported and then stopped; one that has
        # never sent a count is a set-up question, not an alert.
        if not r.get("last_count_at") or not r.get("stale"):
            continue
        name = r.get("warehouse") or "Unassigned"
        key = "warehouse-stale:" + name
        keep.add(key)
        feed_health.raise_issue(
            key, "%s (%s) has not sent a count in %s days (last: %s)."
            % (name, r.get("distributor") or "?",
               int(r.get("days_since_count") or 0),
               str(r.get("last_count_at"))[:10]), "warn")
    feed_health.clear_issues_with_prefix("warehouse-stale:", keep)


def _check_disk() -> None:
    try:
        du = shutil.disk_usage(str(it.DATA_DIR))
    except OSError:
        return
    frac = du.free / du.total if du.total else 1.0
    if frac < DISK_MIN_FREE_FRACTION:
        feed_health.raise_issue(
            "disk-low", "The data disk is %d%% full (%d MB free)."
            % (round((1 - frac) * 100), du.free // 1048576), "error")
    else:
        feed_health.clear_issue("disk-low")


INVENTORY_DROP_FRACTION = 0.20
INVENTORY_DROP_MIN_QTY = 100.0     # below this a 20 % swing is ordinary
# The baseline is the high-water mark over the snapshots of the last this-
# many hours, not just the newest one: backups run at :20 and the watchdog
# at :40, so the newest snapshot usually already holds the loss.
INVENTORY_BASELINE_WINDOW_H = 24
# An open inventory-shrunk issue keeps its baseline (it does not clear just
# because newer snapshots shrank too) until the inventory recovers, a
# restore runs (a newer pre-restore snapshot), or this many days pass.
INVENTORY_SHRINK_HOLD_DAYS = 7


def _snap_counts(name: str, cache: dict) -> dict:
    """{"skus", "total_quantity"} of one snapshot's inventory.json, from its
    manifest (cached by snapshot name)."""
    if name in cache:
        return cache[name]
    from integrations import backups
    man = backups.read_manifest(name) or {}
    base = ((man.get("files") or {}).get("inventory.json")) or {}
    cache[name] = {"skus": base.get("skus"),
                   "total_quantity": base.get("total_quantity")}
    return cache[name]


def _inventory_baseline(rows: list, now: datetime, cache: dict) -> dict | None:
    """High-water SKU count and total cases over the hourly/daily snapshots of
    the last INVENTORY_BASELINE_WINDOW_H hours (the newest one older than
    that when there are none). pre-* snapshots are left out, and so is
    anything before the newest pre-* snapshot: that marks a deliberate
    change (a restore), after which the old level is no longer the norm.
    Returns {"skus", "qty", "skus_from", "qty_from", "since_pre"} or None."""
    def _ts(r):
        return _parse(r.get("ts") or "")
    pre = [t for t in (_ts(r) for r in rows
                       if str(r.get("label") or "").startswith("pre-")) if t]
    since_pre = max(pre) if pre else None
    usable = [r for r in rows
              if not str(r.get("label") or "").startswith("pre-") and _ts(r)
              and _ts(r) <= now
              and (since_pre is None or _ts(r) >= since_pre)]
    if not usable:
        return None
    lo = now - timedelta(hours=INVENTORY_BASELINE_WINDOW_H)
    window = [r for r in usable if _ts(r) >= lo] or [usable[0]]
    out = {"skus": None, "qty": None, "skus_from": "", "qty_from": "",
           "since_pre": since_pre.strftime("%Y-%m-%dT%H:%M:%SZ") if since_pre else ""}
    for r in window:
        c = _snap_counts(r["name"], cache)
        if isinstance(c.get("skus"), int) and (out["skus"] is None or c["skus"] > out["skus"]):
            out["skus"], out["skus_from"] = c["skus"], r["name"]
        q = c.get("total_quantity")
        if isinstance(q, (int, float)) and (out["qty"] is None or q > out["qty"]):
            out["qty"], out["qty_from"] = q, r["name"]
    for k in list(cache):                   # keep the cache to the window
        if k not in {r["name"] for r in window}:
            cache.pop(k, None)
    return out if out["skus"] is not None else None


def _check_inventory_vs_backup(inv: dict, inventory_missing: bool,
                               state: dict | None = None,
                               now: datetime | None = None) -> str:
    """Compare the live inventory with a baseline that predates a loss: the
    high-water mark of the recent backups' manifests (SKU count and total
    cases). Only an EXACTLY empty inventory used to alert; then only a drop
    against the NEWEST snapshot did -- which, taken 20 minutes before the
    check, usually already held the loss, and the issue cleared an hour
    later on its own."""
    now = now or _utcnow()
    state = {} if state is None else state
    rows = _snapshot_rows()
    if inventory_missing:
        if rows:
            feed_health.raise_issue(
                "inventory-missing",
                "The inventory file is missing, but %d backup snapshot(s) "
                "exist (newest %s). Restore from a backup."
                % (len(rows), rows[0]["name"]), "error")
            return "missing"
        feed_health.clear_issue("inventory-missing")
        return "missing, no backups"
    feed_health.clear_issue("inventory-missing")
    if not rows:
        feed_health.clear_issue("inventory-shrunk")
        state.pop("shrink_baseline", None)
        return "no backups"
    cache = state.get("manifest_cache")
    if not isinstance(cache, dict) or "by_name" not in cache:
        cache = {"by_name": {}}
    state["manifest_cache"] = cache
    base = _inventory_baseline(rows, now, cache["by_name"])
    held = state.get("shrink_baseline") if isinstance(
        state.get("shrink_baseline"), dict) else None
    if held:
        since = _parse(held.get("since") or "")
        restored = bool(base and base.get("since_pre") and since
                        and _parse(base["since_pre"]) and _parse(base["since_pre"]) > since)
        expired = since is None or now - since > timedelta(days=INVENTORY_SHRINK_HOLD_DAYS)
        if restored or expired:
            held = None
            state.pop("shrink_baseline", None)
    if base is None and not held:
        return "backup has no inventory counts"
    b_skus = (base or {}).get("skus")
    b_qty = (base or {}).get("qty")
    ref = (base or {}).get("skus_from") or ""
    if held:
        if not isinstance(b_skus, int) or held.get("skus", 0) > b_skus:
            b_skus, ref = held.get("skus"), held.get("name") or ref
        hq = held.get("qty")
        if isinstance(hq, (int, float)) and (not isinstance(b_qty, (int, float)) or hq > b_qty):
            b_qty = hq
    skus = len(inv)
    qty = round(sum(float((v or {}).get("quantity") or 0)
                    for v in inv.values() if isinstance(v, dict)), 2)
    problems = []
    if isinstance(b_skus, int) and b_skus > 0 \
            and skus < b_skus * (1 - INVENTORY_DROP_FRACTION):
        problems.append("%d SKUs now vs %d" % (skus, b_skus))
    if isinstance(b_qty, (int, float)) and b_qty >= INVENTORY_DROP_MIN_QTY \
            and qty < b_qty * (1 - INVENTORY_DROP_FRACTION):
        problems.append("%g cases on hand now vs %g" % (qty, b_qty))
    if problems:
        if not held:
            state["shrink_baseline"] = {"skus": b_skus, "qty": b_qty,
                                        "name": ref, "since": _iso(now)}
        feed_health.raise_issue(
            "inventory-shrunk",
            "The inventory shrank sharply against the backups of the last "
            "%d hours (%s): %s. If nobody did this on purpose, restore from "
            "that backup." % (INVENTORY_BASELINE_WINDOW_H, ref,
                              "; ".join(problems)), "error")
    else:
        state.pop("shrink_baseline", None)
        feed_health.clear_issue("inventory-shrunk")
    return "; ".join(problems) or "ok"


def books_check(inv: dict | None = None, usage: list | None = None) -> list:
    """Per SKU: last count + receipts since - burns/moves since == on-hand.

    Uses the SAME two helpers the count ingest uses to set on-hand
    (sync_inventory._receipts_after_count / _movement_after_count), so this
    is the app's own formula re-run, not a second opinion. Returns the
    mismatches, largest first: [{key, name, expected, quantity, gap}]."""
    from sync_inventory import _movement_after_count, _receipts_after_count
    inv = it.load_inventory() if inv is None else inv
    usage = it.load_usage() if usage is None else usage
    by_key: dict = {}
    for row in usage:
        by_key.setdefault(row.get("item_key") or "", []).append(row)
    out = []
    for key, item in inv.items():
        count_at = item.get("last_count_at") or ""
        counted = item.get("last_count_qty")
        if not count_at or counted is None:
            continue
        rows = by_key.get(key, [])
        try:
            expected = (float(counted)
                        + _receipts_after_count(rows, key, count_at)
                        - _movement_after_count(rows, key, count_at))
            qty = float(item.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        gap = qty - expected
        if abs(gap) > BOOKS_TOLERANCE_CS:
            out.append({"key": key, "name": item.get("name") or key,
                        "warehouse": item.get("warehouse") or "",
                        "expected": round(expected, 2),
                        "quantity": round(qty, 2), "gap": round(gap, 2)})
    out.sort(key=lambda r: abs(r["gap"]), reverse=True)
    return out


def _check_books(now: datetime, inv: dict, usage: list) -> int:
    rows = books_check(inv, usage)
    keep = set()
    for r in rows[:BOOKS_MAX_ISSUES]:
        key = "books:" + r["key"]
        keep.add(key)
        feed_health.raise_issue(
            key, "%s shows %g cs on hand, but its last count plus deliveries "
            "minus usage since comes to %g cs (%+g)."
            % (r["name"], r["quantity"], r["expected"], r["gap"]), "warn")
    feed_health.clear_issues_with_prefix("books:", keep)
    # Yesterday's burn rows exist at all (the burn job ran for that day).
    yday = (now - timedelta(days=1)).date().isoformat()
    burning = any(float(v.get("weekly_usage") or 0) > 0
                  and float(v.get("quantity") or 0) > 0 for v in inv.values())
    have = any(e.get("source") == "forecast-daily" and not e.get("reversed")
               and (e.get("forecast_date") or e.get("timestamp") or "")[:10] == yday
               for e in usage)
    if burning and not have:
        feed_health.raise_issue(
            "burn-missing", "No daily usage was taken off stock for %s." % yday,
            "warn")
    else:
        feed_health.clear_issue("burn-missing")
    return len(rows)


def _run_hooks(summary: dict) -> None:
    for mod_name in ("integrations.ingest_health", "integrations.po_health"):
        try:
            mod = __import__(mod_name, fromlist=["run_checks"])
        except ImportError:
            summary["hooks"][mod_name] = "not installed"
            continue
        try:
            mod.run_checks()
            summary["hooks"][mod_name] = "ok"
        except Exception as exc:  # noqa: BLE001
            summary["hooks"][mod_name] = "failed: %s" % type(exc).__name__
            print("[watchdog] %s.run_checks failed: %s: %s"
                  % (mod_name, type(exc).__name__, exc), file=sys.stderr)


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def alerts_enabled() -> bool:
    return (os.environ.get("ALERTS_ENABLED", "on").strip().lower()
            not in {"off", "0", "false", "no"})


def _recipients() -> list:
    raw = os.environ.get("ALERT_EMAIL_TO") or "jd@hhbagels.com"
    return [a.strip() for a in raw.split(",") if a.strip()]


def _send_email(subject: str, body: str, html: str = "") -> tuple:
    """(sent, detail). Goes through the SAME view function as
    POST /api/email/send (blueprints.email.api_email_send), so its recipient
    allowlist and pinned sender apply here too; called in a nested request
    context rather than over HTTP, so it needs no token."""
    try:
        from flask import current_app
        try:
            flask_app = current_app._get_current_object()
        except RuntimeError:
            import app as _app_mod
            flask_app = _app_mod.app
        from blueprints.email import api_email_send
        payload = {"to": _recipients(), "subject": subject, "body": body}
        if html:
            from integrations.alert_email import logo_attachment
            payload.update(html=html, inline_images=logo_attachment())
        with flask_app.test_request_context("/api/email/send", method="POST",
                                            json=payload):
            resp = flask_app.make_response(api_email_send())
            data = resp.get_json(silent=True) or {}
        if data.get("ok") and data.get("sent"):
            return True, "sent to %s" % ", ".join(payload["to"])
        return False, str(data.get("error") or "send failed")[:300]
    except Exception as exc:  # noqa: BLE001
        # Full text to the log only: this detail is returned by
        # POST /api/watchdog/run (CodeQL py/stack-trace-exposure).
        print("[watchdog] send failed: %s: %s" % (type(exc).__name__, exc),
              file=sys.stderr)
        return False, "%s (see server log)" % type(exc).__name__


def _state_path():
    return it.DATA_DIR / "watchdog_state.json"


def _load_state() -> dict:
    try:
        st = it._read_json(_state_path(), {})
    except Exception:  # noqa: BLE001
        st = {}
    if not isinstance(st, dict):
        st = {}
    st.setdefault("notified", {})
    return st


def _week_stats(snap: dict, now: datetime) -> dict:
    """Alerts cleared in the last 7 days, and new ones this week against the
    week before (left out until the log is two weeks deep). Counted by group,
    so one problem that flapped is one."""
    from integrations import alert_text
    log = [r for r in snap.get("resolved") or [] if isinstance(r, dict)]

    def _groups(rows, field, lo, hi):
        return len({alert_text.describe(r.get("key") or "", r, now)["group"]
                    for r in rows
                    if (_parse(r.get(field) or "") or lo) > lo
                    and (_parse(r.get(field) or "") or lo) <= hi})
    wk = timedelta(days=7)
    out = {"cleared_7d": _groups(log, "closed_at", now - wk, now)}
    closed = [t for t in (_parse(r.get("closed_at") or "") for r in log) if t]
    if closed and min(closed) <= now - 2 * wk:
        rows = log + [dict(v, key=k) for k, v in (snap.get("issues") or {}).items()]
        out["new_7d"] = _groups(rows, "first_seen", now - wk, now)
        out["prev_7d"] = _groups(rows, "first_seen", now - 2 * wk, now - wk)
    return out


def _notify(now: datetime, digest: bool, send: bool, summary: dict) -> bool:
    """Email JD what HE has to do. Returns False when a send failed.

    integrations/alert_text sorts every open issue into now / soon / tracker:
      * a new "now" item is emailed on the next hourly run;
      * the morning email goes out when something for JD is new or due a
        reminder: daily for a "now" item's first REMIND_DAYS days, otherwise
        every REMIND_DAYS days;
      * "tracker" items never cause an email. They are one line at the bottom
        of one, and become "soon" if they have not cleared in 3 days.
    """
    from integrations import alert_email, alert_text
    state = _load_state()
    cutoff = now - timedelta(hours=RENOTIFY_HOURS)
    state["notified"] = {k: v for k, v in state["notified"].items()
                         if (_parse(v) or now) >= cutoff - timedelta(days=7)}
    snap = feed_health.snapshot()
    issues = snap.get("issues") or {}
    items = alert_text.build(issues, now)
    you = [d for d in items if d["tier"] != alert_text.TRACKER]
    handled = [d for d in items if d["tier"] == alert_text.TRACKER]
    urgent = [d for d in you if d["tier"] == alert_text.NOW]
    never = datetime.min.replace(tzinfo=timezone.utc)

    def _told(d):
        return _parse(state["notified"].get(d["group"]) or "") or never
    # A problem that clears and comes back is "new" again to feed_health;
    # this keeps it to one email per problem per 24 h.
    fresh = [d for d in urgent if _told(d) < cutoff
             and any(not issues[k].get("notified_at") for k in d["keys"])]
    today = now.date().isoformat()
    digest_due = bool(digest and state.get("last_digest") != today)
    # Half a day of slack: the morning run drifts by minutes from day to day.
    remind = now - timedelta(days=REMIND_DAYS) + timedelta(hours=12)
    daily = now - timedelta(hours=12)
    want_digest = digest_due and any(
        _told(d) < (daily if d["tier"] == alert_text.NOW
                    and d["days_open"] <= REMIND_DAYS else remind) for d in you)
    summary["new_issues"] = len(fresh)
    summary["open_issues"] = len(issues)
    summary["for_you"], summary["handled"] = len(you), len(handled)
    if digest_due and not want_digest:
        # Nothing for JD this morning: the digest is done for today.
        state["last_digest"] = today
        _save_state(state)
    if not (fresh or want_digest):
        return True
    if not send or not alerts_enabled():
        summary["email"] = "not sent (alerts off)" if send else "not sent (send=false)"
        return True
    listed = you if want_digest else fresh
    stats = _week_stats(snap, now)
    quiet = handled if want_digest else []
    ok, detail = _send_email(
        alert_email.subject(listed),
        alert_email.text(listed, quiet, stats, _app_url()),
        alert_email.html(listed, quiet, stats, _app_url()))
    summary["email"] = detail
    if not ok:
        return False
    feed_health.mark_notified([k for d in listed for k in d["keys"]])
    stamp = _iso(now)
    for d in listed:
        state["notified"][d["group"]] = stamp
    if want_digest:
        state["last_digest"] = today
    _save_state(state)
    return True


def _save_state(state: dict) -> None:
    try:
        it._write_json(_state_path(), state)
    except Exception as exc:  # noqa: BLE001
        print("[watchdog] could not save state: %s" % type(exc).__name__,
              file=sys.stderr)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_RUN_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _run_lock():
    """Non-blocking: yields True when this call may run, False when another
    run (any thread, any gunicorn worker) is in progress. Two overlapping
    runs (the hourly job plus a manual "run now") both saw the same issues
    as un-notified and sent the same email twice, and raced on
    watchdog_state.json."""
    if not _RUN_THREAD_LOCK.acquire(blocking=False):
        yield False
        return
    fh = None
    try:
        try:
            import fcntl
        except ImportError:                 # Windows desktop: one process
            fcntl = None
        if fcntl is not None:
            try:
                it.DATA_DIR.mkdir(exist_ok=True)
                fh = open(it.DATA_DIR / ".watchdog.lock", "w")
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if fh is not None:
                    fh.close()
                    fh = None
                yield False
                return
        yield True
    finally:
        if fh is not None:
            fh.close()                      # releases the flock
        _RUN_THREAD_LOCK.release()


def run(now: datetime | None = None, *, books: bool | None = None,
        digest: bool | None = None, send: bool = True) -> dict:
    """One watchdog pass. `books` / `digest` default to "not done yet today
    and it is at least 07:00 / 13:00 UTC" -- they used to need a run inside
    that exact UTC hour, so one missed hourly run skipped the day's check.
    Never raises. Returns {"ok": True, "skipped": "already running"} while
    another run is in progress."""
    with _run_lock() as held:
        if not held:
            return {"ok": True, "skipped": "already running",
                    "at": _iso(now or _utcnow())}
        return _run_locked(now, books=books, digest=digest, send=send)


def _run_locked(now, *, books, digest, send) -> dict:
    now = now or _utcnow()
    state = _load_state()
    today = now.date().isoformat()
    auto_books = books is None
    if books is None:
        books = now.hour >= BOOKS_HOUR_UTC and state.get("last_books") != today
    books = bool(books)
    if digest is None:
        digest = now.hour >= DIGEST_HOUR_UTC
    digest = bool(digest)
    summary = {"ok": True, "at": _iso(now), "hooks": {}, "checks": {},
               "books_checked": books, "digest": digest}
    problems = []

    def _step(name, fn):
        try:
            res = fn()
            summary["checks"][name] = "ok" if res is None else res
        except Exception as exc:  # noqa: BLE001
            summary["checks"][name] = "failed: %s" % type(exc).__name__
            problems.append(name)
            print("[watchdog] %s failed: %s: %s"
                  % (name, type(exc).__name__, exc), file=sys.stderr)

    inv = {}
    inventory_missing = not it.INVENTORY_FILE.exists()
    try:
        inv = it.load_inventory()
        feed_health.clear_issue("inventory-unreadable")
    except Exception as exc:  # noqa: BLE001
        problems.append("inventory")
        feed_health.raise_issue(
            "inventory-unreadable",
            "The inventory file could not be read (%s). Restore from a backup."
            % type(exc).__name__, "error")
    if inv == {} and "inventory" not in problems and it.INVENTORY_FILE.exists():
        feed_health.raise_issue(
            "inventory-empty", "The inventory is empty: 0 SKUs on file.", "error")
    else:
        feed_health.clear_issue("inventory-empty")
    if "inventory" not in problems:
        _step("inventory_vs_backup", lambda: _check_inventory_vs_backup(
            inv, inventory_missing, state, now))

    _step("unparsed", lambda: _check_unparsed(now))
    _step("scan_po_failures", _check_scan_po_failures)
    _step("warehouses", lambda: _check_warehouses(now, inv))
    _step("disk", _check_disk)
    _run_hooks(summary)
    if books:
        def _books():
            return "%d mismatch(es)" % _check_books(now, inv, it.load_usage())
        _step("books", _books)
        if auto_books and "books" not in problems:
            state["last_books"] = today
    if state.get("manifest_cache") or state.get("last_books") == today \
            or "shrink_baseline" in state or "shrink_baseline" in _load_state():
        # Fresh read: _notify() loads and saves the state on its own.
        cur = _load_state()
        for k in ("manifest_cache", "last_books", "shrink_baseline"):
            if k in state:
                cur[k] = state[k]
            elif k == "shrink_baseline":
                cur.pop(k, None)
        _save_state(cur)
    # Feeds last, with this run counted: the watchdog is alive if it got here.
    feed_health.record("watchdog", True, "checks running")
    _step("feeds", lambda: _check_feeds(feeds_view(now), now))

    sent_ok = True
    try:
        sent_ok = _notify(now, digest, send, summary)
    except Exception as exc:  # noqa: BLE001
        sent_ok = False
        summary["email"] = "failed: %s" % type(exc).__name__
        print("[watchdog] notify failed: %s: %s" % (type(exc).__name__, exc),
              file=sys.stderr)
    summary["ok"] = sent_ok and not problems
    detail = ("alert email could not be sent: %s" % summary.get("email")
              if not sent_ok else
              "check(s) failed: %s" % ", ".join(problems) if problems else
              "%d open issue(s)" % summary.get("open_issues", 0))
    feed_health.record("watchdog", summary["ok"], detail)
    view = feeds_view(now)
    summary["stale_feeds"] = sorted(n for n, f in view["feeds"].items() if f["stale"])
    summary["issues"] = [i["key"] for i in view["issues"]]
    return summary
