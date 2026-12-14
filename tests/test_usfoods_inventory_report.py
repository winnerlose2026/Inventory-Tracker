"""Tests for the US Foods "Weekly Bagel Inventory & Usage Report" body parser.

Covers the standalone parser (HTML + text fallback, nearest-week selection,
variety resolution via Vendor#/MFG and the USF-item fallback) and the
email_scanner integration (an inline-table message from a known rep yields
on_hand events with weekly_usage, keyed to the rep's warehouse).

Run:  python3 test_usfoods_inventory_report.py
"""

import email

from integrations import usfoods_inventory_report as R
from integrations.email_scanner import parse_message_with_errors


# Two weeks of forecast is enough to exercise nearest-week selection. The
# nearest week (earliest date, 5/31/2026) must win over 6/7/2026.
HEADER = ("ITEM", "Vendor#", "Description", "CURRENT ON HAND",
          "ON ORDER ETA 6/10", "Forecast 5/31/2026", "Forecast 6/7/2026")

ROWS = [
    # item,    vendor#, description,                     OH,  OO, wk1,    wk2
    ("1055010", "1184", "BAGEL, EGG 4.06 Z UNSL HEAT &",  23,  16, 5.39,  5.54),
    ("7095637", "1150", "BAGEL, PLN 4.25 Z UNSL PARBK",   81,  96, 22.28, 22.9),
    ("7309056", "1158", "BAGEL, EVTHG 4 Z UNSL PARBK",   101,  96, 24.8,  25.49),
    ("2954526", "1155", "BAGEL, CIN RAI 4.75 Z UNSL",     29,  40, 9.75,  10.02),
]

SENDER = "maria.hernandez@usfoods.com"


def _html(rows=ROWS, header=HEADER, include_quoted=True):
    def row_html(cells):
        return "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
    table = "<table>" + row_html(header)
    for r in rows:
        table += row_html(r)
    table += "</table>"
    # A quoted older report (ITEM / CURRENT ON HAND only) sits below the
    # latest reply -- the parser must take the FIRST (top) table.
    quoted = ""
    if include_quoted:
        quoted = ("<table>"
                  "<tr><td>ITEM</td><td>CURRENT ON HAND</td><td>5/24/2026</td></tr>"
                  "<tr><td>1055010</td><td>25</td><td>5.14</td></tr>"
                  "</table>")
    return f"<html><body><p>Here is the information today.</p>{table}{quoted}</body></html>"


def _text(rows=ROWS, header=HEADER):
    """Outlook flattens the table to one cell per line, blank-separated."""
    cells = list(header)
    for r in rows:
        cells.extend(str(c) for c in r)
    return "Here is the information today.\n\n" + "\n\n".join(str(c) for c in cells) + "\n"


def _mime(html=None, text=None, sender=SENDER,
          subject="RE: Weekly Bagel Inventory & Usage Report — H&H Bagels"):
    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f'"Hernandez, Maria" <{sender}>'
    msg["To"] = "JD Gross <JD@hhbagels.com>"
    msg["Message-ID"] = "<test-report@usfoods.com>"
    msg.set_content(text or "see html")
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return email.message_from_bytes(bytes(msg))


def test_sender_resolves_to_zebulon():
    dist, wh = R.warehouse_for_sender(f'"Hernandez, Maria" <{SENDER}>')
    assert dist == "US Foods", dist
    assert wh == "Zebulon, NC", wh
    # Unknown sender -> (None, None)
    assert R.warehouse_for_sender("someone@example.com") == (None, None)
    print("ok: sender resolves to Zebulon, NC")


