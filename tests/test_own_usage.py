"""Our own weekly usage from counts, next to the reps' (integrations/own_usage.py),
and the permanent count history it reads (inventory_tracker.COUNT_HISTORY_FILE)."""
from datetime import date, datetime, timedelta

import inventory_tracker as it
from integrations.own_usage import (build_report, count_points, daily_rates, holidays,
                                    usage_windows)

KEY = "plain bagel 4oz [usf - manassas]"
NAME = "Plain Bagel 4oz [USF - Manassas]"
NOW = datetime(2026, 12, 23, 9)


def _item(**kw):
    return dict({"name": NAME, "warehouse": "Manassas, VA", "distributor": "US Foods",
                 "category": "bagels", "weekly_usage": 14.0, "quantity": 0}, **kw)


def _counts(start, qtys, step=7):
    d = datetime.fromisoformat(start)
    return [[(d + timedelta(days=step * i)).isoformat(), q, None] for i, q in enumerate(qtys)]


def _receipt(day, cs):
    return {"item_key": KEY, "source": "on_order_rollover", "amount": -cs, "po_number": "P1",
            "arrival_date": day + "T00:00:00", "timestamp": day + "T12:00:00"}


def _audit(ts, qty, name=NAME, **kw):
    return dict({"ts": ts, "name": name, "warehouse": "Manassas, VA", "event_type": "on_hand",
                 "old_quantity": 0, "new_quantity": qty}, **kw)


def test_usage_is_count_plus_deliveries_minus_count():
    rows = _counts("2026-11-02T10:00:00", [100, 90, 136, 126])
    w = usage_windows(_item(), KEY, rows, {KEY: [_receipt("2026-11-12", 56)]})
    assert [round(x["used"]) for x in w] == [10, 10, 10]


def test_rise_without_a_delivery_is_not_negative_usage():
    # Nothing explains +100: that stretch is dropped, the others stand.
    w = usage_windows(_item(), KEY, _counts("2026-11-02T10:00:00", [50, 40, 140, 130]), {})
    assert [x["valid"] for x in w] == [True, False, True]
    assert min(daily_rates(w).values()) > 0


def test_delivery_on_the_wrong_side_of_a_count_is_judged_with_the_week_before():
    # Booked 11/8, really landed after the 11/9 count: 66 "used", then a rise.
    w = usage_windows(_item(), KEY, _counts("2026-11-02T10:00:00", [100, 90, 136]),
                      {KEY: [_receipt("2026-11-08", 56)]})
    assert len(w) == 1 and w[0]["valid"] and round(w[0]["used"]) == 20


def test_rereads_of_one_report_are_one_count():
    rows = [["2026-09-07T12:00:00", 80, None], ["2026-09-07T18:00:00", 80, None],
            ["2026-09-08T18:00:00", 80, None], ["2026-09-09T18:00:00", 80, None],
            ["2026-09-10T18:00:00", 80, None], ["2026-09-11T18:00:00", 70, None]]
    assert [p[2] for p in count_points(rows)] == [80, 70]


def test_report_compares_the_four_week_average_with_the_rep():
    # 10 cs a week by the counts, the rep says 14.
    qtys = [200 - 10 * i for i in range(8)]
    rows = _counts("2026-11-02T10:00:00", qtys)
    inv = {KEY: _item(last_count_at=rows[-1][0], last_count_qty=qtys[-1],
                      last_usage_report_at="2026-11-07")}
    r = build_report(inv, [], {"rows": {KEY: rows}}, NOW, 8)
    w = r["warehouses"][0]
    assert w["own_4w"] == 10.0 and w["rep"] == 14.0 and w["gap_pct"] == 40
    assert w["skus"][0]["flag"] == "rep_high" and w["rep_stale"] is True
    assert w["flag"] == ""                     # 4 cs is noise for a whole DC


def test_too_little_history_gives_no_average():
    rows = _counts("2026-12-14T10:00:00", [50, 40])
    inv = {KEY: _item(last_count_at=rows[-1][0], last_count_qty=40)}
    s = build_report(inv, [], {"rows": {KEY: rows}}, NOW)["warehouses"][0]["skus"][0]
    assert s["own_4w"] is None and s["gap_pct"] is None


