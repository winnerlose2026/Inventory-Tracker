"""The Inventory On Order date matches the Pending POs arrival.

12/7: Manassas PO 2326935O read "est. 12/12" in the On Order column (ship +
transit stored on the PO lines) while Pending POs showed Lineage's 12/8 7:30
appointment. Both now use the appointment.
"""
import sys

sys.path.insert(0, ".")

import blueprints.inventory as binv
from blueprints.inventory import _enrich_on_order


def _line(po, arr="2026-12-12T00:00:00", src="ship+transit"):
    return {"po_number": po, "qty": 56, "arrival_date": arr, "eta": arr,
            "arrival_source": src}


def test_lineage_appointment_wins_over_stored_estimate():
    item = _enrich_on_order({"name": "Plain Bagel 4oz [USF - Manassas]",
                             "on_order": [_line("2326935O")]},
                            {"2326935O": "2026-12-08T07:30:00"})
    assert item["on_order_next_arrival"] == "2026-12-08T07:30:00"
    assert item["on_order_next_kind"] == "appointment"


def test_po_number_normalised_and_other_pos_untouched():
    item = _enrich_on_order({"name": "x", "on_order": [_line(" 2326935o "), _line("999", "2026-12-20T00:00:00")]},
                            {binv._norm_po_safe("2326935O"): "2026-12-08T07:30:00"})
    assert item["on_order_next_arrival"] == "2026-12-08T07:30:00"
    later = _enrich_on_order({"name": "x", "on_order": [_line("999", "2026-12-20T00:00:00")]},
                             {"2326935O": "2026-12-08T07:30:00"})
    assert later["on_order_next_arrival"] == "2026-12-20T00:00:00"
    assert later["on_order_next_kind"] == "estimate"


def test_only_scheduled_records_become_appointments(monkeypatch):
    import inventory_tracker
    monkeypatch.setattr(inventory_tracker, "load_po_delivery", lambda: {
        "2326935O": {"status": "scheduled", "delivery_appt": "2026-12-08T07:30:00-05:00"},
        "111": {"status": "requested"},
        "222": {"status": "delivered", "delivery_appt": "2026-12-01T08:00:00-05:00"},
    })
    appts = binv._lineage_appointments()
    assert list(appts) == [binv._norm_po_safe("2326935O")]
    assert appts[binv._norm_po_safe("2326935O")].startswith("2026-12-08T07:30")


def test_tracking_read_error_is_not_fatal(monkeypatch):
    import inventory_tracker
    def boom():
        raise OSError("disk")
    monkeypatch.setattr(inventory_tracker, "load_po_delivery", boom)
    assert binv._lineage_appointments() == {}
