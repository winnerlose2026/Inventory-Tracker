"""The long-run history (integrations/history_store.py, blueprints/history.py)."""
from datetime import datetime

import pytest

import app as app_module
import inventory_tracker as it
from integrations import history_store as hs

PG = "Punta Gorda, FL"
KEY = "blueberry bagel 4oz [cb - punta gorda]"
NOW = datetime(2026, 7, 28, 9, 0)


def _row(ts, amount, note, **kw):
    return dict({"item_key": KEY, "item_name": "Blueberry Bagel 4oz [CB - Punta Gorda]",
                 "amount": amount, "unit": "cs", "note": note, "timestamp": ts}, **kw)


def _sync(ts, amount):
    return _row(ts, amount, "Email on-hand sync (subject: Usage)")


def _seed(usage=None, qty=6.0):
    inv = {KEY: {"name": "Blueberry Bagel 4oz [CB - Punta Gorda]", "quantity": qty, "unit": "cs",
                 "category": "bagels", "distributor": "Cheney Brothers", "warehouse": PG,
                 "weekly_usage": 7.0, "on_order": []}}
    it.save_inventory_and_usage(inv, usage or [], allow_shrink=True)
    return inv


# 20 counted 7/6, the 7/20 count first misread as 1,171 (the Cheney product
# code) then corrected to 9 two minutes later, 6 counted 7/27.
MISREAD = [_sync("2026-07-06T15:00:00", 0.0),
           _sync("2026-07-20T15:11:00", -1151.0), _sync("2026-07-20T15:13:00", 1162.0),
           _sync("2026-07-27T15:00:00", 3.0)]


def test_on_hand_walks_the_ledger_back_and_a_same_day_correction_wins():
    inv = _seed(MISREAD)
    days = hs.sku_days(inv, MISREAD, {"rows": {}}, "2026-07-27")[KEY]
    assert min(days) == "2026-07-06" and max(days) == "2026-07-27"
    assert [days[d][0] for d in ("2026-07-06", "2026-07-19", "2026-07-20", "2026-07-27")] \
        == [20.0, 20.0, 9.0, 6.0]
    # 11 cases over 14 days, then 3 over 7; never the misread 1,171.
    assert sum(days[d][1] or 0 for d in days) == pytest.approx(14.0, abs=0.1)


def test_days_are_the_bakerys_not_utc():
    u = [_sync("2026-07-06T15:00:00Z", 0.0), _sync("2026-07-21T02:00:00Z", 5.0)]
    days = hs.sku_days(_seed(u), u, {"rows": {}}, "2026-07-27")[KEY]
    assert days["2026-07-19"][0] == 11.0 and days["2026-07-20"][0] == 6.0


def test_rep_rate_is_what_the_burn_ran_on_and_survives_a_later_change():
    burn = _row("2026-07-08T05:05:00", 0.5, "Forecast burn", source="forecast-daily",
                forecast_date="2026-07-08")
    inv = _seed(MISREAD + [burn])
    days = hs.sku_days(inv, MISREAD + [burn], {"rows": {}}, "2026-07-27")[KEY]
    assert days["2026-07-08"][2] == 3.5          # not today's 7.0
    assert days["2026-07-27"][2] == 7.0


def test_a_count_run_dc_keeps_the_reps_own_figure():
    burn = _row("2026-07-08T05:05:00", 0.5, "Forecast burn", source="forecast-daily",
                forecast_date="2026-07-08")
    inv = _seed(MISREAD + [burn])
    inv[KEY].update(usage_source="counts", rep_weekly_usage=2.0)
    hist = {"rows": {}, "count_usage_since": {PG: "2026-07-07T12:00:00"}}
    days = hs.sku_days(inv, MISREAD + [burn], hist, "2026-07-27")[KEY]
    assert days["2026-07-08"][2] is None and days["2026-07-27"][2] == 2.0


