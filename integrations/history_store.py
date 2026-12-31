"""Long-run history in SQLite (data/history.sqlite3): one row per day, kept
for good, so months and years can be compared.

Why: the live files answer "where are we now". A rep's weekly usage is
overwritten by the next report, on-hand by the next count, and the audit
trail keeps 5,000 rows. Nothing recorded what a day looked like.

The tables:
  sku_day  one row per SKU per day: on-hand at the end of the day, cases used
           that day (ours, from the counts) and the rep's weekly rate in force.
  flow     dated events per PO / sheet / invoice / week: ordered, delivered,
           produced, shipped, freight, bakery_sales.
  past_day like sku_day, for days before the tracker: old rep reports and
           spreadsheets (history_past.py). build() never touches it, nor the
           flow kind store_usage that comes with it.

build() runs nightly and reads only what the app already stores. Rules that
keep it trustworthy:
  * sku_day is never deleted. The last REVISE_DAYS are rewritten (late counts
    change them); older days only have blanks filled in.
  * A flow ref the source still has is replaced whole, at any age. One the
    source no longer has is removed only inside REVISE_DAYS (a canceled PO),
    so trimming an old source file never erases history. If a lot of them
    vanish at once the source is suspect: nothing is removed and an issue is
    raised.
It changes no stock, plan or order.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from contextlib import closing
from datetime import date, datetime, timedelta

REVISE_DAYS = 120
FLOW_KINDS = ("ordered", "delivered", "produced", "shipped", "freight", "bakery_sales")
# More than this share (and more than MIN) of a kind's recent refs gone from
# the source at once = a damaged source, not cancellations.
VANISH_SHARE, VANISH_MIN = 0.10, 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sku (
    id          INTEGER PRIMARY KEY,
    item_key    TEXT NOT NULL UNIQUE,
    variety     TEXT NOT NULL,
    distributor TEXT NOT NULL,
    warehouse   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sku_day (
    day      TEXT NOT NULL,
    sku_id   INTEGER NOT NULL,
    on_hand  REAL,
    used     REAL,
    rep_rate REAL,
    PRIMARY KEY (day, sku_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS past_day (
    day      TEXT NOT NULL,
    sku_id   INTEGER NOT NULL,
    on_hand  REAL,
    used     REAL,
    rep_rate REAL,
    PRIMARY KEY (day, sku_id)
) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS any_day AS
    SELECT day, sku_id, on_hand, used, rep_rate FROM sku_day
    UNION ALL SELECT p.day, p.sku_id, p.on_hand, p.used, p.rep_rate FROM past_day p
    WHERE NOT EXISTS (SELECT 1 FROM sku_day s WHERE s.day = p.day AND s.sku_id = p.sku_id);
CREATE TABLE IF NOT EXISTS flow (
    kind        TEXT NOT NULL,
    ref         TEXT NOT NULL,
    day         TEXT NOT NULL,
    distributor TEXT NOT NULL DEFAULT '',
    warehouse   TEXT NOT NULL DEFAULT '',
    variety     TEXT NOT NULL DEFAULT '',
    amount      REAL NOT NULL,
    PRIMARY KEY (kind, ref, day, distributor, warehouse, variety)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS flow_by_day ON flow (kind, day);
CREATE TABLE IF NOT EXISTS since (
    kind TEXT PRIMARY KEY,      -- POs from before the tracker started are only
    day  TEXT NOT NULL          -- strays: totals are complete from this day on
);
CREATE TABLE IF NOT EXISTS held (
    kind TEXT NOT NULL,         -- refs kept when many vanished at once, and the
    ref  TEXT NOT NULL,         -- day it happened
    day  TEXT NOT NULL,
    PRIMARY KEY (kind, ref)
) WITHOUT ROWID;
"""

_ready: set = set()
_ready_lock = threading.Lock()


def _it():
    import inventory_tracker as it
    return it


def db_path():
    return _it().HISTORY_DB_FILE


def _connect(path=None) -> sqlite3.Connection:
    path = str(path or db_path())
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.execute("PRAGMA busy_timeout = 30000")
    return con


