"""Review fix (finding 5): Cheney stock-grid quantity heading selection."""
import io

import openpyxl

from integrations.cheney_inventory_report import _is_qty, parse_report_xlsx


def _wb(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def test_coverage_and_money_headings_are_not_quantity():
    for h in ("weeks on hand", "days on hand", "on hand value", "on hand $",
              "on hand cost", "on hand amount"):
        assert not _is_qty(h), h
    for h in ("stock", "cases on hand", "on hand quantity", "on hand"):
        assert _is_qty(h), h


def test_exact_stock_heading_wins_over_coverage_column_to_its_left():
    rows = [
        ["Item #", "Description", "Days On Hand", "On Hand Value", "Stock"],
        ["10153048", "BAGEL EVERYTHING PARBAKED", 9, 5520.0, 184],
        ["10153018", "BAGEL PLAIN PARBAKED", 7, 5430.0, 181],
    ]
    ev, _err = parse_report_xlsx(_wb(rows), "HHBagRVB6-8-2026.xlsx")
    assert {e["item"]["variety"]: e["item"]["quantity"] for e in ev} == {
        "Everything": 184, "Plain": 181}


def test_exact_heading_preferred_over_fuzzy_qty():
    rows = [
        ["Item #", "Description", "Qty", "Cases On Hand"],
        ["10153048", "BAGEL EVERYTHING PARBAKED", 1, 184],
    ]
    ev, _err = parse_report_xlsx(_wb(rows), "HHBagRVB6-8-2026.xlsx")
    assert [e["item"]["quantity"] for e in ev] == [184]
