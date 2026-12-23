"""US Foods Plainfield (DC B5, 2077) rolls up to the "Chicago, IL" warehouse.

It replaces Bensenville. Its first PO, 442439B5 (12/17/2026), parsed fine but
all 8 lines were skipped on every scan because PLAINFIELD was not mapped --
the same failure as Houston, Aurora and Bensenville before it.

The mail for that PO, in order (all sent by USF's confirmation mailbox):
    21:25:32Z  rev 0000001  208 cs
    21:25:34Z  rev 0000002  208 cs
    22:05:53Z  rev 0000001  448 cs   <- the correction, REUSING number 1
"""
from datetime import datetime, timedelta, timezone

import pytest

from integrations.lineage_freight_parser import _normalise_destination
from integrations.parsers._common import canonical_warehouse
from integrations.parsers.inventory_csv import parse_inventory_csv
from integrations.production_pdf_parser import classify_warehouse_with_subject
from integrations.usfoods_po_parser import parse_po_text
from tests.test_po_downward_revision import _seed, _setup_temp_inventory

PO = "442439B5"
_ITEMS = [  # code, description, first cut, corrected
    ("1184", "BAGEL, EGG 4.06 Z UNSL HEAT &", 16, 56),
    ("1171", "BAGEL, BLBRY WHEAT 4.06 Z UNSL", 8, 56),
    ("1159", "BAGEL, ASIGO CHS WHEAT 4.06 Z", 16, 56),
    ("1189", "BAGEL, JLP CHEDR CHS WHEAT Z &", 16, 56),
    ("1155", "BAGEL, CIN RAI 4.75 Z UNSL", 16, 56),
    ("1153", "BAGEL, SESME 4.25 Z UNSL PARBK", 24, 56),
    ("1150", "BAGEL, PLN 4.25 Z UNSL PARBK", 56, 56),
    ("1158", "BAGEL, EVTHG 4 Z UNSL PARBK", 56, 56),
]


def _text(rev, col):
    rows = "".join(
        f"              10859313006226  6/10/4.06OZ -H&HBAGELS  1055010\n"
        f"   {it[col]:>2} CASES   {it[0]}            {it[1]:<36} 27.00"
        f"                          27.00\n" for it in _ITEMS)
    return f"""\
 PURCHASE ORDER NO.    {PO} {rev}    *        US  F O O D S                *           12/17/2026 16:05:39
                               ORDER DATE: 12/17/26  CANCEL DATE: 00/00/00     PREPAID  X   COLLECT
                               SCHEDULE SHIPMENT TO ARRIVE ON: 01/16/27
  VENDOR 150345                                                                OUR DOCK     VENDORS DOCK
 --------- V E N D O R --------        -------- B I L L   T O -------          S H I P P I N G   P O I N T
 H&H BAGELS                            US FOODS-PLAINFIELD
 QUEENS          NY 11377              P.O. BOX 29283
 000-000-0000                          PHOENIX         AZ 85038
 -------- M A I L   T O -------        -------- S H I P   T O -------
 H&H BAGELS                            2077 PLAINFIELD/B5
 54-18 37TH AVE                        25815 W. 143RD ST.
 QUEENS          NY 11377              PLAINFIELD      IL 60544         ---------- R E M A R K S ----------
 BUYER: 619 L X FIORENTINO
ORDER ORDER   SCC/GTIN CODE      PACK SIZE - LABEL     ITEM
{rows} **** TOTALS ****  {sum(it[col] for it in _ITEMS)}   UNITS   7761 WEIGHT   574 CUBE
"""


def test_plainfield_po_resolves_to_chicago():
    po = parse_po_text(_text("0000001", 3))
    assert (po.po_number, po.ship_to_city, po.warehouse) == (PO, "PLAINFIELD", "Chicago, IL")
    assert not po.integrity_error and not po.unmapped_items
    assert sum(ln.quantity for ln in po.lines) == 448


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 2, 0)])
def test_corrected_448_wins_and_books_once_on_chicago(tmp_path, monkeypatch, order):
    """Whatever order the scan reads the three emails in, and on a re-scan."""
    import inventory_tracker
    import sync_inventory
    from integrations import email_scanner as ES

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for mod, names in ((inventory_tracker, ("DATA_DIR", "INVENTORY_FILE", "USAGE_FILE")),
                       (sync_inventory, ("INVENTORY_FILE",))):
        for n in names:
            monkeypatch.setattr(mod, n, getattr(mod, n))   # restore afterwards
    it, si = _setup_temp_inventory(tmp_path)
    _seed(it)

    day = (datetime.now(timezone.utc) - timedelta(days=1)).date()
    docs = [("0000001", 2, "21:25:32"), ("0000002", 2, "21:25:34"), ("0000001", 3, "22:05:53")]
    monkeypatch.setattr(ES, "_usfoods_parse_po_pdf", lambda b: parse_po_text(b.decode()))
    events = []
    for i in order:
        rev, col, at = docs[i]
        text = _text(rev, col).replace("12/17/26", day.strftime("%m/%d/%y"))
        evs, errs = ES._usfoods_po_to_events(
            text.encode(), "US Foods", f"m{i}", f"USF PO 442439 B5/2077 ({i})",
            received_at=f"{day}T{at}Z", sender="CENTRALCONFIRMATIONS.SHARED@USFOODS.COM")
        assert not errs
        events += evs
    for _ in range(2):
        si._apply_events(list(events), dry_run=False)
        rows = [(i["warehouse"], i["distributor"], p["qty"])
                for i in it.load_inventory().values()
                for p in (i.get("on_order") or []) if p.get("po_number") == PO]
        assert len(rows) == 8
        assert {r[:2] for r in rows} == {("Chicago, IL", "US Foods")}
        assert sum(r[2] for r in rows) == 448


