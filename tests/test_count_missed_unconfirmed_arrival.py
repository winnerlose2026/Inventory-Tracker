"""A same-day count that plainly predates an UNCONFIRMED arrival must not
swallow it.

Punta Gorda, PO 064511790048 (112 cs: Plain 32, Everything 56, Asiago 16,
Onion 8). Lineage's appointment was 2026-12-07 08:30 ET; the PO was marked
Arrived and rolled in at 18:52. Cheney's stock sheet (sent 14:42 ET the same
day) counted 110 cs across those four SKUs -- right on the no-delivery
projection (~106) and nowhere near the 218 cs on-hand with it. The calendar-
day rule called the receipt "inside" the count and the 112 cs vanished. The
old physical test (counted < receipt) could not see it: 110 vs 112.
"""
from __future__ import annotations

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import inventory_tracker as it
import sync_inventory as sync
from core.util import count_missed_delivery

PO = "064511790048"
WH = "Punta Gorda, FL"
COUNT_AT = "2026-12-07T19:42:35Z"
# variety: (on-hand before the count incl. receipt, PO line, counted, cs/wk)
LINES = {"Plain": (80.29, 32, 46, 12), "Everything": (73.29, 56, 23, 12),
         "Asiago": (43.14, 16, 30, 6), "Onion": (21.71, 8, 11, 2)}


def _key(v):
    return f"{v} Bagel 4oz [CB - Punta Gorda]".lower()


def test_projection_catches_a_count_the_size_of_the_po():
    lines = [{"receipt": o, "counted": c, "weekly_usage": w, "before": b}
             for b, o, c, w in LINES.values()]
    missed, why = count_missed_delivery(lines, 14.0)
    assert missed and "without the delivery" in why
    # Without ``before`` the old test alone cannot tell (110 vs 112).
    assert not count_missed_delivery(
        [{k: v for k, v in l.items() if k != "before"} for l in lines], 14.0)[0]


def test_projection_leaves_a_count_that_holds_the_po():
    lines = [{"receipt": o, "counted": b - 1, "weekly_usage": w, "before": b}
             for b, o, c, w in LINES.values()]
    assert not count_missed_delivery(lines, 14.0)[0]


def _setup(tmp: Path, monkeypatch, counted_fn, arrived=True):
    monkeypatch.setenv("DATA_DIR", str(tmp))
    monkeypatch.setattr(it, "DATA_DIR", tmp)
    monkeypatch.setattr(it, "INVENTORY_FILE", tmp / "inventory.json")
    monkeypatch.setattr(it, "USAGE_FILE", tmp / "usage.json")
    monkeypatch.setattr(sync, "INVENTORY_FILE", tmp / "inventory.json", raising=False)
    monkeypatch.setattr(it, "load_po_delivery", lambda: {})
    inv, usage = {}, []
    for v, (before, order, counted, wk) in LINES.items():
        inv[_key(v)] = {
            "name": f"{v} Bagel 4oz [CB - Punta Gorda]",
            "distributor": "Cheney Brothers", "warehouse": WH, "unit": "cs",
            "quantity": float(before), "weekly_usage": float(wk),
            "last_count_at": "2026-11-29T12:40:43Z",
            "last_count_qty": float(counted + 15), "on_order": []}
        usage.append({"item_key": _key(v), "item_name": inv[_key(v)]["name"],
                      "amount": -float(order), "unit": "cs", "po_number": PO,
                      "po_revision": "", "source": "on_order_rollover",
                      "arrival_date": "2026-12-07T00:00:00",
                      "arrival_confirmed": arrived,
                      "timestamp": "2026-12-07T18:52:29", "warehouse": WH,
                      "note": f"PO {PO} arrived (ETA 2026-12-07)"})
    it.save_inventory(inv)
    it.save_usage(usage)
    from integrations.base import SyncItem
    from integrations.email_scanner import EmailEvent
    return [EmailEvent(
        event_type="on_hand",
        item=SyncItem(quantity=counted_fn(b, o, c), distributor="Cheney Brothers",
                      variety=v, warehouse=WH, unit="cases", weekly_usage=w),
        source_message_id="cheney-1207", source_subject="Usage & Stock @Cheney",
        count_date=COUNT_AT, source_received_at=COUNT_AT,
        source_sender="ross@cheneybrothers.com")
        for v, (b, o, c, w) in LINES.items()]