def test_parse_html_nearest_week_and_varieties():
    rep = R.parse_report_html(_html(), distributor="US Foods", warehouse="Zebulon, NC")
    assert rep is not None
    assert rep.week_label == "Forecast 5/31/2026", rep.week_label
    assert rep.unmapped_codes == [], rep.unmapped_codes
    assert len(rep.lines) == len(ROWS), len(rep.lines)
    by_variety = {L.variety: L for L in rep.lines}
    assert by_variety["Plain"].cases_on_hand == 81
    assert by_variety["Plain"].weekly_usage == round((22.28 + 22.9) / 2, 2)  # avg of the forecast weeks
    assert by_variety["Egg"].weekly_usage == round((5.39 + 5.54) / 2, 2)
    assert by_variety["Everything"].cases_on_hand == 101
    assert by_variety["Plain"].usf_item_no == "7095637"
    print("ok: HTML parse picks nearest week + resolves all varieties")


def test_parse_html_ignores_quoted_older_report():
    # Top table has CURRENT ON HAND for Egg = 23; the quoted table says 25.
    rep = R.parse_report_html(_html(include_quoted=True))
    egg = next(L for L in rep.lines if L.variety == "Egg")
    assert egg.cases_on_hand == 23, egg.cases_on_hand
    print("ok: parses the latest (top) table, not the quoted one")


def test_text_fallback():
    rep = R.parse_report_text(_text(), distributor="US Foods", warehouse="Zebulon, NC")
    assert rep is not None
    assert len(rep.lines) == len(ROWS), len(rep.lines)
    by_variety = {L.variety: L for L in rep.lines}
    assert by_variety["Plain"].cases_on_hand == 81
    assert by_variety["Plain"].weekly_usage == round((22.28 + 22.9) / 2, 2)
    print("ok: text fallback parses rows + avg usage")


def test_usf_item_fallback_without_vendor_column():
    """Original format (no Vendor# column) still resolves via USF item #."""
    header = ("ITEM", "CURRENT ON HAND", "5/31/2026", "6/7/2026")
    rows = [("7095637", 81, 22.28, 22.9), ("1055010", 23, 5.39, 5.54)]
    rep = R.parse_report_html(_html(rows=rows, header=header, include_quoted=False),
                              distributor="US Foods", warehouse="Zebulon, NC")
    assert rep is not None, "should still parse a Vendor#-less report"
    assert rep.unmapped_codes == [], rep.unmapped_codes
    varieties = {L.variety for L in rep.lines}
    assert {"Plain", "Egg"} <= varieties, varieties
    print("ok: USF item-number fallback resolves varieties without Vendor#")


def test_scanner_integration_emits_on_hand_events():
    msg = _mime(html=_html(), text=_text())
    events, errors, cw_pos = parse_message_with_errors(msg)
    assert not cw_pos
    assert errors == [], errors
    assert len(events) == len(ROWS), (len(events), errors)
    for e in events:
        assert e.event_type == "on_hand", e.event_type
        assert e.item.distributor == "US Foods"
        assert e.item.warehouse == "Zebulon, NC"
        assert e.item.unit == "cs"
        assert e.item.case_size == R.CASE_SIZE
        assert e.item.weekly_usage is not None
    plain = next(e for e in events if e.item.variety == "Plain")
    assert plain.item.quantity == 81
    assert plain.item.weekly_usage == round((22.28 + 22.9) / 2, 2)
    assert plain.item.distributor_sku == "7095637"
    print("ok: scanner emits on_hand events w/ weekly_usage for a known rep")


def test_scanner_text_only_message():
    """Some clients send text/plain only -- the fallback must still fire."""
    msg = _mime(html=None, text=_text())
    events, errors, _ = parse_message_with_errors(msg)
    assert errors == [], errors
    assert len(events) == len(ROWS), (len(events), errors)
    print("ok: scanner handles a text-only report via the fallback")


def test_scanner_unknown_rep_surfaces_error():
    msg = _mime(html=_html(), sender="newrep@usfoods.com")
    events, errors, _ = parse_message_with_errors(msg)
    assert events == [], events
    assert any("unknown rep" in e for e in errors), errors
    print("ok: unknown rep surfaces an error instead of silently dropping")


