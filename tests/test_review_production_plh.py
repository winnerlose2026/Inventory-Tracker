#!/usr/bin/env python3
"""Review fix: $PLH revenue skips production booked to a canceled PO."""
import sys
sys.path.insert(0, ".")

import inventory_tracker as it
import integrations.production_store as ps


def test_canceled_po_bake_is_not_revenue(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    from core.util import business_today
    day = business_today().isoformat()
    recs = [
        {"production_date": day, "distributor": "US Foods", "po_number": "PO-1",
         "lines": [{"variety": "Plain", "cs_count": 56}]},
        {"production_date": day, "distributor": "US Foods", "po_number": "po2",
         "lines": [{"variety": "Plain", "cs_count": 112}]},
    ]
    monkeypatch.setattr(it, "load_production", lambda: recs)
    monkeypatch.setattr(it, "load_labor", lambda: [])
    monkeypatch.setattr(it, "load_bakery_sales", lambda: [])
    monkeypatch.setattr(ps, "canceled_po_keys", lambda: {ps._norm("PO2")})
    from app import app
    j = app.test_client().get("/api/report/plh?grain=week",
                              headers={"X-Inventory-Token": "tok"}).get_json()
    b = next(x for x in j["buckets"] if x["start"] <= day <= x["end"])
    assert b["total_cs"] == 56 and b["canceled_cs"] == 112
    assert b["revenue_dollars"] == 56 * j["case_prices"]["US Foods"]
