"""Review fixes for integrations/usfoods_inventory_report.py (findings 3, 5, 7)."""
import io

import openpyxl

from integrations import usfoods_inventory_report as R


def _xlsx(header, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(header)
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def _html(header, rows):
    tr = lambda cells: "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"  # noqa: E731
    return "<table>" + tr(header) + "".join(tr(r) for r in rows) + "</table>"


def test_money_and_price_columns_are_not_averaged_into_weekly_usage():
    """Reproduction: 'Average Cost', 'Last Week Sold $' and 'Avg Price' were
    averaged with the real demand column -> 148.17 instead of 5."""
    header = ["APN", "Description", "Manufacturer Product Number", "On Hand Quantity",
              "Average Cost", "Weekly Average Demand (Last 4 Weeks)",
              "Last Week Sold $", "Avg Price"]
    rows = [[7095637, "BAGEL, PLAIN", 1150, 2, 31.5, 5, 525.0, 31.17]]
    rep = R.parse_report_xlsx(_xlsx(header, rows))
    assert [(l.variety, l.cases_on_hand, l.weekly_usage) for l in rep.lines] == [("Plain", 2, 5)]
    assert rep.warnings == [], rep.warnings


def test_two_usage_columns_pick_one_and_warn():
    header = ["APN", "Description", "Cases On Hand", "4 Wk Avg Sold",
              "Weekly Average Demand (Last 4 Weeks)"]
    rep = R.parse_report_xlsx(_xlsx(header, [[7095637, "BAGEL, PLAIN", 20, 9, 6]]))
    assert rep.lines[0].weekly_usage == 6
    assert any("several usage columns" in w for w in rep.warnings), rep.warnings


def test_days_on_hand_and_money_on_hand_are_not_the_count():
    for bad in ("Days On Hand", "On Hand $", "OH $", "On Hand Value", "Weeks On Hand"):
        assert not R.looks_on_hand(R._norm(bad), bad), bad
    # money/coverage column LEFT of the real count must not win
    header = ["APN", "Description", "On Hand $", "Days On Hand", "Cases On Hand", "Cases"]
    rep = R.parse_report_xlsx(_xlsx(header, [[7095637, "BAGEL, PLAIN", 640.0, 12, 20, 4]]))
    assert [(l.cases_on_hand, l.weekly_usage) for l in rep.lines] == [(20, 4)]
    html = _html(["ITEM", "Vendor#", "Description", "OH $", "On Hand", "Forecast 6/1/2026"],
                 [["7095637", "1150", "BAGEL, PLAIN", "640.00", "20", "4"]])
    rep = R.parse_report_html(html)
    assert [l.cases_on_hand for l in rep.lines] == [20]


def test_exact_on_hand_heading_preferred_over_fuzzy():
    header = ["APN", "Description", "Hand Count Adj", "Cases On Hand", "Cases"]
    rep = R.parse_report_xlsx(_xlsx(header, [[7095637, "BAGEL, PLAIN", 3, 20, 4]]))
    assert rep.lines[0].cases_on_hand == 20


def test_mfg_disagreeing_with_item_blocks_the_row_html_and_xlsx():
    html = _html(["ITEM", "Vendor#", "Description", "Cases On Hand", "Forecast 6/1/2026"],
                 [["7095637", "1158", "BAGEL, PLAIN", "20", "4"],     # 7095637 is 1150
                  ["7309056", "1158", "BAGEL, EVTHG", "9", "3"]])
    rep = R.parse_report_html(html)
    assert [l.variety for l in rep.lines] == ["Everything"]
    assert any("7095637" in w and "1150" in w and "not applied" in w for w in rep.warnings)

    header = ["APN", "Description", "Manufacturer Product Number", "On Hand Quantity",
              "Weekly Average Demand (Last 4 Weeks)"]
    rep = R.parse_report_xlsx(_xlsx(header, [[7095637, "BAGEL, PLAIN", 1158, 2, 5],
                                             [7309056, "BAGEL, EVTHG", 1158, 9, 3]]))
    assert [l.variety for l in rep.lines] == ["Everything"]
    assert any("7095637" in w for w in rep.warnings)


def test_duplicate_varieties_dropped_and_reported():
    html = _html(["ITEM", "Vendor#", "Description", "Cases On Hand", "Forecast 6/1/2026"],
                 [["7095637", "1150", "BAGEL, PLAIN", "20", "4"],
                  ["", "1150", "BAGEL, PLAIN 2", "0", "4"],
                  ["7309056", "1158", "BAGEL, EVTHG", "9", "3"]])
    rep = R.parse_report_html(html)
    assert [l.variety for l in rep.lines] == ["Everything"]
    assert any("duplicate variety 'Plain'" in w for w in rep.warnings), rep.warnings

    header = ["APN", "Description", "Cases On Hand", "Cases"]
    rep = R.parse_report_xlsx(_xlsx(header, [[7095637, "BAGEL, PLAIN", 20, 4],
                                             [7095637, "BAGEL, PLAIN", 0, 4]]))
    assert rep is not None and rep.lines == []
    assert any("duplicate variety 'Plain'" in w for w in rep.warnings)


def test_unused_num_re_removed():
    assert not hasattr(R, "_NUM_RE")
