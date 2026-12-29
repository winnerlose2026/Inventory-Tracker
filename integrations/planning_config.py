"""Planning reference data (Phase 1 of the weekly production planner).

Single source for the planner\'s reference tables: warehouses (region,
transit, transfer pool), varieties (top-4), capacity, freezer cap, buffer
targets, and distributor priority. Ships sane DEFAULTS in code; an optional
data/planning_config.json on the service disk overrides any key WITHOUT a
deploy and fails safe to DEFAULTS on any error -- same pattern as rep_map.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

TOP4 = ["Plain", "Everything", "Sesame", "Cinnamon Raisin"]

_VARIETIES = [
    "Plain", "Everything", "Sesame", "Cinnamon Raisin", "Asiago", "Blueberry",
    "Egg", "Jalapeno Cheddar", "Onion", "Poppy Seed", "Whole Wheat",
    "Whole Wheat Everything",
]

# Varieties H&H no longer makes. They stay on the Inventory tab while the DCs
# sell through, but nothing may suggest, pad or ask for a reorder. JD told
# US Foods (11/12/2026) and Cheney (11/13) to stop ordering Whole Wheat
# Everything; "nobody should be reordering that anymore" (12/29/2026).
DISCONTINUED_VARIETIES = ["Whole Wheat Everything"]

_WAREHOUSES = [
    {"distributor": "US Foods", "warehouse": "Manassas, VA", "region": "Mid-Atlantic", "transit_days": 7, "transfer_group": None},
    {"distributor": "US Foods", "warehouse": "Zebulon, NC", "region": "Southeast", "transit_days": 7, "transfer_group": None, "min_po_pallets": 6},
    {"distributor": "US Foods", "warehouse": "La Mirada, CA", "region": "West", "transit_days": 7, "transfer_group": None, "min_po_pallets": 6},
    {"distributor": "US Foods", "warehouse": "Chicago, IL", "region": "Midwest", "transit_days": 7, "transfer_group": None, "min_po_pallets": 6},
    {"distributor": "US Foods", "warehouse": "Alcoa, TN", "region": "Southeast", "transit_days": 7, "transfer_group": None},
    {"distributor": "US Foods", "warehouse": "Houston, TX", "region": "South", "transit_days": 7, "transfer_group": None},
    {"distributor": "Cheney Brothers", "warehouse": "Riviera Beach, FL", "region": "Florida", "transit_days": 7, "transfer_group": "cheney-fl", "min_po_pallets": 6},
    {"distributor": "Cheney Brothers", "warehouse": "Ocala, FL", "region": "Florida", "transit_days": 7, "transfer_group": "cheney-fl", "min_po_pallets": 6},
    {"distributor": "Cheney Brothers", "warehouse": "Punta Gorda, FL", "region": "Florida", "transit_days": 7, "transfer_group": "cheney-fl"},
]

DEFAULTS = {
    "pallet_cs": 56,
    # Transit is an ASSUMPTION (no measured delivery dates yet) -- plan long.
    "transit_default_days": 7,
    # Internal finished-goods buffer ceiling: ~110 pallets of freezer.
    "freezer_pallet_cap": 110,
    "capacity": {
        "dependable_cs_per_day": 224,   # 4 pallets/day -- the rate we reliably hit
        # JD 2026-10-23: production caps at 6 pallets/day, Mon-Fri.
        "max_cs_per_day": 336,
        "production_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "weekend_surge": False,
        "expansion_levers": ["packaging-machine efficiency", "true night shift"],
    },
    "top4": TOP4,
    # Warehouse service level (cover to defend at each distributor warehouse).
    "warehouse_buffer_days": {"top4_floor": 7, "top4_target": 14, "other_floor": 5},
    # Target days of top-4 to build-ahead in H&H\'s own freezer (within cap).
    "internal_buffer_target_days_top4": 10,
    "distributor_priority": ["US Foods", "Cheney Brothers", "Chefs Warehouse"],
    "transfer_groups": {
        # Cheney FL warehouses POOL stock -- they transfer cases between each
        # other to avoid OOS, so the planner judges their cover at the POOL
        # level (a thin single warehouse may be coverable by a sibling).
        "cheney-fl": ["Riviera Beach, FL", "Ocala, FL", "Punta Gorda, FL"],
    },
    "warehouses": _WAREHOUSES,
    # PO minimums (JD 2026-10-23): 2 pallets everywhere; 6 at Riviera Beach,
    # La Mirada, Ocala, US Foods Chicago and Zebulon (per-warehouse
    # "min_po_pallets" above). Varieties mix on a pallet, so only the PO
    # total has to land on whole pallets.
    "min_po_pallets_default": 2,
    # Order planning (integrations/order_plan.py). Lead time is fixed at 30
    # days (JD 2026-10-23); usage "reps" = the weekly usage the warehouse
    # reps report, "counts" = what our count-to-count history shows.
    "ordering": {
        "lead_days": 30,
        "review_days": 7,
        "safety_days_top4": 14,
        "safety_days_other": 10,
        "line_multiple_cs": 8,
        "usage_basis": "reps",
        # Warehouses whose weekly_usage comes from our own count-to-count
        # history instead of the rep (integrations/count_usage.py). JD
        # 2026-12-11: Houston only -- Tom's typed usage ran ~35-65% over
        # what his own counts show.
        "count_usage_warehouses": ["Houston, TX"],
        "horizon_days": 56,
        "exclude_categories": ["bagels-lto"],
        "discontinued_varieties": list(DISCONTINUED_VARIETIES),
        # Seasonal uplift on daily demand (and so on safety stock) for the
        # dates in each window -- "MM-DD" both ends, inclusive; a window may
        # wrap the year end. Edit or empty this list in
        # data/planning_config.json ("ordering": {"seasonal": [...]}).
        "seasonal": [
            {"from": "12-15", "to": "01-02", "factor": 1.25, "label": "Holiday"},
        ],
    },
    # How old a DC's numbers may be before Suggested Orders says "check data
    # first" instead of "order now" (integrations/order_plan.py).
    "data_age": {"count_max_days": 10, "usage_max_days": 21},
    "varieties": [{"name": v, "top4": v in TOP4, "case_size": 60} for v in _VARIETIES],
}

_CACHE = {"key": None, "data": None}


def _override_path() -> Path:
    return Path(os.environ.get("PLANNING_CONFIG_FILE", "data/planning_config.json"))


def _copy(o):
    return json.loads(json.dumps(o))


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


_ISSUE_UNREADABLE = "planning-config:unreadable"
_ISSUE_DAYS = "planning-config:production-days"


def _issue(key: str, message: str | None) -> None:
    """Open (message) or clear (None) a feed-health issue. Never raises."""
    try:
        from core import feed_health
        if message is None:
            feed_health.clear_issue(key)
        else:
            feed_health.raise_issue(key, message, "warn")
    except Exception:  # noqa: BLE001 -- config loading must never fail on this
        pass


def load_planning_config() -> dict:
    """DEFAULTS deep-merged with the optional on-disk override. Fail-safe:
    an override that cannot be parsed falls back to DEFAULTS, and so does a
    production_days list with no recognisable day -- each raises a
    feed-health issue (once per file version) instead of failing silently."""
    path = _override_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        if _CACHE["key"] != ("missing", str(path)):
            _CACHE["key"], _CACHE["data"] = ("missing", str(path)), None
            _issue(_ISSUE_UNREADABLE, None)
            _issue(_ISSUE_DAYS, None)
        return _copy(DEFAULTS)
    if _CACHE["key"] == key and _CACHE["data"] is not None:
        return _copy(_CACHE["data"])
    cfg = _copy(DEFAULTS)
    try:
        over = json.loads(path.read_text())
        if not isinstance(over, dict):
            raise ValueError("top level is not a JSON object")
        cfg = _deep_merge(cfg, over)
        _issue(_ISSUE_UNREADABLE, None)
    except Exception as exc:  # noqa: BLE001 -- never let a bad override break callers
        cfg = _copy(DEFAULTS)
        _issue(_ISSUE_UNREADABLE,
               "%s could not be read (%s), so the planner is using its "
               "built-in defaults. Fix the file." % (path.name, type(exc).__name__))
    raw_days = (cfg.get("capacity") or {}).get("production_days")
    days, bad = parse_production_days(raw_days)
    if raw_days is not None and (bad or not days):
        if not days:
            days = list(range(5))
        if not isinstance(cfg.get("capacity"), dict):
            cfg["capacity"] = _copy(DEFAULTS["capacity"])
        cfg["capacity"]["production_days"] = [_DAY_NAMES[i] for i in days]
        _issue(_ISSUE_DAYS,
               "%s: capacity.production_days has day name(s) the planner "
               "does not know (%s); using %s." % (
                   path.name, ", ".join(map(str, bad)) or "empty list",
                   ", ".join(_DAY_NAMES[i] for i in days)))
    else:
        _issue(_ISSUE_DAYS, None)
    _CACHE["key"] = key
    _CACHE["data"] = _copy(cfg)
    return _copy(cfg)


_DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_DAY_ALIASES = {
    0: ("m", "mo", "mon", "monday"),
    1: ("t", "tu", "tue", "tues", "tuesday"),
    2: ("w", "we", "wed", "weds", "wednesday"),
    3: ("th", "thu", "thur", "thurs", "thursday", "r"),
    4: ("f", "fr", "fri", "friday"),
    5: ("sa", "sat", "saturday"),
    6: ("su", "sun", "sunday"),
}
_DAY_LOOKUP = {a: i for i, names in _DAY_ALIASES.items() for a in names}


def parse_production_days(raw) -> tuple:
    """(sorted weekday indexes Mon=0, [entries not understood]). Accepts full
    names, the usual abbreviations (M/T/W/Th/F/Sa/Su, Tue, Thu, Thurs ...)
    in any case, and integers 0-6."""
    if raw is None:
        return [], []
    if isinstance(raw, str):
        raw = [x for x in raw.replace(",", " ").split() if x]
    if not isinstance(raw, (list, tuple)):
        return [], [raw]
    days, bad = set(), []
    for x in raw:
        if isinstance(x, bool):
            bad.append(x)
            continue
        if isinstance(x, int):
            if 0 <= x <= 6:
                days.add(x)
            else:
                bad.append(x)
            continue
        tok = str(x).strip().lower().rstrip(".")
        if tok in _DAY_LOOKUP:
            days.add(_DAY_LOOKUP[tok])
        else:
            bad.append(x)
    return sorted(days), bad


def is_top4(variety: str) -> bool:
    return (variety or "").strip() in set(load_planning_config().get("top4") or [])


def transfer_group_for(warehouse: str):
    w = (warehouse or "").strip()
    for wh in load_planning_config().get("warehouses") or []:
        if wh.get("warehouse") == w:
            return wh.get("transfer_group")
    return None


def pool_members(group: str) -> list:
    return list((load_planning_config().get("transfer_groups") or {}).get(group) or [])


def min_po_pallets_for(warehouse: str) -> int:
    cfg = load_planning_config()
    w = (warehouse or "").strip()
    for wh in cfg.get("warehouses") or []:
        if wh.get("warehouse") == w and wh.get("min_po_pallets"):
            return int(wh["min_po_pallets"])
    return int(cfg.get("min_po_pallets_default") or 2)


def transit_days_for(warehouse: str) -> int:
    cfg = load_planning_config()
    w = (warehouse or "").strip()
    for wh in cfg.get("warehouses") or []:
        if wh.get("warehouse") == w:
            return int(wh.get("transit_days") or cfg.get("transit_default_days") or 7)
    return int(cfg.get("transit_default_days") or 7)


def daily_capacity_cs(cfg: dict | None = None) -> float:
    """The one daily bake cap every planner view uses (6 pallets/day)."""
    cfg = cfg if cfg is not None else load_planning_config()
    try:
        v = float((cfg.get("capacity") or {}).get("max_cs_per_day") or 0)
    except (TypeError, ValueError):
        v = 0.0
    return v or float(DEFAULTS["capacity"]["max_cs_per_day"])


def production_weekdays(cfg: dict | None = None) -> list:
    """Production days as weekday indexes (Mon=0)."""
    cfg = cfg if cfg is not None else load_planning_config()
    days, _bad = parse_production_days(
        (cfg.get("capacity") or {}).get("production_days"))
    # Never empty: an empty list sent daily_schedule() looking for a
    # production day forever (OverflowError -> HTTP 500).
    return days or [0, 1, 2, 3, 4]


def weekly_capacity_cs(cfg: dict | None = None) -> float:
    cfg = cfg if cfg is not None else load_planning_config()
    return daily_capacity_cs(cfg) * (len(production_weekdays(cfg)) or 5)


def discontinued_set(cfg: dict | None = None) -> set:
    """Lowercased names in "ordering.discontinued_varieties" (the built-in
    list when the config doesn't carry the key; an empty list means none)."""
    names = ((cfg or {}).get("ordering") or {}).get("discontinued_varieties")
    if names is None:
        names = DISCONTINUED_VARIETIES
    return {str(n).strip().lower() for n in names}


def planning_inventory(inv: dict, cfg: dict | None = None, *,
                       drop_finished_lto: bool = False) -> dict:
    """The inventory every planning view works from: hidden SKUs (finished
    LTOs taken off the Inventory tab) are out. ``drop_finished_lto`` also
    drops the LTO categories ("ordering.exclude_categories") -- Buffer Watch
    must not ask anyone to build ahead on a promo that is over."""
    out = {k: v for k, v in (inv or {}).items() if not (v or {}).get("hidden")}
    if drop_finished_lto:
        cfg = cfg if cfg is not None else load_planning_config()
        cats = set(((cfg.get("ordering") or {}).get("exclude_categories")) or [])
        out = {k: v for k, v in out.items() if (v.get("category") or "") not in cats}
    return out