def test_lumper_invoice_adds_dollars_not_cases_and_returns_are_not_shipments():
    def inv(n, shipment, base, due, extra="FUEL SURCHARGE"):
        return {"invoice_number": n, "shipment_id": shipment, "ship_date": "2026-01-09",
                "distributor": "US Foods", "dest_dc": "La Mirada, CA", "po_number": "5959034C",
                "cases": 336, "total_due": due,
                "line_items": [{"description": "BASIS ITEM", "total": base},
                               {"description": extra, "total": due - base}]}
    rows = hs.freight_flows([
        inv("1", "HHB-5959034C", 2764.2, 3621), inv("2", "DUMMY:HHB-5959034C", 0.01, 320, "LUMPER"),
        inv("4", "HHB-5959034C.", 250, 250),              # the same load billed again
        inv("5", "HHB-5959034C-2", 2764.2, 3621),         # a second, equal truck
        {"invoice_number": "3", "ship_date": "2026-01-10", "distributor": "H&H Internal",
         "dest_dc": "H&H (Returns)", "cases": 100, "total_due": 50}])
    assert sum(r[-1] for r in rows if r[0] == "shipped") == 672
    assert sum(r[-1] for r in rows if r[0] == "freight") == 7862


def test_po_flows_skip_canceled_and_date_a_broken_eta_by_when_it_rolled():
    line = [{"variety": "Plain", "qty": 32}]
    rows = hs.po_flows([
        {"po_number": "1", "status": "canceled", "ordered_at": "2026-06-01", "lines": line},
        {"po_number": "8513015G", "status": "arrived", "ordered_at": "2026-06-10",
         "arrival_date": "0002-07-17T00:00:00", "rolled_at": "2026-07-02T15:18:07", "lines": line},
        {"po_number": "3", "status": "pending", "ordered_at": "2026-07-01", "lines": line}],
        {("8513015G", ""): ""})
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("ordered", "8513015G", "2026-06-10"), ("delivered", "8513015G", "2026-07-02"),
        ("ordered", "3", "2026-07-01")]


def test_the_landed_half_of_a_split_po_keeps_its_own_date():
    rows = hs.po_flows([{"po_number": "9", "status": "pending", "arrival_date": "2026-08-20",
                         "ordered_at": "2026-07-01", "lines": [
                             {"variety": "Plain", "qty": 8, "item_key": "a"},
                             {"variety": "Egg", "qty": 16, "item_key": "b", "arrived": True}]}],
                       {("9", "b"): "2026-07-20"})
    assert [(r[2], r[-1]) for r in rows if r[0] == "delivered"] == [("2026-07-20", 16.0)]


def _sheet(i, day="2026-07-01"):
    return {"source_message_id": f"m{i}", "production_date": day, "warehouse": PG,
            "distributor": "Cheney Brothers", "lines": [{"variety": "Plain", "cs_count": 10}]}


def _baked():
    r = hs.query("produced", "year")
    return r["series"][0]["values"][0] if r["series"] else 0


def test_build_repeats_safely_and_never_loses_history_to_a_bad_source():
    _seed(MISREAD)
    it.save_production([_sheet(i) for i in range(20)] + [_sheet("old", "2026-01-05")])
    hs.build(NOW)
    first = hs.fingerprint()
    assert hs.build(NOW)["held"] == {} and hs.fingerprint() == first and _baked() == 210

    # One sheet deleted in the app goes; an old one trimmed from the file stays.
    it.save_production([_sheet(i) for i in range(1, 20)])
    hs.build(NOW)
    assert _baked() == 200
    # The whole file wiped: nothing is removed and it is reported.
    it.save_production([])
    assert hs.build(NOW)["held"] == {"produced": 19} and _baked() == 200
    # Held once, not for ever: a later single removal works, and the notice
    # ends after a week. Back in the source, the refs are ordinary again.
    it.save_production([_sheet("x"), _sheet("y")])
    hs.build(NOW)
    it.save_production([_sheet("y")])
    assert hs.build(datetime(2026, 8, 6))["held"] == {} and _baked() == 210
    it.save_production([_sheet(i) for i in range(1, 20)] + [_sheet("y")])
    hs.build(datetime(2026, 8, 6))
    it.save_production([_sheet(i) for i in range(2, 20)] + [_sheet("y")])
    hs.build(datetime(2026, 8, 6))
    assert _baked() == 200

    # The ledger trimmed months later: the days already recorded stand.
    _seed([])
    hs.build(datetime(2027, 3, 1))
    r = hs.query("on_hand", "week", since="2026-07-20", until="2026-07-26")
    assert r["series"][0]["values"] == [9.0]


