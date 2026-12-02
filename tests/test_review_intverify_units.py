"""Units on the email / CSV paths (int-verify review of the combined fixes).

* A hand-keyed body line ("Plain @ Ocala, FL: 30") is a CASE count. The body
  parser defaulted the unit to "each", and once sync_inventory started
  honouring evt.item.unit the 30 became 0.5 cs. Only a line that says
  each / ea / eaches is an each figure.
* An each-denominated row's weekly usage is in eaches too: it is converted
  with the same case size as the quantity (sync and the CSV / Cheney parsers).
"""
from __future__ import annotations

import inventory_tracker as it
import sync_inventory as sync
from integrations import email_scanner as ES
from integrations.base import SyncItem
from integrations.email_scanner import EmailEvent
from ingest_fakes import mime, sku

KEY, REC = sku("Plain", "Ocala", "Ocala, FL", distributor="Cheney Brothers", qty=50.0)


def _apply_body(text):
    it.save_inventory({KEY: dict(REC)})
    it.save_usage([])
    evts = ES.parse_message(mime("rep@cheneybrothers.com", "Ocala inventory",
                                 text=text))
    sync._apply_events(evts, dry_run=False, source="t")
    return it.load_inventory()[KEY]["quantity"]


def test_hand_keyed_body_line_is_a_case_count():
    assert _apply_body("Plain @ Ocala, FL: 30\n") == 30.0


def test_body_line_that_says_each_is_converted():
    assert _apply_body("Plain @ Ocala, FL: 120 each\n") == 2.0
    assert _apply_body("Plain @ Ocala, FL: 30 cs\n") == 30.0


def test_body_parser_unit_defaults_to_cases():
    _evt, _wh, items = ES._parse_body_items(
        "Plain @ Ocala, FL: 30\nSesame @ Ocala, FL: 120 ea\n", "Cheney Brothers",
        "on_hand")
    assert [(i.quantity, i.unit) for i in items] == [(30.0, "cs"), (120.0, "each")]


def test_each_event_converts_weekly_usage_with_the_same_case_size():
    evt = EmailEvent(event_type="on_hand",
                     item=SyncItem(quantity=600.0, distributor="Cheney Brothers",
                                   variety="Plain", warehouse="Ocala, FL",
                                   unit="each", weekly_usage=120.0),
                     source_message_id="m", source_subject="s", po_number="",
                     po_revision="", count_date="2026-11-30")
    out, err = sync._event_in_case_units(evt, {"unit": "cs", "case_size": 60})
    assert err == ""
    assert (out.item.quantity, out.item.unit, out.item.weekly_usage) == (10.0, "cs", 2.0)


def test_csv_each_uom_still_converts_quantity_and_usage():
    from integrations.parsers.inventory_csv import parse_inventory_csv
    csv = (b"variety,warehouse,quantity,unit,case_size,weekly_usage,as_of\n"
           b"Plain,Ocala,600,each,60,120,2026-11-30\n"
           b"Sesame,Ocala,12,cs,60,3,2026-11-30\n")
    events, errors = parse_inventory_csv("Cheney Brothers", "inv.csv", csv)
    got = {e["item"]["variety"]: (e["item"]["quantity"], e["item"]["unit"],
                                  e["item"]["weekly_usage"]) for e in events}
    assert got == {"Plain": (10.0, "cs", 2.0), "Sesame": (12.0, "cs", 3.0)}, (got, errors)


def test_usage_to_cases_matches_normalize_to_cases():
    from integrations.parsers._common import normalize_to_cases, usage_to_cases
    q, u = normalize_to_cases(600, "each", 60)
    assert (q, u) == (10.0, "cs") and usage_to_cases(120, "each", u, 60) == 2.0
    q, u = normalize_to_cases(600, "each", None)        # unknown size: unchanged
    assert u == "each" and usage_to_cases(120, "each", u, None) == 120
    assert usage_to_cases(5, "cs", "cs", 60) == 5
    assert usage_to_cases(None, "each", "cs", 60) is None