def test_scanner_ignores_unrelated_mail():
    msg = _mime(html="<html><body><p>Lunch at noon?</p></body></html>",
                text="Lunch at noon?", subject="lunch")
    events, errors, _ = parse_message_with_errors(msg)
    assert events == [], events
    assert errors == [], errors
    print("ok: unrelated mail produces no events and no noise")


def _manassas_xlsx_bytes():
    """Build an in-memory "Product Usage" .xlsx mirroring the Manassas layout:
    Product Number / Cases (one-week usage) / Cases On Hand, no Vendor# column.
    """
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Product Usage"
    ws.append(["Time Frame May 24 - 31", "Customer Name", "Customer Number",
               "Product Number", "Product Description", "Cases", None,
               "Cases On Hand"])
    data = [
        # product#,  description,                     cases used, on hand
        ("7095637", "BAGEL, PLN 4.25 Z UNSL PARBK",   7, 32),
        ("7928199", "BAGEL, ONION 4.25 Z UNSL PARBK", 0, 21),   # zero usage
        ("1528283", "BAGEL, POPPY SEED 4.25 Z UNSL",  4, 7),
    ]
    for item, desc, used, oh in data:
        ws.append(["Total Time Frame", "HH BAGELS", "91634139", item, desc,
                   used, None, oh])
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def _mime_xlsx(xlsx_bytes, sender="jasmin.gomez@usfoods.com",
               subject="HH Bagels Report"):
    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f'"Gomez, Jasmin" <{sender}>'
    msg["To"] = "jd@hhbagels.com"
    msg["Message-ID"] = "<test-xlsx@usfoods.com>"
    msg.set_content("Please see attached.")
    msg.add_attachment(
        xlsx_bytes, maintype="application",
        subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="HH Bagels Report.xlsx",
    )
    return email.message_from_bytes(bytes(msg))


def test_xlsx_product_usage_parser():
    rep = R.parse_report_xlsx(_manassas_xlsx_bytes(),
                              distributor="US Foods", warehouse="Manassas, VA")
    assert rep is not None
    assert rep.unmapped_codes == [], rep.unmapped_codes
    assert len(rep.lines) == 3, len(rep.lines)
    bv = {L.variety: L for L in rep.lines}
    assert bv["Plain"].cases_on_hand == 32
    assert bv["Plain"].weekly_usage == 7          # "Cases" = cases used = usage
    assert bv["Onion"].weekly_usage == 0          # zero usage is valid
    assert bv["Poppy Seed"].cases_on_hand == 7
    assert bv["Plain"].mfg_code == "1150"         # resolved via USF item #
    print("ok: xlsx Product Usage parser (Cases=usage, Cases On Hand=on hand)")


def test_scanner_xlsx_attachment_known_rep():
    msg = _mime_xlsx(_manassas_xlsx_bytes())
    events, errors, cw = parse_message_with_errors(msg)
    assert not cw
    assert errors == [], errors
    assert len(events) == 3, (len(events), errors)
    for e in events:
        assert e.event_type == "on_hand"
        assert e.item.distributor == "US Foods"
        assert e.item.warehouse == "Manassas, VA"
        assert e.item.unit == "cs"
        assert e.item.case_size == R.CASE_SIZE
    plain = next(e for e in events if e.item.variety == "Plain")
    assert plain.item.quantity == 32
    assert plain.item.weekly_usage == 7
    print("ok: scanner ingests Manassas .xlsx report for a known rep")


def test_scanner_xlsx_unknown_rep_surfaces_error():
    msg = _mime_xlsx(_manassas_xlsx_bytes(), sender="newcoord@usfoods.com")
    events, errors, _ = parse_message_with_errors(msg)
    assert events == [], events
    assert any("unknown rep" in e for e in errors), errors
    print("ok: unknown rep .xlsx report surfaces an error")


