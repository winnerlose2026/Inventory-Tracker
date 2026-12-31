"""Usage and stock from before the tracker started, taken from old rep reports
and spreadsheets (POST /api/history/import), for the History tab.

Kept in its own table (past_day), so the nightly build never touches it and it
never touches what the tracker recorded itself. What each report says:
  * its counts are on-hand for that day, and stand until the next count (or
    HOLD_COUNT days);
  * cases gone between two counts are usage, but only when no variety went up
    and no Lineage shipment on file could have landed in between: with a
    delivery in it, the drop is not the usage. ``transfer`` on a report says
    stock left for another warehouse after it, so that drop is not usage either;
  * a rep's weekly rate is in force from ``rate_from`` (or the report day)
    until the next one, or HOLD_RATE days.
A stated usage window (cases per variety between two days) beats the counts.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta

from integrations import history_store as hs

HOLD_COUNT, HOLD_RATE, MAX_GAP = 14, 31, 45
MAX_CASES = 5000


class BadImport(ValueError):
    """An entry the import refuses; the text is written here, for the operator."""


# A truck shipped this many days before a count may land after it, and one
# shipped this close to the next count has not landed yet.
SLOW, FAST = 5, 3


def _num(v, low=0) -> "float | None":
    """A plain number in range, None for a blank; BadImport otherwise."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= MAX_CASES:
        raise BadImport(f"{v!r} is not a case count")
    return float(v)


def _date(v) -> str:
    if not isinstance(v, str) or hs._day(v) != v:
        raise BadImport(f"{v!r} is not a YYYY-MM-DD day")
    return v