def ensure_ready() -> None:
    path = str(db_path())
    if path in _ready and os.path.exists(path):
        return
    with _ready_lock:
        with closing(_connect(path)) as con:
            con.execute("PRAGMA journal_mode = WAL")
            con.executescript(_SCHEMA)
            con.commit()
        _ready.add(path)


# ---------------------------------------------------------------------------
# what each source says (pure)
# ---------------------------------------------------------------------------

def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _dicts(rows) -> list:
    """The records in a stored list; a junk entry must not stop the build."""
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _day(raw) -> str:
    """YYYY-MM-DD of a stored date ("05-14-2026" too), or ""."""
    s = str(raw or "").strip()
    m = re.match(r"^(\d{2})-(\d{2})-(\d{4})$", s)
    if m:
        s = f"{m.group(3)}-{m.group(1)}-{m.group(2)}"
    try:
        d = date.fromisoformat(s[:10])
    except ValueError:
        return ""
    return d.isoformat() if d.year >= 2000 else ""     # PO 8513015G: "0002-07-17"


def _biz_day(raw) -> str:
    """The bakery's calendar day of a timestamp."""
    from core.util import business_tz, naive_local_dt
    dt = naive_local_dt(raw)
    return dt.astimezone(business_tz()).date().isoformat() if dt else ""


def _variety(name: str) -> str:
    return (name or "").split(" Bagel")[0].strip()


def sku_days(inv: dict, usage: list, history: dict, last: str) -> dict:
    """{item_key: {day: [on_hand, used, rep_rate]}} through ``last``.

    on_hand walks the ledger back from today's quantity (every change to stock
    has a ledger row), starting at the SKU's first reported count: before that
    the stock was a seed value. used comes from the counts exactly as the
    Inventory tab's Our Usage does. rep_rate is the weekly figure the daily
    burn ran on; a DC burning on our own counts has the rep's kept apart."""
    from integrations.own_usage import daily_rates, usage_windows

    by_key: dict = {}
    for r in _dicts(usage):
        by_key.setdefault(r.get("item_key") or "", []).append(r)
    since = history.get("count_usage_since") or {}
    out: dict = {}
    for key, it in inv.items():
        rows = sorted(by_key.get(key, ()), key=lambda r: r.get("timestamp") or "",
                      reverse=True)
        q = _f(it.get("quantity"))
        moves: dict = {}                 # day -> net cases out
        counts = []                      # ledger counts, newest first
        for r in rows:
            ts = r.get("timestamp") or ""
            amt = _f(r.get("amount"))
            if str(r.get("note") or "").startswith("Email on-hand sync"):
                counts.append([ts, round(q, 2), round(q + amt, 2)])
            d = _biz_day(ts)
            if d:
                moves[d] = moves.get(d, 0.0) + amt
            q += amt
        kept = (history.get("rows") or {}).get((it.get("name") or key).strip().lower()) or []
        # The count log starts in July 2026; the ledger's own count rows fill
        # in what came before it.
        first_kept = kept[0][0] if kept else "9999"
        points = [c for c in reversed(counts) if c[0] < first_kept] + list(kept)
        # A second count the same day corrects the first (a Cheney product
        # code read as 1,171 cases, fixed two minutes later): the last stands.
        points = list({_biz_day(c[0]): c for c in points}.values())
        if not points:
            continue
        first = _biz_day(points[0][0])
        if not first or first > last:
            continue
        days: dict = {}
        q, d = _f(it.get("quantity")), max([last, *moves])
        while d >= first:                # q = stock at the end of day d
            if d <= last:
                days[d] = [round(q, 2), None, None]
            q += moves.get(d, 0.0)
            d = (date.fromisoformat(d) - timedelta(days=1)).isoformat()
        for dt, rate in daily_rates(usage_windows(it, key, points, by_key)).items():
            if dt.isoformat() in days:
                days[dt.isoformat()][1] = round(rate, 3)
        own_from = _biz_day(since.get(it.get("warehouse") or "")) or "9999"
        for r in rows:
            d = _day(r.get("forecast_date") or r.get("timestamp"))
            if (r.get("source") != "forecast-daily" or r.get("reversed")
                    or d not in days or d >= own_from):
                continue
            if days[d][0] > 0.01:        # at zero the burn is cut short
                days[d][2] = round(_f(r.get("amount")) * 7, 2)
        if last in days:
            rep = (it.get("rep_weekly_usage") if (it.get("usage_source") or "") == "counts"
                   else it.get("weekly_usage"))
            if rep is not None:
                days[last][2] = round(_f(rep), 2)
        out[key] = days
    return out