def test_same_day_count_without_the_po_keeps_the_receipt(monkeypatch):
    with TemporaryDirectory() as td:
        events = _setup(Path(td), monkeypatch, lambda b, o, c: c)
        rep = sync._apply_events(events, dry_run=False)
        after = it.load_inventory()
        assert after[_key("Plain")]["quantity"] == 46 + 32
        assert after[_key("Everything")]["quantity"] == 23 + 56
        assert rep.get("count_missed_delivery")
        # A re-read of the same sheet moves nothing.
        sync._apply_events(events, dry_run=False)
        assert it.load_inventory()[_key("Plain")]["quantity"] == 46 + 32


def test_same_day_count_that_holds_the_po_absorbs_it(monkeypatch):
    with TemporaryDirectory() as td:
        events = _setup(Path(td), monkeypatch, lambda b, o, c: round(b))
        rep = sync._apply_events(events, dry_run=False)
        assert it.load_inventory()[_key("Plain")]["quantity"] == 80
        assert not rep.get("count_missed_delivery")


def test_eta_guess_rollover_is_left_to_the_count(monkeypatch):
    """A PO that rolled in on a guessed ETA has no arrival evidence: the
    same-day count that lacks it is the truth and absorbs it."""
    with TemporaryDirectory() as td:
        events = _setup(Path(td), monkeypatch, lambda b, o, c: c, arrived=False)
        rep = sync._apply_events(events, dry_run=False)
        assert not rep.get("count_missed_delivery")
        assert it.load_inventory()[_key("Plain")]["quantity"] == 46


def test_real_downward_correction_is_not_called_missed():
    # 300 on hand with a 100 cs receipt (200 without); the shelf really holds
    # the receipt but earlier stock had drifted 80 high: count 220.
    line = {"receipt": 100, "counted": 220, "weekly_usage": 0, "before": 300}
    assert not count_missed_delivery([line], 14.0)[0]
    # A count on the no-receipt figure is still missed.
    assert count_missed_delivery([dict(line, counted=203)], 14.0)[0]


def test_second_same_day_po_does_not_hide_a_held_one(monkeypatch):
    """Two 100 cs POs on 50 cs of stock (250). The count of 145 holds one
    of them; each PO is judged against the figure without ALL receipts."""
    with TemporaryDirectory() as td:
        tmp = Path(td)
        events = _setup(tmp, monkeypatch, lambda b, o, c: c)
        inv, usage = it.load_inventory(), it.load_usage()
        k = _key("Plain")
        for kk in list(inv):
            if kk != k:
                del inv[kk]
        usage = [u for u in usage if u["item_key"] == k]
        events = [e for e in events if e.item.variety == "Plain"]
        inv[k]["quantity"] = 250.0
        usage[0]["amount"] = -100.0
        usage.append(dict(usage[0], po_number="OTHERPO2"))
        events[0].item.quantity = 145.0
        events[0].item.weekly_usage = 0.0
        inv[k]["weekly_usage"] = 0.0
        it.save_inventory(inv)
        it.save_usage(usage)
        rep = sync._apply_events(events, dry_run=False)
        assert not rep.get("count_missed_delivery")
        assert it.load_inventory()[k]["quantity"] == 145
# ---------------------------------------------------------------------------
# Rollover path: the count is on file first, then an operator marks the PO
# Arrived (dated the count's day).
# ---------------------------------------------------------------------------

