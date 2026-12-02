#!/usr/bin/env python3
"""Review fixes for /api/admin/production/renormalize-varieties:
  * derived (assorted) groups keep each variety's own lot, two assorted rows
    stay two groups, and intact groups are left untouched;
  * a line whose variety changes gets its lot re-paired from the sheet's
    lots via the mfg code, or is flagged instead of keeping a wrong lot.
"""
import sys
sys.path.insert(0, ".")

import blueprints.production as prod
import inventory_tracker as it
from app import app


def _run(monkeypatch, records):
    monkeypatch.setattr(it, "load_production", lambda: records)
    monkeypatch.setattr(it, "save_production", lambda d: None)
    # admin route: a full-scope key counts as admin
    monkeypatch.setenv("INVENTORY_API_TOKEN", "admin-key")
    with app.test_request_context(json={}, headers={"X-Inventory-Token": "admin-key"}):
        resp = prod.api_admin_production_renormalize_varieties()
    return resp.get_json(), records


def _d(v, cs, lot=""):
    return {"variety": v, "raw_variety": "ASSORTED", "derived_from": "ASSORTED",
            "cs_count": cs, "lot_number": lot}


def test_rebuilt_assorted_group_keeps_each_varietys_lot(monkeypatch):
    # Row 1 (24 cs) collapsed to "Assorted" except it still carries lots;
    # Row 2 (8 cs) is an intact split.
    row1 = [_d("Plain", 6, "115009152026"), _d("Sesame", 6, "115309152026"),
            _d("Everything", 6, "115809152026"), _d("Assorted", 6, "")]
    row2 = [_d("Plain", 2, "115009162026"), _d("Sesame", 2, "115309162026"),
            _d("Everything", 2, "115809162026"), _d("Cinnamon Raisin", 2, "115509162026")]
    rec = {"po_number": "P", "lines": row1 + row2, "total_cases": 32,
           "unmapped_varieties": []}
    _run(monkeypatch, [rec])
    lines = rec["lines"]
    assert len(lines) == 8                      # two rows, not merged into one
    assert sum(L["cs_count"] for L in lines) == 32
    by_lot = {L["lot_number"]: (L["variety"], L["cs_count"]) for L in lines
              if L["lot_number"]}
    # intact row untouched
    assert by_lot["115009162026"] == ("Plain", 2)
    assert by_lot["115509162026"] == ("Cinnamon Raisin", 2)
    # rebuilt row: each variety kept its OWN lot (not group[0]'s)
    assert by_lot["115309152026"] == ("Sesame", 6)
    assert by_lot["115809152026"] == ("Everything", 6)
    cr1 = [L for L in lines if L["variety"] == "Cinnamon Raisin" and L["cs_count"] == 6]
    assert cr1 and cr1[0]["lot_number"] != "115009152026"


def test_intact_group_is_not_rewritten(monkeypatch):
    row = [_d("Plain", 6, "A"), _d("Sesame", 6, "B"), _d("Everything", 6, "C"),
           _d("Cinnamon Raisin", 6, "D")]
    rec = {"po_number": "P", "lines": [dict(x) for x in row], "total_cases": 24,
           "unmapped_varieties": []}
    out, _ = _run(monkeypatch, [rec])
    assert out["lines_changed"] == 0
    assert [L["lot_number"] for L in rec["lines"]] == ["A", "B", "C", "D"]


def test_changed_variety_is_repaired_from_sheet_lots(monkeypatch):
    rec = {"po_number": "P", "total_cases": 8, "unmapped_varieties": ["PARB-WHEAT EVERYTHING"],
           "sheet_lots": ["115809152026", "115709152026"],
           "lines": [
               {"variety": "Everything", "raw_variety": "PARB-EVERYTHING",
                "cs_count": 4, "lot_number": "115809152026"},
               {"variety": "In-House Inventory", "raw_variety": "PARB-WHEAT EVERYTHING",
                "cs_count": 4, "lot_number": ""}]}
    out, _ = _run(monkeypatch, [rec])
    ww = rec["lines"][1]
    assert ww["variety"] == "Whole Wheat Everything"
    assert ww["lot_number"] == "115709152026"
    assert "lot_unpaired" not in ww
    assert out["lots_repaired"] == 1


def test_changed_variety_without_a_matching_lot_is_flagged(monkeypatch):
    rec = {"po_number": "P", "total_cases": 4, "unmapped_varieties": [],
           "lines": [{"variety": "Plain", "raw_variety": "PARB-ONION",
                      "cs_count": 4, "lot_number": "115009152026"}]}
    out, _ = _run(monkeypatch, [rec])
    L = rec["lines"][0]
    assert L["variety"] == "Onion"
    assert L["lot_number"] == "" and L["lot_unpaired"] is True
    assert out["lines_without_lot"] == 1


def test_parser_records_sheet_lots():
    from integrations.production_pdf_parser import parse_production_text
    import integrations.production_store as ps
    text = ("CS Count SKU\n24 CS PARB-ONION\n24 Total CasesOCALA.PO.054511751617\n"
            "Lot#\n115109152026\n115709152026\n")
    sheet = parse_production_text(text, subject="Daily Production OCALA.PO.054511751617",
                                  received_at="2026-09-16T18:00:00Z")
    rec = ps.record_from_sheet(sheet, message_id="<x>")
    assert rec["sheet_lots"] == ["115109152026", "115709152026"]