# Production sheets name the Chefs Warehouse DCs loosely.
_CW_PLACES = {"chefs warehouse, ny": "Bronx, NY", "chefs warehouse, fl": "Opa Locka, FL",
              "chefs warehouse, mid-atlantic": "Hanover, MD",
              "chefs warehouse, chicago": "Chicago, IL"}


def _place(raw: str) -> str:
    return _CW_PLACES.get(str(raw or "").strip().lower(), str(raw or "").strip())


def po_flows(ledger: list, arrivals: "dict | None" = None) -> list:
    """ordered / delivered rows from the PO ledger. ``arrivals`` is
    {(po, item_key): day}, each arrived line's own date: the PO's date is the
    pending half's when only part of it has landed."""
    out = []
    for r in _dicts(ledger):
        po, status = str(r.get("po_number") or "").strip(), r.get("status") or ""
        if not po or status == "canceled":
            continue
        base = (r.get("distributor") or "", _place(r.get("warehouse")))
        for ln in _dicts(r.get("lines")):
            qty, var = _f(ln.get("qty")), ln.get("variety") or ""
            if qty <= 0:
                continue
            out.append(("ordered", po, _day(r.get("ordered_at")), *base, var, qty))
            if status == "arrived" or ln.get("arrived"):
                day = ((arrivals or {}).get((po, ln.get("item_key") or ""))
                       or _day(r.get("arrival_date"))
                       or _biz_day(r.get("rolled_at")))
                out.append(("delivered", po, day, *base, var, qty))
    return out


def production_flows(records: list) -> list:
    out = []
    for r in _dicts(records):
        ref = str(r.get("source_message_id") or "") or "|".join(
            str(r.get(k) or "") for k in ("po_number", "warehouse", "production_date"))
        for ln in _dicts(r.get("lines")):
            out.append(("produced", ref, _day(r.get("production_date")),
                        r.get("distributor") or "", _place(r.get("warehouse")),
                        ln.get("variety") or "", _f(ln.get("cs_count"))))
    return out


def _extra_charge(x: dict) -> bool:
    """A lumper / detention invoice, not a truck: Lineage bills those on a
    separate invoice that repeats the PO's cases, with a base charge of $0 or
    $0.01 (all 32 on file to 12/2026)."""
    base = [_f(ln.get("total")) for ln in _dicts(x.get("line_items"))
            if "BASIS" in str(ln.get("description") or "").upper()]
    return bool(base) and sum(base) <= 1


def freight_flows(invoices: list) -> list:
    """shipped (cases) and freight (dollars) by ship date. Every invoice's
    dollars count; cases count once per shipment."""
    out, seen = [], set()
    for x in sorted(_dicts(invoices), key=lambda x: str(x.get("invoice_number") or "")):
        ref, day = str(x.get("invoice_number") or ""), _day(x.get("ship_date"))
        if not ref or not day:
            continue
        base = (x.get("distributor") or "", _place(x.get("dest_dc")))
        load = str(x.get("shipment_id") or "").rstrip(". ") or ref
        if (base[0] != "H&H Internal" and load not in seen      # returns are not shipments
                and not _extra_charge(x)):
            seen.add(load)
            out.append(("shipped", ref, day, *base, "", _f(x.get("cases"))))
        out.append(("freight", ref, day, *base, "", _f(x.get("total_due"))))
    return out


def bakery_flows(rows: list) -> list:
    """The bakery workbook's weekly sales, one row per channel, on the week's
    first day (a week that straddles two months counts in the first)."""
    out = []
    for r in _dicts(rows):
        day, total = _day(r.get("week_start")), _f(r.get("total"))
        ref = f"{r.get('location') or 'Bakery'}|{day}"
        left = total
        ch_rows = r.get("channels")
        for ch, v in (ch_rows if isinstance(ch_rows, dict) else {}).items():
            out.append(("bakery_sales", ref, day, "", str(ch), "", _f(v)))
            left -= _f(v)
        if abs(left) >= 0.5:
            out.append(("bakery_sales", ref, day, "", "", "", left))
    return out


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------

