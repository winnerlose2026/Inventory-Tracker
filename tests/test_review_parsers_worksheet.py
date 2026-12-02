"""Review fixes for integrations/bagel_inventory_worksheet.py (findings 4, 7, 14)."""
import io

import openpyxl

from integrations import bagel_inventory_worksheet as W


def _sheet(date_labels, rows):
    """date_labels: one label per (CS OH, USE) pair; rows: [usf, mfg, desc, (oh, use)...]."""
    wb = openpyxl.Workbook()
    ws = wb.active
    top = ["DATE", "", ""]
    head = ["USF #", "MFG #", "DESCRIPTION"]
    for lab in date_labels:
        top += [lab, ""]
        head += ["CS OH", "WKLY USE"]
    ws.append(top)
    ws.append(head)
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def _parse(data):
    return W.parse_worksheet_xlsx(data, distributor="US Foods", warehouse="Chicago, IL")


def test_newer_week_with_yearless_or_text_label_wins_over_older_dated_week():
    for new_label in ("6/15", "June 15", "6.15", "this week"):
        data = _sheet(["6.8.26", new_label],
                      [["1055064", 1150, "BAGEL, PLAIN", 48, 6, 30, 7]])
        ws = _parse(data)
        assert [(l.cases_on_hand, l.weekly_usage) for l in ws.lines] == [(30, 7)], new_label
        assert ws.snapshot_label == new_label


def test_warns_when_chosen_pair_is_not_rightmost_populated():
    data = _sheet(["6.15.26", "6.8.26"],
                  [["1055064", 1150, "BAGEL, PLAIN", 48, 6, 30, 7]])
    ws = _parse(data)
    assert ws.lines[0].cases_on_hand == 48
    assert any("rightmost" in w for w in ws.warnings), ws.warnings


def test_normal_dated_sheet_has_no_warning():
    data = _sheet(["6.1.26", "6.8.26", "6.15.26"],
                  [["1055064", 1150, "BAGEL, PLAIN", 40, 5, 48, 6, None, None]])
    ws = _parse(data)
    assert ws.lines[0].cases_on_hand == 48 and ws.warnings == []


def test_duplicate_variety_rows_dropped_and_reported():
    data = _sheet(["6.8.26"], [["1055064", 1150, "BAGEL, PLAIN", 48, 6],
                               ["", 1150, "BAGEL, PLAIN 2", 0, 6],
                               ["", 1158, "BAGEL, EVERYTHING", 20, 4]])
    ws = _parse(data)
    assert [l.variety for l in ws.lines] == ["Everything"]
    assert any("duplicate variety 'Plain'" in w for w in ws.warnings), ws.warnings


def test_unused_num_re_removed():
    assert not hasattr(W, "_NUM_RE")
