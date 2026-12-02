#!/usr/bin/env python3
"""Review fix: malformed bodies are 400s (with the bad entry's index), not
500s raised while holding data_lock, and nothing is half-written."""
import sys
sys.path.insert(0, ".")

import pytest

import inventory_tracker as it

H = {"X-Inventory-Token": "tok"}


@pytest.fixture
def c(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    saved = []
    monkeypatch.setattr(it, "load_labor", lambda: [], raising=False)
    monkeypatch.setattr(it, "save_labor", lambda d: saved.append(d), raising=False)
    monkeypatch.setattr(it, "load_bakery_sales", lambda: [], raising=False)
    monkeypatch.setattr(it, "save_bakery_sales", lambda d: saved.append(d), raising=False)
    from app import app
    client = app.test_client()
    client.saved = saved
    return client


def test_production_ingest_list_body_is_400(c):
    assert c.post("/api/production/ingest", json=[1, 2], headers=H).status_code == 400
    assert c.post("/api/production/ingest", json={"pdf_b64": "eA==", "subject": 5},
                  headers=H).status_code == 400


def test_labor_bad_hours_is_400_with_index(c):
    r = c.post("/api/admin/labor/ingest", headers=H, json={"entries": [
        {"date": "2026-11-10", "hours": 8}, {"date": "2026-11-11", "hours": "eight"}]})
    assert r.status_code == 400 and r.get_json()["index"] == 1
    assert c.saved == []
    assert c.post("/api/admin/labor/ingest", headers=H,
                  json={"entries": ["x"]}).get_json()["index"] == 0
    assert c.post("/api/admin/labor/ingest", headers=H, json=[1]).status_code == 400


def test_labor_good_entries_still_ingest(c):
    r = c.post("/api/admin/labor/ingest", headers=H, json={"entries": [
        {"date": "2026-11-10", "hours": "8", "dollars": None}]})
    assert r.status_code == 200 and r.get_json()["ok"]


def test_bakery_sales_bad_values_are_400_with_index(c):
    ok = {"week_start": "2026-11-09", "total": 10, "channels": {"x": 1}, "splh": "#DIV/0!"}
    for bad in ({"week_start": "2026-11-16", "total": "lots"},
                {"week_start": "2026-11-16", "channels": {"x": "?"}},
                {"week_start": "2026-11-16", "channels": [1]},
                {"week_start": "2026-11-16", "splh": "n/a"},
                {"week_start": 20261116}):
        r = c.post("/api/admin/bakery-sales/ingest", headers=H,
                   json={"entries": [ok, bad]})
        assert r.status_code == 400 and r.get_json()["index"] == 1, bad
    assert c.saved == []
    r = c.post("/api/admin/bakery-sales/ingest", headers=H, json={"entries": [ok]})
    assert r.status_code == 200
