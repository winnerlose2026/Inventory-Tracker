"""Usage from before the tracker, taken from old rep reports (history_past.py)."""
from datetime import datetime

import pytest

import app as app_module
import inventory_tracker as it
from integrations import history_past as hp
from integrations import history_store as hs

RB = "Riviera Beach, FL"
WH = {"distributor": "Cheney Brothers", "warehouse": RB}
NOW = datetime(2026, 7, 28, 9, 0)


def _rep(day, on_hand=None, weekly=None, **kw):
    return dict({"day": day, "rate_from": day, "on_hand": on_hand or {}, "weekly": weekly or {}}, **kw)


def _live():
    """Two SKUs the tracker has counted since 7/6/2026, and one build."""
    inv, usage = {}, []
    for var in ("Plain", "Egg"):
        key, name = f"{var.lower()} bagel 4oz [cb - riviera beach]", f"{var} Bagel 4oz [CB - Riviera Beach]"
        inv[key] = dict(WH, name=name, quantity=6.0, unit="cs", category="bagels", on_order=[])
        for ts, amt in (("2026-07-06T15:00:00", 0.0), ("2026-07-27T15:00:00", 3.0)):
            usage.append({"item_key": key, "item_name": name, "amount": amt, "unit": "cs",
                          "note": "Email on-hand sync (subject: Usage)", "timestamp": ts})
    it.save_inventory_and_usage(inv, usage, allow_shrink=True)
    hs.build(NOW)


def _load(**kw):
    return hp.import_past(dict({"reports": [dict(WH, day="2025-07-01", on_hand={"Plain": 90, "Egg": 40}),
                                            dict(WH, day="2025-08-01", on_hand={"Plain": 28, "Egg": 9},
                                                 weekly={"Plain": 14, "Egg": 7})]}, **kw), dry_run=False)


def test_a_drop_between_two_counts_is_usage():
    d = hp.derive([_rep("2025-08-04", {"Plain": 34, "Egg": 11}), _rep("2025-08-14", {"Plain": 14, "Egg": 11})], [])
    assert d["Plain"]["2025-08-04"][:2] == [34, 2.0] and d["Plain"]["2025-08-13"][:2] == [16, 2.0]
    assert d["Plain"]["2025-08-14"][:2] == [14, None]             # nothing known after the last count
    assert max(d["Plain"]) == "2025-08-28"                        # which stands for two weeks


def test_a_delivery_in_between_hides_the_usage():
    # Riviera Beach 10/23 -> 11/20/2025: most varieties fell, plain went up.
    a, b = _rep("2025-10-23", {"Plain": 29, "Egg": 22}), _rep("2025-11-20", {"Plain": 66, "Egg": 19})
    assert all(v[1] is None for v in hp.derive([a, b], [])["Egg"].values())
    # Punta Gorda over the same weeks: nothing rose, but Lineage shipped 112
    # cases there on 10/31, so the drop is too small.
    b = _rep("2025-11-20", {"Plain": 20, "Egg": 19})
    used = lambda **k: hp.derive([a, b], [], **k)["Egg"]["2025-11-01"][1]      # noqa: E731
    assert used(shipped=["2025-10-31"]) is None and used(shipped=["2025-11-19", "2025-10-01"]) > 0
    a["transfer"] = True                                          # cases sent to another warehouse
    assert used() is None


def test_rates_reach_back_but_never_over_a_newer_one_and_windows_win():
    d = hp.derive([_rep("2025-07-07", {"Egg": 20}, {"Egg": 7}, rate_from="2025-06-20"),
                   _rep("2025-07-14", {"Egg": 13}, {"Egg": 3}, rate_from="2025-06-30")],
                  [{"from": "2025-07-07", "to": "2025-07-13", "cases": {"Egg": 14}}])["Egg"]
    assert d["2025-06-20"][2] == 7 and d["2025-07-13"][2] == 7 and d["2025-07-14"][2] == 3
    assert d["2025-07-10"][1] == 2.0 and max(d) == "2025-08-14"


def test_import_lets_two_years_be_compared_and_the_build_leaves_it_alone():
    _live()
    res = _load(store_months=[{"month": "2025-07", "cases": {"Plain": 200, "Egg": 0}}])
    assert res["warehouses"][f"{RB} (Cheney Brothers)"]["first_day"] == "2025-07-01"
    r = hs.query("used", "month")
    july = {p["key"]: (v, p["partial"]) for p, v in zip(r["periods"], r["series"][0]["values"])}
    assert july["2025-07"] == (93.0, False) and july["2025-09"] == (None, True)
    assert july["2026-07"][1] is True                             # only from the 6th
    before = hs.fingerprint()
    assert _load(store_months=[{"month": "2025-07", "cases": {"Plain": 200, "Egg": 0}}]) == res
    hs.build(NOW)
    assert hs.fingerprint() == before
    s = hs.query("store_usage", "quarter")
    egg = hs.query("store_usage", "month", variety="Egg")         # a stated 0 is a 0
    assert egg["series"][0]["values"] == [0.0] and egg["periods"][0]["partial"] is False
    assert s["series"][0]["values"] == [200.0] and s["periods"][0]["partial"] is True   # 1 month of 3
    assert hs.query("store_usage", "month")["periods"][0]["partial"] is False


def test_a_tracked_day_is_never_overwritten():
    _live()
    hp.import_past({"reports": [dict(WH, day="2026-06-30", on_hand={"Plain": 500, "Egg": 500})]}, dry_run=False)
    r = hs.query("on_hand", "week", variety="Plain", since="2026-07-01", until="2026-07-12")
    assert r["series"][0]["values"] == [500.0, 9.0]