def _sm_inventory_xlsx_bytes():
    """Build an in-memory La Mirada "SM Inventory" .xlsx: SKU (variety name) /
    US Foods Number / CURR OH / Forecast, plus the extra analysis columns and a
    trailing total row that must be ignored."""
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["US FOODS - SM Inventory"])
    ws.append(["SKU", "US Foods Number", None, "CURR OH", "Forecast", None,
               "Weeks on Hand", "WOH plus next PO", "next PO", None,
               "After next PO", "Pot Forecast on Hand", "Pot  weeks OH"])
    rows = [
        # SKU,        usf#,      curr_oh, forecast
        ("Plain",                7095637, 173, 60),
        ("Poppy",                1528283, 50,  20),   # canonical -> Poppy Seed
        ("Whole Wheat Everything", 1137644, 133, 15),
    ]
    for sku, usf, oh, fc in rows:
        ws.append([sku, usf, None, oh, fc, None, 2.8, 5.1, 100, None, 300,
                   999, 9.9])   # Pot Forecast on Hand=999 must NOT be on_hand
    ws.append([None, "total", None, 356, 95])   # total row -> skipped
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def test_xlsx_sm_inventory_parser():
    rep = R.parse_report_xlsx(_sm_inventory_xlsx_bytes(),
                              distributor="US Foods", warehouse="La Mirada, CA")
    assert rep is not None
    assert rep.unmapped_codes == [], rep.unmapped_codes
    assert len(rep.lines) == 3, len(rep.lines)          # total row excluded
    bv = {L.variety: L for L in rep.lines}
    assert bv["Plain"].cases_on_hand == 173             # CURR OH, not Pot=999
    assert bv["Plain"].weekly_usage == 60               # Forecast column
    assert bv["Poppy Seed"].cases_on_hand == 50         # SKU "Poppy" -> canonical
    assert bv["Whole Wheat Everything"].weekly_usage == 15
    print("ok: xlsx SM Inventory parser (CURR OH / Forecast, total row skipped)")


def test_scanner_sm_inventory_known_rep_no_worksheet_misfire():
    # Subject matches the worksheet heuristic; the report parser must claim it
    # first so the worksheet branch does NOT emit a spurious unknown-rep error.
    msg = _mime_xlsx(_sm_inventory_xlsx_bytes(), sender="sam.travlos@usfoods.com",
                     subject="RE: Weekly Bagel Inventory & Usage Report — H&H Bagels")
    events, errors, cw = parse_message_with_errors(msg)
    assert not cw
    assert errors == [], errors
    assert len(events) == 3, (len(events), errors)
    for e in events:
        assert e.event_type == "on_hand"
        assert e.item.warehouse == "La Mirada, CA"
        assert e.item.unit == "cs"
    plain = next(e for e in events if e.item.variety == "Plain")
    assert plain.item.quantity == 173 and plain.item.weekly_usage == 60
    print("ok: scanner ingests La Mirada SM Inventory; no worksheet misfire")


