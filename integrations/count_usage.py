"""Count-derived weekly usage for warehouses whose rep figure can't be trusted.

Houston (Tom Foley) gives us a weekly on-hand screenshot but types usage only
now and then, and what he typed ran well above what his own counts show
(12/11/2026 comparison: 10/13 figure 113 cs/wk, 11/16 figure 91 cs/wk, counts
10/26 -> 12/7 = 68 cs/wk, every SKU off the same way). JD 12/11: for Houston
only, plan on our own count-to-count average instead.

For a warehouse in ``count_usage_warehouses`` (planning_config "ordering";
default Houston only):

  * ``weekly_usage`` -- what the daily burn, run-out dates, dashboards and the
    order plan all read -- is set from the counts: ``usage_4w`` in
    integrations/stock_insights.count_checks, i.e. (start count + deliveries
    - end count) over the clean count windows of the last ~6 weeks, skipping
    windows where stock rose with no delivery on record.
  * It is only switched once there are at least ``counts_min_windows`` clean
    windows covering ``counts_min_days`` (the same gate the order plan's
    "counts" basis uses). Short of that -- e.g. right after a delivery lands
    inside the window and confuses it -- the SKU keeps the figure it has.
  * The rep's typed usage is still captured, as ``rep_weekly_usage`` (+
    ``rep_usage_reported_at``), for reference and comparison; it no longer
    overwrites ``weekly_usage`` (see sync_inventory._apply_email_event).

Recomputed after every ingest that touches one of these warehouses and on
demand via POST /api/admin/count-usage. Pure apart from the inv dict it edits.
"""
from __future__ import annotations

DEFAULT_WAREHOUSES = ("Houston, TX",)
MIN_CHANGE_CS_WK = 0.05


def count_usage_warehouses() -> set:
    try:
        from integrations.planning_config import load_planning_config
        ordering = load_planning_config().get("ordering") or {}
        whs = ordering.get("count_usage_warehouses")
        if isinstance(whs, list):
            return {str(w) for w in whs if w}
    except Exception:  # noqa: BLE001 -- config trouble must not break ingest
        pass
    return set(DEFAULT_WAREHOUSES)


def _gate() -> tuple:
    try:
        from integrations.planning_config import load_planning_config
        o = load_planning_config().get("ordering") or {}
        return int(o.get("counts_min_windows", 3)), float(o.get("counts_min_days", 14))
    except Exception:  # noqa: BLE001
        return 3, 14.0


EXCLUDED_CATEGORIES = ("bagels-lto",)


def uses_count_usage(item: dict, warehouses: "set | None" = None) -> bool:
    """Does this SKU take its weekly_usage from the counts? The same test
    apply_count_usage uses, so a SKU it never refreshes (an LTO) keeps
    taking the rep's figure."""
    whs = count_usage_warehouses() if warehouses is None else warehouses
    return ((item.get("warehouse") or "") in whs
            and (item.get("category") or "") not in EXCLUDED_CATEGORIES)


def apply_count_usage(inv: dict, usage: list, audit: list, now: str,
                      warehouses: "set | None" = None,
                      dry_run: bool = False) -> list:
    """Set weekly_usage from the counts for every SKU in ``warehouses``.

    Returns one change dict per SKU looked at (``changed`` says whether its
    weekly_usage moved). Edits ``inv`` in place unless ``dry_run``."""
    from integrations.stock_insights import count_checks

    whs = count_usage_warehouses() if warehouses is None else set(warehouses)
    subset = {k: it for k, it in inv.items() if uses_count_usage(it, whs)}
    if not subset:
        return []
    min_windows, min_days = _gate()
    checks = (count_checks(subset, usage, audit) or {}).get("items") or {}
    out = []
    for key, it in sorted(subset.items()):
        c = checks.get(key) or {}
        old = it.get("weekly_usage")
        row = {"item_key": key, "name": it.get("name") or key,
               "warehouse": it.get("warehouse") or "",
               "old_weekly_usage": old,
               "rep_weekly_usage": it.get("rep_weekly_usage", old),
               "counts_weekly_usage": c.get("usage_4w"),
               "windows": c.get("usage_4w_windows"), "days": c.get("usage_4w_days"),
               "changed": False}
        ok = (c.get("usage_4w") is not None
              and (c.get("usage_4w_windows") or 0) >= min_windows
              and (c.get("usage_4w_days") or 0) >= min_days)
        if not ok:
            row["skipped"] = "too little clean count history"
            # Not taken over yet: keep tracking the rep's newest figure (the
            # ingest stores it as rep_weekly_usage for these warehouses).
            rep = it.get("rep_weekly_usage")
            if (it.get("usage_source") or "") != "counts" and rep is not None:
                try:
                    if abs(float(rep) - float(old or 0)) >= MIN_CHANGE_CS_WK:
                        row["new_weekly_usage"] = round(float(rep), 2)
                        row["changed"] = True
                        row["fallback"] = "rep"
                        if not dry_run:
                            it["weekly_usage"] = round(float(rep), 2)
                            it["last_usage_report_at"] = (
                                it.get("rep_usage_reported_at")
                                or it.get("last_usage_report_at") or "")
                            it["updated"] = now
                except (TypeError, ValueError):
                    pass
            out.append(row)
            continue
        new = round(float(c["usage_4w"]), 2)
        try:
            moved = abs(new - float(old or 0)) >= MIN_CHANGE_CS_WK
        except (TypeError, ValueError):
            moved = True
        row["new_weekly_usage"] = new
        row["changed"] = moved
        out.append(row)
        if dry_run:
            continue
        # Keep the rep's last figure the first time we take over, so the
        # comparison stays visible.
        if "rep_weekly_usage" not in it and old is not None:
            it["rep_weekly_usage"] = old
        it["usage_source"] = "counts"
        # Freshness (order_plan / demand_model read last_usage_report_at):
        # the figure is as fresh as the count it comes from.
        if it.get("last_count_at"):
            it["last_usage_report_at"] = it["last_count_at"]
        it["usage_counts_basis"] = {
            "as_of": it.get("last_count_at") or "",
            "windows": c.get("usage_4w_windows"),
            "days": c.get("usage_4w_days"),
            "computed_at": now,
        }
        if moved:
            it["weekly_usage"] = new
            it["updated"] = now
    return out


def audit_rows(changes: list, now: str) -> list:
    """Audit-trail entries for the SKUs whose weekly_usage moved."""
    return [{"ts": now, "source": "count-usage", "name": c["name"],
             "warehouse": c["warehouse"], "event_type": "weekly_usage",
             "old_quantity": None, "new_quantity": None, "delta": 0,
             "old_weekly_usage": c.get("old_weekly_usage"),
             "new_weekly_usage": c.get("new_weekly_usage")}
            for c in changes if c.get("changed")]


__all__ = ["DEFAULT_WAREHOUSES", "count_usage_warehouses", "uses_count_usage",
           "apply_count_usage", "audit_rows"]