def _counted_inv(counted_fn, operator=True, with_check=True):
    inv = {}
    for v, (before, order, counted, wk) in LINES.items():
        projected = before - order            # what we expected without the PO
        c = counted_fn(projected, order, counted)
        entry = {"po_number": PO, "po_revision": "", "qty": float(order), "unit": "cs",
                 "ordered_at": "2026-11-12T00:00:00", "eta": "2026-12-07T00:00:00",
                 "source_received_at": "2026-11-13T19:38:51Z",
                 "source_sender": "donotreply@cheneybrothers.com"}
        if operator:
            entry.update(arrival_date="2026-12-07T00:00:00",
                         arrival_source="operator", arrival_confirmed=True)
        inv[_key(v)] = {
            "name": f"{v} Bagel 4oz [CB - Punta Gorda]",
            "distributor": "Cheney Brothers", "warehouse": WH, "unit": "cs",
            "quantity": float(c), "weekly_usage": float(wk),
            "last_count_at": COUNT_AT, "last_count_qty": float(c),
            "on_order": [entry]}
        if with_check:
            inv[_key(v)]["count_check"] = {"count_at": COUNT_AT,
                                           "projected": round(projected, 2)}
    return inv


def _roll(monkeypatch, inv):
    monkeypatch.setattr(it, "load_po_delivery", lambda: {})
    it._rollover_on_order(inv)
    usage: list = []
    it._append_rollover_usage(inv, usage)
    return usage


def test_operator_arrival_after_a_count_without_it_rolls_in(monkeypatch):
    inv = _counted_inv(lambda p, o, c: c)
    usage = _roll(monkeypatch, inv)
    assert inv[_key("Plain")]["quantity"] == 46 + 32
    assert inv[_key("Everything")]["quantity"] == 23 + 56
    assert {r["source"] for r in usage} == {"on_order_rollover"}
    assert all(r.get("not_in_count_at") == COUNT_AT for r in usage)
    # A re-read of the same sheet keeps the receipt on top of it.
    assert sync._receipts_after_count(usage, _key("Plain"), COUNT_AT, WH) == 32


def test_operator_arrival_inside_the_count_is_absorbed(monkeypatch):
    inv = _counted_inv(lambda p, o, c: round(p + o))
    usage = _roll(monkeypatch, inv)
    assert inv[_key("Plain")]["quantity"] == round(80.29)
    assert {r["source"] for r in usage} == {"on_order_absorbed"}


def test_an_eta_only_rollover_keeps_the_day_rule(monkeypatch):
    inv = _counted_inv(lambda p, o, c: c, operator=False)
    usage = _roll(monkeypatch, inv)
    assert inv[_key("Plain")]["quantity"] == 46
    assert {r["source"] for r in usage} == {"on_order_absorbed"}


def test_no_recorded_projection_keeps_the_day_rule(monkeypatch):
    inv = _counted_inv(lambda p, o, c: c, with_check=False)
    usage = _roll(monkeypatch, inv)
    assert inv[_key("Plain")]["quantity"] == 46
    assert {r["source"] for r in usage} == {"on_order_absorbed"}


def test_operator_arrival_with_a_big_shrink_count_is_absorbed(monkeypatch):
    # Count holds the PO but sits 10 cs/SKU under the with-PO projection
    # (178 vs 218; no-PO figure 106): a real correction, not a missed PO.
    inv = _counted_inv(lambda p, o, c: round(p + o) - 10)
    usage = _roll(monkeypatch, inv)
    assert {r["source"] for r in usage} == {"on_order_absorbed"}


def test_operator_arrival_is_judged_by_the_projection_alone():
    # SKU was at 0; 112 cs marked Arrived; 12 cs used before the count, which
    # shows 100 and holds the PO. No delivery time, so no burn allowance: the
    # physical "cannot contain it" test must not apply.
    line = {"receipt": 112, "counted": 100, "weekly_usage": 0, "before": 112}
    assert count_missed_delivery([line], 0.0)[0]
    assert not count_missed_delivery([line], 0.0, projection_only=True)[0]
    # A count on the no-receipt figure is still caught.
    assert count_missed_delivery([dict(line, counted=3)], 0.0,
                                 projection_only=True)[0]


def test_small_receipt_held_by_the_count_is_not_called_missed():
    # 20 cs delivery, 50 cs/wk burn, count 48 h later shows 120 = the
    # with-receipt figure. The burn tolerance (30.6) spans both figures.
    line = {"receipt": 20, "counted": 120, "weekly_usage": 50, "before": 120}
    assert not count_missed_delivery([line], 48.0)[0]
    assert count_missed_delivery([dict(line, counted=101)], 48.0)[0]


