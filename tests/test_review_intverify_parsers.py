"""Parser regressions (int-verify review of the combined fixes).

* USF typed usage: free text after the per-week qualifier is fine again
  ("... a week Plain", "... a week, thanks", "... cases every week"); an
  "on order" line is still refused; an unreadable line drops only itself.
* USF / Cheney on-hand headings: "On Hand Today" / "On Hand Monday" are
  counts; only days-of-supply headings are coverage.
* USF "Weekly Sales" is case usage; "sales" is money only with $ / amount /
  value / revenue.
* Production sheets: "PARB-SESAME SEED" is Sesame and "EVERYTHING SALT" is
  Everything, as at c4bf4e6.
"""
from __future__ import annotations

import sys
from pathlib import Path

from integrations import cheney_inventory_report as C
from integrations import usf_screenshot as S
from integrations import usfoods_inventory_report as U

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))


def test_usage_lines_with_trailing_text_parse():
    body = ("1055010 – 5 cases a week Plain\n"
            "1055061 - 7 cases a week (plain)\n"
            "1137644 - 3 cases a week, thanks\n"
            "2954526 - 4 cs per week - plain bagels\n"
            "7095637 - 22 cases every week\n")
    usage, unknown = S.parse_usage_lines(body)
    assert usage == {"1055010": 5.0, "1055061": 7.0, "1137644": 3.0,
                     "2954526": 4.0, "7095637": 22.0}, usage
    assert unknown == [] and S.unparsed_usage_lines(body) == []


def test_on_order_lines_are_still_refused():
    for line in ("7095637 - 22 cases on order", "7095637 - 22 cases on order this week",
                 "7095637 - 5 cs on hand this week"):
        assert S.parse_usage_lines(line + "\n") == ({}, []), line
        assert S.unparsed_usage_lines(line + "\n") == [line]


def test_one_unreadable_line_drops_only_itself():
    import usf_screenshot_ocr as R
    res = R.process_message({"body_text": "1055010 – 5 cases a week, thanks\n"
                                          "7309056 - twenty-two\n",
                             "sent": "2026-12-01T14:00:00Z"}, "Houston, TX")
    assert res["usage"] == {"1055010": 5.0}
    assert res["status"] == "usage-only" and len(res["events"]) == 1
    assert any("7309056" in w for w in res["warnings"])


def test_on_hand_day_headings_are_counts():
    for h in ("On Hand Today", "Cases On Hand Today", "On Hand Monday",
              "On Hand (Sunday)"):
        assert U.looks_on_hand(U._norm(h), h), h
        assert C._is_qty(h.lower()), h


def test_days_of_supply_headings_are_not_counts():
    for h in ("Days On Hand", "Days OH", "DOH", "Days of Supply", "Days Supply",
              "Weeks On Hand", "Wks On Hand"):
        assert not U.looks_on_hand(U._norm(h), h), h
        assert not C._is_qty(h.lower()), h


def test_weekly_sales_is_usage_not_money():
    for h in ("Weekly Sales", "Weekly Sales (Cases)", "Avg Weekly Sales"):
        assert U.looks_usage(U._norm(h), h), h
    for h in ("Weekly Sales $", "Sales Amount", "Sales Revenue", "Sales Value"):
        assert not U.looks_usage(U._norm(h), h), h


def test_production_seed_and_salt_aliases():
    from integrations.production_pdf_parser import _normalize_variety
    assert _normalize_variety("PARB-SESAME SEED") == ("Sesame", True)
    assert _normalize_variety("SESAME SEED") == ("Sesame", True)
    assert _normalize_variety("EVERYTHING SALT") == ("Everything", True)
    assert _normalize_variety("PARB-EVERYTHING SALT") == ("Everything", True)
    # the stricter fallback still holds for real qualifiers
    assert _normalize_variety("WHT EVERYTHING")[0] == "In-House Inventory"