def _assortment_tool_xlsx_bytes():
    """Build an in-memory USF "Assortment Management Tool" .xlsx mirroring the
    Alcoa/Knoxville export: a stack of single-cell summary sheets first, with
    the line-item grid on a LATER sheet (so the parser must scan past the
    active sheet). The grid carries a datetime "Date Updated" column, a
    "Market|APN" column that must NOT be read as the item #, the bare "APN"
    item #, "Manufacturer Product Number" (the H&H mfg code), "On Hand
    Quantity", "On Order Quantity" and "Weekly Average Demand (Last 4 Weeks)".
    """
    import io
    import datetime
    import openpyxl
    wb = openpyxl.Workbook()
    # Repurpose the default (active) sheet as the first summary sheet, then add
    # more summary sheets -- none of these is the data grid.
    first = wb.active
    first.title = "DATA LAST REFRESHED"
    first.append(["Max of Date Updated"])
    first.append([datetime.datetime(2026, 6, 1)])
    for name, val in (("QOH", 164), ("QOO", 112), ("APN Count", 13)):
        ws = wb.create_sheet(name)
        ws.append([name])
        ws.append([val])
    # The data grid, created LAST so it is not the active sheet.
    data = wb.create_sheet("ASSORTMENT MANAGEMENT TOOL D")
    data.append(["Date Updated", "Region Name", "Area Name", "Market Name",
                 "Market|APN", "PIM Superclass", "PIM Class", "APN",
                 "Description", "Manufacturer Product Number", "Sales Pack Size",
                 "On Hand Quantity", "On Order Quantity",
                 "Weekly Average Demand (Last 4 Weeks)"])
    rows = [
        # apn,     mfg,    description,                       OH, OO, wkly
        (7095637, "1150", "BAGEL, PLAIN 4.25 OZ UNSLICED",     2, 56, 5),
        (7309056, "1158", "BAGEL, EVERYTHING 4 OZ UNSLICED",  31, 32, 5.5),
        (1055074, "1189", "BAGEL, JALAPENO CHEDDAR WHEAT",    22,  8, 2.25),
        (7928199, "1151", "BAGEL, ONION 4.25 OZ UNSLICED",     8,  0, 0.5),
    ]
    dt = datetime.datetime(2026, 6, 1)
    for apn, mfg, desc, oh, oo, wkly in rows:
        data.append([dt, "SOUTHEAST", "VOLUNTEER STATE", "KNOXVILLE (6H, 2270)",
                     f"2270|{apn}", "GROCERY - REF & FROZEN", "GROCERY, REF & FZN",
                     apn, desc, mfg, "10/6/4.25 OZ", oh, oo, wkly])
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def test_sender_resolves_to_alcoa():
    for addr in ("kimberly.cobb@usfoods.com", "christy.dunn@usfoods.com"):
        dist, wh = R.warehouse_for_sender(f"<{addr}>")
        assert dist == "US Foods", (addr, dist)
        assert wh == "Alcoa, TN", (addr, wh)
    print("ok: Cobb + Dunn resolve to Alcoa, TN")


def test_xlsx_assortment_management_tool_parser():
    rep = R.parse_report_xlsx(_assortment_tool_xlsx_bytes(),
                              distributor="US Foods", warehouse="Alcoa, TN")
    assert rep is not None, "Assortment Management Tool grid (non-active sheet) not found"
    assert rep.unmapped_codes == [], rep.unmapped_codes
    assert len(rep.lines) == 4, len(rep.lines)
    bv = {L.variety: L for L in rep.lines}
    assert bv["Plain"].cases_on_hand == 2            # On Hand Quantity
    assert bv["Plain"].weekly_usage == 5             # Weekly Average Demand
    assert bv["Plain"].on_order == 56                # On Order Quantity (informational)
    assert bv["Plain"].mfg_code == "1150"            # via Manufacturer Product Number
    assert bv["Plain"].usf_item_no == "7095637"      # bare APN, not "2270|..."
    assert bv["Everything"].weekly_usage == 5.5
    assert bv["Jalapeno Cheddar"].cases_on_hand == 22
    print("ok: xlsx Assortment Management Tool parser (non-active sheet, APN/MFG/Weekly Avg Demand)")


def test_scanner_assortment_tool_cobb_known_rep():
    # Subject matches the worksheet heuristic; the report parser must claim it
    # first so the worksheet branch does NOT emit a spurious unknown-rep error.
    msg = _mime_xlsx(_assortment_tool_xlsx_bytes(),
                     sender="kimberly.cobb@usfoods.com",
                     subject="Re: Weekly Bagel Inventory & Usage Report — H&H Bagels")
    events, errors, cw = parse_message_with_errors(msg)
    assert not cw
    assert errors == [], errors
    assert len(events) == 4, (len(events), errors)
    for e in events:
        assert e.event_type == "on_hand"
        assert e.item.distributor == "US Foods"
        assert e.item.warehouse == "Alcoa, TN"
        assert e.item.unit == "cs"
        assert e.item.case_size == R.CASE_SIZE
    plain = next(e for e in events if e.item.variety == "Plain")
    assert plain.item.quantity == 2
    assert plain.item.weekly_usage == 5
    assert plain.item.distributor_sku == "7095637"
    print("ok: scanner ingests Cobb's Assortment Management Tool .xlsx -> Alcoa, TN")


