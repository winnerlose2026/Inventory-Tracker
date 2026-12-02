"""Review fixes in the core storage / rollover layer (fix/review-core).

Each test fails on main @ c4bf4e6 and passes with the fix:
  * a date-only Lineage confirmation stored in UTC lands on the DOCK's day;
  * dock_local_day(datetime) converts a computed instant even at 00:00;
  * FIFO in-transit lots look only at this pair's pending POs, normalised;
  * load_inventory does not queue behind a held data_lock when nothing changes;
  * a FAILED blocking flock raises instead of running the caller unlocked;
  * journal roll-back also restores a file already renamed into place;
  * the activity log trims by bytes, well below the cap;
  * reverse_usage records the amount it actually applied;
  * quarantining a corrupt file never leaves the main file missing;
  * feed_health honours FEED_HEALTH_FILE;
  * warehouse_freshness picks the latest count by instant, not by string.
"""
from __future__ import annotations

import errno
import json
import os
import threading
import time
from datetime import datetime, timezone

import pytest

import inventory_tracker as it

WH = "Manassas, VA"
KEY = "plain bagel 4oz [usf - manassas]"


@pytest.fixture
def server_tz():
    """Run with the server clock zone set to ``zone`` (Render runs in UTC).

    Saves and restores TZ by hand: never monkeypatch.undo(), which would also
    undo conftest's data-dir isolation before its teardown runs."""
    import os
    saved = os.environ.get("TZ")
    def _set(zone):
        os.environ["TZ"] = zone
        time.tzset()
    yield _set
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


def _frozen_now(monkeypatch, aware_utc: datetime):
    """Freeze inventory_tracker's datetime.now() at ``aware_utc``."""
    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            v = aware_utc.astimezone(tz) if tz else aware_utc.astimezone().replace(tzinfo=None)
            return cls(v.year, v.month, v.day, v.hour, v.minute, v.second,
                       v.microsecond, v.tzinfo)
    monkeypatch.setattr(it, "datetime", _DT)


# --- 1. date-only delivery stored in UTC -------------------------------------

EVENING_REC = {"po_number": "7199415O", "status": "delivered",
               # 8:19 pm EST on 12/01, stored in UTC; quote has no time.
               "delivered_at": "2026-12-02T01:19:00+00:00",
               "delivered_time_known": False, "events": []}


def test_date_only_utc_delivery_gates_on_the_dock_day():
    gate, dt = it._delivery_gate({"po_number": "7199415O"},
                                 {"7199415O": EVENING_REC}, WH)
    assert gate == "delivered"
    assert dt == datetime(2026, 12, 1, 0, 0)


def test_date_only_naive_delivery_keeps_the_date_as_written():
    rec = dict(EVENING_REC, delivered_at="2026-12-01T12:00:00")
    assert it._delivery_gate({"po_number": "7199415O"}, {"7199415O": rec},
                             WH)[1] == datetime(2026, 12, 1)


@pytest.mark.parametrize("zone", ["UTC", "America/New_York"])
def test_evening_utc_delivery_rolls_over_the_same_evening(monkeypatch, server_tz, zone):
    server_tz(zone)
    # 9:30 pm Eastern on 12/01 -- after the delivery, before UTC midnight+5h.
    _frozen_now(monkeypatch, datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc))
    it.save_po_delivery({"7199415O": EVENING_REC})
    inv = {KEY: {"name": "Plain Bagel 4oz [USF - Manassas]", "warehouse": WH,
                 "quantity": 10.0, "unit": "cs",
                 "on_order": [{"po_number": "7199415O", "qty": 56.0,
                               "eta": "2026-12-20T00:00:00"}]}}
    assert it._rollover_on_order(inv) is True
    assert inv[KEY]["on_order"] == [] and inv[KEY]["quantity"] == 66.0


# --- 2. dock_local_day on a computed instant -----------------------------------

def test_dock_local_day_converts_a_datetime_even_at_midnight(server_tz):
    from core.util import dock_local_day
    server_tz("UTC")
    midnight_utc_naive = datetime(2026, 12, 2, 0, 0, 0)   # = 7 pm EST 12/01
    one_sec = datetime(2026, 12, 2, 0, 0, 1)
    assert dock_local_day(midnight_utc_naive, WH) == "2026-12-01"
    assert dock_local_day(one_sec, WH) == "2026-12-01"
    assert dock_local_day(datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc),
                          WH) == "2026-12-01"
    assert dock_local_day(midnight_utc_naive, "") == "2026-12-02"
    # Strings keep the data-file convention: naive midnight IS a date.
    assert dock_local_day("2026-12-02T00:00:00", WH) == "2026-12-02"


