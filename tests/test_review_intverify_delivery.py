"""Delivery days (int-verify review of the combined fixes).

* A date-only Lineage confirmation stored as "2026-10-21T00:00:00Z" means
  10/21 -- the day the quote states. The dock-day conversion moved it to
  10/20 at a Central dock, a 10/20 count absorbed the PO and 168 cs vanished.
* A real non-midnight instant with no stated time still lands on the dock's
  day (the 8:19 pm EST delivery stored as 01:19 UTC is 12/01).
* The ledger's _entry_would_roll passes the SKU's warehouse to _delivery_gate
  and treats a date-only delivery like the rollover does.
* _booked_eta anchors on the dock-local day the PO email arrived.
* A split-truck hold can be overridden by a delivered event with force and a
  reason.
"""
from __future__ import annotations

from datetime import datetime

import inventory_tracker as it
from ingest_fakes import sku

KEY, REC = sku("Plain", "Houston", "Houston, TX", qty=300.0,
               last_count_at="2026-10-20T15:00:00-05:00", last_count_qty=300.0)


def _track(at, known=False):
    return {"393072B2": {"po_number": "393072B2", "status": "delivered",
                         "delivered_at": at, "delivered_time_known": known,
                         "events": []}}


def test_midnight_utc_date_only_stamp_is_the_written_day():
    entry = {"po_number": "393072B2"}
    for at in ("2026-10-21T00:00:00Z", "2026-10-21T00:00:00+00:00",
               "2026-10-21T00:00:00-05:00", "2026-10-21T00:00:00"):
        gate, dt = it._delivery_gate(entry, _track(at), "Houston, TX")
        assert gate == "delivered" and dt == datetime(2026, 10, 21), at


def test_evening_utc_instant_without_a_time_still_lands_on_the_dock_day():
    entry = {"po_number": "393072B2"}
    gate, dt = it._delivery_gate(entry, _track("2026-12-02T01:19:00Z"), "Manassas, VA")
    assert dt == datetime(2026, 12, 1)


def test_date_only_delivery_after_the_count_is_not_absorbed():
    rec = dict(REC)
    rec["on_order"] = [{"po_number": "393072B2", "qty": 168.0, "unit": "cs",
                        "ordered_at": "2026-10-01T00:00:00",
                        "eta": "2026-10-31T00:00:00", "lead_days": 30,
                        "lineage_hold": True}]
    it.save_inventory({KEY: rec})
    it.save_usage([])
    it.save_po_delivery(_track("2026-10-21T00:00:00Z"))
    inv = it.load_inventory()
    assert inv[KEY]["quantity"] == 468.0
    assert inv[KEY]["on_order"] == []


def test_ledger_would_roll_uses_the_dock_day_of_a_date_only_delivery():
    from blueprints.pos import _entry_would_roll
    from zoneinfo import ZoneInfo
    entry = {"po_number": "393072B2", "qty": 56.0}
    item = {"warehouse": "Manassas, VA"}
    trk = _track("2026-12-02T01:19:00Z")
    # 6:00 pm Eastern on 12/01 (23:00 UTC), as server-local naive time: the
    # delivery (12/01 at the dock) has rolled; read without the warehouse it
    # was a 12/02 trigger and had not
    now = datetime(2026, 12, 1, 18, 0, tzinfo=ZoneInfo("America/New_York")
                   ).astimezone().replace(tzinfo=None)
    assert _entry_would_roll(entry, item, trk, True, {}, now) is True


def test_booked_eta_anchors_on_the_dock_day_the_po_arrived():
    from blueprints.pos import _booked_eta
    entry = {"ordered_at": "2026-11-01T00:00:00", "lead_days": 30,
             # 9 pm Eastern on 11/09 -- 11/10 in UTC
             "source_received_at": "2026-11-10T02:00:00Z"}
    assert _booked_eta(entry, "US Foods", "Manassas, VA") == "2026-12-09T00:00:00"


def test_split_hold_is_overridden_by_force_with_a_reason(monkeypatch):
    from test_review_delivery_quotes import (CW, CW_LEDGER, H_FULL, _cw_cache,
                                             _cw_rec, _inv, _routes)
    cache = _cw_cache([
        ("1202942 will go on two trucks: 1202942A and 1202942B.", "2026-10-14T12:00:00Z"),
        ("1202942A-delivered 0800AM/15th", "2026-10-15T16:10:00Z"),
    ])
    c, _store = _routes(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {CW: _cw_rec()},
                        synced=cache, extra_ledger=CW_LEDGER)
    ev = {"po_number": CW, "event": "delivered", "delivered_at": "2026-10-15T08:00:00-04:00",
          "evidence": {"message_id": "<m1>", "quote": "1202942A-delivered 0800AM/15th"}}
    held = c.post("/api/pos/delivery/events", json={"events": [dict(ev, force=True)]},
                  headers=H_FULL).get_json()["results"][0]
    assert not held["applied"] and "1202942B" in held["reason"]   # no reason: held
    res = c.post("/api/pos/delivery/events", json={"events": [dict(
        ev, force=True, reason="Rojean confirmed both trucks by phone")]},
        headers=H_FULL).get_json()["results"][0]
    assert res["applied"], res
    assert res["split_hold_overridden"]["trucks"] == ["1202942B"]
