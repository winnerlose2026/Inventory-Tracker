"""Our own weekly usage per SKU, from the counts, next to the reps' figure.

For every pair of counts: used = start count + deliveries in between - end
count (the Houston rule, integrations/count_usage.py, for every DC). That is
spread evenly over the days between the counts, then rolled up two ways:

  * weekly      -- Monday-Sunday, so a week can be put next to the reps' week.
  * 4-week avg  -- the 28 days up to a SKU's last count (at least 14 of them
                   covered by usable counts).

A stretch where stock ROSE with no delivery on record is judged together with
the stretch before it (usually one delivery booked on the wrong side of a
count); if that does not explain it, it is left out rather than counted as
negative usage.

Holidays: for each spike date in HOLIDAYS the warehouse draw in the run-up is
compared with ordinary weeks around it, same SKUs only. Distributors ship
ahead of a holiday, so the run-up is LEAD_DAYS before it through its last day.
This is an indicator: it changes no plan, burn or order.

Pure: blueprints/usage_check.py serves it.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from core.util import naive_local_dt
from integrations.stock_insights import _f, _receipts_between, _variety

EXCLUDED_CATEGORIES = ("bagels-lto",)
AVG_DAYS, AVG_MIN_DAYS = 28, 14
WEEK_MIN_DAYS = 4            # days of a week the counts must cover
WEEK_MIN_SKUS = 0.6          # share of a DC's SKUs needed for a DC total
DC_GAP_PCT, DC_GAP_CS = 20.0, 10.0      # flag a DC past both
SKU_GAP_PCT, SKU_GAP_CS = 30.0, 3.0     # flag a SKU past both
REP_STALE_DAYS = 21
SPIKE_RATIO, SPIKE_CS = 1.5, 5.0
LEAD_DAYS = 10
BASE_DAYS = 42               # ordinary days this far either side

# First evening -> last day.
_ROSH = {2025: ((9, 22), (9, 24)), 2026: ((9, 11), (9, 13)), 2027: ((10, 1), (10, 3)),
         2028: ((9, 20), (9, 22)), 2029: ((9, 9), (9, 11)), 2030: ((9, 27), (9, 29))}
_KIPPUR = {2025: ((10, 1), (10, 2)), 2026: ((9, 20), (9, 21)), 2027: ((10, 10), (10, 11)),
           2028: ((9, 29), (9, 30)), 2029: ((9, 18), (9, 19)), 2030: ((10, 6), (10, 7))}

# What the holiday did in our own stores last season: Toast chain net sales,
# each day against the same weekday in four ordinary weeks around it.
RETAIL_LAST_SEASON = {
    "rosh-hashana": "+5% over the 3 days (Sep 22\u201324, 2025)",
    "yom-kippur": "+67% on the day (Oct 2, 2025)",
    "thanksgiving": "+47% the day before (Nov 26, 2025)",
    "christmas": "+39% Christmas Eve, +47% New Year\u2019s Day (2025\u201326)",
    "bagel-day": "+41% sales, +88% checks (Jan 15, 2026)",
}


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


# ---------------------------------------------------------------------------
# Counts -> usage per day
# ---------------------------------------------------------------------------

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


def _avg(days: dict, last: "date | None", n: int = AVG_DAYS) -> tuple:
    if last is None:
        return None, 0
    vals = [days[d] for d in (last - timedelta(days=i) for i in range(1, n + 1)) if d in days]
    if len(vals) < AVG_MIN_DAYS:
        return None, len(vals)
    return round(sum(vals) / len(vals) * 7.0, 1), len(vals)


def _gap(own, rep) -> "float | None":
    return round((rep - own) / own * 100.0, 0) if own else None


def _gap_flag(own, rep, pct, cs) -> str:
    if own is None or rep is None:
        return ""
    if abs(rep - own) < cs or (own and abs(rep - own) / own * 100.0 < pct):
        return ""
    return "rep_high" if rep > own else "rep_low"


# ---------------------------------------------------------------------------
# Holidays
# ---------------------------------------------------------------------------

def holiday_effect(h: dict, sku_days: list, ordinary) -> "dict | None":
    """Warehouse draw in the holiday's run-up against ordinary days around it,
    only for SKUs whose counts cover both. None = not enough counts."""
    span = [h["from"] + timedelta(days=i) for i in range((h["to"] - h["from"]).days + 1)]
    base = [d for d in (h["from"] - timedelta(days=BASE_DAYS) + timedelta(days=i)
                        for i in range(len(span) + 2 * BASE_DAYS)) if ordinary(d)]
    hot = usual = 0.0
    n = 0
    for days in sku_days:
        a = [days[d] for d in span if d in days]
        b = [days[d] for d in base if d in days]
        if len(a) < 0.7 * len(span) or len(b) < 14:
            continue
        hot += sum(a) / len(a) * 7.0
        usual += sum(b) / len(b) * 7.0
        n += 1
    if not usual or n < 0.5 * max(1, len(sku_days)):
        return None
    return {"cs_wk": round(hot, 0), "usual_cs_wk": round(usual, 0),
            "change_pct": round((hot / usual - 1.0) * 100.0, 0), "skus": n}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def build_report(inv: dict, usage: list, history: dict, now: datetime,
                 weeks: int = 12) -> dict:
    """``history`` is inventory_tracker.load_count_history() with the live
    audit rows merged in."""
    today = now.date()
    this_mon = today - timedelta(days=today.weekday())
    mons = [this_mon - timedelta(days=7 * i) for i in range(weeks - 1, -1, -1)]
    since = history.get("count_usage_since") or {}
    usage_by_key: dict = {}
    rep_days: dict = {}                    # key -> {date: rep figure / 7}
    for r in usage or []:
        k = r.get("item_key") or ""
        usage_by_key.setdefault(k, []).append(r)
        if (r.get("source") or "") == "forecast-daily":
            dt = naive_local_dt(r.get("timestamp"))
            if dt is not None:
                rep_days.setdefault(k, {})[dt.date()] = _f(r.get("amount"))

    whs: dict = {}
    all_days = []
    for key, it in inv.items():
        if (it.get("category") or "") in EXCLUDED_CATEGORIES or it.get("hidden"):
            continue
        rows = (history.get("rows") or {}).get((it.get("name") or key).strip().lower())
        wins = usage_windows(it, key, rows, usage_by_key)
        if not wins:
            continue
        wh = it.get("warehouse") or ""
        days = daily_rates(wins)
        all_days.append(days)
        last = wins[-1]["end"].date()
        avg, avg_n = _avg(days, last)
        on_counts = (it.get("usage_source") or "") == "counts"
        rep = it.get("rep_weekly_usage") if on_counts else it.get("weekly_usage")
        rep = None if rep is None else round(_f(rep), 1)
        cutoff = naive_local_dt(since.get(wh)) if on_counts else None
        wk = []
        for m in mons:
            span = [m + timedelta(days=i) for i in range(7)]
            own = [days[d] for d in span if d in days]
            theirs = [rep_days[key][d] for d in span if d in rep_days.get(key, {})]
            if cutoff is not None and m + timedelta(days=6) >= cutoff.date():
                # The burn was our own figure by then: show the rep's latest.
                theirs = [] if rep is None else [rep / 7.0]
            wk.append({"week_of": m.isoformat(),
                       "own": round(sum(own) / len(own) * 7.0, 1)
                       if len(own) >= WEEK_MIN_DAYS else None,
                       "rep": round(sum(theirs) / len(theirs) * 7.0, 1) if theirs else None})
        done = [w["own"] for w in wk if w["own"] is not None]
        prior = done[-5:-1]
        spike = bool(len(prior) >= 3 and done[-1] >= SPIKE_RATIO * (sum(prior) / len(prior))
                     and done[-1] - sum(prior) / len(prior) >= SPIKE_CS)
        rep_at = (it.get("rep_usage_reported_at") if on_counts
                  else it.get("last_usage_report_at")) or ""
        w = whs.setdefault(wh, {"warehouse": wh, "distributor": it.get("distributor") or "",
                                "plan_basis": "reps", "skus": [], "last_count_at": "",
                                "rep_reported_at": ""})
        if on_counts:
            w["plan_basis"] = "counts"
        w["last_count_at"] = max(w["last_count_at"], it.get("last_count_at") or "")
        w["rep_reported_at"] = max(w["rep_reported_at"], rep_at)
        w["skus"].append({"item_key": key, "variety": _variety(it.get("name") or key),
                          "own_4w": avg, "own_4w_days": avg_n, "rep": rep,
                          "gap_pct": _gap(avg, rep) if avg is not None and rep is not None else None,
                          "flag": _gap_flag(avg, rep, SKU_GAP_PCT, SKU_GAP_CS),
                          "last_week": done[-1] if done else None, "spike": spike,
                          "weeks": wk})

    def week_rows(skus: list) -> list:
        out = []
        for i, m in enumerate(mons):
            cells = [s["weeks"][i] for s in skus]
            got = [c for c in cells if c["own"] is not None]
            full = len(got) >= WEEK_MIN_SKUS * max(1, len(cells))
            both = [c for c in got if c["rep"] is not None]
            out.append({"week_of": m.isoformat(), "skus": len(got), "of": len(cells),
                        "own": round(sum(c["own"] for c in got), 0) if full else None,
                        # the rep's total for the same SKUs, or it is no comparison
                        "rep": round(sum(c["rep"] for c in both), 0)
                        if full and len(both) >= 0.9 * len(got) else None})
        return out

    rows = []
    for w in whs.values():
        w["skus"].sort(key=lambda s: -(s["own_4w"] or s["rep"] or 0))
        ok = [s for s in w["skus"] if s["own_4w"] is not None and s["rep"] is not None]
        w["own_4w"] = round(sum(s["own_4w"] for s in ok), 1) if ok else None
        w["rep"] = round(sum(s["rep"] for s in ok), 1) if ok else None
        w["compared_skus"], w["sku_count"] = len(ok), len(w["skus"])
        w["gap_pct"] = _gap(w["own_4w"], w["rep"]) if ok else None
        w["flag"] = _gap_flag(w["own_4w"], w["rep"], DC_GAP_PCT, DC_GAP_CS)
        dt = naive_local_dt(w["rep_reported_at"])
        w["rep_age_days"] = max(0, (today - dt.date()).days) if dt else None
        w["rep_stale"] = w["rep_age_days"] is None or w["rep_age_days"] > REP_STALE_DAYS
        w["weeks"] = week_rows(w["skus"])
        rows.append(w)
    rows.sort(key=lambda w: (w["distributor"] != "US Foods", w["distributor"], w["warehouse"]))

    hol = holidays(today.year - 1, today.year + 1)
    hot = set()
    for h in hol:
        for i in range((h["to"] - h["from"]).days + 1):
            hot.add(h["from"] + timedelta(days=i))

    def ordinary(d):
        return d not in hot and d < today

    cards = []
    for key in RETAIL_LAST_SEASON:
        mine = [h for h in hol if h["key"] == key]
        nxt = next((h for h in mine if h["end"] >= today), None)
        measured = None
        for h in reversed([h for h in mine if h["end"] < today]):
            eff = holiday_effect(h, all_days, ordinary)
            if eff:
                measured = dict(eff, year=h["start"].year, run_up_from=h["from"].isoformat(),
                                run_up_to=h["to"].isoformat())
                break
        cards.append({"key": key, "label": mine[0]["label"],
                      "next_start": nxt["start"].isoformat() if nxt else "",
                      "next_end": nxt["end"].isoformat() if nxt else "",
                      "days_away": (nxt["start"] - today).days if nxt else None,
                      "warehouses": measured, "stores": RETAIL_LAST_SEASON[key]})
    cards.sort(key=lambda c: c["next_start"] or "9999")

    totals = week_rows([s for w in rows for s in w["skus"]])
    for t in totals:
        a = date.fromisoformat(t["week_of"])
        t["holidays"] = [h["label"] for h in hol
                         if h["start"] <= a + timedelta(days=6) and h["end"] >= a]
    ok = [w for w in rows if w["own_4w"] is not None]
    own_t, rep_t = sum(w["own_4w"] for w in ok), sum(w["rep"] for w in ok)
    first = min((r[0][0] for r in (history.get("rows") or {}).values() if r), default="")
    return {"as_of": now.isoformat(timespec="seconds"), "warehouses": rows, "weeks": totals,
            "total": {"own_4w": round(own_t, 1), "rep": round(rep_t, 1),
                      "gap_pct": _gap(own_t, rep_t)},
            "holidays": cards, "counts_since": first[:10],
            "rules": {"avg_days": AVG_DAYS, "avg_min_days": AVG_MIN_DAYS,
                      "dc_gap_pct": DC_GAP_PCT, "sku_gap_pct": SKU_GAP_PCT,
                      "lead_days": LEAD_DAYS, "rep_stale_days": REP_STALE_DAYS}}


__all__ = ["build_report", "holidays", "usage_windows", "daily_rates", "count_points",
           "holiday_effect", "RETAIL_LAST_SEASON"]
