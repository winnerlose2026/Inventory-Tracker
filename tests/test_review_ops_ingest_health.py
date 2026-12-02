"""po-gap issues are keyed by distributor AND warehouse (Chicago, IL is a
Chefs Warehouse DC and a US Foods DC)."""
from datetime import datetime, timedelta, timezone

from core import feed_health
from integrations import ingest_health as IH

NOW = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)


def _po(dist, wh, days_ago, n):
    return {"po_number": f"{dist[:2]}{n}", "distributor": dist, "warehouse": wh,
            "ordered_at": (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d"),
            "status": "arrived"}


def test_us_foods_chicago_does_not_clear_chefs_warehouse_chicago(monkeypatch):
    import blueprints.pos as pos
    ledger = ([_po("Chefs Warehouse", "Chicago, IL", d, i)
               for i, d in enumerate((44, 37, 30, 23, 16))]          # overdue
              + [_po("US Foods", "Chicago, IL", d, i)
                 for i, d in enumerate((29, 22, 15, 8, 1))])          # on time
    monkeypatch.setattr(pos, "build_po_ledger", lambda: ledger)
    monkeypatch.delenv("PO_GAP_IGNORE", raising=False)
    feed_health.raise_issue("po-gap:Chicago, IL", "legacy key", "warn")
    out = IH.check_po_cadence(now=NOW)
    assert out["Chefs Warehouse|Chicago, IL"]["overdue"] is True
    assert out["US Foods|Chicago, IL"]["overdue"] is False
    issues = feed_health.snapshot()["issues"]
    assert "po-gap:Chefs Warehouse|Chicago, IL" in issues
    assert "po-gap:US Foods|Chicago, IL" not in issues
    assert "po-gap:Chicago, IL" not in issues          # legacy key cleared