def test_eta_receipt_on_top_of_the_count_leaves_the_confirmed_one_absorbed(
        monkeypatch):
    """50 cs of old stock, a Lineage-confirmed 100 cs at 10:00, an ETA-guess
    100 cs dated the next day (on top of the count): on-hand 250. The 14:42
    count shows 150 and holds the confirmed PO; the ETA row must come out of
    the no-receipt figure too, or both receipts would be kept on top."""
    with TemporaryDirectory() as td:
        events = _setup(Path(td), monkeypatch, lambda b, o, c: c)
        inv, usage = it.load_inventory(), it.load_usage()
        k = _key("Plain")
        for kk in list(inv):
            if kk != k:
                del inv[kk]
        events = [e for e in events if e.item.variety == "Plain"]
        confirmed = [u for u in usage if u["item_key"] == k][0]
        confirmed.update(amount=-100.0, delivery_confirmed=True,
                         arrival_date="2026-12-07T10:00:00",
                         arrival_confirmed=False)
        eta = dict(confirmed, po_number="ETAPO", amount=-100.0,
                   arrival_date="2026-12-08T00:00:00")
        eta.pop("delivery_confirmed")
        inv[k]["quantity"] = 250.0
        inv[k]["weekly_usage"] = 0.0
        events[0].item.quantity = 150.0
        events[0].item.weekly_usage = 0.0
        it.save_inventory(inv)
        it.save_usage([confirmed, eta])
        rep = sync._apply_events(events, dry_run=False)
        assert not rep.get("count_missed_delivery")
        assert it.load_inventory()[k]["quantity"] == 250


def test_eta_guess_row_inside_the_count_does_not_hide_a_held_po(monkeypatch):
    """50 cs of old stock, a Lineage-confirmed 100 cs and an ETA-guess 100 cs
    both dated the count's day: on-hand 250. The 14:42 count shows 150 (the
    ETA truck has not come). Every live receipt comes out of the no-receipt
    figure, so the count is seen to hold the confirmed PO and is not called
    missed; on-hand follows the count."""
    with TemporaryDirectory() as td:
        events = _setup(Path(td), monkeypatch, lambda b, o, c: c)
        inv, usage = it.load_inventory(), it.load_usage()
        k = _key("Plain")
        for kk in list(inv):
            if kk != k:
                del inv[kk]
        events = [e for e in events if e.item.variety == "Plain"]
        confirmed = [u for u in usage if u["item_key"] == k][0]
        confirmed.update(amount=-100.0, delivery_confirmed=True,
                         arrival_date="2026-12-07T10:00:00",
                         arrival_confirmed=False)
        eta = dict(confirmed, po_number="ETAPO", amount=-100.0,
                   arrival_date="2026-12-07T00:00:00")
        eta.pop("delivery_confirmed")
        inv[k]["quantity"] = 250.0
        inv[k]["weekly_usage"] = 0.0
        events[0].item.quantity = 150.0
        events[0].item.weekly_usage = 0.0
        it.save_inventory(inv)
        it.save_usage([confirmed, eta])
        rep = sync._apply_events(events, dry_run=False)
        assert not rep.get("count_missed_delivery")
        assert it.load_inventory()[k]["quantity"] == 150


def test_old_receipts_already_in_the_last_count_do_not_hide_a_missed_po(monkeypatch):
    """Nearly every SKU has earlier POs in the ledger. Those dated before the
    item's last count are part of that count, so they must not come out of the
    no-receipt figure: the same-day count that lacks the new PO is still seen
    as missed and the receipt stays on top."""
    with TemporaryDirectory() as td:
        events = _setup(Path(td), monkeypatch, lambda b, o, c: c)
        usage = it.load_usage()
        old = []
        for n in range(20):
            for u in list(usage):
                old.append(dict(u, po_number=f"OLD{n}", amount=-112.0,
                                arrival_date="2026-11-10T00:00:00",
                                timestamp="2026-11-10T18:00:00"))
        it.save_usage(usage + old)
        rep = sync._apply_events(events, dry_run=False)
        after = it.load_inventory()
        assert rep.get("count_missed_delivery")
        assert after[_key("Plain")]["quantity"] == 46 + 32
        assert after[_key("Everything")]["quantity"] == 23 + 56