def _write_sku_days(con, inv: dict, data: dict, cutoff: str) -> int:
    con.executemany(
        "INSERT INTO sku (item_key, variety, distributor, warehouse) VALUES (?,?,?,?) "
        "ON CONFLICT(item_key) DO UPDATE SET variety=excluded.variety, "
        "distributor=excluded.distributor, warehouse=excluded.warehouse",
        [(k, _variety(inv[k].get("name") or k), inv[k].get("distributor") or "",
          inv[k].get("warehouse") or "") for k in data])
    ids = dict(con.execute("SELECT item_key, id FROM sku"))
    recent, older = [], []
    for k, days in data.items():
        for d, (oh, used, rep) in days.items():
            (recent if d >= cutoff else older).append((d, ids[k], oh, used, rep))
    ins = "INSERT INTO sku_day (day, sku_id, on_hand, used, rep_rate) VALUES (?,?,?,?,?) "
    con.executemany(ins + "ON CONFLICT(day, sku_id) DO UPDATE SET on_hand=excluded.on_hand, "
                    "used=excluded.used, rep_rate=COALESCE(excluded.rep_rate, rep_rate)", recent)
    con.executemany(ins + "ON CONFLICT(day, sku_id) DO UPDATE SET "
                    "on_hand=COALESCE(on_hand, excluded.on_hand), "
                    "used=COALESCE(used, excluded.used), "
                    "rep_rate=COALESCE(rep_rate, excluded.rep_rate)", older)
    return len(recent) + len(older)


def _write_flows(con, kind: str, rows: list, cutoff: str, today: str) -> tuple:
    """Returns (rows written, refs kept after vanishing in the last week).
    A held ref is settled: it stays, and later single removals work again."""
    agg: dict = {}
    for k, ref, day, dist, wh, var, amt in rows:
        if k == kind and day and day <= today and amt:
            key = (kind, ref, day, dist, wh, var)
            agg[key] = agg.get(key, 0.0) + amt
    refs = {key[1] for key in agg}
    recent = {r for (r,) in con.execute(
        "SELECT DISTINCT ref FROM flow WHERE kind=? AND day>=?", (kind, cutoff))}
    con.executemany("DELETE FROM held WHERE kind=? AND ref=?", [(kind, r) for r in refs])
    gone = recent - refs - {r for (r,) in con.execute(
        "SELECT ref FROM held WHERE kind=?", (kind,))}
    if len(gone) > max(VANISH_MIN, VANISH_SHARE * len(recent)):
        con.executemany("INSERT INTO held (kind, ref, day) VALUES (?,?,?)",
                        [(kind, r, today) for r in gone])
        gone = set()
    week = (date.fromisoformat(today) - timedelta(days=7)).isoformat()
    held = con.execute("SELECT COUNT(*) FROM held WHERE kind=? AND day>?",
                       (kind, week)).fetchone()[0]
    con.executemany("DELETE FROM flow WHERE kind=? AND ref=?",
                    [(kind, r) for r in refs | gone])
    con.executemany("INSERT INTO flow (kind, ref, day, distributor, warehouse, variety, "
                    "amount) VALUES (?,?,?,?,?,?,?)",
                    [(*key, round(v, 2)) for key, v in agg.items()])
    return len(agg), held


