"""Review fixes for the PO lifecycle (blueprints/pos.py, integrations/po_health.py).

One test (or a few) per finding; each failed before the fix.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from test_po_operator_paths import H, KEY, _book, _day, _ledger, env  # noqa: F401

import blueprints.pos as pos
from integrations import po_delivery as D
from integrations import po_health as PH


def _rolled(it, sync, po, qty=72, order_days_ago=40):
    """A PO auto-rolled on its 30-day ETA (no ship date), never counted."""
    _book(sync, po, qty=qty, order_day=_day(-order_days_ago))
    inv = it.load_inventory()
    assert not inv[KEY]["on_order"]
    return inv[KEY]["quantity"]


def _absorbed(it, sync, po):
    inv = it.load_inventory()
    inv[KEY].update(quantity=40.0, last_count_at=f"{_day(-1)}T12:00:00")
    it.save_inventory(inv)
    _book(sync, po, order_day=_day(-40))
    it.load_inventory()                                  # the read absorbs it
    assert any(e.get("source") == "on_order_absorbed" and e.get("po_number") == po
               for e in it.load_usage())


def _freight(it, po):
    it._write_json(it.FREIGHT_INVOICES_FILE, [
        {"invoice_number": "F9", "po_number": po, "distributor": "US Foods",
         "ship_date": _day(-35), "dest_dc": "Manassas, VA"}])


# 1 -- suggest_absorb counts a split-line SKU once ---------------------------

def _absorb_case(counted, projected, lines):
    now = datetime.now(timezone.utc)
    count_at = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = {"po_number": "014511649940", "warehouse": "Riviera Beach, FL",
           "status": "pending",
           "eta": (now - timedelta(days=6)).strftime("%Y-%m-%dT00:00:00"),
           "lines": [{"item_key": "poppy", "variety": "Poppy", "qty": q} for q in lines]}
    inv = {"poppy": {"last_count_at": count_at, "last_count_qty": counted,
                     "count_check": {"count_at": count_at, "projected": projected}}}
    return PH.suggest_absorb(row, inv, None, now)


def test_suggest_absorb_does_not_double_a_split_line_sku():
    # counted 70 = projected 30 + 40: does NOT contain an 80 cs PO
    assert _absorb_case(70.0, 30.0, [80.0]) is None
    assert _absorb_case(70.0, 30.0, [48.0, 32.0]) is None   # was: absorb 80, "count 140"
    s = _absorb_case(110.0, 30.0, [48.0, 32.0])
    assert s and s["receipt"] == 80.0 and s["counted"] == 110.0
    assert s["projected_without"] == 30.0 and len(s["lines"]) == 1


# 2 -- Arrived without a date on a PO still on order -------------------------

def test_arrived_without_date_refused_while_lines_are_on_order(env):
    it, sync, c = env
    _book(sync, "7800001O", order_day=_day(-3))
    r = c.post("/api/pending/set-status", json={"po_number": "7800001O",
                                                "status": "arrived"}, headers=H)
    assert r.status_code == 400 and r.get_json()["needs_arrival_date"]
    assert "7800001O" not in it.load_status_overrides()


def test_pinned_arrived_label_on_pending_lines_is_not_arrived_on_the_ledger(env):
    it, sync, c = env
    _book(sync, "7800002O", order_day=_day(-3))
    it.save_status_overrides({"7800002O": "arrived"})
    rec = _ledger("7800002O")
    assert rec["status"] == "pending" and rec["override"] == "arrived"


# 3 -- Arrived with a FUTURE date keeps the hold -----------------------------

def test_arrived_with_a_future_date_is_an_estimate_not_a_receipt(env):
    it, sync, c = env
    _book(sync, "7800003O", order_day=_day(-3))
    r = c.post("/api/pending/set-status", json={"po_number": "7800003O",
                                                "status": "arrived",
                                                "arrival_date": _day(4)},
               headers=H).get_json()
    assert r["ok"] and r["arrival_confirmed"] is False
    e = it.load_inventory()[KEY]["on_order"][0]
    assert e["arrival_date"].startswith(_day(4)) and "arrival_confirmed" not in e
    # a Lineage hold therefore stays in force
    rec, _, _ = D.apply_event(None, {
        "po_number": "7800003O", "event": "requested",
        "thread": {"conversation_id": "c1", "subject": "Quote and Schedule"},
        "evidence": {"message_id": "<r>", "sent": datetime.now(timezone.utc).isoformat(),
                     "quote": "PO #: 7800003O"}}, datetime.now(timezone.utc))
    it.save_po_delivery({D.norm_po("7800003O"): rec})
    import inventory_tracker as IT
    assert IT._delivery_gate(e, it.load_po_delivery())[0] == "hold"
    assert _ledger("7800003O")["status"] != "arrived"


def test_arrived_with_a_past_date_still_confirms(env):
    it, sync, c = env
    _book(sync, "7800004O", order_day=_day(-3))
    r = c.post("/api/pending/set-status", json={"po_number": "7800004O",
                                                "status": "arrived",
                                                "arrival_date": _day(-1)},
               headers=H).get_json()
    assert r["arrival_confirmed"] is True


# 4 -- a not-arrived status (or auto) undoes the Arrived stamp ---------------

def test_in_transit_clears_an_arrived_stamp_and_restores_the_booked_eta(env):
    it, sync, c = env
    _book(sync, "7800005O", order_day=_day(-3))
    booked = it.load_inventory()[KEY]["on_order"][0]["eta"]
    c.post("/api/pending/set-status", json={"po_number": "7800005O", "status": "arrived",
                                            "arrival_date": _day(5)}, headers=H)
    r = c.post("/api/pending/set-status", json={"po_number": "7800005O",
                                                "status": "in_transit"},
               headers=H).get_json()
    assert r["arrival_cleared_lines"] == 1
    e = it.load_inventory()[KEY]["on_order"][0]
    assert e["arrival_date"] == "" and e["eta"] == booked
    for k in ("arrival_source", "arrival_confirmed", "arrival_from_status"):
        assert k not in e


def test_auto_clears_a_legacy_confirmed_stamp(env):
    it, sync, c = env
    _book(sync, "7800006O", order_day=_day(-3))
    inv = it.load_inventory()
    inv[KEY]["on_order"][0].update(arrival_date=f"{_day(5)}T00:00:00",
                                   arrival_source="operator", arrival_confirmed=True)
    it.save_inventory(inv)
    c.post("/api/pending/set-status", json={"po_number": "7800006O", "status": ""},
           headers=H)
    e = it.load_inventory()[KEY]["on_order"][0]
    assert "arrival_confirmed" not in e and e["arrival_date"] == ""


# 5 -- arrived-PO adjust never drives on-hand negative ------------------------

def _adjust_direct(monkeypatch, body, inv, usage):
    from app import app
    monkeypatch.setattr(pos, "load_inventory", lambda: inv)
    monkeypatch.setattr(pos, "load_usage", lambda: usage)
    monkeypatch.setattr(pos, "save_inventory_and_usage", lambda i, u: None)
    monkeypatch.setattr(pos, "_freight_ship_date_index", lambda: {})
    with app.test_request_context(json=body):
        resp = pos.api_arrived_po_adjust()
    payload, status = (resp if isinstance(resp, tuple) else (resp, 200))
    return payload.get_json(), status


def test_adjust_clamps_on_hand_at_zero_and_records_it(monkeypatch):
    inv = {"k": {"name": "Plain Bagel 4oz [USF - Chicago]", "quantity": 10.0,
                 "unit": "cs", "warehouse": "Chicago, IL", "last_count_at": ""}}
    usage = [{"source": "on_order_rollover", "po_number": "P1", "item_key": "k",
              "amount": -56.0, "unit": "cs", "arrival_date": f"{_day(-2)}T00:00:00",
              "timestamp": f"{_day(-2)}T04:00:00"}]
    out, st = _adjust_direct(monkeypatch, {"po_number": "P1",
                                           "lines": [{"item_key": "k", "qty": 0}]},
                             inv, usage)
    assert st == 200 and inv["k"]["quantity"] == 0.0
    assert out["onhand_delta_cs"] == -10.0 and out["warnings"]
    audit = [e for e in usage if e.get("source") == "arrived-po-adjust"]
    assert audit[0]["amount"] == 10.0 and audit[0]["clamped_at_zero"]
    assert audit[0]["requested_amount"] == 56.0


# 6 -- arrived-PO adjust has the typo guard ----------------------------------

def test_adjust_refuses_an_implausible_date_without_force(monkeypatch):
    inv = {"k": {"name": "x", "quantity": 56.0, "warehouse": "Chicago, IL"}}
    usage = [{"source": "on_order_rollover", "po_number": "P1", "item_key": "k",
              "amount": -56.0, "arrival_date": f"{_day(-2)}T00:00:00",
              "timestamp": f"{_day(-2)}T04:00:00"}]
    wrong_year = (datetime.now() - timedelta(days=365)).date().isoformat()
    out, st = _adjust_direct(monkeypatch, {"po_number": "P1",
                                           "arrival_date": wrong_year}, inv, usage)
    assert st == 400 and out["needs_force"]
    assert usage[0]["arrival_date"].startswith(_day(-2))
    out, st = _adjust_direct(monkeypatch, {"po_number": "P1", "arrival_date": wrong_year,
                                           "force": True}, inv, usage)
    assert st == 200 and out["ok"]


# 7 -- held pending lines are never "arrived" on the ledger -------------------

def test_rebooked_po_with_a_passed_arrival_stays_pending_and_goes_stuck(env):
    it, sync, c = env
    _book(sync, "7800007O", order_day=_day(-3))
    inv = it.load_inventory()
    inv[KEY]["on_order"][0].update(arrival_date=f"{_day(-3)}T00:00:00",
                                   rebooked_after_count=_day(-9))
    it.save_inventory(inv)
    assert it.load_inventory()[KEY]["on_order"], "the rollover holds it"
    rec = _ledger("7800007O")
    assert rec["status"] == "pending"
    assert rec["stuck"] and rec["hold_kind"] == "rebooked_after_count"


def test_orphaned_lineage_hold_with_a_passed_date_stays_pending(env):
    it, sync, c = env
    _book(sync, "7800008O", order_day=_day(-3))
    inv = it.load_inventory()
    inv[KEY]["on_order"][0].update(arrival_date=f"{_day(-20)}T00:00:00",
                                   arrival_source="lineage", lineage_hold=True)
    it.save_inventory(inv)
    assert it.load_inventory()[KEY]["on_order"]
    rec = _ledger("7800008O")
    assert rec["status"] == "pending" and rec["stuck"]


# 8 -- a reopened PO does not get a 30-day ETA back ---------------------------

def test_reopen_then_set_and_clear_a_ship_date_keeps_it_on_order(env):
    it, sync, c = env
    _rolled(it, sync, "7800009O")
    c.post("/api/pending/reopen", json={"po_number": "7800009O"}, headers=H)
    c.post("/api/on-order/ship-date", json={"po_number": "7800009O",
                                            "ship_date": _day(3)}, headers=H)
    c.post("/api/on-order/ship-date", json={"po_number": "7800009O",
                                            "ship_date": ""}, headers=H)
    inv = it.load_inventory()
    assert [o["po_number"] for o in inv[KEY]["on_order"]] == ["7800009O"]
    assert inv[KEY]["on_order"][0]["eta"] == ""


# 9 -- absorbed lines come back on Reopen and on a future-date adjust ---------

def test_reopen_brings_back_an_all_absorbed_po(env):
    it, sync, c = env
    _absorbed(it, sync, "7800010O")
    r = c.post("/api/pending/reopen", json={"po_number": "7800010O"},
               headers=H).get_json()
    assert r["ok"] and r["restored_lines"] == 1 and r["removed_cs"] == 0
    inv = it.load_inventory()
    assert inv[KEY]["quantity"] == 40.0 and inv[KEY]["on_order"]


def test_future_date_adjust_moves_absorbed_lines_back_on_order(env):
    it, sync, c = env
    _absorbed(it, sync, "7800011O")
    r = c.post("/api/pos/arrived/adjust", json={"po_number": "7800011O",
                                                "arrival_date": _day(6)},
               headers=H).get_json()
    assert r["ok"] and r["unrolled"] and r["lines_touched"] == 1
    assert it.load_inventory()[KEY]["on_order"]


# 10 -- split-suffix exemption only for CW / Cheney bases --------------------

def test_usf_letter_po_is_flagged_even_if_its_digits_are_a_known_po(monkeypatch):
    now = datetime.now(timezone.utc)
    import inventory_tracker as it
    PH._RUN_CACHE.clear()
    monkeypatch.setattr(PH, "_ledger", lambda: [
        {"po_number": "7135734", "distributor": "US Foods"},
        {"po_number": "1202942", "distributor": "Chefs Warehouse"}])
    monkeypatch.setattr(it, "load_canceled_pos", lambda: {})
    monkeypatch.setattr(it, "load_po_delivery_threads", lambda: {})
    monkeypatch.setattr(it, "_read_json", lambda *a, **k: [])
    day = (now - timedelta(days=3)).strftime("%Y-%m-%d")
    monkeypatch.setattr(it, "load_freight_invoices", lambda: [
        {"invoice_number": "F1", "po_number": "7135734C", "distributor": "US Foods",
         "ship_date": day},
        {"invoice_number": "F2", "po_number": "1202942A",
         "distributor": "Chefs Warehouse", "ship_date": day}])
    assert set(PH.untracked_pos(now)) == {"7135734C"}


# 11 -- Cancelled label on an arrived PO -------------------------------------

def test_cancelled_label_on_an_arrived_po_stays_arrived_with_a_remainder(env):
    it, sync, c = env
    _rolled(it, sync, "7800012O")
    r = c.post("/api/pending/set-status", json={"po_number": "7800012O",
                                                "status": "cancelled"}, headers=H)
    assert r.get_json()["ok"]
    rec = _ledger("7800012O")
    assert rec["status"] == "arrived" and rec["canceled_remainder"]


# 12 -- freight-verified lock on the server ----------------------------------

def test_reopen_of_a_freight_invoiced_po_needs_override_and_reason(env):
    it, sync, c = env
    q = _rolled(it, sync, "7800013O")
    _freight(it, "7800013O")
    r = c.post("/api/pending/reopen", json={"po_number": "7800013O"}, headers=H)
    assert r.status_code == 409 and r.get_json()["freight_verified"]
    r = c.post("/api/pending/reopen", json={"po_number": "7800013O",
                                            "override_freight": True}, headers=H)
    assert r.status_code == 400
    assert it.load_inventory()[KEY]["quantity"] == q
    r = c.post("/api/pending/reopen", json={"po_number": "7800013O",
                                            "override_freight": True,
                                            "reason": "invoice was for another PO"},
               headers=H).get_json()
    assert r["ok"] and r["restored_lines"] == 1


def test_set_status_unroll_of_a_freight_invoiced_po_needs_override(env):
    it, sync, c = env
    _rolled(it, sync, "7800014O")
    _freight(it, "7800014O")
    r = c.post("/api/pending/set-status", json={"po_number": "7800014O",
                                                "status": "in_production"}, headers=H)
    assert r.status_code == 409
    assert "7800014O" not in it.load_status_overrides()
    assert not it.load_inventory()[KEY]["on_order"]


# 13 -- malformed bodies are 400s, not 500s -----------------------------------

def test_malformed_bodies_are_refused_cleanly(env):
    it, sync, c = env
    for url in ("/api/on-order/ship-date", "/api/pending/reopen",
                "/api/pos/absorb-pending", "/api/pos/arrived/adjust",
                "/api/pending/set-status", "/api/chefs-warehouse/ship-date",
                "/api/chefs-warehouse/cancel", "/api/chefs-warehouse/ingest-pos",
                "/api/pos/reconcile"):
        r = c.post(url, json=["not", "an", "object"], headers=H)
        assert r.status_code == 400, url
        r = c.post(url, json={"po_number": ["x"]}, headers=H)
        assert r.status_code < 500, url                # never a 500
    _rolled(it, sync, "7800015O")
    for bad in ("NaN", "Infinity", float("nan")):
        r = c.post("/api/pos/arrived/adjust",
                   json={"po_number": "7800015O", "lines": [{"item_key": KEY, "qty": bad}]},
                   headers=H)
        assert r.status_code == 400, bad
    r = c.post("/api/pos/arrived/adjust",
               json={"po_number": "7800015O", "lines": ["oops"]}, headers=H)
    assert r.status_code == 400
    r = c.post("/api/feeds/cheney/heartbeat", json={"ok": True, "files": "abc"},
               headers=H)
    assert r.status_code == 200


# 14 -- CW status needs an operator arrival or Lineage's confirmation --------

def test_cw_ship_transit_estimate_does_not_flip_to_arrived(env, monkeypatch):
    it, sync, c = env
    # Estimates dated before CW_ESTIMATE_ARRIVAL_CUTOFF are grandfathered
    # (tests/test_review_intverify_*); this is the rule from the cutoff on.
    import blueprints.pos as P
    monkeypatch.setattr(P, "CW_ESTIMATE_ARRIVAL_CUTOFF", "2000-01-01")
    base = {"warehouse": "Hanover, MD", "ordered_at": f"{_day(-20)}T00:00:00",
            "lines": [{"variety": "Plain", "qty": 56}]}
    it.save_chefs_warehouse_pos([
        dict(base, po_number="1300001", ship_date=f"{_day(-10)}T00:00:00",
             arrival_date=f"{_day(-3)}T00:00:00", arrival_source="ship+transit"),
        dict(base, po_number="1300002", ship_date=f"{_day(-10)}T00:00:00",
             arrival_date=f"{_day(-3)}T00:00:00", arrival_source="operator"),
        dict(base, po_number="1300003", ship_date=f"{_day(-10)}T00:00:00",
             arrival_date=f"{_day(-3)}T00:00:00")])          # legacy record
    got = {p["po_number"]: p["status"] for p in
           c.get("/api/chefs-warehouse/pos?status=all", headers=H).get_json()["pos"]}
    assert got == {"1300001": "pending", "1300002": "arrived", "1300003": "arrived"}
    assert _ledger("1300001")["status"] == "in_transit"
    assert _ledger("1300002")["status"] == "arrived"


def test_arrived_pos_reports_the_trigger_even_when_earlier_than_the_roll(env):
    it, sync, c = env
    it.save_usage([{"source": "on_order_rollover", "po_number": "7800016O",
                    "item_key": KEY, "amount": -56.0, "unit": "cs",
                    "arrival_date": "2026-11-20T00:00:00",
                    "timestamp": "2026-11-25T09:00:00"}])
    g = next(p for p in c.get("/api/arrived-pos", headers=H).get_json()["pos"]
             if p["po_number"] == "7800016O")
    assert g["arrival_date"] == "2026-11-20T00:00:00"
    assert g["rolled_at"] == "2026-11-25T09:00:00"
