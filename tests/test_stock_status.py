"""Weeks-of-supply status lines (JD 12/14/2026): Low < 3 wk, Short < 6 wk,
OK >= 6 wk, OUT at 0 -- the Inventory tab, the order plan's reorder point and
the weekly rep warning email all use them."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

from core.stock_status import LOW_WEEKS, SHORT_WEEKS, classify
from integrations import low_stock_alert as lsa
from integrations.order_plan import plan_orders
from integrations.planning_config import load_planning_config

NOW = datetime(2026, 12, 15, 14, 0)     # a Tuesday


def test_lines():
    assert (LOW_WEEKS, SHORT_WEEKS) == (3.0, 6.0)
    assert classify(0, 10) == "OUT"
    assert classify(29, 10) == "Low"
    assert classify(30, 10) == "Short"
    assert classify(59, 10) == "Short"
    assert classify(60, 10) == "OK"
    assert classify(5, 0) == "OK"                  # no usage rate


def test_app_js_uses_the_same_lines():
    js = (Path(__file__).resolve().parent.parent / "static" / "app.js").read_text()
    assert re.search(r"const STOCK_LOW_WEEKS = 3;", js)
    assert re.search(r"const STOCK_SHORT_WEEKS = 6;", js)


def _item(variety, wh, qty, wu, dist="US Foods", on_order=None, count=None, **kw):
    d = {"name": f"{variety} Bagel 4oz [{wh}]", "warehouse": wh, "distributor": dist,
         "category": "bagels", "quantity": qty, "weekly_usage": wu,
         "on_order": on_order or [],
         "last_count_at": (count or (NOW - timedelta(days=1))).isoformat()}
    d.update(kw)
    return d


def _inv(*items):
    return {i["name"].lower(): i for i in items}


def test_reorder_point_is_six_weeks():
    cfg = load_planning_config()
    cfg["ordering"] = dict(cfg.get("ordering") or {}, seasonal=[])   # no holiday uplift
    # 5.5 weeks of supply, nothing on order: under the Short line -> order now
    inv = _inv(_item("Plain", "Manassas, VA", 55.0, 10.0))
    w = plan_orders(inv, cfg, "reps", now=NOW)["warehouses"][0]
    assert w["order_now"] and w["reorder_days"] == 42
    assert w["lines"][0]["stock_status"] == "Short"
    # 6.5 weeks: no order yet
    inv = _inv(_item("Plain", "Manassas, VA", 65.0, 10.0))
    w = plan_orders(inv, cfg, "reps", now=NOW)["warehouses"][0]
    assert not w["order_now"]


def test_alert_counts_on_order_and_skips_ok_lto_and_other_distributors():
    inv = _inv(
        _item("Plain", "La Mirada, CA", 20.0, 10.0),                         # Low
        _item("Everything", "La Mirada, CA", 45.0, 10.0),                    # Short
        _item("Sesame", "La Mirada, CA", 40.0, 10.0,                         # Short, covered
              on_order=[{"qty": 30, "po_number": "1"}]),
        _item("Egg", "La Mirada, CA", 80.0, 10.0),                           # OK
        _item("Pumpernickel", "La Mirada, CA", 0.0, 10.0, category="bagels-lto"),
        _item("Plain", "NYC", 1.0, 10.0, dist="Chefs Warehouse"),
    )
    whs = lsa.evaluate(inv, NOW)
    assert [w["warehouse"] for w in whs] == ["La Mirada, CA"]
    assert [l["variety"] for l in whs[0]["lines"]] == ["Plain", "Everything"]
    assert not whs[0]["stale"]


def test_discontinued_variety_is_never_reordered():
    # 12/29/2026: the rep note and Suggested Orders both asked for Whole Wheat
    # Everything after JD discontinued it. Its near-namesakes still count.
    names = ("Whole Wheat Everything", "Whole Wheat", "Everything")
    inv = _inv(*[_item(v, "Manassas, VA", 20.0, 10.0) for v in names])
    whs = lsa.evaluate(inv, NOW)
    assert {l["variety"] for l in whs[0]["lines"]} == {"Whole Wheat", "Everything"}
    cfg = load_planning_config()
    w = plan_orders(inv, cfg, "reps", now=NOW)["warehouses"][0]
    cuts = [w["order_now"], *w["projected_orders"]]
    assert cuts and all(l["variety"] != names[0] for o in cuts for l in o["lines"])
    assert {l["variety"] for l in w["order_now"]["lines"]} == {"Whole Wheat", "Everything"}
    # Low on nothing but the discontinued bagel: no email, no suggested order.
    only = _inv(_item(names[0], "Riviera Beach, FL", 10.0, 12.0, dist="Cheney Brothers"),
                _item("Plain", "Riviera Beach, FL", 900.0, 10.0, dist="Cheney Brothers"))
    assert lsa.evaluate(only, NOW) == []
    assert not plan_orders(only, cfg, "reps", now=NOW)["warehouses"][0]["order_now"]
    # The list is config: emptying it brings the variety back.
    cfg["ordering"]["discontinued_varieties"] = []
    assert plan_orders(only, cfg, "reps", now=NOW)["warehouses"][0]["order_now"]


def test_stale_count_is_held_and_weekly_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(lsa.it, "DATA_DIR", tmp_path)
    sent = []
    monkeypatch.setattr(lsa, "_send", lambda to, cc, s, b, k: (sent.append((to, s, b, cc)) or (True, "sent")))
    monkeypatch.setattr(lsa, "_record", lambda summary, **k: None)
    inv = _inv(_item("Plain", "La Mirada, CA", 20.0, 10.0),
               _item("Plain", "Zebulon, NC", 20.0, 10.0, count=NOW - timedelta(days=20)))
    res = lsa.run(NOW, inv=inv)
    # TO the buyer who cuts the PO, cc the rep (JD 12/15).
    assert len(sent) == 1 and sent[0][0] == ["robin.bell@usfoods.com"]
    assert sent[0][3][0] == "sam.travlos@usfoods.com"
    assert "Hi Robin," in sent[0][2] and "3-5 weeks" in sent[0][2]
    assert any(h["warehouse"] == "Zebulon, NC" and "days old" in h["reason"] for h in res["held"])
    # same week: not again; next week: again (weekly while still short)
    lsa.run(NOW + timedelta(hours=2), inv=inv)
    assert len(sent) == 1
    lsa.run(NOW + timedelta(days=7), inv=inv)
    assert len(sent) == 2


def test_cheney_facilities_share_one_email_to_ross(monkeypatch, tmp_path):
    monkeypatch.setattr(lsa.it, "DATA_DIR", tmp_path)
    sent = []
    monkeypatch.setattr(lsa, "_send", lambda to, cc, s, b, k: (sent.append((to, s, b, cc)) or (True, "sent")))
    monkeypatch.setattr(lsa, "_record", lambda summary, **k: None)
    inv = _inv(_item("Plain", "Ocala, FL", 40.0, 10.0, dist="Cheney Brothers"),
               _item("Plain", "Punta Gorda, FL", 25.0, 10.0, dist="Cheney Brothers"))
    lsa.run(NOW, inv=inv)
    assert len(sent) == 1 and sent[0][0] == ["erinw@cheneybrothers.com"]
    assert sent[0][3] == ["mross@cheneybrothers.com", "jd@hhbagels.com", "isaiah@hhbagels.com"]
    assert "Hi Erin," in sent[0][2]
    assert "Ocala, FL:" in sent[0][2] and "Punta Gorda, FL:" in sent[0][2]


def test_riviera_goes_to_beller_apart_from_ocala():
    groups = lsa.group_by_recipients([{"warehouse": w} for w in
                                      ("Riviera Beach, FL", "Ocala, FL", "Punta Gorda, FL")])
    assert [(to, cc, [w["warehouse"] for w in whs]) for to, cc, whs in groups] == [
        (["erinw@cheneybrothers.com"], ["mross@cheneybrothers.com"], ["Ocala, FL", "Punta Gorda, FL"]),
        (["jbeller@cheneybrothers.com"], ["mross@cheneybrothers.com"], ["Riviera Beach, FL"]),
    ]


def test_alcoa_low_stock_goes_to_haider_cc_kim(monkeypatch, tmp_path):
    # Alcoa was watch-only until 2026-12-15; now the buyer gets it, Kim cc'd.
    monkeypatch.setattr(lsa.it, "DATA_DIR", tmp_path)
    sent = []
    monkeypatch.setattr(lsa, "_send", lambda to, cc, s, b, k: (sent.append((to, s, b, cc)) or (True, "sent")))
    monkeypatch.setattr(lsa, "_record", lambda summary, **k: None)
    lsa.run(NOW, inv=_inv(_item("Plain", "Alcoa, TN", 5.0, 10.0)))
    assert len(sent) == 1 and sent[0][0] == ["haider.cogollo@usfoods.com"]
    assert "kimberly.cobb@usfoods.com" in sent[0][3]
    assert "christy.dunn@usfoods.com" not in sent[0][3]


def test_po_note_goes_to_each_dcs_buyer():
    from integrations import rep_registry as RR
    assert {wh: RR.po_recipients(wh) for wh in RR.WAREHOUSES} == {
        "Manassas, VA": ["lisa.athey@usfoods.com"],
        "Zebulon, NC": ["maria.hernandez@usfoods.com"],
        "La Mirada, CA": ["robin.bell@usfoods.com"],
        "Chicago, IL": ["gabriel.garcia@usfoods.com"],
        "Alcoa, TN": ["haider.cogollo@usfoods.com"],
        "Houston, TX": ["tom.foley@usfoods.com", "morgan.cooper@usfoods.com"],
        "Riviera Beach, FL": ["jbeller@cheneybrothers.com"],
        "Ocala, FL": ["erinw@cheneybrothers.com"],
        "Punta Gorda, FL": ["erinw@cheneybrothers.com"],
    }
    # Nobody on the never-email list (people who left included) is a buyer.
    buyers = {a for wh in RR.WAREHOUSES for a in RR.po_recipients(wh)}
    assert "marbelf@cheneybrothers.com" in RR.never_email()
    assert not buyers & set(RR.NEVER_EMAIL_EXTRA)
    groups = lsa.group_by_recipients([{"warehouse": "Manassas, VA"}])
    assert groups[0][0] == ["lisa.athey@usfoods.com"]
    assert groups[0][1] == ["thomas.paxson@usfoods.com", "jasmin.gomez@usfoods.com"]


def test_filtered_run_never_clears_issues(monkeypatch, tmp_path):
    monkeypatch.setattr(lsa.it, "DATA_DIR", tmp_path)
    calls = []
    import core.feed_health as fh
    monkeypatch.setattr(fh, "clear_issue", lambda k: calls.append(("clear", k)))
    monkeypatch.setattr(fh, "raise_issue", lambda *a: calls.append(("raise", a[0])))
    monkeypatch.setattr(fh, "record", lambda *a, **k: calls.append(("record", a[0])))
    monkeypatch.setattr(lsa, "_send", lambda *a: (True, "sent"))
    lsa.run(NOW, inv=_inv(_item("Plain", "La Mirada, CA", 20.0, 10.0)),
            warehouses=["La Mirada, CA"])
    assert not [c for c in calls if c[0] in ("clear", "record")]


def test_weekly_catch_up_fire_time():
    import scheduler
    from datetime import timezone
    now = datetime(2026, 12, 15, 19, 30, tzinfo=timezone.utc)      # Tue
    assert scheduler._last_fire(now, ((1, 19, 5),)) == now.replace(minute=5)
    now = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)
    assert scheduler._last_fire(now, ((1, 19, 5),)).day == 8
