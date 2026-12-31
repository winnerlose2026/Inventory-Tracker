"""In-process scheduler: the jobs that run INSIDE the web service.

Each job POSTs to one of this service's own endpoints on localhost with the
X-Inventory-Token header (they began as thin Render cron scripts that did the
same from outside). All times UTC.

  job                     when                      endpoint
  forecast-burn           05:05 daily               POST /api/forecast/decrement-daily
                                                    (today, plus any of the last 7
                                                    days, per warehouse with no
                                                    burn rows for that day)
  graph-renew             09:00 and 21:00           POST /api/graph/subscriptions/renew
                          + hourly :35 while a renew failure is open
  production-scan         23:30 daily               POST /api/production/scan
  delivery-sync           every 10 min (:07..:57), 10:00-03:59  POST /api/pos/delivery/sync-threads
  toast-nightly           08:15 daily               POST /api/toast/nightly-pull
  history                 07:10 daily               POST /api/history/build
  backup                  hourly at :20             POST /api/admin/backup/run
  watchdog                hourly at :40             POST /api/watchdog/run
  low-stock-alert         Tuesdays 19:05            POST /api/planning/low-stock-alert/run
  scheduler (heartbeat)   every 5 minutes           (writes feed health directly)
  catch-up                once, ~90 s after start   re-runs a job whose last
                                                    success predates its most
                                                    recent scheduled fire time

Every run is recorded in core.feed_health under the job's name (ok / detail),
so "it stopped" and "it runs but fails" both reach /api/feeds/health and the
watchdog instead of only stderr.

The heavy 6-hour mailbox scan (scripts/cowork_graph_scan.py) intentionally
stays its own cron: it does outbound Microsoft Graph fetches and pypdf parsing
that we do not want to run inside the web dyno.

Safety
------
* Runs in its own process, `python scheduler.py --serve` (run_forever),
  started by the gunicorn arbiter's when_ready hook, restarted from pre_fork
  and from a supervisor thread in each web worker if it dies (see
  gunicorn.conf.py). It holds an flock (core/sched_lock.py) for its life, so
  a second copy exits at once; and serve() restarts its loop with backoff on
  any exception. The arbiter never forks with scheduler threads live.
* Every target endpoint is idempotent (forecast is idempotent per SKU + UTC
  date; renew is safe to call repeatedly), so even a duplicate fire -- e.g. if
  the service is ever scaled to more than one instance -- is harmless.
* Calls stay on localhost (never leaves the container) unless SELF_BASE_URL is
  set explicitly.
* Disable entirely with INPROCESS_SCHEDULER=off.
"""
from __future__ import annotations

import logging
import os
import sys
import urllib.error
import urllib.request

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

# gunicorn configures its own loggers but not arbitrary ones, so a bare logger
# defaults to WARNING and drops our INFO lines (the "started" confirmation and
# each run's POST result). Attach a stderr handler at INFO once and don't
# propagate, so the scheduler's activity is visible in Render logs without
# double-printing under the root/gunicorn loggers.
log = logging.getLogger("inproc-scheduler")
if not any(isinstance(h, logging.StreamHandler) for h in log.handlers):
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(
        logging.Formatter("[%(asctime)s] [inproc-scheduler] [%(levelname)s] %(message)s")
    )
    log.addHandler(_handler)
log.setLevel(logging.INFO)
log.propagate = False

# APScheduler 3.x requires a pytz timezone (its 3.x internals reject a plain
# zoneinfo tzinfo with "Only timezones from the pytz library are supported").
UTC = pytz.utc

_scheduler: BackgroundScheduler | None = None
_started_at = None     # UTC datetime start_scheduler() last started one


def _self_base_url() -> str:
    """Base URL of this very service. Prefer localhost so the scheduled call
    never leaves the container; allow an explicit override for unusual setups."""
    explicit = (os.environ.get("SELF_BASE_URL") or "").rstrip("/")
    if explicit:
        return explicit
    return f"http://127.0.0.1:{os.environ.get('PORT', '10000')}"


