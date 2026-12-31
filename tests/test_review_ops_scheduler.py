"""scheduler.py: catch-up by last scheduled fire time, per-warehouse
forecast backfill, backup/watchdog calls that never connect."""
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("apscheduler")

import scheduler  # noqa: E402
from core import feed_health  # noqa: E402
from test_scheduler_jobs import _ok_at, http  # noqa: E402,F401


def _feeds():
    return feed_health.snapshot()["feeds"]


def test_deploy_over_the_daily_fire_time_still_burns(monkeypatch):
    """Burn ran 05:06 yesterday; the service was down over today's 05:05 and
    came back at 05:30. The old 25-h rule saw a 24.4-h-old success and
    skipped the day."""
    ran = []
    monkeypatch.setattr(scheduler, "_CATCH_UP", tuple(
        (feed, (lambda f=feed: ran.append(f)), fires, even)
        for feed, _fn, fires, even in scheduler._CATCH_UP))
    monkeypatch.setattr(scheduler, "_started_at", None)
    day2 = datetime(2026, 11, 13, 5, 31, 30, tzinfo=timezone.utc)
    _ok_at("forecast-burn", datetime(2026, 11, 12, 5, 6, tzinfo=timezone.utc))
    _ok_at("backup", day2 - timedelta(minutes=5))
    _ok_at("history", day2 - timedelta(hours=20))
    assert scheduler._catch_up(day2) == ["forecast-burn"]


def test_fire_time_after_start_belongs_to_the_live_scheduler(monkeypatch):
    ran = []
    monkeypatch.setattr(scheduler, "_CATCH_UP", tuple(
        (feed, (lambda f=feed: ran.append(f)), fires, even)
        for feed, _fn, fires, even in scheduler._CATCH_UP))
    start = datetime(2026, 11, 13, 5, 4, tzinfo=timezone.utc)
    _ok_at("forecast-burn", datetime(2026, 11, 12, 5, 6, tzinfo=timezone.utc))
    _ok_at("backup", start)
    _ok_at("history", start)
    # the 05:05 job fired after start (it is running / ran itself)
    assert scheduler._catch_up(start + timedelta(seconds=90), started=start) == []


def test_last_fire_helper():
    now = datetime(2026, 11, 13, 9, 10, tzinfo=timezone.utc)
    assert scheduler._last_fire(now, ((None, 20),)) == now.replace(hour=8, minute=20)
    assert scheduler._last_fire(now, ((9, 0), (21, 0))) == now.replace(minute=0)
    assert scheduler._last_fire(now, ((23, 30),)) == datetime(
        2026, 11, 12, 23, 30, tzinfo=timezone.utc)


def test_backfill_fills_the_warehouse_that_was_not_burned(http):
    """Day D was burned by hand for Ocala only. The old rule saw a skipped
    SKU and left Alcoa's day D unburned for good."""
    calls, routes = http
    today = datetime.now(timezone.utc).date()
    missed = (today - timedelta(days=3)).isoformat()

    def burn(p):
        p = p or {}
        if p.get("dry_run"):
            if p["date"] == missed:
                return 200, {"ok": True,
                             "applied": [{"name": "B", "warehouse": "Alcoa, TN"}],
                             "skipped_existing": ["A"]}
            return 200, {"ok": True, "applied": [], "skipped_existing": ["A", "B"]}
        return 200, {"ok": True, "applied": [{"name": "B"}], "skipped_existing": []}
    routes["/api/forecast/decrement-daily"] = burn
    old = (today - timedelta(days=20)).isoformat()
    routes["/api/inventory"] = lambda p: (200, [
        {"name": "A", "warehouse": "Ocala, FL", "weekly_usage": 7, "last_count_at": old},
        {"name": "B", "warehouse": "Alcoa, TN", "weekly_usage": 7, "last_count_at": old},
    ])
    scheduler._run_forecast_decrement()
    real = [c[2] for c in calls if c[1] == "/api/forecast/decrement-daily"
            and not (c[2] or {}).get("dry_run")]
    assert real == [{"date": missed, "warehouse_prefix": "Alcoa, TN"}, {}]


def test_backfill_leaves_a_day_alone_when_a_burned_sku_is_unknown(http):
    calls, routes = http
    today = datetime.now(timezone.utc).date()
    missed = (today - timedelta(days=2)).isoformat()
    routes["/api/forecast/decrement-daily"] = lambda p: (
        (200, {"ok": True, "applied": [{"name": "B", "warehouse": "Alcoa, TN"}],
               "skipped_existing": ["Gone SKU"]})
        if (p or {}).get("dry_run") and p["date"] == missed else
        (200, {"ok": True, "applied": [], "skipped_existing": []}))
    routes["/api/inventory"] = lambda p: (200, [
        {"name": "B", "warehouse": "Alcoa, TN", "weekly_usage": 7}])
    scheduler._run_forecast_decrement()
    real = [c[2] for c in calls if c[1] == "/api/forecast/decrement-daily"
            and not (c[2] or {}).get("dry_run")]
    assert real == [{}]


def test_backup_and_watchdog_that_never_connect_are_recorded(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")

    def boom(req, timeout=0):
        raise ConnectionRefusedError("down")
    monkeypatch.setattr(scheduler.urllib.request, "urlopen", boom)
    scheduler._run_backup()
    scheduler._run_watchdog()
    f = _feeds()
    assert f["backup"]["ok"] is False and f["watchdog"]["ok"] is False
    assert "not reached" in f["backup"]["detail"]


def test_backup_auth_failure_is_recorded(http):
    calls, routes = http
    routes["/api/admin/backup/run"] = lambda p: (403, {"ok": False, "error": "admin only"})
    scheduler._run_backup()
    assert _feeds()["backup"]["ok"] is False
    # a real snapshot failure is recorded by the endpoint, not twice here
    routes["/api/admin/backup/run"] = lambda p: (200, {"ok": True, "name": "x"})
    scheduler._run_backup()
    assert "backup" in _feeds()


def test_watchdog_already_running_is_not_a_failure(http):
    calls, routes = http
    routes["/api/watchdog/run"] = lambda p: (409, {"skipped": "already running"})
    scheduler._run_watchdog()
    assert "watchdog" not in _feeds()
