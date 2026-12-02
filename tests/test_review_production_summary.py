#!/usr/bin/env python3
"""Review fix: /api/production/summary adds line sums everywhere, so
total_cs == sum(by_distributor) == sum(by_variety); the printed header
totals are exposed separately."""
import sys
sys.path.insert(0, ".")

import inventory_tracker as it


def test_summary_uses_line_sums_and_reports_header_mismatch(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    recs = [
        {"production_date": "2026-11-10", "distributor": "US Foods",
         "total_cases": 112,                              # header says 112 ...
         "lines": [{"variety": "Plain", "cs_count": 56}]},  # ... lines say 56
        {"production_date": "2026-11-10", "distributor": "Cheney Brothers",
         "total_cases": 24, "lines": [{"variety": "Sesame", "cs_count": 24}]},
    ]
    monkeypatch.setattr(it, "load_production", lambda: recs)
    from app import app
    j = app.test_client().get("/api/production/summary?period=day",
                              headers={"X-Inventory-Token": "tok"}).get_json()
    b = next(x for x in j["buckets"] if x["key"] == "2026-11-10")
    assert b["total_cs"] == 80
    assert sum(b["by_distributor"].values()) == 80 == sum(b["by_variety"].values())
    assert b["by_distributor"]["US Foods"] == 56
    assert b["header_total_cs"] == 136 and b["header_mismatches"] == 1