def _record(feed: str | None, ok: bool, detail: str) -> None:
    """Note a job run in the shared feed-health record. Never raises."""
    if not feed:
        return
    try:
        from core import feed_health
        feed_health.record(feed, ok, detail)
    except Exception as exc:  # noqa: BLE001
        log.error("could not record feed %s: %s", feed, type(exc).__name__)


def _issue(key: str, message: str | None, severity: str = "error") -> None:
    """Open (message given) or clear (None) an issue. Never raises."""
    try:
        from core import feed_health
        if message is None:
            feed_health.clear_issue(key)
        else:
            feed_health.raise_issue(key, message, severity)
    except Exception as exc:  # noqa: BLE001
        log.error("could not update issue %s: %s", key, type(exc).__name__)


def _request(method: str, path: str, timeout: int = 120,
             payload: dict | None = None, feed: str | None = None,
             optional: bool = False):
    """Call one of our own endpoints with the INVENTORY_API_TOKEN. Returns
    (status, parsed JSON or None); status is 0 when the call never happened.
    Records the outcome under `feed`. Never raises -- a failure is logged and
    recorded, and the next scheduled run tries again.

    optional=True: a 404/405 means the endpoint is not deployed yet; that is
    logged at INFO and recorded nowhere."""
    import json as _json
    token = (os.environ.get("INVENTORY_API_TOKEN") or "").strip()
    if not token:
        # Used to be a silent skip: every job quietly did nothing.
        log.error("cannot run %s - INVENTORY_API_TOKEN is not set", path)
        _record(feed, False, "INVENTORY_API_TOKEN is not set")
        _issue("scheduler-no-token",
               "Scheduled jobs cannot run: INVENTORY_API_TOKEN is not set on "
               "the web service.")
        return 0, None
    url = f"{_self_base_url()}{path}"
    data = None
    headers = {"X-Inventory-Token": token}
    if method != "GET":
        data = _json.dumps(payload or {}).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    status, text = 0, ""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            text = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            text = ""
    except Exception as exc:  # noqa: BLE001 - log and let the next run retry
        log.error("%s failed: %s: %s", path, type(exc).__name__, exc)
        _record(feed, False, f"{type(exc).__name__}: {exc}"[:300])
        return 0, None
    parsed = None
    try:
        parsed = _json.loads(text) if text else None
    except ValueError:
        parsed = None
    if optional and status in (404, 405):
        log.info("%s -> HTTP %s (not deployed yet)", path, status)
        return status, parsed
    ok = 200 <= status < 300 and not (
        isinstance(parsed, dict) and parsed.get("ok") is False)
    if ok:
        log.info("%s -> HTTP %s %s", path, status, text[:500])
    else:
        log.error("%s -> HTTP %s: %s", path, status, text[:500])
    detail = f"HTTP {status}"
    if isinstance(parsed, dict) and parsed.get("error"):
        detail += f": {str(parsed.get('error'))[:200]}"
    _record(feed, ok, detail)
    return status, parsed


def _post(path: str, timeout: int = 120, payload: dict | None = None,
          feed: str | None = None, optional: bool = False):
    """POST a JSON body to one of our own endpoints. See _request."""
    return _request("POST", path, timeout, payload, feed, optional)


def _backfill_days() -> int:
    try:
        return max(0, min(14, int(os.environ.get("FORECAST_BACKFILL_DAYS", "7"))))
    except (TypeError, ValueError):
        return 7