def build(now: "datetime | None" = None) -> dict:
    """Bring the history up to yesterday. Safe to run any number of times."""
    from blueprints.pos import build_po_ledger
    from core.util import absorbed_row_live, business_now, rollover_row_live
    from sync_inventory import _rollover_arrival
    it = _it()
    now = now or business_now()
    today = now.date().isoformat()
    last = (now.date() - timedelta(days=1)).isoformat()
    cutoff = (now.date() - timedelta(days=REVISE_DAYS)).isoformat()

    with it.data_lock():                 # one consistent moment
        inv, usage = it.load_inventory(), it.load_usage()
        hist = it.load_count_history()
        ledger = build_po_ledger()
        produced, invoices = it.load_production(), it.load_freight_invoices()
        bakery = it.load_bakery_sales()
    arrivals: dict = {}
    for r in usage:
        po = str(r.get("po_number") or "").strip()
        if po and (rollover_row_live(r) or absorbed_row_live(r)):
            key = (po, r.get("item_key") or "")
            arrivals[key] = max(arrivals.get(key, ""), _day(_rollover_arrival(r)))
    flows = (po_flows(ledger, arrivals) + production_flows(produced)
             + freight_flows(invoices) + bakery_flows(bakery))
    data = sku_days(inv, usage, hist, last)

    ensure_ready()
    out = {"ok": True, "through": last, "flows": {}, "held": {}}
    with closing(_connect()) as con:
        con.execute("BEGIN IMMEDIATE")
        out["sku_days"] = _write_sku_days(con, inv, data, cutoff)
        started = min((_biz_day(r.get("timestamp")) or today for r in usage), default="")
        if started:
            con.executemany(
                "INSERT INTO since (kind, day) VALUES (?,?) ON CONFLICT(kind) "
                "DO UPDATE SET day=MIN(day, excluded.day)",
                [("ordered", started), ("delivered", started)])
        for kind in FLOW_KINDS:
            n, held = _write_flows(con, kind, flows, cutoff, today)
            out["flows"][kind] = n
            if held:
                out["held"][kind] = held
        con.commit()
    return out


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------

METRICS = {
    "used": ("Usage (ours)", "cs"), "rep_usage": ("Usage (reps)", "cs"),
    "on_hand": ("On hand", "cs"), "ordered": ("Ordered on POs", "cs"),
    "delivered": ("Delivered", "cs"), "produced": ("Baked", "cs"),
    "shipped": ("Shipped by Lineage", "cs"), "freight": ("Freight cost", "$"),
    "bakery_sales": ("Bakery sales", "$"), "store_usage": ("NYC store usage", "cs"),
}
PERIODS = ("week", "month", "quarter", "year")
SPLITS = ("total", "warehouse", "variety", "distributor")
_SKU_COL = {"used": "used", "rep_usage": "rep_rate / 7.0", "on_hand": "on_hand"}
# A usage period is a fair total only if most SKU-days in it were measured.
FULL_COVERAGE = 0.85
# The warehouses' first counts came in over a few weeks: a SKU first counted
# inside this window was already in stock when the tracker started.
START_WINDOW = 45


def _spans(con, cond: str, args: list) -> list:
    """[(distributor, warehouse, variety, first day, last day, sure)] per SKU:
    the days it should have a figure for. ``sure``: that first day is known,
    not just the first report we happen to hold."""
    t0 = con.execute("SELECT MIN(day) FROM sku_day").fetchone()[0]
    limit = (date.fromisoformat(t0) + timedelta(days=START_WINDOW)).isoformat() if t0 else ""
    # A warehouse was stocked from its first Lineage load, reports or not.
    opened = {(d, w): day for d, w, day in con.execute(
        "SELECT distributor, warehouse, MIN(day) FROM flow WHERE kind='shipped' GROUP BY 1, 2")}
    counted = {(d, w): day for d, w, day in con.execute(
        "SELECT distributor, warehouse, MIN(day) FROM sku_day JOIN sku ON sku.id = sku_id "
        "GROUP BY 1, 2")}
    out = []
    for d, w, v, live, a, b in con.execute(
            "SELECT distributor, warehouse, variety, (SELECT MIN(day) FROM sku_day s WHERE "
            "s.sku_id = sku.id), MIN(day), MAX(day) FROM any_day JOIN sku ON sku.id = sku_id "
            f"WHERE {cond} GROUP BY sku.id", args):
        late = a == live and a > limit   # the tracker saw it start
        first, sure = a, late
        load = opened.get((d, w), "9999")
        if late and a > counted[(d, w)]:
            pass                         # a new variety at a warehouse already counted
        elif load < a:
            first, sure = load, True
        elif a == live and not late:     # in stock before the tracker, since who knows when
            first = "0001-01-01"
        if live and live <= limit:
            first = min(first, t0)
        out.append((d, w, v, first, b, sure))
    return out