def test_houston_compares_with_the_reps_figure_not_our_own():
    rows = _counts("2026-11-02T10:00:00", [100 - 5 * i for i in range(8)])
    inv = {KEY: _item(last_count_at=rows[-1][0], last_count_qty=65, usage_source="counts",
                      weekly_usage=5.0, rep_weekly_usage=12.0)}
    burn = [{"item_key": KEY, "source": "forecast-daily", "amount": 1.0,
             "timestamp": f"2026-12-{d:02d}T05:05:00"} for d in range(1, 22)]
    hist = {"rows": {KEY: rows}, "count_usage_since": {"Manassas, VA": "2026-12-11T20:59:00"}}
    w = build_report(inv, burn, hist, NOW, 4)["warehouses"][0]
    assert w["plan_basis"] == "counts" and w["rep"] == 12.0
    weeks = {x["week_of"]: x["rep"] for x in w["skus"][0]["weeks"]}
    assert weeks["2026-11-30"] == 7.0          # his figure, before the switch
    assert weeks["2026-12-14"] == 12.0         # the burn was ours by then


def test_holiday_run_up_is_measured_against_ordinary_weeks():
    # 10 a week, except 20 a week over the Thanksgiving run-up.
    q, rows, d = 500.0, [], datetime(2026, 10, 5, 10)
    while d <= datetime(2026, 12, 21, 10):
        rows.append([d.isoformat(), q, None])
        q -= 20 if datetime(2026, 11, 14) < d < datetime(2026, 11, 26) else 10
        d += timedelta(days=7)
    inv = {KEY: _item(last_count_at=rows[-1][0], last_count_qty=rows[-1][1])}
    r = build_report(inv, [], {"rows": {KEY: rows}}, NOW)
    by = {h["key"]: h for h in r["holidays"]}
    assert by["thanksgiving"]["warehouses"]["change_pct"] > 60
    assert by["christmas"]["warehouses"] is None and by["christmas"]["days_away"] == 1


def test_holiday_dates():
    h = {(x["key"], x["start"].year): (x["start"], x["end"]) for x in holidays(2026, 2027)}
    assert h[("rosh-hashana", 2026)] == (date(2026, 9, 11), date(2026, 9, 13))
    assert h[("yom-kippur", 2027)] == (date(2027, 10, 10), date(2027, 10, 11))
    assert h[("thanksgiving", 2026)][1] == date(2026, 11, 26)
    assert h[("bagel-day", 2027)][0] == date(2027, 1, 15)


def test_counts_outlive_the_audit_cap():
    it.append_inventory_audit([_audit("2026-01-05T10:00:00", 50)])
    it.append_inventory_audit([_audit(f"2026-02-01T10:00:{i:02d}", i, name=f"x{i}")
                               for i in range(5)], cap=5)
    assert all(a["name"] != NAME for a in it.load_inventory_audit(0))
    assert it.load_count_history()["rows"][KEY] == [["2026-01-05T10:00:00", 50.0, 0.0]]


def test_history_starts_from_the_audit_already_on_disk():
    it._write_json(it.INVENTORY_AUDIT_FILE, [_audit("2026-01-05T10:00:00", 50)])
    it.append_inventory_audit([_audit("2026-01-12T10:00:00", 40)])
    assert [r[1] for r in it.load_count_history()["rows"][KEY]] == [50.0, 40.0]


def test_import_adds_older_counts_once(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "t")
    import app as app_mod
    c, hd = app_mod.app.test_client(), {"X-Inventory-Token": "t"}
    url, body = "/api/admin/count-history/import", {"entries": [_audit("2025-12-01T10:00:00", 9)]}
    assert c.post(url, json=body, headers=hd).get_json() == {"ok": True, "dry_run": True, "added": 1}
    assert it.load_count_history()["rows"] == {}
    body["dry_run"] = False
    assert c.post(url, json=body, headers=hd).get_json()["added"] == 1
    assert c.post(url, json=body, headers=hd).get_json()["added"] == 0
    assert c.post(url, json={}, headers=hd).status_code == 400
    assert c.post(url, json=body).status_code in (401, 403)
    assert c.get("/api/usage/own-weekly", headers=hd).get_json()["ok"] is True