def _run_forecast_decrement() -> None:
    """Take today's usage off stock, and fill any of the last 7 UTC days the
    burn never ran for (service down at 05:05, a failed run).

    Decided per warehouse (asked with a dry run first): a past day is filled
    for a warehouse that has NO burn rows for that day -- one warehouse
    burned by hand no longer stops the rest from being filled -- and whose
    SKUs have not been counted on or after that day: a count is the truth
    as of its own date, so burning a day the count already covers would take
    the cases off twice.
    """
    from datetime import datetime, timedelta, timezone
    path = "/api/forecast/decrement-daily"
    if not (os.environ.get("INVENTORY_API_TOKEN") or "").strip():
        _post(path, feed="forecast-burn")      # records the failure + issue
        return
    today = datetime.now(timezone.utc).date()
    filled, notes = [], []
    days = _backfill_days()
    inv = None
    for back in range(days, 0, -1):
        day = (today - timedelta(days=back)).isoformat()
        status, res = _post(path, payload={"date": day, "dry_run": True})
        if not (200 <= status < 300) or not isinstance(res, dict):
            notes.append(f"{day}: could not check")
            continue
        applied = res.get("applied") or []
        if not applied:
            continue                       # burned already, or nothing to burn
        if inv is None:
            _st, inv = _request("GET", "/api/inventory")
            if not isinstance(inv, list):
                notes.append("backfill skipped: inventory unreadable")
                break
        name_wh = {(i.get("name") or ""): (i.get("warehouse") or "")
                   for i in inv if isinstance(i, dict)}
        skipped = res.get("skipped_existing") or []
        if any(n not in name_wh for n in skipped):
            # A burn row we cannot place: leave the whole day alone.
            notes.append(f"{day}: partly burned, warehouse unknown")
            continue
        burned_whs = {name_wh[n] for n in skipped}
        by_wh: dict = {}
        for item in inv:
            if float(item.get("weekly_usage") or 0) <= 0:
                continue
            wh = item.get("warehouse") or ""
            counted_since = (item.get("last_count_at") or "")[:10] >= day
            by_wh[wh] = by_wh.get(wh, False) or counted_since
        # Warehouses the dry run would burn (every usage warehouse when the
        # endpoint does not say).
        would = ({a.get("warehouse") or "" for a in applied}
                 if all("warehouse" in a for a in applied) else set(by_wh))
        done = 0
        for wh, counted_since in sorted(by_wh.items()):
            if not wh or counted_since or wh in burned_whs or wh not in would:
                continue
            st2, r2 = _post(path, payload={"date": day, "warehouse_prefix": wh})
            if 200 <= st2 < 300 and isinstance(r2, dict):
                done += len(r2.get("applied") or [])
        if done:
            filled.append(f"{day} ({done} SKUs)")
    status, res = _post(path)
    ok = 200 <= status < 300 and isinstance(res, dict) and res.get("ok") is not False
    detail = (f"today: {len(res.get('applied') or [])} burned, "
              f"{len(res.get('skipped_existing') or [])} already done"
              if ok else f"HTTP {status}")
    if filled:
        detail += "; filled missed day(s): " + ", ".join(filled)
    if notes:
        detail += "; " + "; ".join(notes)
    if status:                              # 0 = no token; already recorded
        _record("forecast-burn", ok, detail[:480])


def _run_graph_renew() -> None:
    _post("/api/graph/subscriptions/renew", feed="graph-renew")


def _run_graph_renew_retry() -> None:
    """Hourly at :35, but only while a renew failure is open: a Microsoft
    503 at 09:00 used to wait twelve hours for the 21:00 run (2026-11-13)."""
    try:
        from integrations.graph_subscriptions import renew_failure_pending
        if not renew_failure_pending():
            return
    except Exception:  # noqa: BLE001
        return
    _post("/api/graph/subscriptions/renew", feed="graph-renew")


def _run_production_scan() -> None:
    """Ingest Daily Production sheets from the mailbox.

    Nothing scheduled this before, so /api/production/scan only ran when
    someone remembered to call it by hand -- the last time was 2026-06-22 and
    the tab silently sat ten weeks behind.

    The 14-day lookback is deliberate overlap, not thoroughness for its own
    sake: ingestion is idempotent on source_message_id, so a run that fails
    or a day the service is down heals itself on the next run instead of
    leaving a permanent hole. The timeout is generous because each sheet
    costs a Graph attachment fetch plus a pypdf parse.
    """
    _post("/api/production/scan", timeout=600,
          payload={"lookback_days": 14, "max_messages": 200},
          feed="production-scan")


def _run_delivery_sync() -> None:
    """Re-read the Lineage "Quote and Schedule" threads so a delivery
    confirmation reaches the Pending POs tab (and on-hand) within ~10 minutes
    of landing, instead of at the cloud task's next 9:22 / 3:22 run. The sync
    only reads mail and applies plain confirmations -- it never sends a
    follow-up (that stays with the task's send-followups call). 60-day
    lookback so no open thread drops out of the cache between task runs."""
    _post("/api/pos/delivery/sync-threads", timeout=170,
          payload={"lookback_days": 60}, feed="delivery-sync")