def _mime_dated(subject, date_hdr, html=None, text=None, sender=SENDER):
    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f'"Hernandez, Maria" <{sender}>'
    msg["To"] = "JD Gross <JD@hhbagels.com>"
    msg["Date"] = date_hdr
    msg["Message-ID"] = "<test-report-dated@usfoods.com>"
    msg.set_content(text or "see html")
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return email.message_from_bytes(bytes(msg))


def test_count_date_from_subject_helper():
    from integrations.email_scanner import _count_date_from_subject as f
    assert f("Weekly Bagel Inventory & Usage Report \u2014 H&H Bagels - 6/29/26") == "2026-06-29"
    assert f("Weekly Bagel Inventory & Usage Report \u2014 H&H Bagels - 6/8/26") == "2026-06-08"
    assert f("Re: Weekly Bagel Inventory & Usage Report \u2014 H&H Bagels") == ""   # no date
    assert f("USF PO 899412 5O 06/17/26 H&H BAGELS") == ""                          # not a worksheet
    print("ok: _count_date_from_subject parses the trailing report date")


def test_count_date_uses_subject_not_late_send():
    # Rep counts for Monday 6/8 but emails it Tuesday 6/9 -> count date must be
    # 6/8 (subject), not 6/9 (send).
    msg = _mime_dated("Weekly Bagel Inventory & Usage Report \u2014 H&H Bagels - 6/8/26",
                      "Tue, 09 Jun 2026 13:52:32 +0000", html=_html(), text=_text())
    events, errors, _ = parse_message_with_errors(msg)
    assert errors == [], errors
    assert events, "expected on_hand events"
    for e in events:
        assert (e.count_date or "")[:10] == "2026-06-08", e.count_date
    print("ok: subject count date beats a late send date")


def test_count_date_survives_rfc2047_encoded_subject():
    # Outlook RFC2047-encodes the whole subject because of the em-dash; the
    # scanner must decode it before reading the count date (regression: the
    # encoded header hid the date, so count_date fell back to the send time).
    from email.header import Header
    enc = Header("Weekly Bagel Inventory & Usage Report \u2014 H&H Bagels - 6/8/26", "utf-8").encode(maxlinelen=500)
    msg = _mime_dated(enc, "Tue, 09 Jun 2026 13:52:32 +0000", html=_html(), text=_text())
    events, errors, _ = parse_message_with_errors(msg)
    assert errors == [], errors
    assert events, "expected on_hand events"
    for e in events:
        assert (e.count_date or "")[:10] == "2026-06-08", e.count_date
    print("ok: count date decoded from an RFC2047-encoded subject")


def test_count_date_falls_back_to_send_when_no_subject_date():
    msg = _mime_dated("RE: Weekly Bagel Inventory & Usage Report \u2014 H&H Bagels",
                      "Tue, 09 Jun 2026 13:52:32 +0000", html=_html(), text=_text())
    events, errors, _ = parse_message_with_errors(msg)
    assert errors == [], errors
    assert events
    for e in events:
        assert (e.count_date or "").startswith("2026-06-09"), e.count_date
    print("ok: falls back to send date when subject has no date")