def test_query_marks_partial_periods_and_fills_empty_months():
    _seed(MISREAD)
    it.save_production([_sheet(1, "2026-05-10"), _sheet(2, "2026-07-01")])
    hs.build(NOW)
    r = hs.query("produced", "month")
    assert [p["key"] for p in r["periods"]] == ["2026-05", "2026-06", "2026-07"]
    assert r["series"][0]["values"] == [10.0, 0.0, 10.0]
    assert [p["partial"] for p in r["periods"]][:2] == [True, False]
    assert hs.query("used", "month")["periods"][0]["partial"] is True      # July from the 6th


def test_nothing_measured_is_an_empty_answer():
    u = [_sync("2026-07-27T15:00:00", 0.0)]          # one count: no usage yet
    _seed(u)
    hs.build(NOW)
    assert hs.query("on_hand", "month")["series"] and hs.query("used", "month")["periods"] == []


def test_junk_records_do_not_stop_the_build():
    ok = {"invoice_number": "1", "ship_date": "2026-01-09", "cases": 56, "total_due": 9,
          "line_items": [{"description": "BASIS ITEM", "total": 9}, "junk"]}
    assert [r[-1] for r in hs.freight_flows([ok, "junk", None])] == [56, 9]
    assert hs.production_flows(["junk", dict(_sheet(1), lines=["junk"])]) == []
    assert hs.bakery_flows(["junk", {"week_start": "2026-01-05", "total": 5, "channels": []}])[0][-1] == 5
    assert hs.po_flows(["junk", {"po_number": "1", "lines": ["junk"]}]) == []


def test_two_distributors_in_one_city_stay_apart():
    _seed(MISREAD)
    it.save_production([
        dict(_sheet(1), warehouse="Chicago, IL", distributor="US Foods"),
        dict(_sheet(2), warehouse="Chefs Warehouse, Chicago", distributor="Chefs Warehouse")])
    hs.build(NOW)
    names = {s["name"] for s in hs.query("produced", "month", "warehouse")["series"]}
    assert names == {"Chicago, IL", "Chicago, IL (Chefs Warehouse)"} <= set(hs.choices()["warehouses"])
    assert hs.query("produced", "month", warehouse="Chicago, IL")["series"][0]["values"] == [10.0]


@pytest.mark.parametrize("day,period,key,slot", [
    ("2026-12-31", "week", "2026-W53", 53), ("2027-01-01", "week", "2026-W53", 53),
    ("2026-12-31", "quarter", "2026-Q4", 4), ("2028-02-29", "month", "2028-02", 2)])
def test_period_edges(day, period, key, slot):
    k, a, b, _label, s = hs.period_of(day, period)
    assert (k, s) == (key, slot) and a.isoformat() <= day <= b.isoformat()


def test_routes(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "t")
    h = {"X-Inventory-Token": "t"}
    _seed(MISREAD)
    c = app_module.app.test_client()
    assert c.get("/api/history", headers=h).get_json()["periods"] == []       # before a build
    assert c.post("/api/history/build", headers=h).get_json()["ok"] is True
    d = c.get("/api/history?metric=on_hand&split=warehouse", headers=h).get_json()
    assert d["ok"] and d["series"][0]["name"] == PG and PG in d["choices"]["warehouses"]
    for bad in ("metric=x", "period=day", "split=x", "from=tomorrow", "from=05-14-2026"):
        assert c.get("/api/history?" + bad, headers=h).status_code == 400
    from core import feed_health
    assert feed_health._load()["feeds"]["history"]["ok"] is True


def test_backup_carries_and_restores_the_history():
    from integrations import backups
    _seed(MISREAD)
    hs.build(NOW)
    want = hs.fingerprint()
    snap = backups.make_snapshot("test", record_feed=False)
    assert snap["ok"] and snap["files"]["history.sqlite3"]["valid"]
    with hs._connect() as con:
        con.execute("DELETE FROM sku_day")
    dry = backups.restore(snap["name"], dry_run=True)
    assert "history.sqlite3" in dry["would_write"] and hs.fingerprint() != want
    assert "history.sqlite3" in backups.restore(snap["name"], dry_run=False)["written"]
    assert hs.fingerprint() == want
