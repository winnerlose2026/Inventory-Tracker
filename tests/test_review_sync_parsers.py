"""SFTP CSV parsers + the apply-side guards they rely on (review, sync slice):
dated counts, partial-fill sums, order dates, variety spellings, and unit
conversion."""
import inventory_tracker as it
import sync_inventory as sync
from integrations.base import SyncItem
from integrations.email_scanner import EmailEvent
from integrations.parsers import parse_inventory_csv, parse_shipments_csv
from integrations.parsers._common import canonical_variety

from ingest_fakes import sku

KEY, REC = sku("Plain", "Ocala", "Ocala, FL", distributor="Cheney Brothers",
               qty=100.0, last_count_at="2026-11-20T12:00:00")


def _report():
    return {"unmatched": [], "changes": [], "updated": 0, "unchanged": 0,
            "source": "test"}


# --- finding 4: inventory CSV counts carry their date ---------------------

def test_inventory_csv_reads_as_of_column():
    csv = (b"variety,warehouse,on hand,as of\n"
           b"Plain,Ocala,40,2026-11-30 06:15\n")
    events, errors = parse_inventory_csv("Cheney Brothers", "inv.csv", csv)
    assert not errors
    assert events[0]["count_date"] == "2026-11-30T06:15:00"
    assert events[0]["parser_source"].startswith("inventory-csv")


def test_inventory_csv_falls_back_to_filename_date():
    csv = b"variety,warehouse,on hand\nPlain,Ocala,40\n"
    events, _ = parse_inventory_csv("Cheney Brothers", "ocala_inv_20261130.csv", csv)
    assert events[0]["count_date"] == "2026-11-30"


def test_inventory_csv_without_any_date_is_skipped_loudly():
    csv = b"variety,warehouse,on hand\nPlain,Ocala,40\n"
    events, errors = parse_inventory_csv("Cheney Brothers", "inv.csv", csv)
    assert events == [] and any("as-of date" in e for e in errors)


def test_undated_on_hand_is_refused_and_keeps_count_date():
    inv, usage = {KEY: dict(REC)}, []
    rep = _report()
    evt = EmailEvent(event_type="on_hand",
                     item=SyncItem(quantity=5, distributor="Cheney Brothers",
                                   variety="Plain", warehouse="Ocala, FL", unit="cs"),
                     source_message_id="sftp:x#1")
    sync._apply_email_event(evt, inv, usage, "2026-12-01T10:00:00", rep, False)
    assert inv[KEY]["quantity"] == 100.0
    assert inv[KEY]["last_count_at"] == "2026-11-20T12:00:00"
    assert rep["rejected"] and usage == []


# --- finding 5: shipments CSV ---------------------------------------------

def test_shipments_partial_fills_are_summed_and_order_date_mapped():
    csv = (b"po number,variety,warehouse,qty shipped,order date\n"
           b"PO77,Plain,Ocala,10,11/20/2026\n"
           b"PO77,Plain,Ocala,6,11/20/2026\n"
           b"PO77,Sesame,Ocala,4,11/20/2026\n")
    events, errors = parse_shipments_csv("Cheney Brothers", "ship.csv", csv)
    assert not errors
    by = {e["item"]["variety"]: e for e in events}
    assert by["Plain"]["item"]["quantity"] == 16
    assert by["Sesame"]["item"]["quantity"] == 4
    assert by["Plain"]["po_order_date"] == "2026-11-20"


# --- finding 6: variety spellings ------------------------------------------

def test_variety_spellings():
    for raw in ("WW Everything", "whole wht everything", "WHL WHT EVERYTHING",
                "W/W EVERYTHING"):
        assert canonical_variety(raw) == "Whole Wheat Everything", raw
    assert canonical_variety("POPPY") == "Poppy Seed"
    for raw in ("PUMPERNICKLE", "BAGEL, PRNKL 4.06 Z", "Pumpernickel"):
        assert canonical_variety(raw) == "Pumpernickel", raw
    assert canonical_variety("Everything") == "Everything"
    assert canonical_variety("WW") == "Whole Wheat"


# --- finding 7: units -----------------------------------------------------

def _each_evt(qty, case_size=None, unit="each"):
    return EmailEvent(event_type="on_hand",
                      item=SyncItem(quantity=qty, distributor="Cheney Brothers",
                                    variety="Plain", warehouse="Ocala, FL",
                                    unit=unit, case_size=case_size),
                      source_message_id="sftp:x#1",
                      count_date="2026-11-30T06:00:00")


def test_each_on_hand_converts_with_sku_case_size():
    inv, usage = {KEY: dict(REC, case_size=60)}, []
    sync._apply_email_event(_each_evt(600), inv, usage,
                            "2026-12-01T10:00:00", _report(), False)
    assert inv[KEY]["quantity"] == 10.0


def test_each_on_hand_without_case_size_is_refused():
    inv, usage = {KEY: dict(REC, case_size=None)}, []
    rep = _report()
    sync._apply_email_event(_each_evt(600), inv, usage,
                            "2026-12-01T10:00:00", rep, False)
    assert inv[KEY]["quantity"] == 100.0 and rep["rejected"]


def test_pound_restock_is_refused():
    inv, usage = {KEY: dict(REC)}, []
    rep = _report()
    evt = EmailEvent(event_type="restock",
                     item=SyncItem(quantity=50, distributor="Cheney Brothers",
                                   variety="Plain", warehouse="Ocala, FL", unit="lb"),
                     source_message_id="m1")
    sync._apply_email_event(evt, inv, usage, "2026-12-01T10:00:00", rep, False)
    assert inv[KEY]["quantity"] == 100.0 and rep["rejected"]


def test_csv_eaches_end_to_end_through_apply_events():
    it.save_inventory({KEY: dict(REC, case_size=60)})
    it.save_usage([])
    csv = (b"variety,warehouse,on hand,unit,as of\n"
           b"Plain,Ocala,120,each,2026-11-30T06:00:00\n")
    events, _ = parse_inventory_csv("Cheney Brothers", "inv.csv", csv)
    evts = [EmailEvent(event_type=e["event_type"], item=SyncItem(**e["item"]),
                       source_message_id=e["source_message_id"],
                       count_date=e["count_date"],
                       parser_source=e["parser_source"]) for e in events]
    sync._apply_events(evts, dry_run=False)
    assert it.load_inventory()[KEY]["quantity"] == 2.0