def _manassas_metric_source_xlsx_bytes():
    """New 'Customer Metric Source' layout (seen 7/6/26): singular 'Case on
    Hand' header, explicit 'Mfg Code' column, 'APN #' item column."""
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customer Metric Source "
    ws.append(["Customer Name (#)", "Product Description", "APN #",
               "Pack Size", "Mfg Code", "Cases", "Case on Hand "])
    for row in [
        ("HH BAGELS (91634139)", "BAGEL, EVTHG 4 Z UNSL PARBK", "7309056", "10/6/4.25 OZ", "1158", "17", "32"),
        ("HH BAGELS (91634139)", "BAGEL, PLN 4.25 Z UNSL PARBK", "7095637", "10/6/4.25 OZ", "1150", "12", "29"),
        ("HH BAGELS (91634139)", "BAGEL, SESME 4.25 Z UNSL PARBK", "6950804", "10/6/4.25 OZ", "1153", "6", "12"),
    ]:
        ws.append(list(row))
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def test_xlsx_case_on_hand_metric_source_layout():
    # Regression: 'Case on Hand' (singular) was not recognized as an on-hand
    # column, so Manassas' 7/6 'Customer Metric Source' report parsed to
    # nothing and sat in the unparsed queue. Now it parses; variety resolves
    # from the explicit Mfg Code column.
    rep = R.parse_report_xlsx(_manassas_metric_source_xlsx_bytes(),
                              distributor="US Foods", warehouse="Manassas, VA")
    assert rep is not None, "Case on Hand / Mfg Code layout must parse"
    assert rep.unmapped_codes == [], rep.unmapped_codes
    bv = {L.variety: L for L in rep.lines}
    assert bv["Everything"].cases_on_hand == 32
    assert bv["Everything"].weekly_usage == 17     # "Cases" = cases used
    assert bv["Everything"].mfg_code == "1158"
    assert bv["Plain"].cases_on_hand == 29
    print("ok: xlsx 'Case on Hand' / 'Mfg Code' Metric Source layout parses")


def test_manassas_mdc_customercontact_sender_maps():
    # The Manassas "Product Usage Report" now comes from the USF Sales-
    # Coordination alias (Stephanie Warfle, MDC). It must resolve to Manassas
    # so the weekly report ingests instead of sitting unparsed.
    dist, wh = R.warehouse_for_sender('"Warfle, Stephanie" <usfcustomercontact@usfoods.com>')
    assert (dist, wh) == ("US Foods", "Manassas, VA"), (dist, wh)
    print("ok: usfcustomercontact alias maps to Manassas")