@pytest.mark.parametrize("name,lines", [
    ("US FOODS - PLAINFIELD", []),
    ("USF PLAINFIELD", []),
    ("US FOODS", ["25815 W 143RD ST", "PLAINFIELD, IL 60544"]),
    ("US FOODS", ["2810 DUKE PKWY", "AURORA, IL 60502"]),
])
def test_freight_to_plainfield_is_chicago(name, lines):
    assert _normalise_destination(name, lines) == ("Chicago, IL", "US Foods")


@pytest.mark.parametrize("label,subject", [
    ("US FOODS PLAINFIELD", ""), ("PLAINFIELD", ""), ("US FOODS BENSENVILLE", ""),
    ("", "Daily production US FOODS PLAINFIELD PO.442439B5"),
])
def test_production_for_plainfield_is_us_foods_chicago(label, subject):
    assert classify_warehouse_with_subject(label, subject) == ("Chicago, IL", "US Foods")


@pytest.mark.parametrize("raw,code", [("Plainfield, IL", ""), ("", "B5"), ("", "3Y")])
def test_csv_feed_plainfield_is_chicago(raw, code):
    assert canonical_warehouse("US Foods", raw, code) == "Chicago, IL"


def _csv(*rows):
    head = "variety,warehouse,quantity,unit,weekly_usage,as_of\n"
    body = "".join(f'Plain,"{wh}",{q},{u},{use},{d}\n' for wh, q, u, use, d in rows)
    evs, errs = parse_inventory_csv("US Foods", "inv.csv", (head + body).encode())
    return [(e["item"]["warehouse"], e["item"]["quantity"],
             e["item"].get("weekly_usage")) for e in evs], errs


D = "2027-01-18"


def test_inventory_csv_adds_the_chicago_dcs_together():
    """On-hand replaces stock, so one event per DC kept only the last DC."""
    got, errs = _csv(("Bensenville, IL", 30, "cs", 5, D), ("Plainfield, IL", 56, "cs", 6, D),
                     ("Manassas, VA", 9, "cs", 1, D))
    assert got == [("Chicago, IL", 86.0, 11.0), ("Manassas, VA", 9.0, 1.0)] and not errs


def test_inventory_csv_drops_usage_only_some_dcs_report():
    got, _ = _csv(("Aurora, IL", 30, "cs", "", D), ("Plainfield, IL", 56, "cs", 6, D))
    assert got == [("Chicago, IL", 86.0, None)]


@pytest.mark.parametrize("bad", [("Plainfield, IL", "", "cs", 6, D),
                                 ("Plainfield, IL", 40, "lb", 6, D)])
def test_inventory_csv_never_applies_a_partial_chicago_total(bad):
    got, errs = _csv(("Bensenville, IL", 30, "cs", 5, D), bad)
    assert got == [] and any("not applied" in e for e in errs)


def test_inventory_csv_repeat_rows_of_one_dc_and_other_dates_are_not_added():
    got, errs = _csv(("Plainfield, IL", 30, "cs", 5, D), ("Plainfield, IL", 28, "cs", 5, D),
                     ("Bensenville, IL", 10, "cs", 5, "2027-01-11"))
    assert [g[1] for g in got] == [30.0, 28.0, 10.0] and not errs


def test_inventory_csv_adds_dcs_counted_at_different_times_that_day():
    """Each DC stamps its own time; the total takes the latest, in any order."""
    rows = [("Aurora, IL", 30, "cs", 5, f"{D}T05:12:00Z"),
            ("Plainfield, IL", 56, "cs", 6, f"{D}T05:40:00Z"),
            ("Aurora, IL", 99, "cs", 5, f"{D}T04:00:00Z")]     # superseded
    head = "variety,warehouse,quantity,unit,weekly_usage,as_of\n"
    for order in (rows, rows[::-1]):
        body = "".join(f'Plain,"{w}",{q},{u},{use},{d}\n' for w, q, u, use, d in order)
        evs, errs = parse_inventory_csv("US Foods", "inv.csv", (head + body).encode())
        assert not errs and len(evs) == 1
        assert evs[0]["item"]["quantity"] == 86.0
        assert evs[0]["count_date"].startswith(f"{D}T05:40")
