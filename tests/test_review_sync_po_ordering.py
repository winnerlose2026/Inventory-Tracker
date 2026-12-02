"""PO copy ordering fixes (review, sync slice):

* an internal forward of a stale REPRINT must not win over the vendor's
  correction when both land in one scan batch, in either order;
* an OLDER vendor copy carrying a line a newer revision removed is not a
  "parser gain" -- it must not resurrect the line nor drop the newer rows.
"""
from datetime import datetime, timedelta, timezone

import inventory_tracker as it
import sync_inventory as sync
from integrations.base import SyncItem
from integrations.email_scanner import EmailEvent

from ingest_fakes import sku

WH = "Houston, TX"
DAY = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
VENDOR = "Tom Foley <tom.foley@usfoods.com>"
INTERNAL = "JD Gross <jd@hhbagels.com>"


def _seed():
    inv = {}
    for v in ("Plain", "Whole Wheat Everything", "Everything"):
        k, rec = sku(v, "Houston", WH, qty=50.0)
        inv[k] = rec
    it.save_inventory(inv)
    it.save_usage([])


def _doc(po, rev, at, sender, lines):
    return [EmailEvent(
        event_type="restock",
        item=SyncItem(quantity=q, distributor="US Foods", variety=v,
                      warehouse=WH, unit="cases"),
        source_message_id=f"<{po}-{rev}-{at}>", source_subject=f"PO {po}",
        po_number=po, po_revision=rev, po_order_date=DAY,
        source_received_at=at, source_sender=sender) for v, q in lines.items()]


def _pending(po):
    out = {}
    for item in it.load_inventory().values():
        for p in (item.get("on_order") or []):
            if p.get("po_number") == po:
                v = item["name"].split(" Bagel")[0]
                out[v] = out.get(v, 0.0) + float(p.get("qty") or 0)
    return out


# --- finding 2: batch newest-copy selection -------------------------------

def _batch(order):
    fwd = _doc("305202B2", "REPRINT", f"{DAY}T20:00:00Z", INTERNAL, {"Plain": 176.0})
    fix = _doc("305202B2", "0000003", f"{DAY}T19:05:00Z", VENDOR, {"Plain": 168.0})
    return fwd + fix if order == "fwd-first" else fix + fwd


def test_internal_forward_loses_to_vendor_copy_forward_first():
    _seed()
    rep = sync._apply_events(_batch("fwd-first"), dry_run=False)
    assert _pending("305202B2") == {"Plain": 168.0}, rep
    row = [p for i in it.load_inventory().values() for p in i["on_order"]][0]
    assert row["source_sender"] == VENDOR
    assert row["po_revision"] == "0000003"


def test_internal_forward_loses_to_vendor_copy_vendor_first():
    _seed()
    sync._apply_events(_batch("vendor-first"), dry_run=False)
    assert _pending("305202B2") == {"Plain": 168.0}


def test_internal_only_batch_still_books():
    _seed()
    sync._apply_events(_doc("X1", "", f"{DAY}T20:00:00Z", INTERNAL,
                            {"Plain": 10.0}), dry_run=False)
    assert _pending("X1") == {"Plain": 10.0}


# --- finding 3: older copy is not a "gained SKU" ---------------------------

OLD = {"Plain": 32.0, "Whole Wheat Everything": 32.0}
NEW = {"Plain": 40.0}


def test_older_copy_does_not_resurrect_removed_line_pending():
    _seed()
    sync._apply_events(_doc("505876B2", "0000006", f"{DAY}T17:03:00Z", VENDOR, OLD),
                       dry_run=False)
    sync._apply_events(_doc("505876B2", "0000003", f"{DAY}T18:20:00Z", VENDOR, NEW),
                       dry_run=False)
    assert _pending("505876B2") == NEW
    rep = sync._apply_events(
        _doc("505876B2", "0000006", f"{DAY}T17:03:00Z", VENDOR, OLD), dry_run=False)
    assert _pending("505876B2") == NEW, rep
    assert rep.get("reparse_gain_refused")
    assert not rep.get("reparse_gained_skus")
    revs = {p["po_revision"] for i in it.load_inventory().values()
            for p in i["on_order"]}
    assert revs == {"0000003"}


def test_older_copy_does_not_book_removed_line_on_arrived_po():
    _seed()
    inv = it.load_inventory()
    plain = next(k for k in inv if k.startswith("plain"))
    # PO already arrived: rev 0000003 @18:20 rolled into on-hand.
    it.save_usage([{
        "item_key": plain, "item_name": inv[plain]["name"], "amount": -40.0,
        "unit": "cs", "timestamp": f"{DAY}T23:00:00", "po_number": "505876B2",
        "po_revision": "0000003", "source": "on_order_rollover",
        "source_received_at": f"{DAY}T18:20:00Z", "source_sender": VENDOR,
        "warehouse": WH, "note": f"PO 505876B2 rolled over, ETA {DAY}",
    }])
    rep = sync._apply_events(
        _doc("505876B2", "0000006", f"{DAY}T17:03:00Z", VENDOR, OLD), dry_run=False)
    assert _pending("505876B2") == {}, rep
    assert not rep.get("gained_booked")


def test_same_document_reparse_gain_still_applies():
    _seed()
    at = f"{DAY}T17:03:00Z"
    sync._apply_events(_doc("P9", "0000002", at, VENDOR, {"Plain": 8.0}), dry_run=False)
    rep = sync._apply_events(_doc("P9", "0000002", at, VENDOR,
                                  {"Plain": 8.0, "Everything": 4.0}), dry_run=False)
    assert rep.get("reparse_gained_skus")
    assert _pending("P9") == {"Plain": 8.0, "Everything": 4.0}