def _due(spans: list, a: str, b: str) -> int:
    """SKU-days expected in a..b. A SKU whose first report falls inside the
    period counts for all of it: what came before may only be missing."""
    n = 0
    for *_sku, first, last, sure in spans:
        start, end = max(a, first) if sure else a, min(b, last)
        if first <= b and end >= start:
            n += (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    return n


def period_of(day: str, period: str) -> tuple:
    """(key, first day, last day, label, slot) -- slot is the period's place
    in its year, so the same month of two years lines up."""
    d = date.fromisoformat(day)
    if period == "week":
        a = d - timedelta(days=d.weekday())
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}", a, a + timedelta(days=6), f"{a:%b} {a.day}, {a.year}", w
    if period == "month":
        a = d.replace(day=1)
        b = (a + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return f"{d:%Y-%m}", a, b, f"{d:%b %Y}", d.month
    if period == "quarter":
        q = (d.month - 1) // 3 + 1
        a = date(d.year, 3 * q - 2, 1)
        b = (a + timedelta(days=95)).replace(day=1) - timedelta(days=1)
        return f"{d.year}-Q{q}", a, b, f"Q{q} {d.year}", q
    return str(d.year), date(d.year, 1, 1), date(d.year, 12, 31), str(d.year), 1


def _group(split: str, dist: str, wh: str, var: str) -> str:
    if split == "warehouse":
        if not wh:
            return dist or "Not recorded"
        return wh if dist in ("US Foods", "Cheney Brothers", "") or dist in wh \
            else f"{wh} ({dist})"
    if split == "variety":
        return var or "Not recorded"
    if split == "distributor":
        return dist or "Not recorded"
    return "Total"


def query(metric: str, period: str = "month", split: str = "total",
          warehouse: str = "", variety: str = "", since: str = "", until: str = "") -> dict:
    """{periods: [{key, label, year, slot, partial}], series: [{name, values}]}.

    Flows and usage are summed over the period; on_hand is the last recorded
    day in it. ``partial`` marks a period the data does not fully cover: the
    first and last ones, or usage with too few SKU-days measured."""
    ensure_ready()
    where, args = ["1=1"], []
    if since:
        where.append("day >= ?")
        args.append(since[:10])
    if until:
        where.append("day <= ?")
        args.append(until[:10])
    if variety:
        where.append("variety = ?")
        args.append(variety)
    cond = " AND ".join(where)
    sku = metric in _SKU_COL
    if sku:
        col = _SKU_COL[metric]
        sql = (f"SELECT day, distributor, warehouse, variety, SUM({col}), COUNT({col}) "
               f"FROM any_day JOIN sku ON sku.id = sku_id WHERE {cond} "
               "GROUP BY day, distributor, warehouse, variety ORDER BY day")
        full = f"SELECT MIN(day), MAX(day) FROM any_day WHERE {col} IS NOT NULL"
        full_args: tuple = ()
    else:
        sql = ("SELECT day, distributor, warehouse, variety, SUM(amount), COUNT(*) "
               f"FROM flow WHERE kind = ? AND {cond} "
               "GROUP BY day, distributor, warehouse, variety ORDER BY day")
        args = [metric, *args]
        full, full_args = "SELECT MIN(day), MAX(day) FROM flow WHERE kind = ?", (metric,)
    with closing(_connect()) as con:
        rows = con.execute(sql, args).fetchall()
        lo, hi = con.execute(full, full_args).fetchone()
        spans = []
        if sku:                          # expected by day, whatever range is asked for
            spans = _spans(con, "variety = ?" if variety else "1=1", [variety] if variety else [])
        else:
            started = con.execute("SELECT day FROM since WHERE kind = ?", (metric,)).fetchone()
            if lo and started:           # strays from before the tracker started
                lo = max(lo, started[0])
                rows = [r for r in rows if r[0] >= lo]
    if warehouse:                        # by its label: two distributors share a city
        rows = [r for r in rows if _group("warehouse", *r[1:4]) == warehouse]
        spans = [s for s in spans if _group("warehouse", *s[:3]) == warehouse]
    if not rows or not lo:
        return {"periods": [], "series": [], "first_day": lo, "last_day": hi}
    months = {r[0][:7] for r in rows}    # store_usage is whole months, typed in
    if metric == "store_usage":
        hi = period_of(hi, "month")[2].isoformat()
    elif not sku:                        # an event feed is current to yesterday
        from core.util import business_today
        hi = max(hi, (business_today() - timedelta(days=1)).isoformat())
    if since:
        lo = max(lo, since[:10])
    if until:
        hi = min(hi, until[:10])

    info, vals, seen, last_day, last_n = {}, {}, {}, {}, {}
    memo: dict = {}
    for day, dist, wh, var, amt, n in rows:
        p = memo.get(day) or memo.setdefault(day, period_of(day, period))
        info[p[0]] = p
        seen[p[0]] = seen.get(p[0], 0) + n
        if amt is None:
            continue
        s = vals.setdefault(_group(split, dist, wh, var), {})
        if metric == "on_hand":          # rows come oldest first
            if last_day.get(p[0]) != day:
                last_day[p[0]], last_n[p[0]] = day, 0
                for other in vals.values():
                    other.pop(p[0], None)
            last_n[p[0]] += n
        s[p[0]] = s.get(p[0], 0.0) + amt
    if not vals:
        return {"periods": [], "series": [], "first_day": lo, "last_day": hi}
    # Every period in the range, so a month with nothing in it shows as zero.
    first = min(p[1] for p in info.values())
    end = max(p[1] for p in info.values())
    keys, d = [], first
    while d <= end:
        p = info.get(period_of(d.isoformat(), period)[0]) or period_of(d.isoformat(), period)
        keys.append(p)
        d = p[2] + timedelta(days=1)
    periods = []
    for k, a, b, label, slot in keys:
        a_, b_ = a.isoformat(), b.isoformat()
        if metric == "on_hand":          # the closing day, with every SKU counted
            day, end = last_day.get(k), min(b_, hi)
            due = _due(spans, day, day) if day else 0
            partial = (not due or last_n[k] < FULL_COVERAGE * due
                       or (date.fromisoformat(end) - date.fromisoformat(day)).days > 7)
        elif sku:
            due = _due(spans, a_, b_)
            partial = b_ > hi or a_ < lo or not due or seen.get(k, 0) < FULL_COVERAGE * due
        elif metric == "store_usage":    # a month not on file is missing, not zero
            need = {(a + timedelta(days=i)).isoformat()[:7] for i in range((b - a).days + 1)}
            partial = not need <= months
        else:
            partial = b_ > hi or a_ < lo
        periods.append({"key": k, "start": a.isoformat(), "label": label,
                        "year": int(k[:4]), "slot": slot,
                        "partial": bool(partial)})
    blank = None if sku or metric == "store_usage" else 0.0
    series = [{"name": name, "values": [None if v is None else round(v, 1) for v in (
        s.get(p["key"], blank) for p in periods)]} for name, s in vals.items()]
    series.sort(key=lambda s: -sum(v or 0 for v in s["values"]))
    return {"periods": periods, "series": series, "first_day": lo, "last_day": hi}


def choices() -> dict:
    """What the filters can offer, and how far back each metric goes."""
    ensure_ready()
    with closing(_connect()) as con:
        wh = {_group("warehouse", d, w, "") for d, w in con.execute(
            "SELECT distributor, warehouse FROM sku UNION SELECT distributor, warehouse "
            "FROM flow WHERE kind NOT IN ('bakery_sales', 'store_usage')")}
        var = {r[0] for r in con.execute("SELECT variety FROM sku UNION SELECT variety FROM flow")}
        first = dict(con.execute("SELECT kind, MIN(day) FROM flow GROUP BY kind"))
        for kind, day in con.execute("SELECT kind, day FROM since"):
            first[kind] = max(first.get(kind) or "", day)
        for kind, col in _SKU_COL.items():
            first[kind] = con.execute(
                f"SELECT MIN(day) FROM any_day WHERE {col} IS NOT NULL").fetchone()[0]
    return {"warehouses": sorted(wh - {"", "Not recorded"}), "varieties": sorted(var - {""}),
            "metrics": [{"key": k, "label": v[0], "unit": v[1], "first_day": first.get(k) or ""}
                        for k, v in METRICS.items()]}


# ---------------------------------------------------------------------------
# backup / restore (integrations/backups.py)
# ---------------------------------------------------------------------------

_TABLES = {"sku": 5, "sku_day": 5, "past_day": 5, "flow": 7, "since": 2, "held": 3}


def _has(con, table: str) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone())