# --- 3. FIFO in-transit per pair ----------------------------------------------

def test_fifo_in_transit_uses_this_pairs_pending_pos_normalised():
    prod = [{"warehouse": WH, "po_number": po, "production_date": d,
             "received_at": d + "T10:00:00",
             "lines": [{"variety": "Plain", "lot_number": lot, "cs_count": 10}]}
            for po, d, lot in (("222", "2026-11-01", "L1"),
                               ("333", "2026-11-05", "L2"))]
    snap = {
        KEY: {"name": "Plain Bagel 4oz [USF - Manassas]", "warehouse": WH,
              "quantity": 10.0, "on_order": [{"po_number": "hhb-333 ", "qty": 10}]},
        # Same PO number still pending on ANOTHER variety: says nothing here.
        "sesame bagel 4oz [usf - manassas]": {
            "name": "Sesame Bagel 4oz [USF - Manassas]", "warehouse": WH,
            "quantity": 0.0, "on_order": [{"po_number": "222", "qty": 5}]},
    }
    lots = it.compute_lot_fifo_state(WH, "Plain", production_records=prod,
                                     usage_records=[], inventory_snapshot=snap,
                                     canceled_pos=set())
    by = {L["lot"]: L for L in lots}
    assert by["L1"]["is_in_transit"] is False and by["L1"]["cs_remaining"] == 10
    assert by["L2"]["is_in_transit"] is True


# --- 4. reads don't queue on the lock -----------------------------------------

def test_load_inventory_does_not_wait_for_a_held_lock_when_nothing_changes():
    it.save_inventory({KEY: {"name": "Plain Bagel 4oz [USF - Manassas]",
                             "warehouse": WH, "quantity": 5.0, "on_order": []}})
    held, release = threading.Event(), threading.Event()

    def holder():
        with it.data_lock():
            held.set()
            release.wait(10)
    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    out = {}
    r = threading.Thread(target=lambda: out.setdefault("inv", it.load_inventory()))
    r.start()
    r.join(2)
    finished = not r.is_alive()
    release.set()
    t.join(5)
    r.join(5)
    assert finished, "load_inventory blocked behind data_lock with nothing to write"
    assert out["inv"][KEY]["quantity"] == 5.0


def test_load_inventory_still_writes_a_due_rollover_under_the_lock():
    it.save_inventory({KEY: {"name": "Plain Bagel 4oz [USF - Manassas]",
                             "warehouse": WH, "quantity": 5.0, "unit": "cs",
                             "on_order": [{"po_number": "P1", "qty": 3.0,
                                           "eta": "2026-01-02T00:00:00"}]}})
    it.save_usage([])
    inv = it.load_inventory()
    assert inv[KEY]["quantity"] == 8.0 and inv[KEY]["on_order"] == []
    assert json.loads(it.INVENTORY_FILE.read_text())[KEY]["quantity"] == 8.0
    assert it.load_inventory()[KEY]["quantity"] == 8.0          # idempotent
    assert len([u for u in it.load_usage() if u.get("po_number") == "P1"]) == 1


# --- 5. data_lock failure ------------------------------------------------------

def test_blocking_flock_failure_raises_instead_of_running_unlocked(monkeypatch):
    import fcntl

    def boom(fh, flags):
        if flags & fcntl.LOCK_UN:
            return None
        raise OSError(errno.ENOLCK, "No locks available")
    monkeypatch.setattr(fcntl, "flock", boom)
    with pytest.raises(OSError):
        with it.data_lock():
            pytest.fail("body ran without the lock")


def test_nonblocking_busy_lock_still_yields_false(monkeypatch):
    import fcntl

    def busy(fh, flags):
        if flags & fcntl.LOCK_UN:
            return None
        raise BlockingIOError(errno.EWOULDBLOCK, "busy")
    monkeypatch.setattr(fcntl, "flock", busy)
    with it.data_lock(blocking=False) as held:
        assert held is False


# --- 6. journal roll-back after a partial rename ------------------------------

def test_rollback_restores_a_file_already_renamed_into_place():
    it._save(it.INVENTORY_FILE, {"a": {"quantity": 1}})
    it._save(it.USAGE_FILE, [])
    entries = []
    for path, data in ((it.INVENTORY_FILE, {"a": {"quantity": 9}}),
                       (it.USAGE_FILE, [{"amount": -8}])):
        tmp, sig = it._dump_to_temp(path, data)
        entries.append({"dest": path.name, "tmp": tmp.name, "size": sig[1]})
    (it.DATA_DIR / ".txn").write_text(json.dumps({"files": entries}))
    it._keep_backup(it.INVENTORY_FILE)                     # as commit_state does
    os.replace(it.DATA_DIR / entries[0]["tmp"], it.INVENTORY_FILE)   # 1 of 2 done
    (it.DATA_DIR / entries[1]["tmp"]).write_text('[{"amou')          # 2nd torn
    with it.data_lock():
        pass
    assert json.loads(it.INVENTORY_FILE.read_text())["a"]["quantity"] == 1
    assert json.loads(it.USAGE_FILE.read_text()) == []
    assert it._read_json(it.INVENTORY_FILE, {})["a"]["quantity"] == 1
    assert not (it.DATA_DIR / ".txn").exists()


