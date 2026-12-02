#!/usr/bin/env python3
"""Review fix: /api/forecast/true-up honours reported_at.

Only forecast burns up to the snapshot are reversed; movement after it is
carried forward onto the vendor's number; times are compared as datetimes."""
import sys
sys.path.insert(0, ".")

import pytest

import inventory_tracker as it
from blueprints import reporting as RP

H = {"X-Inventory-Token": "tok"}
KEY = "plain bagel - zebulon"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    state = {"inv": {KEY: {"name": "Plain Bagel - Zebulon", "warehouse": "Zebulon, NC",
                           "quantity": 70.0, "unit": "cs"}},
             "usage": [], "saved": None}
    monkeypatch.setattr(it, "load_inventory", lambda: state["inv"])
    monkeypatch.setattr(it, "load_usage", lambda: state["usage"])
    monkeypatch.setattr(RP, "save_inventory_and_usage",
                        lambda inv, usage: state.update(saved=(inv, usage)))
    from app import app
    return app.test_client(), state


def _burn(day, amt=10.0):
    return {"item_key": KEY, "amount": amt, "source": "forecast-daily",
            "forecast_date": day, "timestamp": day + "T05:05:00"}


def _post(c, **body):
    body.setdefault("warehouse", "Zebulon, NC")
    return c.post("/api/forecast/true-up", json=body, headers=H)


def test_burns_after_the_snapshot_are_kept_and_carried_forward(env):
    c, st = env
    # 100 on hand, burns of 10 on 11-09, 11-10, 11-11 -> live 70.
    st["usage"][:] = [_burn("2026-11-09"), _burn("2026-11-10"), _burn("2026-11-11")]
    r = _post(c, reported_at="2026-11-10", items=[{"name": KEY, "reported_qty": 85}])
    assert r.status_code == 200, r.get_json()
    [rec] = r.get_json()["reconciled"]
    assert rec["forecast_burned_reversed"] == 20       # 11-09 and 11-10 only
    assert rec["consumed_after_snapshot"] == 10
    assert rec["new_quantity"] == 75                   # 85 - the 11-11 burn
    assert rec["actual_used"] == 15                    # 100 -> 85 by the 10th
    reversed_days = [e["forecast_date"] for e in st["usage"] if e.get("reversed")]
    assert reversed_days == ["2026-11-09", "2026-11-10"]
    assert st["inv"][KEY]["quantity"] == 75


def test_offset_timestamps_compare_as_datetimes(env):
    c, st = env
    # A restock at 03:00-05:00 (08:00Z) is AFTER a 06:00Z snapshot, though
    # its string sorts before "2026-11-11T06:00:00Z".
    st["usage"][:] = [
        {"item_key": KEY, "amount": -20.0, "source": "restock",
         "timestamp": "2026-11-11T03:00:00-05:00"},
    ]
    st["inv"][KEY]["quantity"] = 90.0
    r = _post(c, reported_at="2026-11-11T06:00:00Z",
              items=[{"name": KEY, "reported_qty": 60}])
    [rec] = r.get_json()["reconciled"]
    assert rec["arrivals_since"] == 0 and rec["arrivals_after_snapshot"] == 20
    assert rec["new_quantity"] == 80


def test_snapshot_older_than_latest_truth_is_skipped(env):
    c, st = env
    st["usage"][:] = [{"item_key": KEY, "amount": 5.0, "source": "vendor-truth",
                       "reported_at": "2026-11-12", "timestamp": "2026-11-12T15:00:00Z"}]
    r = _post(c, reported_at="2026-11-10", items=[{"name": KEY, "reported_qty": 50}])
    j = r.get_json()
    assert j["reconciled"] == [] and "later vendor truth" in j["skipped"][0]["reason"]


def test_bad_bodies_are_400s(env):
    c, _ = env
    assert _post(c, items=["x"]).status_code == 400
    r = _post(c, items=[{"name": KEY, "reported_qty": 1}, 5])
    assert r.status_code == 400 and r.get_json()["index"] == 1
    assert _post(c, reported_at="next tuesday",
                 items=[{"name": KEY, "reported_qty": 1}]).status_code == 400
    assert c.post("/api/forecast/true-up", json=[1], headers=H).status_code == 400
