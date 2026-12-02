"""Production-day parsing/validation and pallet padding when the line
multiple does not divide the pallet."""
from __future__ import annotations

import json
from datetime import datetime

import pytest

import integrations.planning_config as pc
from core import feed_health
from integrations.order_plan import daily_schedule, plan_orders
from test_order_plan import NOW, _inv, _item


@pytest.fixture
def override(tmp_path, monkeypatch):
    path = tmp_path / "planning_config.json"
    monkeypatch.setenv("PLANNING_CONFIG_FILE", str(path))
    pc._CACHE.update(key=None, data=None)
    yield path
    pc._CACHE.update(key=None, data=None)


def _write(path, obj_or_text):
    path.write_text(obj_or_text if isinstance(obj_or_text, str)
                    else json.dumps(obj_or_text))
    pc._CACHE.update(key=None, data=None)


def test_abbreviations_are_understood():
    days, bad = pc.parse_production_days(["M", "T", "W", "Th", "F"])
    assert days == [0, 1, 2, 3, 4] and bad == []
    days, bad = pc.parse_production_days(["Tues", "thurs", "Sa", "Su", "monday."])
    assert days == [0, 1, 3, 5, 6] and bad == []
    assert pc.production_weekdays({"capacity": {"production_days": ["Tu", "Th"]}}) == [1, 3]


def test_unknown_day_names_no_longer_500_the_schedule(override):
    _write(override, {"capacity": {"production_days": ["Lundi", "Mardi"]}})
    cfg = pc.load_planning_config()
    assert pc.production_weekdays(cfg) == [0, 1, 2, 3, 4]
    assert "planning-config:production-days" in feed_health.snapshot()["issues"]
    sch = daily_schedule([], {"warehouses": []}, cfg, [], now=NOW)
    assert len(sch["days"]) == 10
    # and a raw cfg handed straight in (no load) is safe too
    raw = {"capacity": {"production_days": ["xx"]}, "pallet_cs": 56}
    assert len(daily_schedule([], {"warehouses": []}, raw, [], now=NOW)["days"]) == 10
    _write(override, {"capacity": {"production_days": ["M", "W", "F"]}})
    cfg = pc.load_planning_config()
    assert pc.production_weekdays(cfg) == [0, 2, 4]
    assert "planning-config:production-days" not in feed_health.snapshot()["issues"]


def test_unparseable_override_raises_an_issue(override):
    _write(override, "{not json")
    cfg = pc.load_planning_config()
    assert cfg["capacity"]["max_cs_per_day"] == 336           # defaults
    assert "planning-config:unreadable" in feed_health.snapshot()["issues"]
    _write(override, {"freezer_pallet_cap": 100})
    assert pc.load_planning_config()["freezer_pallet_cap"] == 100
    assert "planning-config:unreadable" not in feed_health.snapshot()["issues"]


def test_padding_lands_exactly_on_the_pallet_when_mult_does_not_divide_it():
    cfg = pc.load_planning_config()
    cfg["ordering"]["line_multiple_cs"] = 10          # 56 % 10 != 0
    inv = _inv(_item("Egg", "Alcoa, TN", 5.0, 1.0),
               _item("Plain", "Alcoa, TN", 30.0, 4.0))
    o = plan_orders(inv, cfg, "reps", now=NOW)["warehouses"][0]["order_now"]
    assert o["total_cs"] % 56 == 0
    assert sum(l["qty"] for l in o["lines"]) == o["total_cs"]
    assert o["padded_cs"] == o["total_cs"] - o["needed_cs"]
    assert o["pallets"] == o["total_cs"] // 56


def test_monday_only_schedule():
    cfg = {"capacity": {"production_days": ["M"], "max_cs_per_day": 336},
           "pallet_cs": 56}
    sch = daily_schedule([], {"warehouses": []}, cfg, [], now=datetime(2026, 10, 23, 9))
    assert all(datetime.fromisoformat(d["date"]).weekday() == 0 for d in sch["days"])