# --- 2026-10-12 Manassas "Customer Metric Source" + encoded filename ---------
def _customer_metric_xlsx_bytes():
    """Jasmin's 10/12/2026 layout: Customer Name (#) | Product Description |
    APN # | Pack Size | Mfg Code | Cases | Cases on Hand  (trailing space)."""
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customer Metric Source"
    ws.append(["Customer Name (#)", "Product Description", "APN #", "Pack Size",
               "Mfg Code", "Cases", "Cases on Hand "])
    for apn, desc, mfg, used, oh in [
            ("7309056", "BAGEL, EVTHG 4 Z UNSL PARBK", "1158", 13, 34),
            ("7095637", "BAGEL, PLN 4.25 Z UNSL PARBK", "1150", 13, 13),
            ("1055074", "BAGEL, JLP CHEDR CHS WHEAT Z &", "1189", 1, 15)]:
        ws.append(["HH BAGELS (91634139)", desc, apn, "10/6/4.25 OZ", mfg, used, oh])
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def _mime_raw_filename(xlsx_bytes, raw_filename):
    """A message whose attachment filename header is sent VERBATIM (Outlook
    puts an RFC 2047 encoded-word inside filename="..." for non-ASCII names)."""
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    m = MIMEMultipart()
    m["Subject"] = "HH Bagel Report"
    m["From"] = '"Gomez, Jasmin" <Jasmin.Gomez@usfoods.com>'
    m["To"] = "JD@hhbagels.com"
    m["Date"] = "Mon, 12 Oct 2026 14:12:42 +0000"
    m["Message-ID"] = "<test-encoded-name@usfoods.com>"
    m.attach(MIMEText("Hello,\n\nPlease see attached. Ty"))
    part = MIMEApplication(
        xlsx_bytes, "vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    part["Content-Disposition"] = f'attachment; filename="{raw_filename}"'
    m.attach(part)
    return email.message_from_bytes(m.as_bytes())


def test_xlsx_customer_metric_source_parser():
    rep = R.parse_report_xlsx(_customer_metric_xlsx_bytes(),
                              distributor="US Foods", warehouse="Manassas, VA")
    assert rep is not None and rep.unmapped_codes == [], rep
    bv = {L.variety: L for L in rep.lines}
    assert bv["Everything"].cases_on_hand == 34 and bv["Everything"].weekly_usage == 13
    assert bv["Jalapeno Cheddar"].cases_on_hand == 15
    assert bv["Jalapeno Cheddar"].weekly_usage == 1


def test_rfc2047_encoded_attachment_name_is_still_ingested():
    """The real 10/12 header: a non-breaking space made Outlook encode the
    name, and the scanner silently skipped the report."""
    from integrations.email_scanner import _attachments, _carries_report_payload
    raw = "=?iso-8859-1?Q?Customer_Metric_Source=A0_(1).xlsx?="
    msg = _mime_raw_filename(_customer_metric_xlsx_bytes(), raw)
    names = [n for n, _p in _attachments(msg)]
    assert names == ["Customer Metric Source\xa0 (1).xlsx"], names
    assert _carries_report_payload(msg, "HH Bagel Report")
    events, errors, _cw = parse_message_with_errors(msg)
    assert errors == [], errors
    got = {e.item.variety: (e.item.quantity, e.item.weekly_usage) for e in events}
    assert got == {"Everything": (34, 13), "Plain": (13, 13),
                   "Jalapeno Cheddar": (15, 1)}, got
    assert {e.item.warehouse for e in events} == {"Manassas, VA"}
    assert {e.count_date[:10] for e in events} == {"2026-10-12"}


if __name__ == "__main__":
    test_sender_resolves_to_zebulon()
    test_parse_html_nearest_week_and_varieties()
    test_parse_html_ignores_quoted_older_report()
    test_text_fallback()
    test_usf_item_fallback_without_vendor_column()
    test_scanner_integration_emits_on_hand_events()
    test_scanner_text_only_message()
    test_scanner_unknown_rep_surfaces_error()
    test_scanner_ignores_unrelated_mail()
    test_xlsx_product_usage_parser()
    test_scanner_xlsx_attachment_known_rep()
    test_scanner_xlsx_unknown_rep_surfaces_error()
    test_xlsx_sm_inventory_parser()
    test_scanner_sm_inventory_known_rep_no_worksheet_misfire()
    test_sender_resolves_to_alcoa()
    test_xlsx_assortment_management_tool_parser()
    test_scanner_assortment_tool_cobb_known_rep()
    test_xlsx_case_on_hand_metric_source_layout()
    test_manassas_mdc_customercontact_sender_maps()
    test_count_date_from_subject_helper()
    test_count_date_uses_subject_not_late_send()
    test_count_date_falls_back_to_send_when_no_subject_date()
    test_count_date_survives_rfc2047_encoded_subject()
    print("\nAll usfoods_inventory_report tests passed.")


def test_month_labelled_forecast_column_is_not_a_second_candidate():
    """La Mirada 12/2: 'Forecast' plus an old 'SEPT FORECAST' column raised a
    partial-parse warning every week. The dated snapshot is dropped quietly."""
    from integrations.usfoods_inventory_report import _pick_column, _usage_rank
    warn = []
    header = ["Item", "Forecast", "SEPT FORECAST"]
    assert _pick_column([1, 2], _usage_rank, header, "usage", warn) == 1
    assert warn == []
    warn = []
    assert _pick_column([1, 2], _usage_rank, ["Item", "Forecast", "Cases"], "usage", warn) in (1, 2)
    assert warn            # two live candidates are still reported