def backup_to(dest) -> bool:
    if not os.path.exists(str(db_path())):
        return False
    with closing(_connect()) as src, closing(sqlite3.connect(str(dest))) as dst:
        src.backup(dst)
    return True


def restore_from(snapshot_db) -> int:
    """Make the live tables hold exactly the snapshot's rows."""
    ensure_ready()
    n = 0
    with closing(sqlite3.connect(str(snapshot_db))) as snap, closing(_connect()) as con:
        con.execute("BEGIN IMMEDIATE")
        # A snapshot from before the older reports were loaded (1.7.0) has
        # neither half of them: what is live stays, matched to its SKU by key
        # because the snapshot's ids replace the live ones.
        old = not _has(snap, "past_day")
        kept = con.execute(
            "SELECT day, on_hand, used, rep_rate, item_key, variety, distributor, warehouse "
            "FROM past_day JOIN sku ON sku.id = sku_id").fetchall() if old else []
        for t, cols in _TABLES.items():
            if old and t == "past_day":  # sku, the first table, is already swapped
                con.execute("DELETE FROM past_day")
                con.executemany("INSERT OR IGNORE INTO sku (item_key, variety, distributor, "
                                "warehouse) VALUES (?,?,?,?)", {r[4:] for r in kept})
                con.executemany("INSERT INTO past_day SELECT ?, id, ?, ?, ? FROM sku "
                                "WHERE item_key = ?", [r[:5] for r in kept])
                continue
            con.execute(f"DELETE FROM {t}" + (
                " WHERE kind != 'store_usage'" if old and t == "flow" else ""))
            marks = ",".join("?" * cols)
            n += con.executemany(f"INSERT INTO {t} VALUES ({marks})",
                                 snap.execute(f"SELECT * FROM {t}")).rowcount
        con.commit()
    return n


