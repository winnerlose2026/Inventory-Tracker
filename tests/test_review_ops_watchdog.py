"""watchdog: off-site copy required, inventory shrink vs backup, books /
digest on the first run after their hour, one run at a time."""
import threading
from datetime import datetime, timedelta, timezone

import inventory_tracker as it
from core import feed_health
from integrations import backups, watchdog
from test_watchdog import _all_green, _roomy_disk, sent  # noqa: F401  (fixtures)

NOW = datetime(2026, 11, 12, 15, 40, tzinfo=timezone.utc)


def _snapshot_at(dt, inv=None):
    """A real snapshot archive renamed to carry timestamp `dt`."""
    if inv is not None:
        it.save_inventory(inv)
    res = backups.make_snapshot("hourly", record_feed=False)
    assert res["ok"], res
    src = backups.backup_dir() / res["name"]
    dst = backups.backup_dir() / ("%s-hourly.tar.gz" % dt.strftime("%Y%m%dT%H%M%SZ"))
    src.rename(dst)
    return dst.name


def _inv(n, qty=50):
    return {f"k{i}": {"name": f"SKU {i}", "quantity": qty, "warehouse": "X"}
            for i in range(n)}


# --- #5 off-site --------------------------------------------------------

def test_offsite_never_reported_is_stale_once_backups_are_old_enough():
    _all_green()
    _snapshot_at(NOW - timedelta(hours=2), _inv(3))
    assert "backup-offsite" not in watchdog.feeds_view(NOW)["feeds"]
    _snapshot_at(NOW - timedelta(hours=31))
    f = watchdog.feeds_view(NOW)["feeds"]["backup-offsite"]
    assert f["stale"] is True and f["last_ok"] == ""


def test_offsite_ack_of_an_old_snapshot_is_stale():
    _all_green()
    rec = feed_health._load()
    ts = (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = (NOW - timedelta(hours=40)).strftime("%Y%m%dT%H%M%SZ")
    rec["feeds"]["backup-offsite"] = {"ok": True, "last_ok": ts, "last_attempt": ts,
                                      "detail": "", "last_name": old + "-hourly.tar.gz"}
    feed_health._save(rec)
    assert watchdog.feeds_view(NOW)["feeds"]["backup-offsite"]["stale"] is True
    rec["feeds"]["backup-offsite"]["last_name"] = (
        (NOW - timedelta(hours=2)).strftime("%Y%m%dT%H%M%SZ") + "-hourly.tar.gz")
    feed_health._save(rec)
    assert watchdog.feeds_view(NOW)["feeds"]["backup-offsite"]["stale"] is False


# --- #6 inventory shrink ------------------------------------------------

def test_sharp_sku_drop_since_the_last_backup_alerts(sent):
    _all_green()
    _snapshot_at(NOW - timedelta(minutes=20), _inv(10))
    it._write_json(it.INVENTORY_FILE, _inv(5))     # half the SKUs gone
    it._FILE_CACHE.clear()
    res = watchdog.run(NOW)
    assert "inventory-shrunk" in res["issues"]
    it.save_inventory(_inv(10))
    assert "inventory-shrunk" not in watchdog.run(NOW + timedelta(minutes=5))["issues"]


def test_sharp_quantity_drop_alerts():
    _all_green()
    _snapshot_at(NOW - timedelta(minutes=20), _inv(10, qty=50))     # 500 cs
    it.save_inventory(_inv(10, qty=5))
    assert "inventory-shrunk" in watchdog.run(NOW, send=False)["issues"]


def test_missing_inventory_file_with_backups_alerts():
    _all_green()
    _snapshot_at(NOW - timedelta(minutes=20), _inv(3))
    it.INVENTORY_FILE.unlink()
    it._FILE_CACHE.clear()
    assert "inventory-missing" in watchdog.run(NOW, send=False)["issues"]


# --- #7 books / digest --------------------------------------------------

def test_digest_goes_out_on_the_first_run_after_13_utc(sent):
    _all_green(datetime(2026, 11, 12, 15, 40, tzinfo=timezone.utc))
    feed_health.raise_issue("po:1", "PO 1 is stuck")
    feed_health.mark_notified(["po:1"])
    # the 13:40 and 14:40 runs never happened
    watchdog.run(NOW)
    assert len(sent) == 1 and sent[0][1].startswith("Daily summary")
    watchdog.run(NOW + timedelta(hours=1))
    assert len(sent) == 1


def test_no_digest_due_means_a_later_new_issue_is_not_called_a_summary(sent):
    t = datetime(2026, 11, 12, 13, 40, tzinfo=timezone.utc)
    _all_green(t)
    watchdog.run(t)                                 # nothing open at 13:40
    feed_health.raise_issue("po:2", "PO 2 is stuck")
    _all_green(t + timedelta(hours=2))
    watchdog.run(t + timedelta(hours=2))
    assert len(sent) == 1 and not sent[0][1].startswith("Daily summary")


# --- #14 one run at a time ----------------------------------------------

def test_concurrent_run_is_skipped(sent):
    _all_green()
    feed_health.raise_issue("po:3", "PO 3 is stuck")
    gate, out = threading.Event(), {}
    real = watchdog._run_locked

    def slow(*a, **k):
        gate.wait(5)
        return real(*a, **k)
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(watchdog, "_run_locked", slow)
    try:
        t = threading.Thread(target=lambda: out.setdefault("a", watchdog.run(NOW)))
        t.start()
        for _ in range(100):
            if watchdog._RUN_THREAD_LOCK.locked():
                break
            threading.Event().wait(0.01)
        second = watchdog.run(NOW)
        gate.set()
        t.join(5)
    finally:
        mp.undo()
    assert second == {"ok": True, "skipped": "already running",
                      "at": second["at"]}
    assert out["a"]["ok"] and len(sent) == 1
    assert watchdog.run(NOW + timedelta(minutes=1)).get("skipped") is None
