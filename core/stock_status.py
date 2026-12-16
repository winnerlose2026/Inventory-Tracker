"""Weeks-of-supply status: the ONE place the Low / Short / OK lines live.

A PO takes 3-5 weeks to land (JD, 12/14/2026), so:

  on-hand <= 0                 -> OUT
  weeks of supply < 3          -> Low    (an order placed now may not land in time)
  3 <= weeks < 6               -> Short  (time to get the next PO ready)
  weeks >= 6, or no usage rate -> OK

Weeks of supply = on-hand cases / weekly usage. The Inventory tab
(static/app.js invStatusInfo), the Low Stock Alerts card, the order plan's
reorder point and the weekly rep warning email (integrations/low_stock_alert)
all use these numbers; tests/test_stock_status.py fails if app.js drifts.
"""
from __future__ import annotations

LOW_WEEKS = 3.0
SHORT_WEEKS = 6.0

OUT, LOW, SHORT, OK = "OUT", "Low", "Short", "OK"
SEVERITY = {OUT: 0, LOW: 1, SHORT: 2, OK: 3}


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def weeks_of_supply(qty, weekly):
    """qty / weekly, or None when there is no usage rate."""
    w = _f(weekly)
    return (_f(qty) / w) if w > 0 else None


def classify(qty, weekly) -> str:
    q = _f(qty)
    if q <= 0:
        return OUT
    wks = weeks_of_supply(q, weekly)
    if wks is None:
        return OK
    if wks < LOW_WEEKS:
        return LOW
    if wks < SHORT_WEEKS:
        return SHORT
    return OK


def needs_attention(status: str) -> bool:
    return status in (OUT, LOW, SHORT)
