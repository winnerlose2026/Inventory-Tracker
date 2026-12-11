"""Houston's weekly usage comes from our own counts, not Tom's typed figure
(JD 2026-12-11, integrations/count_usage.py).

  * apply_count_usage sets weekly_usage to the count-to-count rate once there
    is enough clean history, keeps the rep's figure as rep_weekly_usage, and
    leaves other warehouses alone;
  * too little history -> the SKU keeps what it has;
  * an ingest no longer lets Tom's typed usage overwrite Houston's
    weekly_usage (on_hand or usage_rate) -- it is captured as
    rep_weekly_usage -- while every other warehouse still takes the rep's.
"""
from __future__ import annotations

from datetime import datetime, timedelta

HOU = "plain bagel 4oz [usf - houston]"
ZEB = "plain bagel 4oz [usf - zebulon]"


def _seed():
    import inventory_tracker as it
    from seed_bagels import BAGELS
    inv = {b["name"].lower(): dict(b, on_order=[]) for b in BAGELS}
    it.save_inventory(inv)
    it.save_usage([])
    return it


def _history(name, counts, start):
    """Audit on_hand rows one week apart + the item's latest-count stamp."""
    rows = []
    for i, q in enumerate(counts):
        ts = (start + timedelta(days=7 * i)).isoformat(timespec="seconds")
        rows.append({"ts": ts, "source": "usf-screenshot-ocr", "name": name,
                     "warehouse": "Houston, TX", "event_type": "on_hand",
                     "old_quantity": q + 1, "new_quantity": q, "delta": -1})
    rows.reverse()                       # audit is newest-first
    last_at = (start + timedelta(days=7 * (len(counts) - 1))).isoformat(timespec="seconds")
    return rows, last_at


def test_houston_weekly_usage_follows_the_counts():
    it = _seed()
    inv = it.load_inventory()
    start = datetime.now() - timedelta(days=36)
    counts = [260, 248, 236, 224, 212, 200]          # 12 cs/wk, 5 windows
    audit, last_at = _history(inv[HOU]["name"], counts, start)
    inv[HOU].update(weekly_usage=19.0, last_count_at=last_at,
                    last_count_qty=200.0, quantity=200.0)
    zeb_before = inv[ZEB]["weekly_usage"]

    from integrations.count_usage import apply_count_usage, audit_rows
    rows = apply_count_usage(inv, [], audit, datetime.now().isoformat())

    assert abs(inv[HOU]["weekly_usage"] - 12.0) < 0.2
    assert inv[HOU]["rep_weekly_usage"] == 19.0
    assert inv[HOU]["usage_source"] == "counts"
    assert inv[ZEB]["weekly_usage"] == zeb_before            # untouched
    hou = next(r for r in rows if r["item_key"] == HOU)
    assert hou["changed"] and hou["windows"] >= 3
    assert any(a["name"] == inv[HOU]["name"] for a in audit_rows(rows, "now"))


def test_too_little_history_keeps_the_current_figure():
    it = _seed()
    inv = it.load_inventory()
    start = datetime.now() - timedelta(days=8)
    audit, last_at = _history(inv[HOU]["name"], [100, 90], start)
    inv[HOU].update(weekly_usage=19.0, last_count_at=last_at,
                    last_count_qty=90.0, quantity=90.0)
    from integrations.count_usage import apply_count_usage
    rows = apply_count_usage(inv, [], audit, datetime.now().isoformat())
    assert inv[HOU]["weekly_usage"] == 19.0
    assert next(r for r in rows if r["item_key"] == HOU).get("skipped")


def test_dry_run_changes_nothing():
    it = _seed()
    inv = it.load_inventory()
    start = datetime.now() - timedelta(days=36)
    audit, last_at = _history(inv[HOU]["name"], [260, 248, 236, 224, 212, 200], start)
    inv[HOU].update(weekly_usage=19.0, last_count_at=last_at,
                    last_count_qty=200.0, quantity=200.0)
    from integrations.count_usage import apply_count_usage
    rows = apply_count_usage(inv, [], audit, "now", dry_run=True)
    assert inv[HOU]["weekly_usage"] == 19.0 and "rep_weekly_usage" not in inv[HOU]
    assert next(r for r in rows if r["item_key"] == HOU)["new_weekly_usage"] < 13


def _evt(event_type, wh, qty, wu, when):
    from integrations.base import SyncItem
    from integrations.email_scanner import EmailEvent
    return EmailEvent(
        event_type=event_type,
        item=SyncItem(quantity=qty, distributor="US Foods", variety="Plain",
                      warehouse=wh, unit="cs", weekly_usage=wu),
        source_message_id=f"m-{wh}-{event_type}-{qty}", source_subject="Weekly report",
        count_date=when, source_received_at=when, source_sender="rep@usfoods.com")


