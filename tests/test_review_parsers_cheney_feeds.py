"""Review fixes for the Cheney CSV / order-guide / 810 feed parsers."""
from integrations.cheney_csv_inventory import parse_inventory_csv
from integrations.cheney_order_guide import parse_order_guide


def test_order_guide_never_resolves_variety_from_third_party_brand():
    """EGGLANDS / PLAINVIL / ONIONRNG ... used to keyword-match H&H varieties,
    and the duplicate-collapse then kept the third-party row's bigger qty."""
    stamp = "20260803113325"
    rows = ["10153018,H & H,05,4,001 60CT,30.00," + stamp]    # real H&H Plain
    for i, brand in enumerate(["EGGLANDS", "PLAINVIL", "ONIONRNG", "SESAMEST",
                               "POPPYS", "RAISINBR"]):
        rows.append(f"9000000{i},{brand},05,250,012 1DZ,40.00,{stamp}")
    text = "\n".join(rows) + "\n"
    fn = "OrderGuide-20260803-113325_0060458212.csv"
    parsed, _errs, _meta = parse_order_guide(text, filename=fn)
    assert [r["variety"] for r in parsed if r["variety"]] == ["Plain"], parsed
    events, errors = parse_inventory_csv(text, filename=fn)
    assert [(e["item"]["variety"], e["item"]["quantity"]) for e in events] == [("Plain", 4.0)]
    unmapped = [e for e in errors if "not H&H items we track" in e]
    assert unmapped and "6 catalog row(s)" in unmapped[0] and "90000000" in unmapped[0]