def test_a_month_missing_a_warehouse_is_partial():
    _live()
    _load(windows=[])
    r = hs.query("on_hand", "month", until="2025-09-30")
    assert [(p["key"], p["partial"]) for p in r["periods"]] == [
        ("2025-07", False), ("2025-08", True), ("2025-09", True)]


def test_a_warehouse_with_no_old_reports_makes_the_old_total_partial():
    _live()
    _load()
    with hs._connect() as con:                                    # stocked when the tracker began
        con.execute("INSERT INTO sku VALUES (99, 'x', 'Plain', 'US Foods', 'Chicago, IL')")
        con.execute("INSERT INTO sku_day VALUES ('2026-07-08', 99, 5, 1, 1)")
    july = lambda **k: hs.query("used", "month", **k)["periods"][0]    # noqa: E731
    assert july()["key"] == "2025-07" and july()["partial"] is True
    assert july(warehouse=RB)["partial"] is False
    with hs._connect() as con:                                    # its first load says it opened later
        con.execute("INSERT INTO flow VALUES ('shipped', '1', '2026-04-18', 'US Foods', 'Chicago, IL', '', 952)")
    assert july()["partial"] is False
    # A variety added months later was not missing before that.
    with hs._connect() as con:
        con.execute("INSERT INTO sku VALUES (98, 'y', 'Rye', 'US Foods', 'Chicago, IL')")
        con.execute("INSERT INTO sku_day VALUES ('2026-10-05', 98, 5, 1, 1)")
        # A whole warehouse first counted late was stocked from its first load.
        con.execute("INSERT INTO sku VALUES (97, 'z', 'Plain', 'US Foods', 'Houston, TX')")
        con.execute("INSERT INTO sku_day VALUES ('2026-10-05', 97, 5, 1, 1)")
        con.execute("INSERT INTO flow VALUES ('shipped', '2', '2025-07-01', 'US Foods', 'Houston, TX', '', 56)")
        first = {x[1:3]: x[3] for x in hs._spans(con, "1=1", [])}
    assert first[("Chicago, IL", "Rye")] == "2026-10-05" and first[("Houston, TX", "Plain")] == "2025-07-01"
    assert july()["partial"] is True


@pytest.mark.parametrize("body", [
    None, {"reports": {}}, {"reports": ["junk"]}, {"reports": [dict(WH, day="7/1/2025")]},
    {"reports": [dict(WH, day="2025-07-01", on_hand={"Rye": 5})]},
    {"reports": [dict(WH, day="2025-07-01", on_hand={"Egg": -5})]},
    {"reports": [dict(WH, day="2025-07-01", on_hand={"Egg": "5"})]},
    {"reports": [dict(WH, day="2099-07-01")]}, {"reports": [dict(WH, day="2025-07-01")] * 2},
    {"reports": [{"warehouse": "Mars", "day": "2025-07-01"}]},
    {"windows": [dict(WH, **{"from": "2025-07-01", "to": "2025-06-01", "cases": {}})]},
    {"store_months": [{"month": "2025-13", "cases": {}}]},
    {"store_months": [{"month": "2025-03", "cases": {"Egg": 1}}] * 2}])
def test_a_bad_entry_saves_nothing(monkeypatch, body):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "t")
    _live()
    before = hs.fingerprint()
    r = app_module.app.test_client().post("/api/history/import", json=body, headers={"X-Inventory-Token": "t"})
    assert r.status_code == 400 and r.get_json()["error"] and hs.fingerprint() == before


def test_the_route_is_a_dry_run_unless_told_otherwise(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "t")
    _live()
    before, h = hs.fingerprint(), {"X-Inventory-Token": "t"}
    body = {"reports": [dict(WH, day="2025-07-01", on_hand={"Egg": 5})]}
    c = app_module.app.test_client()
    assert c.post("/api/history/import", json=body, headers=h).get_json()["dry_run"] is True
    assert hs.fingerprint() == before
    c.post("/api/history/import", json=dict(body, dry_run=False), headers=h)
    assert hs.fingerprint() != before


def test_backups_carry_it_and_an_older_snapshot_does_not_wipe_it():
    from integrations import backups
    _live()
    _load(store_months=[{"month": "2025-07", "cases": {"Plain": 200}}])
    want = hs.fingerprint()
    snap = backups.make_snapshot("test", record_feed=False)["name"]
    with hs._connect() as con:
        con.execute("DELETE FROM past_day")
    assert "history.sqlite3" in backups.restore(snap, dry_run=False)["written"]
    assert hs.fingerprint() == want
    old = str(it.HISTORY_DB_FILE) + ".old"
    hs.backup_to(old)
    with hs._connect(old) as con:                                 # as 1.7.0 wrote it
        con.execute("DROP VIEW any_day")
        con.execute("DROP TABLE past_day")
        con.execute("DELETE FROM flow WHERE kind = 'store_usage'")
        con.execute("DELETE FROM sku WHERE variety = 'Egg'")       # added after that snapshot
        con.execute("UPDATE sku SET id = 50")
    eggs = hs.query("used", "month", variety="Egg", until="2025-12-31")
    hs.fingerprint(old), hs.describe_db(old), hs.restore_from(old)
    assert hs.fingerprint() == want
    assert hs.query("used", "month", variety="Egg", until="2025-12-31")["series"] == eggs["series"] != []