def _add(day: str, n: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def _gap(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def derive(reports: list, windows: list, shipped=()) -> dict:
    """{variety: {day: [on_hand, used, rep_rate]}} for ONE warehouse;
    ``shipped`` is the days Lineage picked up a load for it."""
    out: dict = {}

    def cell(var, day):
        return out.setdefault(var, {}).setdefault(day, [None, None, None])

    reports = sorted(reports, key=lambda r: r["day"])
    pairs = {}                                   # (variety, day of a count) -> cases a day
    for a, b in zip(reports, reports[1:]):
        both = [v for v in a["on_hand"] if v in b["on_hand"]]
        n = _gap(a["day"], b["day"])
        truck = any(_add(a["day"], -SLOW) <= s <= _add(b["day"], -FAST) for s in shipped)
        if both and n <= MAX_GAP and not truck and not a.get("transfer") and all(b["on_hand"][v] <= a["on_hand"][v] for v in both):
            for v in both:
                pairs[(v, a["day"])] = ((a["on_hand"][v] - b["on_hand"][v]) / n, n)
    for var in {v for r in reports for v in r["on_hand"]}:
        counts = [r for r in reports if var in r["on_hand"]]
        for r, nxt in zip(counts, counts[1:] + [None]):
            day, q = r["day"], r["on_hand"][var]
            rate, n = pairs.get((var, day), (None, HOLD_COUNT + 1))
            if nxt:
                n = min(n, _gap(day, nxt["day"]))
            for i in range(n):
                c = cell(var, _add(day, i))
                c[0] = round(q - (rate or 0) * i, 2)
                if rate is not None:
                    c[1] = round(rate, 3)
    for var in {v for r in reports for v in r["weekly"]}:
        rated = [r for r in reports if var in r["weekly"]]
        for r, nxt in zip(rated, rated[1:] + [None]):
            n = HOLD_RATE + 1 if nxt is None else min(HOLD_RATE + 1, _gap(r["day"], nxt["day"]))
            back = _gap(r["rate_from"], r["day"])
            for i in range(-back, n):
                c = cell(var, _add(r["day"], i))
                if i >= 0 or c[2] is None:       # an average never overwrites a newer rate
                    c[2] = r["weekly"][var]
    for w in windows:
        n = _gap(w["from"], w["to"]) + 1
        for var, cases in w["cases"].items():
            for i in range(n):
                cell(var, _add(w["from"], i))[1] = round(cases / n, 3)
    return out


def _clean(payload: dict, known: dict, today: str) -> tuple:
    """(reports and windows per warehouse, store usage rows); BadImport names
    the first bad entry."""
    by_wh: dict = {}

    def place(r):
        key = (r.get("distributor") or "", r.get("warehouse") or "")
        if key not in known:
            raise BadImport(f"unknown warehouse {key}")
        return key

    def lines(raw, key, low=0):
        got = {v: _num(n, low) for v, n in (raw or {}).items()}
        bad = [v for v in got if v not in known[key]]
        if bad:
            raise BadImport(f"unknown variety {bad[0]!r} at {key[1]}")
        return {v: n for v, n in got.items() if n is not None}

    def one(r, i, what, fn):
        try:
            return fn(r)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise BadImport(f"{what} {i + 1}: " + (str(exc) if isinstance(exc, BadImport)
                            else "a field is missing or malformed")) from exc

    def report(r):
        key, day = place(r), _date(r["day"])
        since = _date(r.get("rate_from") or day)
        if day >= today or not 0 <= _gap(since, day) <= MAX_GAP:
            raise BadImport("day or rate_from out of range")
        row = {"day": day, "rate_from": since, "transfer": r.get("transfer") is True,
               "on_hand": lines(r.get("on_hand"), key),
               "weekly": lines(r.get("weekly"), key)}
        slot = by_wh.setdefault(key, ([], []))[0]
        if any(x["day"] == day for x in slot):
            raise BadImport(f"two reports for {key[1]} on {day}")
        slot.append(row)

    def window(r):
        key, a, b = place(r), _date(r["from"]), _date(r["to"])
        if b >= today or not 0 <= _gap(a, b) <= MAX_GAP:
            raise BadImport("from / to out of range")
        # A recount can make one week slightly negative; the total still holds.
        by_wh.setdefault(key, ([], []))[1].append(
            {"from": a, "to": b, "cases": lines(r["cases"], key, -50)})

    def month(r):
        day = _date(r["month"] + "-01")
        if day >= today:
            raise BadImport("a month still to come")
        if r["month"] in months:
            raise BadImport(f"two entries for {r['month']}")
        months.add(r["month"])
        varieties = set().union(*known.values())
        bad = [v for v in r["cases"] if v not in varieties]
        if bad:
            raise BadImport(f"unknown variety {bad[0]!r}")
        return [("store_usage", r["month"], day, "", "NYC stores", v, _num(n))
                for v, n in r["cases"].items() if n is not None]

    if not isinstance(payload, dict):
        raise BadImport("a JSON object is needed")
    stores, months = [], set()
    for what, fn in (("reports", report), ("windows", window), ("store_months", month)):
        rows = payload.get(what, [])
        if not isinstance(rows, list):
            raise BadImport(f"{what} must be a list")
        for i, r in enumerate(rows):
            stores += one(r, i, what, fn) or []
    return by_wh, stores


def import_past(payload: dict, dry_run: bool = True) -> dict:
    """Replace the older days of every warehouse named, and every store month
    named. Days from a SKU's first tracked day on are never written. Safe to
    repeat; a dry run says what would be written."""
    from core.util import business_today
    hs.ensure_ready()
    with closing(hs._connect()) as con:
        con.execute("BEGIN IMMEDIATE")
        ids, known = {}, {}
        for i, var, dist, wh in con.execute(
                "SELECT id, variety, distributor, warehouse FROM sku"):
            ids[(dist, wh, var)] = i
            known.setdefault((dist, wh), set()).add(var)
        by_wh, stores = _clean(payload, known, business_today().isoformat())
        live = dict(con.execute("SELECT sku_id, MIN(day) FROM sku_day GROUP BY sku_id"))
        out = {"ok": True, "dry_run": dry_run, "warehouses": {}, "store_months": len(
            {r[1] for r in stores})}
        for (dist, wh), (reports, windows) in sorted(by_wh.items()):
            shipped = [d for (d,) in con.execute(
                "SELECT DISTINCT day FROM flow WHERE kind='shipped' AND distributor=? "
                "AND warehouse=?", (dist, wh))]
            rows = [(day, ids[(dist, wh, var)], *vals)
                    for var, days in derive(reports, windows, shipped).items()
                    for day, vals in sorted(days.items())
                    if day < live.get(ids[(dist, wh, var)], "9999")]
            con.execute("DELETE FROM past_day WHERE sku_id IN (SELECT id FROM sku "
                        "WHERE distributor=? AND warehouse=?)", (dist, wh))
            con.executemany("INSERT INTO past_day VALUES (?,?,?,?,?)", rows)
            out["warehouses"][f"{wh} ({dist})"] = {
                "sku_days": len(rows), "first_day": min((r[0] for r in rows), default=""),
                "last_day": max((r[0] for r in rows), default=""),
                "used": round(sum(r[3] or 0 for r in rows), 1)}
        con.executemany("DELETE FROM flow WHERE kind='store_usage' AND ref=?",
                        {(r[1],) for r in stores})
        con.executemany("INSERT INTO flow (kind, ref, day, distributor, warehouse, variety, "
                        "amount) VALUES (?,?,?,?,?,?,?)", stores)
        if dry_run:
            con.rollback()
        else:
            con.commit()
    return out
