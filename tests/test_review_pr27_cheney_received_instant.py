"""A Cheney snapshot is dated by the instant it was received (as_of /
received_at), not by the bare date in its filename -- that reads as 00:00Z
and made a newer snapshot lose to an earlier same-day count (f-fc6de6c0)."""
import inventory_tracker as it
from integrations.cheney_csv_inventory import _date_undated, parse_inventory_csv

from ingest_fakes import isolate, sku

KEY, REC = sku("Plain", "Ocala", "Ocala, FL", distributor="Cheney Brothers",
               qty=100.0, last_count_at="2026-11-30T10:00:00Z")
CSV = "description,warehouse,on hand\nH&H PLAIN BAGEL,Ocala FL,40\n"


def test_received_instant_beats_filename_day():
    evs, _ = parse_inventory_csv(CSV, filename="onhand_20261130.csv",
                                 received_at="2026-11-30T14:00:00Z")
    assert evs[0]["count_date"] == "2026-11-30T14:00:00Z"
    assert evs[0]["source_received_at"] == "2026-11-30T14:00:00Z"
    # no instant: the filename's day is still the fallback
    evs, _ = parse_inventory_csv(CSV, filename="onhand_20261130.csv")
    assert evs[0]["count_date"] == "2026-11-30"
    # a row's own timestamp is never overwritten
    assert _date_undated([{"count_date": "2026-11-29"}], "x_20261130.csv",
                         "2026-11-30T14:00:00Z")[0]["count_date"] == "2026-11-29"


def test_route_applies_newer_same_day_snapshot(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch, inventory={KEY: dict(REC)})
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
    from app import app
    app.config["TESTING"] = True
    r = app.test_client().post(
        "/api/ingest/cheney-inventory-csv?filename=onhand_20261130.csv"
        "&as_of=2026-11-30T14:00:00Z", data=CSV,
        headers={"X-Inventory-Token": "tok", "Content-Type": "text/csv"})
    assert r.status_code == 200, r.get_data(as_text=True)
    inv = it.load_inventory()[KEY]
    assert inv["quantity"] == 40
    assert inv["last_count_at"] == "2026-11-30T14:00:00Z"


def test_generic_sftp_parser_prefers_received_instant():
    from integrations.parsers.inventory_csv import parse_inventory_csv as P
    body = (b"variety,warehouse,quantity,unit\n"
            b"Plain,\"Riviera Beach, FL\",12,cs\n")
    evs, _ = P("Cheney Brothers", "inv_20261130.csv", body,
               received_at="2026-11-30T14:00:00Z")
    assert evs and evs[0]["count_date"] == ""
    assert evs[0]["source_received_at"] == "2026-11-30T14:00:00Z"
    evs, _ = P("Cheney Brothers", "inv_20261130.csv", body)
    assert evs[0]["count_date"] == "2026-11-30"
