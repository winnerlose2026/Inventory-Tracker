"""Review fixes for scripts/cheney_stock_ocr.py (findings 1, 8, 14)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import cheney_stock_ocr as C  # noqa: E402

ITEMS = ["10153043", "10153044", "10153045", "10153046", "10153047", "10153048",
         "10153034", "10153018", "10153019", "10153041", "10153049", "10153042"]

# Item # | Description | Brand | Pack | Size | UOM | Stock   (x0 of each column)
COLS = {"item": 10, "desc": 120, "brand": 320, "pack": 420, "size": 480,
        "uom": 560, "stock": 640}


def _tok(x, y, text, w=40):
    return (float(x), float(x + w), float(x + w / 2.0), float(y), text, 0.99)


def _table(stock_by_row, drop_stock_rows=()):
    toks = [_tok(COLS["item"], 10, "Item #"), _tok(COLS["desc"], 10, "Description"),
            _tok(COLS["brand"], 10, "Brand"), _tok(COLS["pack"], 10, "Pack"),
            _tok(COLS["size"], 10, "Size"), _tok(COLS["uom"], 10, "UOM"),
            _tok(COLS["stock"], 10, "Stock")]
    for i, (item, stock) in enumerate(zip(ITEMS, stock_by_row)):
        y = 40 + 25 * i
        toks += [_tok(COLS["item"], y, item), _tok(COLS["desc"], y, "BAGEL PARBAKED"),
                 _tok(COLS["brand"], y, "H&H"), _tok(COLS["pack"], y, "1", w=8),
                 _tok(COLS["size"], y, "60", w=14), _tok(COLS["uom"], y, "CS")]
        if i not in drop_stock_rows:
            toks.append(_tok(COLS["stock"] + 10, y, str(stock), w=14))
    return toks


def test_missing_stock_cell_blocks_row_instead_of_booking_pack_or_size():
    """Reproduction: 12-row table, the detector misses the lone Stock cell of
    one row. The old rule booked that row's Size/Pack as its stock silently."""
    stocks = [10 + n for n in range(12)]
    rows = C._rows_from_tokens(_table(stocks, drop_stock_rows={7}))
    assert len(rows) == 12
    missing = [r for r in rows if r["item"] == ITEMS[7]][0]
    assert missing["stock"] is None and "Stock column" in missing["problem"]
    good = {r["item"]: r["stock"] for r in rows if r["stock"] is not None}
    assert good == {it: s for i, (it, s) in enumerate(zip(ITEMS, stocks)) if i != 7}

    texts = [t[4] for t in _table(stocks, drop_stock_rows={7})]
    orig = C._ocr_page
    try:
        C._ocr_page = lambda png: (rows, texts)
        ev, warn, _n = C.events_from_image(b"png", "Ocala, FL", "2026-06-27")
    finally:
        C._ocr_page = orig
    assert len(ev) == 11 and ITEMS[7] not in {e["item"]["distributor_sku"] for e in ev}
    assert any(ITEMS[7] in w and "not committed" in w for w in warn), warn


def test_genuine_stock_of_1_and_60_still_read_from_stock_column():
    stocks = [1, 60] + [5] * 10
    rows = C._rows_from_tokens(_table(stocks))
    assert [r["stock"] for r in rows] == stocks
    assert all(not r["problem"] for r in rows)


def test_no_stock_header_blocks_every_row():
    toks = [t for t in _table([5] * 12) if t[4] != "Stock"]
    rows = C._rows_from_tokens(toks)
    assert rows and all(r["stock"] is None for r in rows)


def test_on_hand_count_date_is_sent_time_not_usage_period_end():
    rows = [{"desc": "", "item": it, "stock": 5, "min_score": 1.0, "problem": ""}
            for it in ITEMS]
    texts = ["Item #", "Description", "Stock"]
    orig = C._ocr_page
    try:
        C._ocr_page = lambda png: (rows, texts)
        ev, warn, _ = C.events_from_image(b"png", "Ocala, FL", "2026-06-27")
        assert warn == [] and all("count_date" not in e for e in ev)
        ev, warn, _ = C.events_from_image(b"png", "Ocala, FL", "2026-06-27",
                                          sent_at="2026-06-29T16:51:00Z")
        assert all(e["count_date"] == "2026-06-29T16:51:00Z" for e in ev)
    finally:
        C._ocr_page = orig


def test_dead_ocr_rows_helper_removed():
    assert not hasattr(C, "_ocr_rows")


def test_endpoint_ingest_dates_on_hand_by_email_received_time(monkeypatch):
    import ingest_cheney_stock_from_endpoint as E
    data = {"ok": True, "facilities": [{"warehouse": "Ocala, FL",
                                        "count_date": "2026-11-07",
                                        "received": "2026-11-09T16:51:00Z",
                                        "image_b64": "aGk="}]}
    monkeypatch.setattr(E, "_get", lambda base, token, path, timeout=90: data)
    posted = []
    monkeypatch.setattr(E, "_post", lambda base, token, payload, timeout=90: (
        posted.append(payload) or {"reports": [{"status": "ok", "updated": 1}]}))
    rows = [{"desc": "", "item": it, "stock": 5, "min_score": 1.0, "problem": ""}
            for it in ITEMS]
    monkeypatch.setattr(E.ocr, "_ocr_page", lambda png: (rows, ["Item #", "Stock"]))
    rc = E.main(["--api-token", "t", "--app-url", "https://app", "--commit"])
    assert rc == 0 and posted
    evs = posted[0]["events"]
    assert len(evs) == 12
    assert all(e["count_date"] == "2026-11-09T16:51:00Z" for e in evs)
