"""A Chefs Warehouse re-ingest keeps arrival_source / transit_* with the
arrival date, so a ship + transit estimate does not turn into a "legacy"
record that flips to arrived on its date (f-1f1be5c9)."""
from __future__ import annotations

import pytest

import inventory_tracker
import sync_inventory as sync
from blueprints.pos import cw_arrival_source_ok


def _rec(total_cs, received, po="1226111"):
    return {"po_number": po, "warehouse": "Opa Locka, FL", "ship_to_id": "600001",
            "total_cs": total_cs, "total_usd": None,
            "lines": [{"cw_item": "10507809", "qty": total_cs, "ext_cost": None}],
            "source_received_at": received,
            "source_sender": "nlopez@chefswarehouse.com"}


@pytest.fixture
def store(monkeypatch):
    state = {"recs": [], "canceled": {}}
    monkeypatch.setattr(sync, "load_chefs_warehouse_pos", lambda: list(state["recs"]))
    monkeypatch.setattr(sync, "save_chefs_warehouse_pos",
                        lambda recs: state.update(recs=list(recs)))
    monkeypatch.setattr(inventory_tracker, "load_canceled_pos",
                        lambda: state["canceled"])
    from integrations import po_health
    monkeypatch.setattr(po_health, "flag_cw_review", lambda *a, **k: None)
    return state


def test_reingest_carries_arrival_source_and_transit(store):
    sync._apply_cw_pos([_rec(112, "2026-12-01T15:00:00Z")])
    store["recs"][0].update(ship_date="2026-12-03T00:00:00",
                            arrival_date="2026-12-08T00:00:00",
                            arrival_source="ship+transit",
                            transit_days=5, transit_basis="learned")
    sync._apply_cw_pos([_rec(168, "2026-12-02T15:00:00Z")])     # corrected PO
    r = store["recs"][0]
    assert r["total_cs"] == 168
    assert r["arrival_source"] == "ship+transit"
    assert r["transit_days"] == 5 and r["transit_basis"] == "learned"
    assert not cw_arrival_source_ok(r.get("arrival_source"), r["arrival_date"])


def test_reingest_of_record_without_source_adds_none(store):
    sync._apply_cw_pos([_rec(112, "2026-12-01T15:00:00Z")])
    sync._apply_cw_pos([_rec(168, "2026-12-02T15:00:00Z")])
    assert "arrival_source" not in store["recs"][0]
