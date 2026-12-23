"""Our own weekly usage per SKU, from the counts: a sanity check on the reps.

The Inventory tab shows it beside the rep's figure and marks a SKU only when
the two are wildly apart. For every pair of counts, used = start count +
deliveries in between - end count (the Houston rule, integrations/
count_usage.py, for every DC); the figure is the average over the 28 days up
to the SKU's last count.

A stretch where stock ROSE with no delivery on record is judged together with
the stretch before it (usually one delivery booked on the wrong side of a
count); if that does not explain it, it is left out rather than counted as
negative usage.

It changes no plan, burn or order. Pure: blueprints/usage_check.py serves it.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from core.util import naive_local_dt
from integrations.stock_insights import _f, _receipts_between

EXCLUDED_CATEGORIES = ("bagels-lto",)
AVG_DAYS, AVG_MIN_DAYS = 28, 14
# "Wildly off": past BOTH, so a 2-case SKU at 4 stays quiet.
OFF_PCT, OFF_CS = 50.0, 5.0
LEAD_DAYS = 10               # distributors stock up ahead of a holiday

# First evening -> last day.
_ROSH = {2025: ((9, 22), (9, 24)), 2026: ((9, 11), (9, 13)), 2027: ((10, 1), (10, 3)),
         2028: ((9, 20), (9, 22)), 2029: ((9, 9), (9, 11)), 2030: ((9, 27), (9, 29))}
_KIPPUR = {2025: ((10, 1), (10, 2)), 2026: ((9, 20), (9, 21)), 2027: ((10, 10), (10, 11)),
           2028: ((9, 29), (9, 30)), 2029: ((9, 18), (9, 19)), 2030: ((10, 6), (10, 7))}


def _thanksgiving(y: int) -> date:
    d = date(y, 11, 1)
    return d + timedelta(days=(3 - d.weekday()) % 7 + 21)


def holidays(first: int, last: int) -> list:
    """Every spike date starting in the years first..last, oldest first."""
    out = []
    for y in range(first, last + 1):
        rows = [("bagel-day", "National Bagel Day", date(y, 1, 15), date(y, 1, 15))]
        for key, label, tbl in (("rosh-hashana", "Rosh Hashana", _ROSH),
                                ("yom-kippur", "Yom Kippur", _KIPPUR)):
            if y in tbl:
                a, b = tbl[y]
                rows.append((key, label, date(y, *a), date(y, *b)))
        t = _thanksgiving(y)
        rows.append(("thanksgiving", "Thanksgiving", t - timedelta(days=1), t))
        rows.append(("christmas", "Christmas / New Year", date(y, 12, 24), date(y + 1, 1, 1)))
        for key, label, a, b in rows:
            out.append({"key": key, "label": label, "start": a, "end": b,
                        "from": a - timedelta(days=LEAD_DAYS), "to": b})
    return sorted(out, key=lambda h: h["start"])


def count_points(rows: list) -> list:
    """[(dt, ts, qty)], one per COUNT, from count-history rows [ts, qty, before].

    Until 2026-10-08 every scan re-applied the same report, so rows close
    together with the same quantity are one count and its first row is when it
    landed. A different quantity 3+ days on is a new count even if re-reads
    filled the gap."""
    out, last_dt = [], None
    for r in rows or []:
        dt = naive_local_dt(r[0])
        if dt is None:
            continue
        q = _f(r[1])
        new = (last_dt is None or (dt - last_dt) > timedelta(hours=36)
               or (abs(q - out[-1][2]) > 0.01 and dt - out[-1][0] >= timedelta(days=3)))
        if new:
            out.append((dt, r[0], q))
        last_dt = dt
    return out


def usage_windows(item: dict, key: str, rows: list, usage_by_key: dict) -> list:
    pts = count_points(rows)
    cdt = naive_local_dt(item.get("last_count_at") or "")
    if cdt is not None and item.get("last_count_qty") is not None:
        # The newest count is known exactly; its audit row is the ingest time.
        pts = [p for p in pts if p[0] < cdt - timedelta(hours=12)]
        pts.append((cdt, item["last_count_at"], _f(item["last_count_qty"])))
    out = []
    for (d0, t0, q0), (d1, t1, q1) in zip(pts, pts[1:]):
        days = (d1 - d0).total_seconds() / 86400.0
        if days < 2:
            continue
        used = q0 + _receipts_between(usage_by_key, key, t0, t1) - q1
        w = {"start": d0, "end": d1, "days": days, "used": used, "q0": q0}
        w["valid"] = used >= -max(2.0, 0.05 * q0)
        if not w["valid"] and out and out[-1]["valid"]:
            p = out[-1]
            both = {"start": p["start"], "end": d1, "days": p["days"] + days,
                    "used": p["used"] + used, "q0": p["q0"], "valid": True}
            if both["used"] >= -max(2.0, 0.05 * both["q0"]):
                out[-1] = both
                continue
        out.append(w)
    return out


def daily_rates(windows: list) -> dict:
    """{date: cases used that day} for the days usable windows cover."""
    out = {}
    for w in windows:
        if not w["valid"]:
            continue
        rate = max(0.0, w["used"]) / w["days"]
        d, end = w["start"].date(), w["end"].date()
        while d < end:                      # the count day belongs to the next one
            out[d] = rate
            d += timedelta(days=1)
    return out


def average(days: dict, last: date) -> tuple:
    """(cases a week, days covered) over the AVG_DAYS before ``last``."""
    vals = [days[d] for d in (last - timedelta(days=i) for i in range(1, AVG_DAYS + 1))
            if d in days]
    if len(vals) < AVG_MIN_DAYS:
        return None, len(vals)
    return round(sum(vals) / len(vals) * 7.0, 1), len(vals)


def compare(inv: dict, usage: list, history: dict, now: datetime) -> dict:
    """{item_key: {own, rep, days, off, rep_at, plan, holidays}} for every SKU
    with enough counts. ``off`` is "high" / "low" (the rep against us) or "".
    ``history`` is load_count_history() with the live audit rows merged in."""
    usage_by_key: dict = {}
    for r in usage or []:
        usage_by_key.setdefault(r.get("item_key") or "", []).append(r)
    cal = holidays(now.year - 1, now.year + 1)
    out = {}
    for key, it in inv.items():
        if (it.get("category") or "") in EXCLUDED_CATEGORIES:
            continue
        rows = (history.get("rows") or {}).get((it.get("name") or key).strip().lower())
        wins = usage_windows(it, key, rows, usage_by_key)
        if not wins:
            continue
        last = wins[-1]["end"].date()
        own, covered = average(daily_rates(wins), last)
        if own is None:
            continue
        # A count-usage DC (Houston) plans on our figure already: show that
        # one, so it agrees with its weeks remaining, against what the rep says.
        on_counts = (it.get("usage_source") or "") == "counts"
        if on_counts:
            own = round(_f(it.get("weekly_usage")), 1)
        rep = it.get("rep_weekly_usage") if on_counts else it.get("weekly_usage")
        rep = None if rep is None else round(_f(rep), 1)
        off = ""
        if rep is not None and abs(rep - own) >= OFF_CS \
                and abs(rep - own) >= OFF_PCT / 100.0 * own:
            off = "high" if rep > own else "low"
        out[key] = {"own": own, "rep": rep, "days": covered, "off": off,
                    "plan": "counts" if on_counts else "reps",
                    "rep_at": str((it.get("rep_usage_reported_at") if on_counts
                                   else it.get("last_usage_report_at")) or "")[:10],
                    "holidays": [h["label"] for h in cal if h["from"] < last
                                 and h["to"] >= last - timedelta(days=AVG_DAYS)]}
    return out


__all__ = ["compare", "average", "holidays", "usage_windows", "daily_rates", "count_points"]
