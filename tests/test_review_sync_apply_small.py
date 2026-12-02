"""Small apply-path fixes (review, sync slice): usage clamp ledger, PO ETA
anchor day, missed-delivery marking only for counts that will apply, and
fallback dedupe for plain events with no message id."""
import inventory_tracker as it
import sync_inventory as sync
from integrations.base import SyncItem
from integrations.email_scanner import EmailEvent

from ingest_fakes import sku
from test_count_missed_confirmed_delivery import (
    COUNT_AT, DELIVERED, PO, SCREEN, WH, _count_evt, _inv, _key)


def _report():
    return {"unmatched": [], "changes": [], "updated": 0, "unchanged": 0,
            "source": "test", "by_event_type": {}}


# --- finding 9 -------------------------------------------------------------

def test_usage_clamped_at_zero_logs_what_actually_moved():
    key, rec = sku("Plain", "Ocala", "Ocala, FL", distributor="Cheney Brothers",
                   qty=12.0)
    inv, usage = {key: rec}, []
    evt = EmailEvent(event_type="usage",
                     item=SyncItem(quantity=30, distributor="Cheney Brothers",
                                   variety="Plain", warehouse="Ocala, FL", unit="cs"),
                     source_message_id="<u1>")
    sync._apply_email_event(evt, inv, usage, "2026-12-01T10:00:00", _report(), False)
    assert inv[key]["quantity"] == 0.0
    assert usage[0]["amount"] == 12.0


# --- finding 10 ------------------------------------------------------------

def test_eta_anchor_uses_local_received_day(monkeypatch):
    monkeypatch.setenv("PO_LEAD_DAYS", "30")
    key, rec = sku("Plain", "Manassas", "Manassas, VA", qty=10.0)
    inv, usage = {key: rec}, []
    # 9 pm Eastern on 11/23 is 02:00 UTC on 11/24.
    evt = EmailEvent(event_type="restock",
                     item=SyncItem(quantity=8, distributor="US Foods", variety="Plain",
                                   warehouse="Manassas, VA", unit="cs"),
                     source_message_id="<po>", po_number="P1", po_revision="0000001",
                     po_order_date="2026-11-20",
                     source_received_at="2026-11-24T02:00:00Z",
                     source_sender="buyer@usfoods.com")
    sync._apply_email_event(evt, inv, usage, "2026-11-24T03:00:00", _report(), False)
    assert inv[key]["on_order"][0]["eta"].startswith("2026-12-23")


# --- finding 11 ------------------------------------------------------------

def _houston(rank):
    arrival = it._parse_sane_dt(DELIVERED).isoformat()
    inv = _inv(count_at=COUNT_AT)
    usage = []
    for v, (hand, order, wk) in SCREEN.items():
        inv[_key(v)]["on_order"] = []
        inv[_key(v)]["quantity"] = float(hand + order)
        if rank is not None:
            inv[_key(v)]["last_count_rank"] = rank
        usage.append({"item_key": _key(v), "item_name": inv[_key(v)]["name"],
                      "amount": -float(order), "unit": "cs", "po_number": PO,
                      "po_revision": "0000005", "source": "on_order_rollover",
                      "arrival_date": arrival, "delivery_confirmed": True,
                      "timestamp": "2026-10-19T14:00:00", "warehouse": WH,
                      "note": f"PO {PO} arrived"})
    events = [_count_evt(v, h, w, COUNT_AT) for v, (h, o, w) in SCREEN.items()]
    return inv, usage, events


def test_count_that_will_be_skipped_does_not_mark_receipts():
    # Same count date, but a higher-trust count is already on file: the
    # incoming screenshot read is skipped, so it must not stamp receipts.
    inv, usage, events = _houston(rank=100)
    rep = _report()
    sync._mark_counts_that_missed_deliveries(events, inv, usage, rep,
                                             "2026-10-20T12:00:00")
    assert not rep.get("count_missed_delivery")
    assert not any(r.get("not_in_count_at") for r in usage)


def test_count_that_will_apply_still_marks_receipts():
    inv, usage, events = _houston(rank=None)
    rep = _report()
    sync._mark_counts_that_missed_deliveries(events, inv, usage, rep,
                                             "2026-10-20T12:00:00")
    assert rep.get("count_missed_delivery")