def test_ingest_keeps_tom_usage_as_reference_only():
    it = _seed()
    import sync_inventory as sync
    inv = it.load_inventory()
    inv[HOU]["weekly_usage"] = 12.5
    inv[HOU]["usage_source"] = "counts"      # counts already took over
    inv[ZEB]["weekly_usage"] = 3.0
    it.save_inventory(inv)
    when = (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds") + "Z"
    sync._apply_events([_evt("on_hand", "Houston, TX", 180, 17.0, when),
                        _evt("on_hand", "Zebulon, NC", 40, 6.0, when)])
    inv = it.load_inventory()
    assert inv[HOU]["weekly_usage"] == 12.5           # not Tom's 17
    assert inv[HOU]["rep_weekly_usage"] == 17.0
    assert inv[HOU]["last_count_qty"] == 180          # the count still lands
    assert inv[ZEB]["weekly_usage"] == 6.0            # other DCs: rep figure

    sync._apply_events([_evt("usage_rate", "Houston, TX", 0, 22.0, when)])
    inv = it.load_inventory()
    assert inv[HOU]["weekly_usage"] == 12.5
    assert inv[HOU]["rep_weekly_usage"] == 22.0


def test_counts_stamp_usage_freshness_and_planner_basis():
    it = _seed()
    inv = it.load_inventory()
    start = datetime.now() - timedelta(days=36)
    audit, last_at = _history(inv[HOU]["name"], [260, 248, 236, 224, 212, 200], start)
    inv[HOU].update(weekly_usage=19.0, last_count_at=last_at, last_count_qty=200.0,
                    quantity=200.0, last_usage_report_at="2026-10-13T14:26:49Z")
    from integrations.count_usage import apply_count_usage
    from integrations.order_plan import ORDER_DEFAULTS, usage_rate
    apply_count_usage(inv, [], audit, "now")
    assert inv[HOU]["last_usage_report_at"] == last_at
    wk, basis = usage_rate(inv[HOU], HOU, "reps", {}, ORDER_DEFAULTS)
    assert basis == "counts" and abs(wk - 12.0) < 0.2


def test_lto_sku_keeps_taking_the_rep_figure():
    it = _seed()
    import sync_inventory as sync
    from integrations.count_usage import uses_count_usage
    key = "pumpernickel bagel 4oz [usf - houston]"
    inv = it.load_inventory()
    assert not uses_count_usage(inv[key])
    when = (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds") + "Z"
    from integrations.base import SyncItem
    from integrations.email_scanner import EmailEvent
    sync._apply_events([EmailEvent(
        event_type="usage_rate",
        item=SyncItem(quantity=0, distributor="US Foods", variety="Pumpernickel",
                      warehouse="Houston, TX", unit="cs", weekly_usage=3.0),
        source_message_id="m-lto", source_subject="r", count_date=when,
        source_received_at=when, source_sender="rep@usfoods.com")])
    assert it.load_inventory()[key]["weekly_usage"] == 3.0


def test_below_the_gate_follows_the_rep_until_counts_take_over():
    it = _seed()
    inv = it.load_inventory()
    start = datetime.now() - timedelta(days=8)
    audit, last_at = _history(inv[HOU]["name"], [100, 90], start)
    inv[HOU].update(weekly_usage=19.0, rep_weekly_usage=15.0,
                    rep_usage_reported_at=last_at, last_count_at=last_at,
                    last_count_qty=90.0, quantity=90.0)
    from integrations.count_usage import apply_count_usage
    apply_count_usage(inv, [], audit, "now")
    assert inv[HOU]["weekly_usage"] == 15.0


def test_refresh_failure_alert_closes_only_after_a_refresh_succeeds(monkeypatch):
    it = _seed()
    import sync_inventory as sync
    import integrations.count_usage as cu
    when = (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds") + "Z"

    real = cu.apply_count_usage

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(cu, "apply_count_usage", boom)
    rep = sync._apply_events([_evt("on_hand", "Houston, TX", 180, None, when)])
    assert any(i["key"] == "count-usage:refresh" for i in rep.get("issues") or [])
    assert "count-usage:refresh" not in (rep.get("resolved_issues") or [])

    monkeypatch.setattr(cu, "apply_count_usage", real)
    rep = sync._apply_events([_evt("on_hand", "Zebulon, NC", 40, None, when)])
    assert "count-usage:refresh" not in (rep.get("resolved_issues") or [])  # no retry, no close
    rep = sync._apply_events([_evt("on_hand", "Houston, TX", 170, None, when)])
    assert "count-usage:refresh" in (rep.get("resolved_issues") or [])
