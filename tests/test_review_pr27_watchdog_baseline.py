"""inventory-shrunk compares against a baseline that predates the loss
(high-water mark of the last 24 h of snapshots), and stays open until the
inventory recovers (f-d3fc9020)."""
from datetime import datetime, timedelta, timezone

import inventory_tracker as it
from core import feed_health
from integrations import backups, watchdog
from test_watchdog import _all_green, _roomy_disk, sent  # noqa: F401  (fixtures)

# Relative to the real clock: make_snapshot() prunes by today's date, so a
# fixed NOW let the pre-restore snapshot age past KEEP_PRE_DAYS and vanish
# (this test started failing on 2026-12-13 with no code change).
NOW = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
    hour=15, minute=40, second=0, microsecond=0)


def _snap(dt, inv, label="hourly"):
    _live(inv)
    res = backups.make_snapshot(label, record_feed=False)
    assert res["ok"], res
    src = backups.backup_dir() / res["name"]
    dst = backups.backup_dir() / ("%s-%s.tar.gz" % (dt.strftime("%Y%m%dT%H%M%SZ"), label))
    src.rename(dst)
    return dst.name


def _inv(n, qty=50):
    return {f"k{i}": {"name": f"SKU {i}", "quantity": qty, "warehouse": "X"}
            for i in range(n)}


def _live(inv):
    it._write_json(it.INVENTORY_FILE, inv)
    it._FILE_CACHE.clear()


def _open():
    return "inventory-shrunk" in (feed_health.snapshot().get("issues") or {})


def test_loss_already_in_the_newest_snapshot_still_alerts_and_stays_open():
    _all_green()
    _snap(NOW - timedelta(hours=1, minutes=20), _inv(10))
    _snap(NOW - timedelta(minutes=20), _inv(5))        # :20 backup took the loss
    _live(_inv(5))
    watchdog.run(NOW, send=False)
    assert _open()
    # an hour later the newer snapshot shrank too: still open
    _snap(NOW + timedelta(minutes=40), _inv(5))
    watchdog.run(NOW + timedelta(hours=1), send=False)
    assert _open()
    # even after the 24 h window has slid past the good snapshot
    _snap(NOW + timedelta(hours=26), _inv(5))
    watchdog.run(NOW + timedelta(hours=26, minutes=20), send=False)
    assert _open()
    # recovered -> closed
    _live(_inv(10))
    watchdog.run(NOW + timedelta(hours=27), send=False)
    assert not _open()


def test_pre_snapshots_are_ignored_and_mark_a_deliberate_change():
    _all_green()
    _snap(NOW - timedelta(hours=3), _inv(10))
    _snap(NOW - timedelta(hours=2), _inv(20), label="pre-restore")
    _snap(NOW - timedelta(minutes=20), _inv(5))
    _live(_inv(5))
    watchdog.run(NOW, send=False)
    assert not _open()


def test_ordinary_noise_does_not_alert():
    _all_green()
    for h in range(1, 6):
        _snap(NOW - timedelta(hours=h, minutes=-20), _inv(10, qty=50))
    _live(_inv(9, qty=45))
    watchdog.run(NOW, send=False)
    assert not _open()


def test_held_baseline_expires_after_the_hold():
    _all_green()
    _snap(NOW - timedelta(hours=1), _inv(10))
    _snap(NOW - timedelta(minutes=20), _inv(5))
    _live(_inv(5))
    watchdog.run(NOW, send=False)
    assert _open()
    later = NOW + timedelta(days=watchdog.INVENTORY_SHRINK_HOLD_DAYS + 1)
    _snap(later - timedelta(minutes=20), _inv(5))
    watchdog.run(later, send=False)
    assert not _open()