# --- 7. activity log trim ------------------------------------------------------

def test_activity_trim_goes_well_below_the_cap(monkeypatch):
    from core import activity
    monkeypatch.setattr(activity, "TRIM_BYTES", 20_000)
    monkeypatch.setattr(activity, "TRIM_KEEP_BYTES", 10_000, raising=False)
    for i in range(200):                                    # ~200 B per line
        activity.record({"i": i, "pad": "x" * 180})
    path = activity._log_path()
    size = path.stat().st_size
    assert size <= 20_000
    lines = path.read_text().splitlines()
    assert json.loads(lines[-1])["i"] == 199                 # newest kept
    before = path.stat().st_mtime_ns, size
    activity.record({"i": 200, "pad": "x"})
    assert path.stat().st_size > before[1]                   # appended, no rewrite


# --- 8. reverse_usage clamp -----------------------------------------------------

def test_reversal_records_only_what_it_applied():
    it.save_inventory({KEY: {"name": "Plain Bagel 4oz [USF - Manassas]",
                             "warehouse": WH, "quantity": 20.0, "unit": "cs",
                             "on_order": []}})
    ts = "2026-11-20T10:00:00"
    it.save_usage([{"item_key": KEY, "item_name": "Plain", "amount": -50.0,
                    "unit": "cs", "note": "Restocked", "timestamp": ts,
                    "source": "manual"}])
    r = it.reverse_usage(ts, KEY, -50.0)
    assert r["ok"] and r["new_quantity"] == 0
    row = [u for u in it.load_usage() if u.get("source") == "reversal"][0]
    assert row["amount"] == 20.0
    assert row["clamped_at_zero"] is True and row["requested_amount"] == 50.0
    assert "only 20 of 50 applied" in row["note"]


# --- 9. quarantine never leaves the main file missing -------------------------

def test_quarantine_keeps_the_main_file_present_throughout(monkeypatch):
    it._save(it.INVENTORY_FILE, {"a": {"quantity": 1}})
    it._save(it.INVENTORY_FILE, {"a": {"quantity": 2}})      # .bak = qty 1
    it.INVENTORY_FILE.write_text('{"a": {"quan')
    it._FILE_CACHE.clear()
    real = os.replace
    seen = []

    def spy(src, dst):
        real(src, dst)
        seen.append(it.INVENTORY_FILE.exists())
    monkeypatch.setattr(it.os, "replace", spy)
    assert it._read_json(it.INVENTORY_FILE, {})["a"]["quantity"] == 1
    assert seen and all(seen)
    assert list(it.DATA_DIR.glob("inventory.json.corrupt-*"))
    assert json.loads(it.INVENTORY_FILE.read_text())["a"]["quantity"] == 1


# --- 10. feed_health path ----------------------------------------------------

def test_feed_health_uses_its_configured_file(tmp_path, monkeypatch):
    from core import feed_health
    target = tmp_path / "elsewhere" / "fh.json"
    target.parent.mkdir()
    monkeypatch.setattr(feed_health, "FEED_HEALTH_FILE", target)
    feed_health.raise_issue("k", "msg")
    assert "k" in json.loads(target.read_text())["issues"]
    assert not (it.DATA_DIR / "feed_health.json").exists()


# --- 11. warehouse_freshness ---------------------------------------------------

def test_warehouse_freshness_picks_latest_by_instant():
    later = "2026-11-10T23:30:00-05:00"          # = 11-11 04:30Z
    earlier = "2026-11-11T01:00:00Z"             # string-greater, but earlier
    inv = {"a": {"distributor": "USF", "warehouse": WH, "last_count_at": later},
           "b": {"distributor": "USF", "warehouse": WH, "last_count_at": earlier},
           "c": {"distributor": "USF", "warehouse": "Zebulon, NC"}}
    rows = {r["warehouse"]: r for r in it.warehouse_freshness(inv=inv)}
    assert rows[WH]["last_count_at"] == later
    assert rows["Zebulon, NC"]["last_count_at"] is None and rows["Zebulon, NC"]["stale"]