def fingerprint(path=None) -> tuple:
    if path is None:
        ensure_ready()
    with closing(_connect(path)) as con:
        return tuple(con.execute(
            "SELECT COUNT(*), MIN(day), MAX(day), ROUND(TOTAL(on_hand), 1), "
            "ROUND(TOTAL(used), 1), ROUND(TOTAL(rep_rate), 1) FROM sku_day").fetchone()
            + con.execute("SELECT COUNT(*), ROUND(TOTAL(amount), 1) FROM flow").fetchone()
            + (con.execute("SELECT COUNT(*), ROUND(TOTAL(on_hand), 1), ROUND(TOTAL(used), 1), "
                           "ROUND(TOTAL(rep_rate), 1) FROM past_day").fetchone()
               if _has(con, "past_day") else (0, 0.0, 0.0, 0.0)))


def count() -> int:
    ensure_ready()
    with closing(_connect()) as con:
        return con.execute("SELECT (SELECT COUNT(*) FROM sku_day) + "
                           "(SELECT COUNT(*) FROM past_day) + (SELECT COUNT(*) FROM flow)").fetchone()[0]


def describe_db(path) -> dict:
    with closing(sqlite3.connect(str(path))) as con:
        n, lo, hi = con.execute("SELECT COUNT(*), MIN(day), MAX(day) FROM sku_day").fetchone()
        flows = con.execute("SELECT COUNT(*) FROM flow").fetchone()[0]
        if _has(con, "past_day"):
            flows += con.execute("SELECT COUNT(*) FROM past_day").fetchone()[0]
    return {"type": "sqlite", "rows": n + flows, "first_date": lo or "", "last_date": hi or ""}
