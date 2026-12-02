"""Review fixes for integrations/usf_screenshot.py (findings 9, 10)."""
import json
from pathlib import Path

from integrations import usf_screenshot as S

FIX = Path(__file__).resolve().parent / "fixtures" / "usf_screenshot"


def _table(day="2026-10-13"):
    data = json.loads((FIX / f"houston_{day}.boxes.json").read_text())
    boxes = [S.Box(t, x0, x1, y0, y1, sc) for t, x0, x1, y0, y1, sc in data["boxes"]]
    return S.parse_buyer_screen(boxes, image_width=data["image_width"])


def test_screen_missing_one_expected_sku_is_blocked_and_names_it():
    """11 or 12 of 13 rows used to pass MIN_ROWS=10 silently."""
    table = _table()
    dropped = [r.usf_item_no for r in table.rows[:2]]
    table.rows = table.rows[2:]
    _rows, warnings = S.validate_table(table, "Houston, TX")
    w = [x for x in warnings if "missing" in x]
    assert w and all(d in w[0] for d in dropped), warnings


def test_full_screen_still_clean():
    _rows, warnings = S.validate_table(_table(), "Houston, TX")
    assert warnings == []


def test_reasonable_usage_line_forms_are_accepted():
    body = ("1055010 – 5 cases\n7095637 - 22 cs weekly\n2954526 5 cases a week\n"
            "1055061: 7 cs/wk\n")
    usage, unknown = S.parse_usage_lines(body)
    assert usage == {"1055010": 5.0, "7095637": 22.0, "2954526": 5.0,
                     "1055061": 7.0}, usage
    assert unknown == []


def test_unparseable_line_with_known_item_is_reported():
    body = "7309056 - about twenty or so\n1055010 – 5 cases a week\nThanks, Tom\n"
    usage, unknown = S.parse_usage_lines(body)
    assert usage == {"1055010": 5.0}
    assert S.unparsed_usage_lines(body) == ["7309056 - about twenty or so"]
    # a known item # with cases that are NOT a weekly rate is not usage
    assert S.parse_usage_lines("7095637 - 22 cases on order\n") == ({}, [])
    assert S.unparsed_usage_lines("7095637 - 22 cases on order\n") == [
        "7095637 - 22 cases on order"]


def test_process_message_surfaces_unparsed_usage_line():
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import usf_screenshot_ocr as R
    res = R.process_message({"body_text": "1055010 – 5 cases a week\n"
                                          "7309056 - twenty-two\n"}, "Houston, TX")
    assert any("7309056" in w and "not understood" in w for w in res["warnings"])
