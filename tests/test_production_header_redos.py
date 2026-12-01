"""The production-sheet header match must stay linear on hostile text."""
import time

from integrations.production_pdf_parser import _match_header, parse_production_text


def test_header_captures_total_warehouse_and_po():
    got = _match_header("noise\n120 Total Cases CW-MID-ATL.PO.AB1234\nmore")
    assert got == (120, "CW-MID-ATL", "AB1234")


def test_header_absorbs_lot_digits_before_warehouse():
    got = _match_header("45 Total Cases 7 LA MIRADA .PO . X9")
    assert got[0] == 45
    assert got[1].strip() == "LA MIRADA"
    assert got[2] == "X9"


def test_header_needs_digits_before_anchor():
    assert _match_header("Total Cases NY.PO.A1") is None


def test_header_skips_anchor_without_tail_and_finds_next():
    got = _match_header("3 Total Cases oops\n8 Total Cases NY.PO.Z1")
    assert got == (8, "NY", "Z1")


def test_parse_uses_header():
    sheet = parse_production_text("10 Total Cases NY.PO.Q7\n")
    assert (sheet.total_cases, sheet.warehouse_raw, sheet.po_number) == (10, "NY", "Q7")


def test_header_match_is_linear_on_crafted_text():
    n = 200_000
    for text in (
        "9" * n,
        "9 total cases" + " " * n,
        "9 total casesa" + " " * n,
        "9 Total Cases" * 20000,
        ("9 " * n),
    ):
        t0 = time.perf_counter()
        _match_header(text)
        assert time.perf_counter() - t0 < 2.0


def test_header_lot_digits_and_digit_runs_after_anchor():
    assert _match_header("5 Total Cases 12 345 NY.PO.A1") is None  # lot # is one run
    assert _match_header("5 Total Cases 12 NY.PO.A1") == (5, "NY", "A1")
    n = 200_000
    for text in ("5 Total Cases " + "9" * n, ("5 Total Cases " + "9" * 50 + " ") * 4000):
        t0 = time.perf_counter()
        assert _match_header(text) is None
        assert time.perf_counter() - t0 < 2.0