def _run_toast_nightly() -> None:
    """Pull yesterday's Toast sales. The endpoint ships separately: until it
    exists the 404 is logged at INFO and nothing is recorded."""
    _post("/api/toast/nightly-pull", timeout=600, feed="toast-nightly",
          optional=True)


def _run_history_build() -> None:
    """Add yesterday to the long-run history (integrations/history_store.py)."""
    # The endpoint records feed "history" itself; this notes a run that never
    # got there.
    status, _res = _post("/api/history/build", timeout=300)
    if status not in (200, 500):
        _record("history", False,
                f"HTTP {status}" if status else "history endpoint not reached")


def _run_backup() -> None:
    """Hourly snapshot of every data file (integrations/backups.py)."""
    # The endpoint records feed "backup" itself (with the snapshot's name);
    # only a call that never produced an answer is recorded from here.
    status, res = _post("/api/admin/backup/run", timeout=300,
                        payload={"label": "hourly"})
    # The endpoint answers 200 / 500 / 507 with make_snapshot()'s {"ok": ...}
    # and has then recorded the feed. Anything else -- no connection at all
    # (status 0: service down, no token, timeout), a 401/403/404, a page
    # that is not JSON -- never reached it and used to be recorded nowhere.
    reached = (status in (200, 500, 507) and isinstance(res, dict)
               and "ok" in res)
    if not reached:
        _record("backup", False,
                f"HTTP {status}" if status else "backup endpoint not reached")


def _run_watchdog() -> None:
    """Hourly health check + alert email (integrations/watchdog.py). The
    watchdog records its own feed; this only notes a run that never got
    there."""
    status, _res = _post("/api/watchdog/run", timeout=300)
    if status == 409:
        return              # another run is in progress; it records the feed
    if not (200 <= status < 300):
        # status 0 = the call never connected (or no token); that used to be
        # recorded nowhere, so a watchdog that could not run looked fine
        # until its feed went stale.
        _record("watchdog", False,
                f"HTTP {status}" if status else "watchdog endpoint not reached")


def _run_low_stock_alert() -> None:
    """Weekly low-stock warning to the US Foods / Cheney reps
    (integrations/low_stock_alert.py). The module records its own feed; this
    only notes a run that never got there."""
    status, _res = _post("/api/planning/low-stock-alert/run", timeout=300)
    if not (200 <= status < 300):
        _record("low-stock-alert", False,
                f"HTTP {status}" if status else "low-stock-alert endpoint not reached")


def _heartbeat() -> None:
    """Every 5 minutes: prove the scheduler thread is alive (/readyz and the
    watchdog read feed "scheduler")."""
    n = len(_scheduler.get_jobs()) if _scheduler is not None else 0
    _record("scheduler", True, f"{n} job(s) scheduled")
    if (os.environ.get("INVENTORY_API_TOKEN") or "").strip():
        _issue("scheduler-no-token", None)


# feed -> (runner, its scheduled UTC fire times as (hour or None = every
#          hour, minute), run at start-up even if it has never run before?)
# Keep in step with the CronTriggers in start_scheduler().
_CATCH_UP = (
    ("backup", _run_backup, ((None, 20),), True),
    ("forecast-burn", _run_forecast_decrement, ((5, 5),), True),
    ("graph-renew", _run_graph_renew, ((9, 0), (21, 0)), False),
    ("production-scan", _run_production_scan, ((23, 30),), False),
    ("toast-nightly", _run_toast_nightly, ((8, 15),), False),
    ("history", _run_history_build, ((7, 10),), True),
    # Weekly: (weekday Mon=0, hour, minute). The module's once-per-ISO-week
    # marker stops a double send if the regular fire also ran.
    ("low-stock-alert", _run_low_stock_alert, ((1, 19, 5),), False),
)

# How long after start-up the catch-up pass runs (see start_scheduler).
CATCH_UP_DELAY_S = 90


def _last_fire(now, fires):
    """The most recent scheduled fire time at or before `now` (UTC). A fire is
    (hour or None, minute), or (weekday Mon=0, hour, minute) for weekly."""
    from datetime import timedelta
    best = None
    for fire in fires:
        if len(fire) == 3:
            wd, hour, minute = fire
            cand = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            cand -= timedelta(days=(cand.weekday() - wd) % 7)
            if cand > now:
                cand -= timedelta(days=7)
            if best is None or cand > best:
                best = cand
            continue
        hour, minute = fire
        if hour is None:
            cand = now.replace(minute=minute, second=0, microsecond=0)
            if cand > now:
                cand -= timedelta(hours=1)
        else:
            cand = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if cand > now:
                cand -= timedelta(days=1)
        if best is None or cand > best:
            best = cand
    return best


def _catch_up(now=None, started=None) -> list:
    """Run once shortly after start: APScheduler keeps its jobs in memory, so
    a run that fell while the service was down or deploying was simply lost.

    A job is due when its last success is older than its most recent
    scheduled fire time and that fire time fell before this scheduler
    started (a later one was this scheduler's own to run). It used to wait
    for a whole period (25 h for a daily job): a deploy over 05:05 skipped
    the day's burn whenever the previous burn was under 25 h old. Returns
    the feeds it ran."""
    from datetime import datetime, timedelta, timezone
    now = now or datetime.now(timezone.utc)
    started = started or _started_at or (now - timedelta(seconds=CATCH_UP_DELAY_S))
    try:
        from core import feed_health
        feeds = feed_health.snapshot().get("feeds") or {}
    except Exception as exc:  # noqa: BLE001
        log.error("catch-up: feed health unreadable: %s", type(exc).__name__)
        return []
    ran = []
    for feed, runner, fires, even_if_never in _CATCH_UP:
        last_ok = (feeds.get(feed) or {}).get("last_ok") or ""
        fire = _last_fire(now, fires)
        due = False
        if fire is not None and fire >= started:
            due = False                    # fell while we were up: ours
        elif not last_ok:
            due = even_if_never
        else:
            try:
                dt = datetime.fromisoformat(last_ok.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                due = fire is not None and dt < fire
            except ValueError:
                due = even_if_never
        if not due:
            continue
        log.info("catch-up: running %s (last ok: %s)", feed, last_ok or "never")
        try:
            runner()
        except Exception as exc:  # noqa: BLE001
            log.error("catch-up %s failed: %s: %s", feed,
                      type(exc).__name__, exc)
        ran.append(feed)
    return ran


def start_scheduler() -> BackgroundScheduler | None:
    """Start the background scheduler once. Idempotent within a process; a
    no-op when INPROCESS_SCHEDULER is turned off."""
    global _scheduler
    if (os.environ.get("INPROCESS_SCHEDULER", "on").strip().lower()
            in {"off", "0", "false", "no"}):
        log.info("in-process scheduler disabled via INPROCESS_SCHEDULER")
        return None
    if _scheduler is not None:
        return _scheduler

    global _started_at
    from datetime import datetime as _datetime
    _started_at = _datetime.now(UTC)
    sched = BackgroundScheduler(timezone=UTC)
    # Forecast decrement — was Render cron "5 5 * * *" (daily 05:05 UTC).
    sched.add_job(
        _run_forecast_decrement,
        CronTrigger(hour=5, minute=5, timezone=UTC),
        id="forecast-decrement-daily",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    # Graph subscription renew — was Render cron "0 9 * * *" (daily 09:00 UTC).
    sched.add_job(
        _run_graph_renew,
        CronTrigger(hour=9, minute=0, timezone=UTC),
        id="graph-subscriptions-renew",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    # Daily Production sheet ingest — 23:30 UTC (7:30pm ET), after the
    # production day's sheets have been sent.
    sched.add_job(
        _run_production_scan,
        CronTrigger(hour=23, minute=30, timezone=UTC),
        id="production-scan-daily",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    # Second renew attempt 12 hours later: mail subscriptions expire after
    # ~71 h, so one failed 09:00 run used to leave a single chance to save
    # them.
    sched.add_job(
        _run_graph_renew,
        CronTrigger(hour=21, minute=0, timezone=UTC),
        id="graph-subscriptions-renew-pm",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    # Renew retry -- hourly at :35, a no-op unless the last renew failed.
    sched.add_job(
        _run_graph_renew_retry,
        CronTrigger(minute=35, timezone=UTC),
        id="graph-subscriptions-renew-retry",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )
    # Lineage delivery confirmations — every 10 min, 6am-11pm ET (10-03 UTC).
    sched.add_job(
        _run_delivery_sync,
        CronTrigger(minute="7,17,27,37,47,57", hour="0-3,10-23", timezone=UTC),
        id="delivery-sync-20m",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )
    # Nightly Toast sales pull — 08:15 UTC.
    sched.add_job(
        _run_toast_nightly,
        CronTrigger(hour=8, minute=15, timezone=UTC),
        id="toast-nightly-pull",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    # History -- 07:10 UTC: past midnight in New York all year, after the burn.
    sched.add_job(
        _run_history_build,
        CronTrigger(hour=7, minute=10, timezone=UTC),
        id="history-nightly",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    # Hourly backup at :20 and watchdog at :40.
    sched.add_job(
        _run_backup,
        CronTrigger(minute=20, timezone=UTC),
        id="backup-hourly",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=900,
    )
    sched.add_job(
        _run_watchdog,
        CronTrigger(minute=40, timezone=UTC),
        id="watchdog-hourly",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=900,
    )
    # Low-stock rep warning -- Tuesdays 19:05 UTC (2:05pm ET in winter), after
    # Monday's inventory reports and the Mon/Tue chasers. Weekly while a SKU
    # stays under 6 weeks of supply; once per warehouse per ISO week.
    sched.add_job(
        _run_low_stock_alert,
        CronTrigger(day_of_week="tue", hour=19, minute=5, timezone=UTC),
        id="low-stock-alert-weekly",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3 * 3600,
    )
    # Heartbeat every 5 minutes.
    sched.add_job(
        _heartbeat,
        IntervalTrigger(minutes=5, timezone=UTC),
        id="scheduler-heartbeat",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=120,
    )
    # One catch-up pass ~90 s after start, once the workers are serving.
    from datetime import datetime, timedelta
    sched.add_job(
        _catch_up,
        DateTrigger(run_date=datetime.now(UTC)
                    + timedelta(seconds=CATCH_UP_DELAY_S), timezone=UTC),
        id="catch-up-once",
        max_instances=1,
        misfire_grace_time=600,
    )
    sched.start()
    _scheduler = sched
    try:
        _heartbeat()
    except Exception:  # noqa: BLE001 -- never let a health write stop start-up
        pass
    log.info(
        "in-process scheduler started: forecast-burn 05:05 UTC, "
        "graph-renew 09:00 + 21:00 UTC, production-scan 23:30 UTC, "
        "delivery-sync every 10 min 10:00-03:59 UTC, toast-nightly 08:15 UTC, "
        "history 07:10 UTC, "
        "backup hourly :20, watchdog hourly :40, heartbeat every 5 min, "
        "catch-up in 90 s (base=%s)",
        _self_base_url(),
    )
    return sched


# ---------------------------------------------------------------------------
# Dedicated scheduler process (started from gunicorn's arbiter)
# ---------------------------------------------------------------------------
SUPERVISE_EVERY_S = 15


def _scheduler_alive(sched) -> bool:
    try:
        return bool(sched is not None and sched.running)
    except Exception:  # noqa: BLE001
        return False


def run_forever(parent_pid: int | None = None, *, sleep=None,
                getppid=os.getppid, max_loops: int | None = None,
                parent_alive=None) -> int:
    """Supervision loop of the scheduler process.

    The scheduler used to run as threads inside gunicorn's arbiter, which
    then forked every web worker with those threads live -- a fork while a
    job thread holds a lock (logging, a file lock's bookkeeping) can leave
    the new worker deadlocked. Now the arbiter starts this as its own
    process (fork + exec, so the arbiter stays single-threaded), and this
    loop restarts the scheduler if it ever stops and exits when the arbiter
    is gone. ``parent_alive`` (default: our parent is still ``parent_pid``)
    lets a worker-started process follow the arbiter instead of the worker
    that spawned it. A failed restart is logged and retried on the next
    loop; it never ends the process. Returns the exit status."""
    import time as _time
    sleep = sleep or _time.sleep
    parent_pid = parent_pid or getppid()
    if parent_alive is None:
        def parent_alive():
            return getppid() == parent_pid
    global _scheduler
    sched = start_scheduler()
    if sched is None:
        return 0                               # INPROCESS_SCHEDULER=off
    loops = 0
    while max_loops is None or loops < max_loops:
        loops += 1
        sleep(SUPERVISE_EVERY_S)
        if not parent_alive():
            log.info("gunicorn arbiter %s is gone; scheduler process exiting",
                     parent_pid)
            try:
                sched.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
            return 0
        if not _scheduler_alive(sched):
            log.error("scheduler stopped running; starting it again")
            try:
                _record("scheduler", False, "scheduler stopped; restarted")
            except Exception:  # noqa: BLE001
                pass
            _scheduler = None
            try:
                sched = start_scheduler() or sched
            except Exception as exc:  # noqa: BLE001 -- retry next loop
                log.exception("scheduler restart failed: %s", exc)
                _scheduler = None
    return 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


SERVE_BACKOFF_START_S = 5
SERVE_BACKOFF_MAX_S = 300


def serve(parent_pid: int | None = None, *, sleep=None, getppid=os.getppid,
          max_restarts: int | None = None, run=None) -> int:
    """Entry point of ``python scheduler.py --serve [--parent-pid N]``.

    * Exactly once: takes the scheduler flock (core.sched_lock) for the life
      of the process; when another scheduler already holds it, exits 0 at
      once. Whoever starts us (arbiter when_ready / pre_fork, or a worker's
      supervisor thread) can never produce a second scheduler.
    * Self-supervising: any exception out of run_forever restarts it with
      exponential backoff (5 s doubling to 5 min) instead of ending the
      process.
    * ``parent_pid`` given explicitly (worker-started) means "the arbiter":
      we exit when that pid is gone rather than when our direct parent
      changes."""
    import time as _time
    from core import sched_lock
    sleep = sleep or _time.sleep
    run = run or run_forever
    fd = sched_lock.acquire(sched_lock.sched_lock_path())
    if fd is None:
        log.info("another scheduler process holds %s; exiting",
                 sched_lock.sched_lock_path())
        return 0
    sched_lock.write_pid()
    if parent_pid:
        arbiter = parent_pid

        def parent_alive():
            return _pid_alive(arbiter)
    else:
        parent_pid = getppid()
        parent_alive = None
    global _scheduler
    backoff = SERVE_BACKOFF_START_S
    restarts = 0
    try:
        while True:
            try:
                return run(parent_pid, sleep=sleep, getppid=getppid,
                           parent_alive=parent_alive)
            except Exception as exc:  # noqa: BLE001 -- keep the process up
                restarts += 1
                log.exception("scheduler loop crashed (%s); restarting in %ss",
                              exc, backoff)
                try:
                    _record("scheduler", False,
                            f"scheduler loop crashed: {exc}; restarting")
                except Exception:  # noqa: BLE001
                    pass
                old, _scheduler = _scheduler, None
                try:
                    if old is not None:
                        old.shutdown(wait=False)
                except Exception:  # noqa: BLE001
                    pass
                if max_restarts is not None and restarts > max_restarts:
                    return 1
                sleep(backoff)
                backoff = min(backoff * 2, SERVE_BACKOFF_MAX_S)
    finally:
        sched_lock.release(fd)


def _parse_parent_pid(argv) -> int | None:
    if "--parent-pid" in argv:
        try:
            return int(argv[argv.index("--parent-pid") + 1])
        except (IndexError, ValueError):
            return None
    return None


if __name__ == "__main__":
    if "--serve" in sys.argv[1:]:
        sys.exit(serve(_parse_parent_pid(sys.argv[1:])))
    print("usage: python scheduler.py --serve   (started by gunicorn.conf.py)",
          file=sys.stderr)
    sys.exit(2)
