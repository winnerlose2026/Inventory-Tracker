#!/usr/bin/env python3
"""Sync on-hand bagel quantities from Cheney Brothers and US Foods.

For each distributor client, fetches current inventory (live API if
credentials are configured, otherwise a CSV drop at
integrations/<slug>_inventory.csv) and applies the numbers to our local
inventory. Every quantity change is written to the usage log so it is
auditable.

Usage:
    python sync_inventory.py              # sync both distributors
    python sync_inventory.py --dry-run    # show what would change, make no edits
    python sync_inventory.py --cheney     # sync only Cheney Brothers
    python sync_inventory.py --usfoods    # sync only US Foods
"""

import copy
import dataclasses
import os
import re
import sys
from datetime import datetime, timedelta
from typing import Iterable

from core.util import rollover_row_live, _norm_po_key
from core.util import row_superseded, is_po_reversal_row, with_data_lock
from integrations import (
    CheneyBrothersClient, USFoodsClient,
    DistributorClient, EmailInboxClient, NotConfiguredError, SyncItem,
)
from inventory_tracker import save_inventory_and_usage
from inventory_tracker import (
    load_inventory, save_inventory, load_usage, save_usage,
    load_chefs_warehouse_pos, save_chefs_warehouse_pos,
)


# Must match the naming convention in seed_bagels.py
DISTRIBUTOR_TAG = {"Cheney Brothers": "CB", "US Foods": "USF"}


_ROLLOVER_ETA_RE = re.compile(r"ETA (\d{4}-\d{2}-\d{2})")

# --- on_hand integrity + source trust -------------------------------------
# A distributor's on-hand count and H&H's internal mfg codes (1150-1189) live
# in adjacent columns on Cheney's exports. A parser that grabs the wrong column
# writes a mfg code into the quantity field, which looks like a plausible case
# count to every other check. No real on-hand figure has ever approached 1150
# cases at a Cheney facility (the all-time high is 453), so treat an exact match
# against a mfg code as a parser fault and refuse the write, whatever the
# source. Belt-and-braces backstop for scripts/cheney_stock_ocr.py, the cron and
# any future ingest path.
try:
    from integrations.hh_mfg_codes import HH_MFG_CODE_TO_VARIETY as _MFG_CODES
except ImportError:  # pragma: no cover - standalone use
    _MFG_CODES = {}


def _is_mfg_code_quantity(amount) -> bool:
    """True when an on_hand quantity is exactly an H&H mfg code."""
    try:
        f = float(amount)
    except (TypeError, ValueError):
        return False
    if f <= 0 or abs(f - round(f)) > 1e-9:
        return False
    return str(int(round(f))) in _MFG_CODES


# Higher rank wins. Cheney's weekly workbook is stamped with its period-end
# date, so the cell-grid read and an OCR read of the SAME file carry the SAME
# count_date -- a date comparison alone can't order them and whichever applies
# last wins. Rank makes that deterministic: a screenshot OCR can never
# overwrite a figure read straight out of the cells.
_ONHAND_SOURCE_RANKS = (
    ("manual-correction", 100),      # a human explicitly fixing a number
    ("admin", 100),
    ("restore", 100),
    ("cheney-xlsx", 60),             # Stock column read from worksheet cells
    ("usfoods-xlsx", 60),
    ("inventory-csv", 60),
    ("bagel-worksheet", 60),
    ("cheney-stock-image", 20),      # OCR of an embedded screenshot
    ("cheney-stock-endpoint", 20),
    ("cheney-stock-ocr", 20),
)
_DEFAULT_ONHAND_RANK = 40


def _rollover_arrival(e: dict) -> str:
    """Effective arrival date (YYYY-MM-DD) of an on_order_rollover usage row."""
    a = (e.get("arrival_date") or "").strip()[:10]
    if a:
        return a
    # Older rows predate the arrival_date field; the ETA is in the note.
    m = _ROLLOVER_ETA_RE.search(e.get("note") or "")
    return m.group(1) if m else (e.get("timestamp") or "")[:10]


def _receipts_after_count(usage: list, item_key: str, count_date: str,
                          warehouse: str = "") -> float:
    """Cases received for this SKU whose ARRIVAL postdates ``count_date``.

    A reported on-hand figure is the truth at the moment it was counted -- it
    cannot know about a delivery that landed afterwards. Re-applying the raw
    count would silently erase that receipt, which is exactly what happened on
    2026-08-03: PO 2055126H (Alcoa, 112 cs) rolled in at 13:34, then the
    July 27 report was re-scanned at 14:15 and reset on-hand to its 7/27 level,
    wiping 104 of the 112 cases. Nine POs across five warehouses showed the same
    fingerprint.

    Compared on ARRIVAL date, not the row's posting timestamp: a wide-lookback
    backfill posts long-past arrivals "now", and those genuinely ARE already
    inside a later count -- re-adding them would double-count.
    """
    cd = (count_date or "")[:10]
    if not cd or not item_key:
        return 0.0
    from core.util import receipt_inside_count
    total = 0.0
    for e in usage:
        # A superseded arrival is not a live addend: _reverse_po_entries either
        # took its cases back out of on-hand, or left them inside a count that
        # already absorbed them. Re-adding it here would double the receipt --
        # the replacement row is the one that counts.
        if not rollover_row_live(e):
            continue
        if (e.get("item_key") or "") != item_key:
            continue
        # By day, refined for confirmed deliveries (exact time, and a count
        # proven to have missed the receipt) -- core.util.receipt_inside_count.
        if not receipt_inside_count(e, count_date, _rollover_arrival(e),
                                    warehouse=warehouse):
            total += abs(float(e.get("amount") or 0))
    return total


def _onhand_will_apply(evt, item: dict, now: str, source: str = "") -> bool:
    """Would _apply_email_event let this on_hand event write a count?

    Mirrors its refusals and ordering skips (undated, unit, bounds, mfg code,
    future date, older count, lower-trust source on the same date, older
    email for the same date and source) without side effects. Used to keep
    pre-apply bookkeeping from acting on a count that will be thrown away."""
    cd = str(getattr(evt, "count_date", "") or "").strip()
    if not cd:
        return False
    evt, unit_err = _event_in_case_units(evt, item)
    if unit_err:
        return False
    amount = evt.item.quantity
    if _onhand_bound_violation(amount, item) or _is_mfg_code_quantity(amount):
        return False
    cd_dt, now_dt = _count_dt(cd), _count_dt(now)
    if cd_dt is not None and now_dt is not None \
            and cd_dt > now_dt + COUNT_DATE_MAX_AHEAD:
        return False
    cur_cd = item.get("last_count_at") or ""
    if cur_cd:
        cmp = _stamp_cmp(cd, cur_cd)
        if cmp < 0:
            return False
        if cmp == 0:
            rank = _onhand_source_rank(getattr(evt, "parser_source", ""),
                                       getattr(evt, "source_message_id", ""),
                                       source)
            cur_rank = item.get("last_count_rank")
            if cur_rank is not None and rank < int(cur_rank):
                return False
            rcv = getattr(evt, "source_received_at", "") or ""
            cur_rcv = item.get("last_count_received_at") or ""
            if ((cur_rank is None or rank == int(cur_rank))
                    and rcv and cur_rcv and _stamp_cmp(rcv, cur_rcv) < 0):
                return False
    return True


def _mark_counts_that_missed_deliveries(events: list, inv: dict, usage: list,
                                        report: dict, now: str = "") -> None:
    """Before a batch of on_hand counts is applied: stamp ``not_in_count_at``
    on CONFIRMED-delivery receipts the incoming count plainly does not contain,
    so _receipts_after_count keeps them on top of that count.

    The mirror of inventory_tracker._counts_that_missed_deliveries, for the
    other order of events -- Lineage confirms the delivery first, the
    distributor's on-hand screen (which lags its own receiving) arrives a few
    hours later. Tested per PO across its lines at the warehouse, inside
    CONFIRMED_DELIVERY_WINDOW_HOURS of the delivery, with the counted figures
    from THIS batch. Only ever keeps a receipt; never removes one.
    """
    from core.util import (CONFIRMED_DELIVERY_WINDOW_HOURS, count_missed_delivery,
                           dock_local_day, naive_local_dt, receipt_inside_count)
    counts: dict = {}           # item_key -> (count_at, counted, weekly_usage)
    for evt in events:
        if getattr(evt, "event_type", "") != "on_hand":
            continue
        cat = getattr(evt, "count_date", "") or ""
        if "T" not in cat:
            continue
        key = _find_local_key(inv, evt.item)
        if not key:
            continue
        item = inv[key]
        # Only a count that will actually be applied may mark a receipt:
        # a refused / older / lower-trust one is thrown away below, and the
        # stamp it left would keep a receipt on top of the WRONG count.
        if not _onhand_will_apply(evt, item, now or datetime.now().isoformat(),
                                  report.get("source", "")):
            continue
        prev = counts.get(key)
        if prev and _stamp_cmp(prev[0], cat) >= 0:
            continue
        wu = evt.item.weekly_usage
        counts[key] = (cat, float(evt.item.quantity or 0),
                       float(wu if wu is not None else (item.get("weekly_usage") or 0)))
    if not counts:
        return
    groups: dict = {}
    # item_key -> {usage row index: cs} of the live receipts that sit on top of
    # the item's CURRENT count, i.e. that on-hand holds beyond that count.
    on_top: dict = {}
    for idx, e in enumerate(usage):
        if not rollover_row_live(e):
            continue
        confirmed = bool(e.get("delivery_confirmed"))
        # An operator-confirmed arrival ("Arrived" on the Pending tab) carries
        # only a DAY, so the calendar rule absorbs it into any count that day.
        # Test those too, but only for a count on the SAME dock day -- Punta
        # Gorda PO 064511790048, marked Arrived for its 12/7 8:30 appointment,
        # was wiped by Cheney's 12/7 stock sheet that did not contain it. A
        # receipt that rolled in on a guessed ETA has no arrival evidence, so
        # the count (the truth) keeps absorbing it.
        key = e.get("item_key") or ""
        if key not in counts:
            continue
        cat, counted, wu = counts[key]
        amount = abs(float(e.get("amount") or 0))
        # A receipt the item's current count does not hold is in on-hand on
        # top of it -- an ETA guess or not, tested below or skipped by a
        # filter -- so it must come out of the no-receipt figure. One the
        # current count already holds is part of that count (months of earlier
        # POs are), so it stays.
        item_wh = e.get("warehouse") or inv.get(key, {}).get("warehouse") or ""
        if not receipt_inside_count(e, inv.get(key, {}).get("last_count_at") or "",
                                    _rollover_arrival(e), warehouse=item_wh):
            on_top.setdefault(key, {})[idx] = amount
        if not receipt_inside_count(e, cat, _rollover_arrival(e)):
            continue
        if not confirmed and not e.get("arrival_confirmed"):
            continue
        a, c = naive_local_dt(e.get("arrival_date")), naive_local_dt(cat)
        if a is None or c is None:
            continue
        wh = (e.get("warehouse") or inv.get(key, {}).get("warehouse") or "")
        if not confirmed:
            if (_rollover_arrival(e) or "")[:10] != dock_local_day(cat, wh):
                continue
            a = min(a, c)
        hrs = (c - a).total_seconds() / 3600.0
        if hrs < 0 or hrs > CONFIRMED_DELIVERY_WINDOW_HOURS:
            continue
        g = groups.setdefault((e.get("po_number") or "", wh, cat),
                              {"hrs": 0.0, "by_key": {}, "rows": [],
                               "lineage": False})
        g["hrs"] = max(g["hrs"], hrs)
        g["lineage"] = g["lineage"] or confirmed
        # before: on-hand right now, i.e. with this receipt still on top --
        # count_missed_delivery's projection test needs it. It is trimmed
        # below so the "without" figure drops every receipt for the SKU.
        line = g["by_key"].setdefault(key, {"receipt": 0.0, "counted": counted,
                                            "weekly_usage": wu,
                                            "before": float(inv.get(key, {})
                                                            .get("quantity") or 0)})
        line["receipt"] += amount
        g["rows"].append(idx)
        # The receipt under test is on top of on-hand even when a same-day
        # count of the item already held it.
        on_top.setdefault(key, {})[idx] = amount
    # Each PO group subtracts only its own receipt to get the no-receipt
    # figure, so another live receipt for the same SKU (a second same-day PO)
    # would stay inside "without" and make a count that holds it look missed.
    # Take the others out of ``before``; a lone PO is unchanged.
    for g in groups.values():
        for key, line in g["by_key"].items():
            line["before"] -= max(0.0, sum(on_top.get(key, {}).values())
                                  - line["receipt"])
    for (po, wh, cat), g in groups.items():
        # An operator-marked arrival has only a day, so no delivery time to
        # measure burn from: judge it by the projection test alone.
        is_missed, why = count_missed_delivery(
            list(g["by_key"].values()), g["hrs"],
            projection_only=not g["lineage"])
        if not is_missed:
            continue
        for idx in g["rows"]:
            usage[idx]["not_in_count_at"] = cat
            usage[idx]["count_missed_reason"] = why
        report.setdefault("count_missed_delivery", []).append(
            f"PO {po} ({wh}): the {cat} count does not contain the "
            f"delivery -- {why}; receipt kept on top of it.")


# Ledger sources that represent a real movement of cases AFTER a count and
# must therefore survive a re-read of that count. Rollover receipts are
# handled separately by _receipts_after_count (matched on arrival date).
_POST_COUNT_MOVEMENT_SOURCES = ("forecast-daily", "manual-use", "manual-restock",
                                "manual-correction")


def _movement_after_count(usage: list, item_key: str, count_date: str,
                          warehouse: str = "") -> float:
    """Net cases consumed for this SKU by movements dated AFTER ``count_date``
    (positive = consumed; a manual restock counts negative).

    A reported count is the truth at its count date. The daily forecast burn
    and any manual Use/Restock entered after that date are movements the count
    could not have seen, so a later re-read of the same report must not reset
    them. Before this, every 6-hourly scan re-applied the week's count as
    ``count + receipts`` and wiped the burns since: Zebulon Onion showed
    +0.45 forecast-daily at 05:05 and -0.45 "Email on-hand sync" at 10:12,
    three days running -- on-hand never moved between weekly counts.
    """
    # The count's day AT THE DOCK (a Monday-evening count is stamped Tuesday
    # in UTC and used to reset Tuesday's burn). Rows carry their own day.
    from core.util import dock_local_day
    cd = dock_local_day(count_date or "", warehouse)
    if not cd or not item_key:
        return 0.0
    total = 0.0
    for e in usage:
        if (e.get("item_key") or "") != item_key:
            continue
        if e.get("reversed"):
            continue
        if e.get("source") not in _POST_COUNT_MOVEMENT_SOURCES:
            continue
        eff = (e.get("forecast_date") or e.get("timestamp") or "")[:10]
        if eff > cd:
            total += float(e.get("amount") or 0)
    return total


def _onhand_source_rank(*texts) -> int:
    """Trust rank for an on_hand write, from its source id / ingest source."""
    blob = " ".join(str(t or "") for t in texts).lower()
    for needle, rank in _ONHAND_SOURCE_RANKS:
        if needle in blob:
            return rank
    return _DEFAULT_ONHAND_RANK

# Incoming POs are booked to on_order with this lead time before promoting
# into quantity. Overridable via env var for testing.
def _po_lead_days() -> int:
    try:
        return max(0, int(os.environ.get("PO_LEAD_DAYS", "30")))
    except (TypeError, ValueError):
        return 30


def _warehouse_short(full: str) -> str:
    return full.split(",")[0].strip() if full else ""


def _candidate_names(item: SyncItem) -> list[str]:
    """Build plausible local SKU names for a sync row."""
    candidates: list[str] = []
    if item.name:
        candidates.append(item.name)
    if item.variety and item.warehouse and item.distributor:
        tag = DISTRIBUTOR_TAG.get(item.distributor, item.distributor)
        short = _warehouse_short(item.warehouse)
        candidates.append(f"{item.variety} Bagel 4oz [{tag} - {short}]")
    return candidates


def _find_local_key(inv: dict, item: SyncItem) -> str | None:
    for name in _candidate_names(item):
        key = name.lower().strip()
        if key in inv:
            return key
    return None


def _sync_one(client: DistributorClient, inv: dict, usage: list,
              dry_run: bool, prefetched=None) -> dict:
    """Apply one distributor feed's METADATA (price, case cost, case size)
    to ``inv`` and turn its quantities into dated on_hand events.

    The quantities are NOT written here. They used to be: a raw overwrite of
    ``quantity`` that skipped every guard the email path has (bounds, mfg-code
    tripwire, plausibility hold, source rank, receipts after the count) and
    never stamped last_count_at. They are returned in ``report["_events"]``
    for sync_all() to route through _apply_events, like any other count.
    ``usage`` is unused and kept for signature compatibility."""
    has_live = getattr(client, "_has_live_credentials", None)
    live = bool(has_live()) if callable(has_live) else False
    report = {
        "distributor": client.name,
        "source": "live" if live else "csv",
        "status": "ok",
        "fetched": 0,
        "updated": 0,
        "unchanged": 0,
        "unmatched": [],
        "changes": [],
        "error": None,
        "_events": [],
    }

    if isinstance(prefetched, NotConfiguredError):
        report["status"] = "not_configured"
        report["error"] = str(prefetched)
        return report
    try:
        items: Iterable[SyncItem] = (prefetched if prefetched is not None
                                     else client.fetch_inventory())
    except NotConfiguredError as e:
        report["status"] = "not_configured"
        report["error"] = str(e)
        return report

    now = datetime.now().isoformat()
    from integrations.email_scanner import EmailEvent
    for idx, sync_item in enumerate(items, start=1):
        report["fetched"] += 1
        key = _find_local_key(inv, sync_item)
        if key is None:
            report["unmatched"].append(
                sync_item.name or f"{sync_item.variety}@{sync_item.warehouse}"
            )
            continue

        item = inv[key]
        old_price = item.get("price", 0.0)
        new_price = sync_item.price if sync_item.price is not None else old_price
        price_changed = sync_item.price is not None and abs(new_price - (old_price or 0)) > 1e-9
        case_cost_changed = (sync_item.case_cost is not None
                             and abs(sync_item.case_cost - (item.get("case_cost") or 0)) > 1e-9)
        case_size_changed = (sync_item.case_size is not None
                             and sync_item.case_size != (item.get("case_size") or 0))
        if price_changed or case_cost_changed or case_size_changed:
            report["changes"].append({
                "name": item["name"],
                "warehouse": item.get("warehouse", ""),
                "event_type": "item_metadata",
                "old_quantity": item["quantity"],
                "new_quantity": item["quantity"],
                "delta": 0,
                "old_price": old_price,
                "new_price": new_price,
            })
            if not dry_run:
                if price_changed:
                    item["price"] = new_price
                if case_cost_changed:
                    item["case_cost"] = sync_item.case_cost
                if case_size_changed:
                    item["case_size"] = sync_item.case_size
                item["updated"] = now

        report["_events"].append(EmailEvent(
            event_type="on_hand",
            item=sync_item,
            source_message_id=f"sync:{client.name}:{report['source']}:{now}#{idx}",
            source_subject=f"{client.name} inventory sync ({report['source']})",
            count_date=now,
            source_received_at=now,
            parser_source=f"distributor-sync:{client.name}:{report['source']}",
        ))

    return report


def sync_all(clients: list[DistributorClient] | None = None,
             dry_run: bool = False) -> list[dict]:
    if clients is None:
        clients = [CheneyBrothersClient(), USFoodsClient()]
    # Fetch first (a live distributor API is network I/O), then load -> apply
    # -> save under data_lock so /api/sync can't overwrite a concurrent writer.
    fetched = []
    for c in clients:
        try:
            fetched.append(list(c.fetch_inventory()))
        except NotConfiguredError as e:
            fetched.append(e)
    from inventory_tracker import data_lock
    with data_lock():
        inv = load_inventory()
        usage = load_usage()
        reports = [_sync_one(c, inv, usage, dry_run, prefetched=f)
                   for c, f in zip(clients, fetched)]
        if not dry_run:
            save_inventory_and_usage(inv, usage)
        # Quantities go through the same apply pipeline (and guards) as every
        # emailed count. data_lock is re-entrant, so _apply_events' own lock
        # nests inside this one.
        for c, r in zip(clients, reports):
            events = r.pop("_events", [])
            if not events:
                continue
            sub = _apply_events(events, dry_run=dry_run,
                                source=f"{c.name} sync ({r['source']})")
            r["updated"] += sub.get("updated", 0)
            r["unchanged"] += sub.get("unchanged", 0)
            r["unmatched"].extend(sub.get("unmatched") or [])
            r["changes"].extend(sub.get("changes") or [])
            for k in ("rejected", "held_reports", "stale_skipped", "issues"):
                if sub.get(k):
                    r.setdefault(k, []).extend(sub[k])
    return reports


# ---------------------------------------------------------------------------
# Email scanning
# ---------------------------------------------------------------------------

from integrations.po_revision import is_newer as _po_doc_is_newer  # noqa: E402
from integrations.po_revision import parse_dt as _po_parse_dt  # noqa: E402
from integrations.po_revision import (  # noqa: E402
    is_internal_sender as _po_sender_is_internal,
    rev_int as _po_rev_num,
    _addr as _po_sender_addr,
)

# Usage rows tagged with a po_number that are NOT a booked receipt. (An
# `on_order_absorbed` row IS still the record that the PO was processed, so a
# re-read of its email is recognised as a replay; it just carries 0 cs.)
_NOT_APPLIED_RESTOCK_SOURCES = ("arrived-po-adjust", "reversal")


def _highest_applied_rev(usage: list, po_number: str) -> tuple:
    """Return (highest_rev_int, active_indices, rev, received_at, sender) for a PO.
    Active = tagged with this po_number and NOT yet marked superseded_by_revision.
    Used to decide whether an incoming revision supersedes or duplicates."""
    highest = 0
    indices = []
    best_rev, best_received, best_sender = None, "", ""
    for idx, entry in enumerate(usage):
        if entry.get("po_number") != po_number:
            continue
        if row_superseded(entry):
            continue
        if is_po_reversal_row(entry):
            # Reversal audit rows aren't themselves "applied restock" — skip.
            # (By key: a Cheney row's reversal_of_revision is "".)
            continue
        if entry.get("reversed"):
            # Un-rolled by Reopen (or a true-up): its cases are already out of
            # on-hand. Reversing it AGAIN on the next revision drove a SKU to
            # -92 cs.
            continue
        if entry.get("source") in _NOT_APPLIED_RESTOCK_SOURCES:
            # Audit rows that carry a po_number but are not a receipt: the
            # arrived-PO adjust delta (the rollover row itself was edited in
            # place) and reopen/undo reversals.
            continue
        if _po_doc_is_newer(entry.get("po_revision"),
                            entry.get("source_received_at"),
                            best_rev, best_received,
                            entry.get("source_sender") or "", best_sender):
            best_rev = entry.get("po_revision")
            best_received = entry.get("source_received_at") or ""
            best_sender = entry.get("source_sender") or ""
        rev_int = _po_rev_num(entry.get("po_revision"))
        if rev_int > highest:
            highest = rev_int
        indices.append(idx)
    return highest, indices, best_rev, best_received, best_sender


#: Revision tag stored on rows retired by a PO copy that has no revision
#: number (every Cheney PO). Must be non-empty -- see _reverse_po_entries.
NO_REV_TAG = "(no rev)"


def _reverse_po_entries(po_number: str, new_rev: str, active_indices: list[int],
                        inv: dict, usage: list, now: str, report: dict,
                        dry_run: bool) -> None:
    """Reverse previously-applied restock entries for a PO so a new revision
    can replace them. Inventory on-hand is rolled back; entries are marked
    with superseded_by_revision=<new_rev>; a mirror reversal entry is
    appended for audit."""
    # Never an empty tag: Cheney POs carry no revision number, and an empty
    # superseded_by_revision read as "still live" everywhere (PO 014511743693,
    # 2026-08-28 -- see core.util.row_superseded).
    new_rev_tag = str(new_rev or "") or NO_REV_TAG
    for idx in active_indices:
        entry = usage[idx]
        key = entry.get("item_key", "")
        item = inv.get(key)

        # A receipt the warehouse has since COUNTED is already inside the
        # counted figure, so reversing it subtracts cases that are physically
        # on the shelf. This is the mirror of _receipts_after_count(): that
        # guard stops a count erasing a delivery that landed AFTER it; this
        # one stops a later PO re-apply clawing back a delivery an earlier
        # count already absorbed.
        #
        # 2026-08-28: PO 2055126H (Alcoa) had rolled into on-hand twice --
        # ETA 08-03 and a duplicate ETA 08-04 -- and Kim's 08-24 count then
        # set on-hand to physical truth, absorbing both. A re-scan that
        # afternoon resolved pumpernickel as a "gained" SKU, which bypassed
        # the idempotent skip; the supersede path reversed BOTH arrivals
        # (-224 cs) and re-applied one (+112 cs), driving six of Alcoa's
        # twelve SKUs negative and the rest to OUT.
        #
        # Compared on ARRIVAL date, not the row's posting timestamp, for the
        # same reason _receipts_after_count is: a wide-lookback backfill
        # posts long-past arrivals "now". Same-day counts as absorbed.
        if item is not None:
            from core.util import (dock_local_day as _dld,
                                   receipt_inside_count as _inside)
            _wh = item.get("warehouse") or ""
            _count_date = _dld(item.get("last_count_at") or "", _wh)
            _arrival = _rollover_arrival(entry)
            if _count_date and _arrival and _inside(
                    entry, item.get("last_count_at") or "", _arrival,
                    warehouse=_wh):
                report.setdefault("reversals_absorbed", []).append(
                    f"PO {po_number} rev {new_rev_tag}: kept "
                    f"{abs(float(entry.get('amount') or 0)):g} cs of "
                    f"{item.get('name', key)} - it arrived {_arrival}, on or "
                    f"before the {_count_date} count that already absorbed it."
                )
                if not dry_run:
                    # Still retire the row so a later scan can't reverse it
                    # either; just never touch on-hand for it.
                    entry["superseded_by_revision"] = new_rev_tag
                    entry["superseded_at"] = now
                    entry["reversal_skipped_absorbed_by_count"] = _count_date
                continue

        if item is None:
            # SKU got removed since the original restock — nothing to undo
            # on-hand for, but still mark the log entry superseded.
            if not dry_run:
                entry["superseded_by_revision"] = new_rev_tag
                entry["superseded_at"] = now
            continue

        # entry["amount"] is negative for a restock; reversing = add it back
        # to on-hand. e.g. original restock of 24 -> amount=-24 -> on_hand -= 24.
        reverse_delta = entry.get("amount", 0.0)
        old_qty = item["quantity"]
        new_qty = round(old_qty + reverse_delta, 2)

        report["changes"].append({
            "name": item.get("name", key),
            "warehouse": item.get("warehouse", ""),
            "event_type": "po_reversal",
            "old_quantity": old_qty,
            "new_quantity": new_qty,
            "delta": round(new_qty - old_qty, 2),
            "po_number": po_number,
            "superseded_revision": entry.get("po_revision", ""),
            "superseded_by_revision": new_rev_tag,
        })

        if new_qty < 0:
            report.setdefault("warnings", []).append(
                f"PO {po_number} rev {new_rev_tag}: reversing prior rev "
                f"{entry.get('po_revision', '?')} drives {item.get('name', key)} "
                f"below zero ({old_qty} -> {new_qty}). On-hand probably had "
                "consumption between revisions — please reconcile."
            )

        if dry_run:
            continue

        item["quantity"] = new_qty
        item["updated"] = now
        entry["superseded_by_revision"] = new_rev_tag
        entry["superseded_at"] = now

        # Append a reversal audit row so the usage log still reconciles.
        usage.append({
            "item_key": key,
            "item_name": item.get("name", key),
            "amount": -reverse_delta,  # flip sign vs original (original was -24 -> +24 "consumed")
            "unit": item.get("unit", entry.get("unit", "")),
            "note": (f"Reversed by PO {po_number} rev {new_rev_tag} "
                     f"(supersedes rev {entry.get('po_revision', '?')})"),
            "timestamp": now,
            "po_number": po_number,
            "po_revision": entry.get("po_revision", ""),
            "reversal_of_revision": entry.get("po_revision", ""),
        })


#: Distributors that get an automatic 30-day ETA on every PO. For every
#: other distributor (Chefs Warehouse, DeliBag, Carmela Foods, H&H, etc.)
#: the PO sits in the pending list with no ETA until an operator types a
#: ship_date, which sets arrival_date = ship_date + 7 days.
_AUTO_ETA_DISTRIBUTORS = frozenset({"US Foods", "Cheney Brothers"})


def _apply_po_on_order(evt, item: dict, key: str, now: str,
                       report: dict, dry_run: bool) -> None:
    """Record a PO-tagged restock as a pending on_order entry instead of
    bumping on-hand quantity. The rollover in inventory_tracker promotes
    it once ETA passes — but only when an ETA is actually set.

    Auto-ETA rule (as of 2026-05-27): only US Foods and Cheney Brothers
    POs get a 30-day fallback ETA. For every other distributor we leave
    eta="" so the entry stays pending until an operator manually types a
    ship_date (which triggers arrival_date = ship_date + 7 days)."""
    amount = float(evt.item.quantity or 0)
    if amount <= 0:
        return
    distributor = (evt.item.distributor or item.get("distributor") or "").strip()
    auto_eta = distributor in _AUTO_ETA_DISTRIBUTORS

    lead_days = _po_lead_days() if auto_eta else 0
    # Anchor ordered_at to the PO's actual order date (parsed from the
    # PDF) rather than "now". When a backlogged PO is scanned weeks
    # after it was placed, this lets the 30-day rollover into quantity
    # track real lead time instead of restarting the clock at ingest.
    # Falls back to `now` when the parser didn't surface a date.
    po_date_iso = (getattr(evt, "po_order_date", "") or "").strip()
    if po_date_iso:
        try:
            ordered_at_dt = datetime.fromisoformat(po_date_iso)
        except ValueError:
            ordered_at_dt = None
    else:
        ordered_at_dt = None
    if ordered_at_dt is None:
        try:
            ordered_at_dt = datetime.fromisoformat(now)
        except (TypeError, ValueError):
            ordered_at_dt = datetime.now()
    pending = item.get("on_order") or []
    existing_qty = sum(float(p.get("qty") or 0) for p in pending)

    # Look for an existing pending entry at the SAME (po_number, po_revision).
    # If one is there, this is a re-ingest of the same scan — preserve its
    # ordered_at (and ship_date / arrival_date if the operator set them) so
    # downstream views don't flip to "today" every time the cron re-fires.
    new_rev_tag = getattr(evt, "po_revision", "") or ""
    same_rev_existing = None
    for p in pending:
        if (p.get("po_number") == evt.po_number
                and (p.get("po_revision") or "") == new_rev_tag):
            same_rev_existing = p
            break

    if same_rev_existing is not None and not po_date_iso:
        # Incoming event didn't carry the PDF's Order Date and we already
        # have a date booked on this PO — keep the booked one instead of
        # resetting to now.
        prior = (same_rev_existing.get("ordered_at") or "").strip()
        if prior:
            try:
                ordered_at_dt = datetime.fromisoformat(prior)
            except ValueError:
                pass  # malformed, fall back to whatever ordered_at_dt is

    # ETA stays blank for non-auto-ETA distributors; the rollover skips
    # entries with no resolvable arrival date.
    #
    # The lead-time clock starts at the LATER of the PO's order date and the
    # day its email reached us. USF re-cuts a PO under its original order
    # date: Houston 393072B2 was dated 08/10 but re-issued 09/28 (rev 0000005,
    # 1,120 cs). ordered_at + 30 was already three weeks in the past, so the
    # PO rolled straight into on-hand at ingest, the next count absorbed it,
    # and it vanished from the Pending tab. A backlogged scan of a genuinely
    # old email is unaffected: its received date is old too.
    eta_anchor_dt = ordered_at_dt
    received_dt = _po_parse_dt(getattr(evt, "source_received_at", "") or "")
    if received_dt is not None:
        # The calendar day the email arrived where the PO is received (the
        # dock's zone, else the business zone) -- not the UTC day: a PO mailed
        # at 9 pm Eastern is "tomorrow" in UTC and pushed the ETA a day late.
        from core.util import _dock_tz, business_tz
        _tz = (_dock_tz(item.get("warehouse") or evt.item.warehouse or "")
               or business_tz())
        received_local = datetime.combine(received_dt.astimezone(_tz).date(),
                                          datetime.min.time())
        if received_local.date() > ordered_at_dt.date():
            eta_anchor_dt = received_local
    eta_iso = (eta_anchor_dt + timedelta(days=lead_days)).isoformat() if auto_eta else ""

    entry = {
        "qty": amount,
        "unit": item.get("unit", ""),
        "eta": eta_iso,
        "ordered_at": ordered_at_dt.isoformat(),
        "po_number": evt.po_number,
        "po_revision": new_rev_tag,
        # Ordering signals for the next copy of this PO (see po_revision.py).
        "source_received_at": getattr(evt, "source_received_at", "") or "",
        "source_sender": getattr(evt, "source_sender", "") or "",
        "source": "Email Inbox",
        "source_subject": (evt.source_subject or "")[:120],
        "lead_days": lead_days if auto_eta else 0,
    }
    # Carry forward operator-set ship_date / arrival_date too, so a re-scan
    # doesn't wipe them. _apply_po_on_order_ship_date is the only path
    # that sets these; they should outlive any number of re-ingests.
    if same_rev_existing is not None:
        for k in ("ship_date", "arrival_date"):
            if same_rev_existing.get(k):
                entry[k] = same_rev_existing[k]
        # Drop the old in-place so we don't end up with two rows for the
        # same (po, rev). Order preserved below by re-appending.
        pending = [p for p in pending if p is not same_rev_existing]

    report["changes"].append({
        "name": item["name"],
        "warehouse": item.get("warehouse", ""),
        "event_type": "on_order",
        "old_quantity": item["quantity"],
        "new_quantity": item["quantity"],
        "delta": 0,
        "on_order_delta": round(amount, 2),
        "on_order_total": round(existing_qty + amount, 2),
        "eta": eta_iso,
        "po_number": evt.po_number,
        "po_revision": entry["po_revision"],
    })
    report["updated"] += 1
    report.setdefault("by_event_type", {})["on_order"] = \
        report["by_event_type"].get("on_order", 0) + 1

    if dry_run:
        return

    item["on_order"] = pending + [entry]
    item["updated"] = now
    item["last_synced"] = now
    item["last_synced_from"] = "Email Inbox"


def _newest_pending_doc(inv: dict, po_number: str):
    """(revision, source_received_at, source_sender) of the newest PENDING
    on_order row for a PO, or (None, "", "") if there are none.

    A PO that hasn't finished its lead time has no usage row yet, so
    _highest_applied_rev can't see it. Without this, re-reading an OLDER copy
    of the PO (every wide-lookback backfill does) appended a second pending row
    instead of being skipped -- e.g. Greene's stale 305202B2 REPRINT landing on
    top of Foley's correction.
    """
    best_rev, best_received, best_sender = None, "", ""
    seen = False
    for item in inv.values():
        for p in (item.get("on_order") or []):
            if p.get("po_number") != po_number:
                continue
            rev = p.get("po_revision") or ""
            rec = p.get("source_received_at") or ""
            snd = p.get("source_sender") or ""
            if not seen or _po_doc_is_newer(rev, rec, best_rev, best_received,
                                            snd, best_sender):
                best_rev, best_received, best_sender = rev, rec, snd
                seen = True
    return (best_rev if seen else None), best_received, best_sender


def _booked_skus_for_po(inv: dict, usage: list, po_number: str) -> set:
    """(variety, warehouse) pairs already recorded for a PO, pending or applied.

    Used to decide whether an "identical document" really is identical. It
    isn't, if the parser has learned something since the first ingest.
    """
    out = set()
    for key, item in inv.items():
        for p in (item.get("on_order") or []):
            if p.get("po_number") == po_number:
                out.add(((item.get("name", "").split(" Bagel")[0]).strip().lower(),
                         (item.get("warehouse") or "").strip().lower()))
    for entry in usage:
        if entry.get("po_number") != po_number:
            continue
        if row_superseded(entry) or is_po_reversal_row(entry):
            continue
        if entry.get("reversed") or entry.get("source") in _NOT_APPLIED_RESTOCK_SOURCES:
            continue
        name = str(entry.get("item_key") or "")
        # Rollover / absorbed rows written before 2026-10-08 carry no
        # `warehouse`, and a direct restock row may not either. An empty
        # warehouse here never matched the incoming (variety, warehouse), so
        # every arrived PO "gained" all of its SKUs on each re-scan of its
        # email and was reversed + re-booked every 6 hours (Houston 393072B2,
        # La Mirada 6073804C). Resolve it from the SKU record instead.
        wh = (entry.get("warehouse") or "").strip()
        if not wh:
            wh = (inv.get(name, {}) or {}).get("warehouse") or ""
        out.add(((name.split(" bagel")[0]).strip().lower(),
                 wh.strip().lower()))
    return out


def _legacy_same_document(grp, usage: list, active_idx: list, inv: dict) -> bool:
    """True when every booked line equals the incoming line for that SKU.

    The incoming copy may carry EXTRA SKUs (a line the parser could not
    resolve when the PO was first booked -- Punta Gorda 064511757163's
    page-break Whole Wheat line); that is still the same document, and the
    extra lines are handled as a gain below."""
    want = {}
    for e in grp:
        k = ((e.item.variety or "").strip().lower(),
             (e.item.warehouse or "").strip().lower())
        want[k] = want.get(k, 0.0) + float(e.item.quantity or 0)
    have = {}
    for i in active_idx:
        row = usage[i]
        name = str(row.get("item_key") or "")
        wh = (row.get("warehouse") or "").strip() or \
            (inv.get(name, {}) or {}).get("warehouse") or ""
        k = ((name.split(" bagel")[0]).strip().lower(), wh.strip().lower())
        have[k] = have.get(k, 0.0) + abs(float(row.get("amount") or 0))
    if not have or not set(have) <= set(want):
        return False
    return all(abs(want[k] - have[k]) < 1e-6 for k in have)


_ABSORBED_QTY_RE = re.compile(r"(\d+(?:\.\d+)?) cs (?:already on hand|not re-added)")


def _row_qty(row: dict) -> float:
    """Cases a booked usage row stands for. An on_order_absorbed row carries
    amount 0 (it never moved on-hand) but still represents its PO line."""
    amt = abs(float(row.get("amount") or 0))
    if amt or row.get("source") != "on_order_absorbed":
        return amt
    if row.get("absorbed_qty") is not None:
        return abs(float(row.get("absorbed_qty") or 0))
    m = _ABSORBED_QTY_RE.search(row.get("note") or "")
    return float(m.group(1)) if m else 0.0


def _group_content(grp) -> dict:
    out: dict = {}
    for e in grp:
        k = ((e.item.variety or "").strip().lower(),
             (e.item.warehouse or "").strip().lower())
        out[k] = out.get(k, 0.0) + float(e.item.quantity or 0)
    return out


def _booked_content_for_po(inv: dict, usage: list, po_number: str) -> dict:
    """{(variety, warehouse): cases} currently booked for a PO -- pending
    on_order rows plus live applied rows (same predicate as
    _highest_applied_rev)."""
    out: dict = {}
    for key, item in inv.items():
        for p in (item.get("on_order") or []):
            if p.get("po_number") != po_number:
                continue
            k = (((item.get("name") or "").split(" Bagel")[0]).strip().lower(),
                 (item.get("warehouse") or "").strip().lower())
            out[k] = out.get(k, 0.0) + float(p.get("qty") or 0)
    for row in usage:
        if row.get("po_number") != po_number:
            continue
        if (row_superseded(row) or is_po_reversal_row(row)
                or row.get("reversed")
                or row.get("source") in _NOT_APPLIED_RESTOCK_SOURCES):
            continue
        name = str(row.get("item_key") or "")
        wh = (row.get("warehouse") or "").strip() or \
            (inv.get(name, {}) or {}).get("warehouse") or ""
        k = ((name.split(" bagel")[0]).strip().lower(), wh.strip().lower())
        out[k] = out.get(k, 0.0) + _row_qty(row)
    return out


# Two stamps of ONE email: Graph receivedDateTime trails the MIME Date header
# by seconds to minutes (longer when a relay queues). A genuine re-issue with
# the same content is a new email, hours to weeks later.
_SAME_DOC_WINDOW = timedelta(hours=2)


def _same_send_window(a: str, b: str) -> bool:
    """True when both stamps carry a time of day and are within
    _SAME_DOC_WINDOW of each other. A bare date or an unparseable stamp is
    never "the same send" -- the caller falls back to normal ordering."""
    if not a or not b or "T" not in str(a) or "T" not in str(b):
        return False
    da, db = _po_parse_dt(a), _po_parse_dt(b)
    if da is None or db is None:
        return False
    return abs(da - db) <= _SAME_DOC_WINDOW


def _same_content(a: dict, b: dict) -> bool:
    if set(a) != set(b):
        return False
    return all(abs(a[k] - b[k]) < 1e-6 for k in a)


def _gain_allowed(new_rev, new_received, new_sender,
                  stored_rev, stored_received, stored_sender) -> bool:
    """May a copy that carries lines nothing booked has re-apply the PO?

    Only when it is the SAME document as the booking (same revision token,
    and the same instant or the same send window -- two stamps of one email
    differ by seconds to minutes), or a newer one. An older copy's extra lines
    are lines a later revision removed, not lines the parser newly learned."""
    if not _po_doc_is_newer(stored_rev, stored_received, new_rev, new_received,
                            stored_sender, new_sender):
        return True                      # incoming is same-or-newer
    if str(new_rev or "").strip() != str(stored_rev or "").strip():
        return False
    a, b = _po_parse_dt(new_received), _po_parse_dt(stored_received)
    if a is not None and b is not None and a == b:
        return True
    return _same_send_window(new_received, stored_received)


def _skus_in_group(grp) -> set:
    return {((e.item.variety or "").strip().lower(),
             (e.item.warehouse or "").strip().lower()) for e in grp}


def _remove_on_order_by_po(po_number: str, new_rev: str, inv: dict,
                           now: str, report: dict, dry_run: bool,
                           new_received: str = "",
                           new_sender: str = "",
                           drop_same_rev: bool = False) -> None:
    """Drop pending on_order entries for a SUPERSEDED PO revision.

    Same-revision entries are intentionally kept so that
    _apply_po_on_order can replace them in place, preserving
    ordered_at across re-ingests of the same scan (which would
    otherwise reset the date to "now"). Older revisions still get
    nuked here; reversal audit lives in _reverse_po_entries."""
    for key, item in inv.items():
        pending = item.get("on_order") or []
        if not pending:
            continue
        # Match same PO; partition by revision.
        same_po = [p for p in pending if p.get("po_number") == po_number]
        if not same_po:
            continue
        # drop_same_rev (a parser-gain re-apply) also drops the rows of the
        # SAME document so they can be re-booked whole -- but never a row
        # from a NEWER document than the incoming copy.
        removed = [p for p in same_po
                   if _po_doc_is_newer(new_rev, new_received,
                                       p.get("po_revision") or "",
                                       p.get("source_received_at") or "",
                                       new_sender,
                                       p.get("source_sender") or "")
                   or (drop_same_rev
                       and not _po_doc_is_newer(p.get("po_revision") or "",
                                                p.get("source_received_at") or "",
                                                new_rev, new_received,
                                                p.get("source_sender") or "",
                                                new_sender))]
        if not removed:
            continue
        removed_ids = {id(p) for p in removed}
        kept = [p for p in pending if id(p) not in removed_ids]
        removed_qty = round(sum(float(p.get("qty") or 0) for p in removed), 2)
        report["changes"].append({
            "name": item["name"],
            "warehouse": item.get("warehouse", ""),
            "event_type": "on_order_reversed",
            "old_quantity": item["quantity"],
            "new_quantity": item["quantity"],
            "delta": 0,
            "on_order_delta": -removed_qty,
            "po_number": po_number,
            "superseded_by_revision": str(new_rev or ""),
        })
        if not dry_run:
            item["on_order"] = kept
            item["updated"] = now


# --- on_hand sanity bounds + plausibility hold ------------------------------
# An on-hand figure is refused (never applied; listed in report["rejected"]
# and raised as a feed-health issue by the route) when it is negative, not
# finite, a 7-8 digit number (a catalog item # read from the wrong column), or
# far above anything this SKU has held:
#     amount > max(ONHAND_ABS_CEILING, ONHAND_REL_FACTOR x last count + ONHAND_REL_SLACK)
# The all-time high at any warehouse is a few hundred cases.
ONHAND_ABS_CEILING = 2000.0
ONHAND_REL_FACTOR = 10.0
ONHAND_REL_SLACK = 200.0
ONHAND_ITEM_NUMBER_FLOOR = 1_000_000.0   # 7+ digits: an item number, not a count

# Plausibility hold: a "new" report that mostly REPEATS the previous count
# days later is the signature of last week's table being re-read (a quoted
# thread, a re-attached workbook). Such a report is not applied; it is held
# and flagged for a person. Thresholds:
HOLD_MIN_SKUS = 6            # SKUs compared (pairs that are 0 -> 0 don't count)
HOLD_EQUAL_FRACTION = 0.5    # held when MORE than this share is exactly equal
HOLD_MIN_GAP_DAYS = 5        # ...and the report is at least this long after
#                              the previous count
HELD_RELEASES_FILE_NAME = "held_report_releases.json"
# A count / usage report may be dated at most this far ahead of the apply time.
COUNT_DATE_MAX_AHEAD = timedelta(days=1)


def _case_units(unit) -> bool:
    return str(unit or "cs").strip().lower() in ("cs", "case", "cases", "ca")


_EACH_UNITS = ("each", "ea", "eaches", "unit", "units", "pc", "pcs")


def _event_in_case_units(evt, item: dict):
    """(event, error). Converts an each-denominated quantity to cases for a
    SKU tracked in cases, using the event's case size, else the SKU's.

    The parsers hand back eaches unchanged when a file has no case size
    (normalize_to_cases -> (qty, "each")) and this path used to ignore
    evt.item.unit, so 600 eaches became 600 cases. An each figure with no
    known case size, or any other non-case unit (lb, oz), is refused."""
    unit = str(getattr(evt.item, "unit", None) or "").strip().lower()
    if not unit or _case_units(unit) or not _case_units(item.get("unit")):
        return evt, ""
    qty = evt.item.quantity
    if unit in _EACH_UNITS:
        size = evt.item.case_size or item.get("case_size")
        try:
            size = float(size or 0)
        except (TypeError, ValueError):
            size = 0.0
        if size > 0:
            from dataclasses import replace as _dc_replace
            # The row's weekly usage is in the same eaches as its quantity:
            # convert it with the same case size, or a converted count would
            # carry e.g. 600 "cases a week" next to 10 cases on hand.
            wu = getattr(evt.item, "weekly_usage", None)
            if wu is not None:
                try:
                    wu = round(float(wu) / size, 2)
                except (TypeError, ValueError):
                    wu = None
            new_item = _dc_replace(evt.item, quantity=round(float(qty or 0) / size, 2),
                                   unit="cs", weekly_usage=wu)
            return _dc_replace(evt, item=new_item), ""
        return evt, (f"{evt.event_type} {qty!r} is in eaches and no case size "
                     f"is known to convert it to cases")
    return evt, (f"{evt.event_type} {qty!r} is in {unit!r}, not cases; the "
                 f"SKU is tracked in cases")


def _onhand_bound_violation(amount, item: dict) -> str:
    """Why an on-hand figure cannot be a real count, or "" when it can."""
    try:
        f = float(amount)
    except (TypeError, ValueError):
        return "is not a number"
    if f != f or f in (float("inf"), float("-inf")):
        return "is not a finite number"
    if f < 0:
        return "is negative"
    if f >= ONHAND_ITEM_NUMBER_FLOOR:
        return "is a 7+ digit number (an item number read as a count?)"
    scale = 1.0 if _case_units(item.get("unit")) else float(item.get("case_size") or 60)
    try:
        last = float(item.get("last_count_qty") or 0)
    except (TypeError, ValueError):
        last = 0.0
    ceiling = max(ONHAND_ABS_CEILING * scale,
                  ONHAND_REL_FACTOR * last + ONHAND_REL_SLACK * scale)
    if f > ceiling:
        return (f"is above the plausible ceiling of {ceiling:g} "
                f"(last count {last:g})")
    return ""


def _report_issue(report: dict, key: str, message: str, severity: str = "warn") -> None:
    """Queue a stable-keyed problem on the report; the route raises it through
    core.feed_health (this module never writes health state itself)."""
    report.setdefault("issues", []).append(
        {"key": key[:200], "message": message[:600], "severity": severity})


def _count_dt(value):
    """A count / received stamp as an aware UTC datetime, or None."""
    from inventory_tracker import _parse_iso_utc
    return _parse_iso_utc(str(value or ""))


def _stamp_cmp(a, b) -> int:
    """-1 / 0 / 1 ordering of two ISO stamps as INSTANTS (UTC). When either
    will not parse, the old string comparison decides."""
    da, db = _count_dt(a), _count_dt(b)
    if da is not None and db is not None:
        return (da > db) - (da < db)
    sa, sb = str(a or ""), str(b or "")
    return (sa > sb) - (sa < sb)


def _held_report_releases() -> set:
    """Message ids a person released from the plausibility hold
    (POST /api/email/held-reports/release)."""
    try:
        import inventory_tracker as _it
        data = _it._read_json(_it.DATA_DIR / HELD_RELEASES_FILE_NAME, {})
        return set(data) if isinstance(data, dict) else set()
    except Exception:  # noqa: BLE001 -- unreadable: nothing is released
        return set()


def _hold_implausible_counts(events: list, inv: dict, report: dict) -> list:
    """Return ``events`` without the on_hand events of any report that mostly
    repeats the previous count (see the HOLD_* constants). Held reports are
    listed in report["held_reports"] / report["rejected"] and raised as
    "report-held:<warehouse>:<message id>". PLAUSIBILITY_HOLD=off disables."""
    import os as _os
    if _os.environ.get("PLAUSIBILITY_HOLD", "on").strip().lower() in ("off", "0", "false"):
        return events
    groups: dict = {}
    for e in events:
        if getattr(e, "event_type", "") != "on_hand":
            continue
        k = ((e.item.distributor or ""), (e.item.warehouse or ""),
             getattr(e, "count_date", "") or "")
        groups.setdefault(k, []).append(e)
    released = None
    drop = set()
    for (dist, wh, cd), grp in groups.items():
        cd_dt = _count_dt(cd)
        if cd_dt is None:
            continue
        compared = equal = 0
        newest_prev = None
        for e in grp:
            key = _find_local_key(inv, e.item)
            item = inv.get(key) if key else None
            if not item or item.get("last_count_qty") is None:
                continue
            prev_dt = _count_dt(item.get("last_count_at"))
            if prev_dt is None:
                continue
            if newest_prev is None or prev_dt > newest_prev:
                newest_prev = prev_dt
            try:
                prev_q, new_q = float(item["last_count_qty"]), float(e.item.quantity)
            except (TypeError, ValueError):
                continue
            if prev_q == 0 and new_q == 0:
                continue   # out of stock both weeks says nothing either way
            compared += 1
            if abs(prev_q - new_q) < 1e-9:
                equal += 1
        if compared < HOLD_MIN_SKUS or newest_prev is None:
            continue
        if equal <= compared * HOLD_EQUAL_FRACTION:
            continue
        if (cd_dt - newest_prev).total_seconds() < HOLD_MIN_GAP_DAYS * 86400:
            continue
        mids = sorted({getattr(e, "source_message_id", "") or "" for e in grp})
        if released is None:
            released = _held_report_releases()
        if any(m and m in released for m in mids):
            report.setdefault("warnings", []).append(
                f"{wh}: report dated {cd[:10]} repeats {equal} of {compared} "
                "quantities from the previous count; applied because it was "
                "released by an operator.")
            continue
        mid = next((m for m in mids if m), "?")
        msg = (f"{REPORT_HELD_TEXT}{wh} ({dist}): the report dated {cd[:10]} "
               f"repeats {equal} of {compared} on-hand quantities from the "
               f"count of {newest_prev.date().isoformat()} -- NOT applied "
               "(it looks like the previous report re-sent). If it is "
               "genuine, release it: POST /api/email/held-reports/release "
               f"{{\"message_id\": \"{mid}\"}}")
        report.setdefault("held_reports", []).append(
            {"distributor": dist, "warehouse": wh, "count_date": cd,
             "message_id": mid, "equal": equal, "compared": compared,
             "previous_count_at": newest_prev.isoformat()})
        report.setdefault("rejected", []).append(msg)
        _report_issue(report, f"report-held:{wh}:{mid}", msg)
        drop.update(id(e) for e in grp)
    if not drop:
        return events
    return [e for e in events if id(e) not in drop]


REPORT_HELD_TEXT = "report held: "


def _fallback_dedupe_key(evt, key: str) -> str:
    """Idempotency key for a plain restock / usage event with no source
    message id: a hash of its subject, date, SKU, quantity and kind. Without
    one, an id-less event (an ingest-events caller that omits the id) was
    added / subtracted again on every re-post. "" when the event carries
    neither a subject nor a date -- then nothing distinguishes two genuine
    identical movements, and it is applied as before."""
    import hashlib
    subject = (getattr(evt, "source_subject", "") or "").strip()
    when = (getattr(evt, "source_received_at", "") or ""
            or getattr(evt, "count_date", "") or "").strip()
    if not subject and not when:
        return ""
    try:
        qty = f"{float(evt.item.quantity or 0):.4f}"
    except (TypeError, ValueError):
        qty = str(evt.item.quantity)
    blob = "|".join((evt.event_type, key, subject, when, qty))
    return "auto:" + hashlib.sha1(blob.encode("utf-8")).hexdigest()[:20]


def _already_applied_from_message(usage: list, key: str, evt, now: str) -> bool:
    """Is there a live ledger row for this (source message, SKU, event type)
    from an EARLIER apply? Rows written in this same apply (timestamp == now)
    don't count -- one message may legitimately carry two lines for a SKU."""
    mid = getattr(evt, "source_message_id", "") or ""
    fallback = "" if mid else _fallback_dedupe_key(evt, key)
    if not mid and not fallback:
        return False       # nothing to key on (no id, subject or date)
    for row in usage:
        if row.get("item_key") != key:
            continue
        if mid and row.get("source_message_id") != mid:
            continue
        if not mid and row.get("dedupe_key") != fallback:
            continue
        if row.get("event_type") != evt.event_type:
            continue
        if row.get("timestamp") == now:
            continue
        if row.get("reversed") or row_superseded(row):
            continue
        return True
    return False


def _with_count_date_fallback(evt):
    """A count's date, falling back to the source email's received time.

    Several report parsers leave count_date empty on purpose (the Cheney xlsx
    path, see integrations/cheney_inventory_report) and rely on the email's
    send / received time instead. When count_date is empty and
    source_received_at is set, the event is returned as a copy carrying
    count_date = source_received_at; only an event with NEITHER is undated
    (and refused for on_hand). Non-count events are returned unchanged."""
    if getattr(evt, "event_type", "") not in ("on_hand", "usage_rate"):
        return evt
    if str(getattr(evt, "count_date", "") or "").strip():
        return evt
    rcv = str(getattr(evt, "source_received_at", "") or "").strip()
    if not rcv:
        return evt
    import copy as _copy
    import dataclasses as _dc
    if _dc.is_dataclass(evt) and not isinstance(evt, type):
        return _dc.replace(evt, count_date=rcv)
    out = _copy.copy(evt)
    try:
        out.count_date = rcv
    except AttributeError:
        return evt
    return out


def _without_rep_usage(evt):
    """A copy of ``evt`` whose item carries no weekly_usage (the caller's
    event objects are left untouched)."""
    try:
        return dataclasses.replace(
            evt, item=dataclasses.replace(evt.item, weekly_usage=None))
    except TypeError:          # not a dataclass (tests, ad-hoc callers)
        e2 = copy.copy(evt)
        e2.item = copy.copy(evt.item)
        e2.item.weekly_usage = None
        return e2


def _apply_email_event(evt, inv: dict, usage: list, now: str,
                       report: dict, dry_run: bool) -> None:
    """Apply a single EmailEvent to the inventory/usage log."""
    evt = _with_count_date_fallback(evt)
    key = _find_local_key(inv, evt.item)
    if key is None:
        report["unmatched"].append(
            evt.item.name or f"{evt.item.variety}@{evt.item.warehouse}"
        )
        return
    item = inv[key]
    # Count-usage warehouses (Houston): weekly_usage comes from our own
    # count history (integrations/count_usage.py), so the rep's typed figure
    # is kept for reference only and never overwrites it.
    if (evt.event_type in ("on_hand", "usage_rate")
            and getattr(evt.item, "weekly_usage", None) is not None):
        from integrations.count_usage import uses_count_usage
        if uses_count_usage(item):
            if not dry_run:
                item["rep_weekly_usage"] = round(float(evt.item.weekly_usage), 2)
                item["rep_usage_reported_at"] = getattr(evt, "count_date", "") or now
            if evt.event_type == "usage_rate":
                report["unchanged"] += 1
                return
            evt = _without_rep_usage(evt)
    if evt.event_type in ("on_hand", "restock", "usage"):
        evt, _unit_err = _event_in_case_units(evt, item)
        if _unit_err:
            report.setdefault("rejected", []).append(
                f"{item['name']}: {_unit_err} - refused "
                f"(source: {getattr(evt, 'source_message_id', '') or '?'})")
            _report_issue(
                report,
                f"unit-rejected:{key}:{getattr(evt, 'source_message_id', '') or '?'}",
                report["rejected"][-1], "error")
            return
    old_qty = item["quantity"]
    amount = evt.item.quantity
    po_num = getattr(evt, "po_number", "") or ""

    # PO-tagged restocks don't hit on-hand immediately. They're parked in
    # item["on_order"] with a lead-time ETA and promoted by the rollover
    # in inventory_tracker.load_inventory when ETA passes.
    if evt.event_type == "restock" and po_num:
        _apply_po_on_order(evt, item, key, now, report, dry_run)
        return

    # A count cannot be dated in the future. count_date comes from the report
    # (subject / workbook / the email's send time); one stamped ahead of now
    # would outrank every genuine count until the calendar caught up.
    if evt.event_type in ("on_hand", "usage_rate"):
        _cd_dt = _count_dt(getattr(evt, "count_date", "") or "")
        _now_dt = _count_dt(now)
        if _cd_dt is not None and _now_dt is not None \
                and _cd_dt > _now_dt + COUNT_DATE_MAX_AHEAD:
            report.setdefault("rejected", []).append(
                f"{item['name']}: {evt.event_type} dated "
                f"{getattr(evt, 'count_date', '')} is in the future - refused "
                f"(source: {getattr(evt, 'source_message_id', '') or '?'})"
            )
            _report_issue(
                report,
                f"onhand-rejected:{key}:{getattr(evt, 'source_message_id', '') or '?'}",
                report["rejected"][-1], "error")
            return

    if evt.event_type == "usage_rate":
        # A reported average weekly-usage refresh -- e.g. Cheney's case-
        # movement export converted to cases/week. Updates the variety's
        # weekly_usage reference ONLY: it does not touch cases on hand and
        # writes no movement entry to the usage ledger (usage here is
        # reported, not inferred from a count delta).
        new_wu = evt.item.weekly_usage
        old_wu = item.get("weekly_usage")
        wu_changed = (new_wu is not None
                      and abs(float(new_wu) - float(old_wu or 0)) >= 1e-9)
        if not dry_run:
            item["last_usage_report_at"] = getattr(evt, "count_date", "") or now
        if not wu_changed:
            report["unchanged"] += 1
            return
        report["changes"].append({
            "name": item["name"],
            "warehouse": item.get("warehouse", ""),
            "event_type": "usage_rate",
            "old_quantity": old_qty,
            "new_quantity": old_qty,
            "delta": 0,
            "old_weekly_usage": old_wu,
            "new_weekly_usage": round(float(new_wu), 2),
        })
        report["updated"] += 1
        if dry_run:
            return
        item["weekly_usage"] = round(float(new_wu), 2)
        item["updated"] = now
        item["last_synced"] = now
        item["last_synced_from"] = "Email Inbox"
        return

    if evt.event_type == "on_hand":
        # An undated count is refused (count_date AND source_received_at
        # empty; _with_count_date_fallback already used the received time
        # when there was one). The count date anchors everything
        # below: without it last_count_at was stamped with the ingest time
        # and _receipts_after_count / _movement_after_count saw no date, so
        # the figure overwrote on-hand and silently erased every delivery and
        # movement since the count was really taken. Every ingest path dates
        # its counts (report date, workbook, email sent time); one that does
        # not is a parser gap to fix, not a count to trust.
        if not str(getattr(evt, "count_date", "") or "").strip():
            report.setdefault("rejected", []).append(
                f"{item['name']}: on_hand {amount!r} has no count date or "
                f"received time - "
                f"refused, the previous count stands "
                f"(source: {getattr(evt, 'source_message_id', '') or '?'})"
            )
            _report_issue(
                report,
                f"onhand-undated:{key}:{getattr(evt, 'source_message_id', '') or '?'}",
                report["rejected"][-1], "error")
            return
        # Bounds first (they also catch NaN / infinity, which the mfg-code
        # check below cannot round).
        _why = _onhand_bound_violation(amount, item)
        if _why:
            report.setdefault("rejected", []).append(
                f"{item['name']}: on_hand {amount!r} {_why} - refused, the "
                f"previous count stands "
                f"(source: {getattr(evt, 'source_message_id', '') or '?'})"
            )
            _report_issue(
                report,
                f"onhand-rejected:{key}:{getattr(evt, 'source_message_id', '') or '?'}",
                report["rejected"][-1], "error")
            return
        # Refuse an on-hand figure that is exactly an H&H mfg code -- always a
        # column-mapping fault upstream, never a real count. Rejected loudly so
        # the bad row surfaces instead of landing silently.
        if _is_mfg_code_quantity(amount):
            report.setdefault("rejected", []).append(
                f"{item['name']}: on_hand {amount!r} equals H&H mfg code "
                f"{int(float(amount))} ({_MFG_CODES.get(str(int(float(amount))), '?')}) "
                f"- parser column fault, refused "
                f"(source: {getattr(evt, 'source_message_id', '') or '?'})"
            )
            _report_issue(
                report,
                f"onhand-rejected:{key}:{getattr(evt, 'source_message_id', '') or '?'}",
                report["rejected"][-1], "error")
            return
        # Never let an OLDER or LESS TRUSTWORTHY report overwrite a good count.
        # Ordering, in precedence:
        #   1. count_date -- compared in FULL, not truncated to the calendar
        #      day, so several reports landing on one day still order correctly.
        #   2. source rank -- same count_date, lower-trust source loses. This is
        #      what stops an OCR'd screenshot clobbering a cell-grid read of the
        #      very same workbook (both are stamped with its period-end date).
        #   3. source_received_at -- same date and same rank, later email wins.
        # Each step only engages when both sides are known, so first-ever counts
        # and pre-field rows still land.
        _evt_cd = getattr(evt, "count_date", "") or ""
        _cur_cd = item.get("last_count_at") or ""
        _evt_rank = _onhand_source_rank(
            getattr(evt, "parser_source", ""),
            getattr(evt, "source_message_id", ""), report.get("source", ""))
        _cur_rank = item.get("last_count_rank")
        _evt_rcv = getattr(evt, "source_received_at", "") or ""
        _cur_rcv = item.get("last_count_received_at") or ""
        # Dates are compared as instants, not strings: "…T12:51:00-04:00",
        # "…T16:51:00Z" and "…T16:51:00+00:00" are one moment but three
        # different strings, and a string compare ordered them by spelling.
        # (Falls back to the string compare when a stamp will not parse.)
        _cd_cmp = _stamp_cmp(_evt_cd, _cur_cd)
        _rcv_cmp = _stamp_cmp(_evt_rcv, _cur_rcv)
        _same_cd = bool(_evt_cd) and _cd_cmp == 0
        if _evt_cd and _cur_cd:
            if _cd_cmp < 0:
                report["unchanged"] += 1
                return
            if _same_cd:
                if _cur_rank is not None and _evt_rank < int(_cur_rank):
                    report.setdefault("stale_skipped", []).append(
                        f"{item['name']}: on_hand from a lower-trust source "
                        f"(rank {_evt_rank} < {int(_cur_rank)}) for the same "
                        f"count_date {_evt_cd} - skipped"
                    )
                    report["unchanged"] += 1
                    return
                if ((_cur_rank is None or _evt_rank == int(_cur_rank))
                        and _evt_rcv and _cur_rcv and _rcv_cmp < 0):
                    report["unchanged"] += 1
                    return
        # What the distributor's report says is ON ORDER for this SKU. Kept
        # for the read-only cross-check (integrations/ingest_health); it is
        # never added to on-hand or to on_order.
        _roo = getattr(evt, "reported_on_order", None)
        if _roo is not None and not dry_run:
            try:
                item["reported_on_order"] = {
                    "qty": float(_roo), "at": _evt_cd or now,
                    "source": getattr(evt, "source_message_id", "") or ""}
            except (TypeError, ValueError):
                pass
        # An inventory worksheet carries both the on-hand count and the rep's
        # average weekly usage. Treat the event as a no-op only when NEITHER
        # changed, so a weekly-usage refresh still lands even if cases on hand
        # happen to match.
        new_wu = evt.item.weekly_usage
        old_wu = item.get("weekly_usage")
        wu_changed = (new_wu is not None
                      and abs(float(new_wu) - float(old_wu or 0)) >= 1e-9)
        # The very same count document, read again (the 6-hourly scan re-reads
        # everything in its lookback window): same date, same trust rank, same
        # email, same figure. Nothing about on-hand can change -- only a
        # weekly-usage refresh may still land. Decided BEFORE the arithmetic
        # below so a replay can never drift the quantity.
        _cur_qty_at_count = item.get("last_count_qty")
        _is_replay = (
            _evt_cd and _same_cd
            and (_cur_rank is None or _evt_rank == int(_cur_rank))
            and (not _evt_rcv or not _cur_rcv or _rcv_cmp == 0)
            and _cur_qty_at_count is not None
            and abs(float(_cur_qty_at_count) - amount) < 1e-9
        )
        if _is_replay:
            if wu_changed and not dry_run:
                item["weekly_usage"] = round(float(new_wu), 2)
                item["last_usage_report_at"] = getattr(evt, "count_date", "") or now
                item["updated"] = now
                report["changes"].append({
                    "name": item["name"],
                    "warehouse": item.get("warehouse", ""),
                    "event_type": "weekly_usage",
                    "old_quantity": old_qty, "new_quantity": old_qty,
                    "delta": 0,
                    "old_weekly_usage": old_wu,
                    "new_weekly_usage": round(float(new_wu), 2),
                })
                report["updated"] += 1
            else:
                report["unchanged"] += 1
            return
        # The count is authoritative only up to its own count_date. Add back any
        # PO receipt that arrived AFTER it, so re-reading an older report can't
        # erase a delivery, and take off the forecast burn / manual movements
        # dated after it, so they are not reset either. Derived from the
        # reported count plus recorded ledger rows, so re-applying the same
        # report lands on the same number.
        _receipts = _receipts_after_count(usage, key, _evt_cd,
                                          warehouse=item.get("warehouse") or "")
        _moved = _movement_after_count(usage, key, _evt_cd,
                                       warehouse=item.get("warehouse") or "")
        _target_qty = amount + _receipts - _moved
        qty_changed = abs(_target_qty - old_qty) >= 1e-9
        # Record that a fresh count was received for this warehouse today,
        # even when the numbers match last week's. Drives the per-warehouse
        # freshness indicator on the Inventory page.
        if not dry_run:
            # Record the count's true "as of" date (the report email's sent
            # date), not the scan/ingest time, so per-warehouse freshness and
            # the email chasers measure the real gap since the last count.
            item["last_count_at"] = getattr(evt, "count_date", "") or now
            # Remember HOW this count arrived, so a later same-dated write from
            # a weaker source can be rejected rather than silently winning.
            item["last_count_rank"] = _evt_rank
            item["last_count_received_at"] = _evt_rcv
            item["last_count_qty"] = amount
            # Count check (integrations/stock_insights.py): what we projected
            # for this count's date -- on-hand now, less receipts after it, plus
            # the burn / moves after it. Stamped once per NEW count; a same-date
            # correction keeps the original projection.
            if _evt_cd and _cur_cd and not _same_cd:
                item["count_check"] = {
                    "count_at": _evt_cd,
                    "projected": round(old_qty - _receipts + _moved, 2),
                    "prev_count_at": _cur_cd,
                    "prev_counted": _cur_qty_at_count,
                    "weekly_usage_before": old_wu,
                }
        if not qty_changed and not wu_changed:
            report["unchanged"] += 1
            return
        new_qty = _target_qty
        delta_usage = round(old_qty - new_qty, 2)  # positive = consumed
        note = f"Email on-hand sync (subject: {evt.source_subject[:60]})"
        if _receipts:
            note += f" +{_receipts:g} cs received after {_evt_cd}"
            report.setdefault("receipts_preserved", []).append(
                f"{item['name']}: reported {amount:g} cs as of {_evt_cd}, "
                f"+{_receipts:g} cs arrived after that date -> {new_qty:g} cs"
            )
        if abs(_moved) >= 1e-9:
            note += f" -{_moved:g} cs used since {_evt_cd}"
    elif evt.event_type in ("restock", "usage"):
        # A plain (non-PO) restock / usage line has no revision logic to make
        # it idempotent, and the scan re-reads its 14-day window four times a
        # day: without a key the same CSV or "# event:" mail was added or
        # subtracted again on every scan. The source message id is the key --
        # one message moves a SKU once per event type.
        if _already_applied_from_message(usage, key, evt, now):
            report.setdefault("replays_skipped", []).append(
                f"{item['name']}: {evt.event_type} {amount:g} from message "
                f"{getattr(evt, 'source_message_id', '')} was already applied "
                "- skipped")
            report["unchanged"] += 1
            return
        if evt.event_type == "restock":
            new_qty = old_qty + amount
            delta_usage = -round(amount, 2)  # negative = restock in the log
            note = f"Email restock (subject: {evt.source_subject[:60]})"
        else:
            new_qty = max(0.0, old_qty - amount)
            # What actually left on-hand: the clamp at 0 means a 30 cs usage
            # against 12 on hand moves 12, and the ledger must say 12.
            delta_usage = round(old_qty - new_qty, 2)  # positive = consumed
            note = f"Email usage report (subject: {evt.source_subject[:60]})"
    else:
        return

    change = {
        "name": item["name"],
        "warehouse": item.get("warehouse", ""),
        "event_type": evt.event_type,
        "old_quantity": old_qty,
        "new_quantity": new_qty,
        "delta": round(new_qty - old_qty, 2),
        "subject": (evt.source_subject or "")[:80],
    }
    # Surface a weekly-usage refresh (inventory worksheets carry it) so the
    # report shows it even when cases-on-hand didn't move.
    if evt.event_type == "on_hand" and evt.item.weekly_usage is not None:
        change["old_weekly_usage"] = item.get("weekly_usage")
        change["new_weekly_usage"] = round(float(evt.item.weekly_usage), 2)
    report["changes"].append(change)
    report["updated"] += 1

    if dry_run:
        return

    item["quantity"] = new_qty
    item["updated"] = now
    item["last_synced"] = now
    item["last_synced_from"] = "Email Inbox"
    # On-hand worksheets also refresh the variety's average weekly usage.
    if evt.event_type == "on_hand" and evt.item.weekly_usage is not None:
        item["weekly_usage"] = round(float(evt.item.weekly_usage), 2)
        # The worksheet's usage figure is as of this count -- stamp it, so
        # a later worksheet that silently loses its usage column shows as
        # OLD usage instead of hiding behind a fresh count.
        item["last_usage_report_at"] = getattr(evt, "count_date", "") or now
    entry = {
        "item_key": key,
        "item_name": item["name"],
        "amount": delta_usage,
        "unit": item["unit"],
        "note": note,
        "timestamp": now,
    }
    # Which message and which kind of event wrote this row: the idempotency
    # key for plain restock / usage events (_already_applied_from_message),
    # and an audit trail for counts.
    _src_mid = getattr(evt, "source_message_id", "") or ""
    if _src_mid:
        entry["source_message_id"] = _src_mid
        entry["event_type"] = evt.event_type
    elif evt.event_type in ("restock", "usage") and not po_num:
        _fk = _fallback_dedupe_key(evt, key)
        if _fk:
            entry["dedupe_key"] = _fk
            entry["event_type"] = evt.event_type
    # Tag with PO number/revision so a later revision of the same PO can
    # locate and reverse this entry (see _reverse_po_entries).
    po_num = getattr(evt, "po_number", "")
    if po_num:
        entry["po_number"] = po_num
        entry["po_revision"] = getattr(evt, "po_revision", "") or ""
        entry["source_received_at"] = getattr(evt, "source_received_at", "") or ""
        entry["source_sender"] = getattr(evt, "source_sender", "") or ""
    usage.append(entry)


# Chefs Warehouse record fields set by the operator / ship-date paths that a
# re-ingest of the same PO must keep alongside ship_date and arrival_date.
_CW_CARRIED_ARRIVAL_FIELDS = ("arrival_source", "transit_days", "transit_basis")


# Under data_lock: load -> merge -> save of chefs_warehouse_pos.json must not
# interleave with the CW ship-date / cancel endpoints (which hold the lock).
@with_data_lock
def _apply_cw_pos(cw_pos: list,
                  dry_run: bool = False,
                  source: str = "Email Inbox") -> dict:
    """Apply a list of parsed Chefs Warehouse PO records.

    CW POs live in their own file (data/chefs_warehouse_pos.json) and
    never touch inventory.json. This function:
      - Normalizes each record (ordered_at, eta, ingested_at fields)
      - Replaces any prior record with the same po_number (idempotent)
      - Drops records whose PO# is in the canceled-POs list
      - Returns a per-PO change summary

    Returns a dict with the same shape as _apply_events for symmetry,
    but the counters refer to CW PO records rather than EmailEvents.
    """
    from inventory_tracker import load_canceled_pos

    report = {
        "distributor": "Chefs Warehouse",
        "source": source,
        "status": "ok",
        "fetched": len(cw_pos),
        "added": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped_canceled": 0,
        "skipped_invalid":  0,
        "changes": [],
        "error": None,
    }

    if not cw_pos:
        return report

    try:
        existing = load_chefs_warehouse_pos()
    except Exception as exc:  # noqa: BLE001
        report["status"] = "error"
        report["error"]  = f"load_chefs_warehouse_pos failed: {exc}"
        return report

    by_po = {str(r.get("po_number") or "").strip(): r
             for r in existing if r.get("po_number")}

    try:
        canceled = load_canceled_pos()
    except Exception:
        canceled = {}

    # Same normalised match every other canceled-PO check uses (an exact
    # string compare let "HHB-1226111" / " 1226111." back in).
    from core.util import _norm_po_key
    canceled_keys = {_norm_po_key(k) for k in (canceled or {})}
    from integrations.po_revision import is_newer as _doc_is_newer
    from integrations.chefs_warehouse_po_parser import record_integrity_errors

    lead_days = _po_lead_days()
    now_iso = datetime.now().isoformat()
    report.setdefault("skipped_stale", 0)
    report.setdefault("needs_review", [])

    def _parse_cw_date(s: str):
        """Accept MM-DD-YYYY or YYYY-MM-DD."""
        s = (s or "").strip()
        if not s:
            return None
        try:
            return datetime.strptime(s, "%m-%d-%Y")
        except ValueError:
            try:
                return datetime.fromisoformat(s)
            except ValueError:
                return None

    for record in cw_pos:
        po_num = str(record.get("po_number") or "").strip()
        if not po_num:
            report["skipped_invalid"] += 1
            continue
        if _norm_po_key(po_num) in canceled_keys:
            report["skipped_canceled"] += 1
            continue

        # Derive ordered_at from the PO date. ordered_at falls back to
        # today if the parser didn't pick up an order_date.
        order_dt = _parse_cw_date(record.get("order_date"))
        ordered_at = (order_dt or datetime.now()).isoformat()
        # Auto-ETA rule (2026-05-27): CW POs do NOT get an automatic ETA,
        # neither from the printed delivery date nor from a 30-day fallback.
        # They stay pending until an operator types a ship_date, which sets
        # arrival_date = ship_date + 7 days. The printed delivery_date is
        # still preserved on the record (via {**record}) for reference.
        eta = ""

        existing_rec = by_po.get(po_num)
        # Document ordering. Graph lists the mailbox newest first and every
        # record used to overwrite the one before it, so the OLDEST copy of a
        # re-sent PO in the scan window won every scan. A stored copy that is
        # strictly newer than the incoming one is kept; a stored record with
        # no stamp (everything saved before 2026-11) counts as oldest, and
        # two undated copies keep the old last-writer-wins behaviour.
        if existing_rec is not None and existing_rec.get("source_received_at"):
            from integrations.po_revision import parse_dt as _pdt
            _ex_at = _pdt(existing_rec.get("source_received_at"))
            _in_at = _pdt(record.get("source_received_at") or "")
            _same_doc = _ex_at is not None and _ex_at == _in_at
            if not _same_doc and not _doc_is_newer(
                    record.get("po_revision"),
                    record.get("source_received_at") or "",
                    existing_rec.get("po_revision"),
                    existing_rec.get("source_received_at") or "",
                    record.get("source_sender") or "",
                    existing_rec.get("source_sender") or ""):
                report["skipped_stale"] += 1
                report["unchanged"] += 1
                continue
        # Preserve operator-set fields on re-ingest: ship_date,
        # arrival_date with where it came from (arrival_source, transit_days,
        # transit_basis), and the ingested_at of the first booking. Dropping
        # arrival_source made a ship + transit ESTIMATE read as a legacy
        # record, which the CW gate lets flip to arrived on the date alone.
        ship_date    = ""
        arrival_date = ""
        first_ingest = now_iso
        carried: dict = {}
        if existing_rec:
            ship_date    = existing_rec.get("ship_date") or ""
            arrival_date = existing_rec.get("arrival_date") or ""
            first_ingest = existing_rec.get("ingested_at") or now_iso
            for _k in _CW_CARRIED_ARRIVAL_FIELDS:
                if _k in existing_rec:
                    carried[_k] = existing_rec[_k]

        # DC tag from the PDF's Ship To, never the buyer-typed subject tag
        # (PO 1226111: Opa Locka ship-to, subject "MD").
        from integrations.chefs_warehouse_po_parser import cw_dc_code
        normalized = {
            **record,
            "dc_code":      cw_dc_code(record.get("ship_to_id") or "",
                                       record.get("warehouse") or "",
                                       fallback=record.get("dc_code") or ""),
            "po_number":    po_num,
            "distributor":  record.get("distributor") or "Chefs Warehouse",
            "ordered_at":   ordered_at,
            "eta":          eta,
            "ship_date":    ship_date,
            "arrival_date": arrival_date,
            **carried,
            "ingested_at":  first_ingest,
            "last_synced":  now_iso,
            "last_synced_from": source,
        }
        # Lines that don't add up to the PDF's Total USD, a line with no
        # quantity, a non-H&H item: keep the record (it is what was read) but
        # say so, instead of quietly booking short.
        _review = record_integrity_errors(normalized)
        normalized["needs_review"] = bool(_review)
        normalized["integrity_errors"] = _review
        if _review:
            report["needs_review"].append(f"PO {po_num}: " + "; ".join(_review))
            if not dry_run:
                from integrations.po_health import flag_cw_review
                flag_cw_review(po_num, _review)

        if existing_rec is None:
            report["added"] += 1
            change_kind = "added"
        else:
            same = (
                round(float(existing_rec.get("total_cs") or 0), 2)
                    == round(float(normalized.get("total_cs") or 0), 2)
                and len(existing_rec.get("lines") or [])
                    == len(normalized.get("lines") or [])
            )
            if same:
                report["unchanged"] += 1
                change_kind = "unchanged"
            else:
                report["updated"] += 1
                change_kind = "updated"

        report["changes"].append({
            "po_number":   po_num,
            "warehouse":   normalized.get("warehouse", ""),
            "dc_code":     normalized.get("dc_code", ""),
            "total_cs":    normalized.get("total_cs"),
            "total_usd":   normalized.get("total_usd"),
            "event_type":  f"cw_po_{change_kind}",
            "ordered_at":  ordered_at,
            "eta":         eta,
        })

        by_po[po_num] = normalized

    if not dry_run:
        try:
            save_chefs_warehouse_pos(list(by_po.values()))
        except Exception as exc:  # noqa: BLE001
            report["status"] = "error"
            report["error"]  = f"save_chefs_warehouse_pos failed: {exc}"

    return report


# Under data_lock, load through save. The scan / ingest-events / Cheney-CSV
# routes only held _ingest_lock (which serialises ingests against EACH OTHER),
# so the 05:05 forecast burn, an operator's ship date / Adjust / Reopen, a
# delivery confirmation or a GET-triggered rollover landing mid-apply was
# overwritten by this function's stale snapshot -- e.g. the burn's ledger rows
# survived but its on-hand decrement vanished, and the burn never re-ran
# because its rows existed. Callers do the Graph fetch BEFORE calling this, so
# the lock is never held across network I/O. Lock order is always
# _ingest_lock -> data_lock (and _ingest_lock never blocks).
@with_data_lock
def _apply_events(events: list,
                  messages_seen: int = 0,
                  messages_parsed: int = 0,
                  errors: list | None = None,
                  dry_run: bool = False,
                  source: str = "Email Inbox") -> dict:
    """Apply a list of already-parsed EmailEvent objects to inventory.

    This is the "second half" of scan_email() -- it handles PO revision
    replace / supersede, on_order tracking, and writing to usage+inventory.
    Callers that parse email themselves (e.g. a Cowork routine running the
    M365 fetch outside the web service) can POST events to
    /api/email/ingest-events, which invokes this helper. No mailbox access
    is performed here.
    """
    errors = list(errors or [])
    # Undated counts take the source email's received time as their date
    # (so ordering, hold checks and the refusal below all see the same date).
    events = [_with_count_date_fallback(e) for e in (events or [])]
    # Log raw error detail server-side only; never let it reach the HTTP
    # response (CodeQL py/stack-trace-exposure — sanitize at the source so
    # every _apply_events caller's report is exception-text-free).
    if errors:
        import sys as _sys
        print('[apply_events] ' + str(len(errors)) + ' parse error(s): '
              + '; '.join(str(e) for e in errors[:10]), file=_sys.stderr)
    report = {
        "distributor": "Email Inbox",
        "source": source,
        "status": "ok",
        "fetched": len(events),
        "updated": 0,
        "unchanged": 0,
        "unmatched": [],
        "changes": [],
        "error": (str(len(errors)) + " parse error(s) (see server log)") if errors else None,
        "messages_seen": messages_seen,
        "messages_parsed": messages_parsed,
        "by_event_type": {"on_hand": 0, "restock": 0, "usage": 0},
    }

    inv = load_inventory()
    usage = load_usage()
    now = datetime.now().isoformat()

    # Count event types up front so the by-type totals reflect everything
    # the scanner produced, even if a later revision ends up skipped.
    for evt in events:
        report["by_event_type"][evt.event_type] = \
            report["by_event_type"].get(evt.event_type, 0) + 1

    # Split events into PO-tagged groups (subject to revision semantics) and
    # untagged events (applied as before). All events from a single parsed
    # PO share the same po_number and po_revision, so grouping is safe.
    po_groups: dict[str, list] = {}
    non_po_events: list = []
    for evt in events:
        po_num = getattr(evt, "po_number", "")
        if po_num:
            po_groups.setdefault(po_num, []).append(evt)
        else:
            non_po_events.append(evt)

    report["po_revisions_skipped"] = []
    report["po_revisions_superseded"] = []

    # A PO an operator retired with /api/admin/remove-po must stay retired
    # however its email reaches us. The filter lived only on
    # /api/email/ingest-events; the server-side scan ("Scan now", the 6-hour
    # cron) and the Cheney CSV ingest call this function directly and
    # re-booked every canceled PO within hours ("gained" every SKU, since
    # nothing was booked).
    try:
        from inventory_tracker import load_canceled_pos
        _canceled = {_norm_po_key(k) for k in (load_canceled_pos() or {})}
    except Exception:  # noqa: BLE001 -- a missing side table is not an error
        _canceled = set()
    if _canceled:
        for _po in [p for p in po_groups if _norm_po_key(p) in _canceled]:
            report.setdefault("canceled_skipped", []).append(
                f"PO {_po}: on the canceled list - skipped "
                f"{len(po_groups[_po])} event(s)."
            )
            del po_groups[_po]

    for po_num, grp in po_groups.items():
        # Collapse duplicate lines that arrived in the same scan. The
        # scanner pulls from multiple mailboxes (JD@ and info@), and the
        # same PO email is often delivered to both — and the same PO PDF
        # often gets re-attached on a reply or forward (e.g., a "RE:
        # Weekly Bagel Inventory & Usage Report" thread that quoted the
        # original USF confirmation). When two messages parse to the same
        # SKU with the SAME qty, dropping the dupe is obvious. When they
        # parse to the same SKU with DIFFERENT qty (because one email
        # carried a stale or earlier version of the PDF), the previous
        # rule kept BOTH — and the SKU got double-counted (e.g., PO
        # 6454635G shipped 16 cs of Onion but stored as 8 + 16 = 24,
        # inflating the PO total from 448 to 456 cs). Fix: collapse to
        # one event per (variety, warehouse, distributor).
        #
        # FIRST narrow to the NEWEST document for this PO. Two different
        # copies of a PO routinely land in the same scan batch (Greene's
        # 305202B2 REPRINT at 15:57 and Foley's rev 0000003 at 19:05), and
        # picking max-qty across them is wrong whenever an amendment REDUCES
        # a line -- Foley cut Plain from 176 to 168, so max kept the stale
        # 176 and Houston booked 1128 cs against a 1120 cs PO. The revision
        # ordering below never got a chance to run, because both copies were
        # merged into one group first.
        #
        # Once narrowed to a single document, max-qty dedup is safe: what
        # remains is the same PDF delivered to both JD@ and info@, or
        # re-attached on a reply, so the qtys agree.
        #
        # This relies on the PO parsers emitting ONE event per SKU per
        # document. A Cheney PO can list the same variety on two lines
        # (Ocala 054511767347: Poppy 8 + 8, Everything 48 + 24, ... 224 cs),
        # and at this point two 8 cs Poppy events are indistinguishable from
        # the same line read twice -- so `_cheney_po_to_events` /
        # `_usfoods_po_to_events` sum split lines first, where the line
        # position still tells them apart. Max-per-SKU here booked that PO
        # at 152 cs before that.
        # Sender guard, batch-wide. `is_newer` only protects a vendor copy
        # from being OUTRANKED by an internal forward; it says nothing when
        # the forward is picked first and the vendor copy is older by date,
        # so a forward (jd@ re-sending the 176 cs REPRINT at 20:00) and
        # Foley's 19:05 correction (168 cs) both survived to the max-qty
        # collapse below and 176 won. A forward never carries information
        # the vendor's own copy lacks: when the batch has any vendor-sent
        # copy of this PO, drop the internal ones before choosing.
        _vendor_copy = any(
            _po_sender_addr(getattr(_e, "source_sender", "") or "")
            and not _po_sender_is_internal(getattr(_e, "source_sender", "") or "")
            for _e in grp)
        if _vendor_copy:
            _internal = [_e for _e in grp
                         if _po_sender_is_internal(getattr(_e, "source_sender", "") or "")]
            if _internal:
                grp = [_e for _e in grp if _e not in _internal]
                report.setdefault("dedup_dropped", []).append(
                    f"PO {po_num}: dropped {len(_internal)} line(s) from an "
                    f"internal forward; the distributor's own copy is in the "
                    f"same batch.")

        newest_rev, newest_received, newest_sender = None, "", ""
        _seen_doc = False
        for _evt in grp:
            _r = getattr(_evt, "po_revision", "") or ""
            _rc = getattr(_evt, "source_received_at", "") or ""
            _sd = getattr(_evt, "source_sender", "") or ""
            if not _seen_doc or _po_doc_is_newer(_r, _rc, newest_rev,
                                                 newest_received,
                                                 _sd, newest_sender):
                newest_rev, newest_received, newest_sender = _r, _rc, _sd
                _seen_doc = True
        _older = [
            _evt for _evt in grp
            if _po_doc_is_newer(newest_rev, newest_received,
                                getattr(_evt, "po_revision", "") or "",
                                getattr(_evt, "source_received_at", "") or "",
                                newest_sender,
                                getattr(_evt, "source_sender", "") or "")
        ]
        if _older:
            grp = [_evt for _evt in grp if _evt not in _older]
            report.setdefault("dedup_dropped", []).append(
                f"PO {po_num}: dropped {len(_older)} line(s) from an older "
                f"copy in the same batch (kept rev "
                f"{newest_rev or '(none)'} @ {newest_received or 'no date'})."
            )

        best: dict[tuple, object] = {}
        for _evt in grp:
            sku_key = (
                (_evt.item.variety or "").strip().lower(),
                (_evt.item.warehouse or "").strip().lower(),
                (_evt.item.distributor or "").strip().lower(),
            )
            cur = best.get(sku_key)
            if cur is None or float(_evt.item.quantity or 0) > float(
                cur.item.quantity or 0
            ):
                best[sku_key] = _evt
        deduped_grp = list(best.values())
        if len(deduped_grp) < len(grp):
            report.setdefault("dedup_dropped", []).append(
                f"PO {po_num}: collapsed {len(grp) - len(deduped_grp)} "
                f"duplicate line(s) within the scan batch "
                f"(kept max qty per SKU)."
            )
        grp = deduped_grp

        # All events in a group share the same revision; take it from the
        # first one. Fall back to "" if the parser didn't set it.
        new_rev = getattr(grp[0], "po_revision", "") or ""
        new_received = getattr(grp[0], "source_received_at", "") or ""
        new_sender = getattr(grp[0], "source_sender", "") or ""
        (_existing_rev_num, active_idx, active_rev, active_received,
         active_sender) = _highest_applied_rev(usage, po_num)
        # Ordering is by the source email's received time. USF amends a PO
        # without bumping the number (re-sending it "REVISED"/"REPRINT") and
        # sometimes re-numbers DOWNWARD -- Foley's corrected 505876B2 came back
        # as rev 0000003 on top of rev 0000006 -- so the token can't decide.
        # The only guard is the sender: a copy forwarded from our own domain
        # never outranks one the distributor sent. See integrations/po_revision.
        incoming_is_newer = _po_doc_is_newer(
            new_rev, new_received, active_rev, active_received,
            new_sender, active_sender)

        # Legacy bridge. Rollover rows written before 2026-10-08 carry no
        # source_received_at, and "a dated document supersedes an undated
        # row" would reverse every recently-arrived PO the moment its email
        # is re-read (Chicago 5903413Y: -672 cs, re-booked pending for three
        # weeks under the received-date ETA floor). For an undated booking,
        # the same revision token with the SAME lines and quantities is the
        # same document: treat it as a replay and stamp the identity onto
        # the rows so the next read is an ordinary one.
        if active_idx and not active_received and incoming_is_newer \
                and (new_rev or "") == (active_rev or "") \
                and _legacy_same_document(grp, usage, active_idx, inv):
            incoming_is_newer = False
            if not dry_run:
                for _i in active_idx:
                    _row = usage[_i]
                    _row.setdefault("source_received_at", new_received)
                    _row.setdefault("source_sender", new_sender)
                    if not _row.get("warehouse"):
                        _row["warehouse"] = (inv.get(_row.get("item_key") or "", {}) or {}).get("warehouse", "")
            report.setdefault("legacy_identity_stamped", []).append(
                f"PO {po_num}: {len(active_idx)} booked row(s) predate the "
                f"document-identity fields; content matches the incoming copy, "
                f"treated as a replay and stamped {new_received or '(undated)'}.")

        # The "identical document" skips below assume same document => same
        # result. That stops being true the moment the parser learns a code it
        # used to skip: `_usfoods_po_to_events` drops any line whose variety is
        # unresolved, so re-reading the SAME PDF with a wider hh_mfg_codes map
        # legitimately yields MORE lines. That is how every DC's pumpernickel
        # (mfg 1154) stayed invisible after the code was added -- each PO was
        # waved through as a duplicate of the truncated version already booked.
        # If the incoming parse carries a SKU we have nothing booked for,
        # re-apply rather than skip; the qty-per-SKU replace makes it safe.
        # A pending-only PO has no usage row, so also compare against the
        # newest pending on_order doc for this PO.
        pend_rev, pend_received, pend_sender = _newest_pending_doc(inv, po_num)

        gained = _skus_in_group(grp) - _booked_skus_for_po(inv, usage, po_num)
        # ...but NOT for a document the sender guard already outranks. A stale
        # copy forwarded from our own domain "gains" every line the vendor's
        # correction removed, which would let the forward undo the correction.
        # An internal forward can never re-open a PO.
        _stored_sender = pend_sender if pend_rev is not None else active_sender
        if gained and _po_sender_is_internal(new_sender) and _stored_sender \
                and not _po_sender_is_internal(_stored_sender):
            gained = set()
        # ...and NOT for an OLDER document. A superseded copy "gains" every
        # line the newer revision removed (505876B2: rev 0000006 @17:03 had
        # WW Everything, Foley's rev 0000003 @18:20 dropped it); treating that
        # as a parser gain bypassed the not-newer skip, dropped the newer
        # pending rows and re-booked the stale document. A parser gain is a
        # re-read of the SAME document (or a newer one, which supersedes
        # anyway).
        if gained:
            _stored_rev = pend_rev if pend_rev is not None else active_rev
            _stored_received = (pend_received if pend_rev is not None
                                else active_received)
            if not _gain_allowed(new_rev, new_received, new_sender,
                                 _stored_rev, _stored_received, _stored_sender):
                report.setdefault("reparse_gain_refused", []).append(
                    f"PO {po_num} rev {new_rev or '(none)'} "
                    f"({new_received or 'no date'}): carries "
                    f"{len(gained)} line(s) not booked, but it is an older "
                    f"copy than the booked rev {_stored_rev or '(none)'} "
                    f"({_stored_received or 'no date'}) - not re-applied.")
                gained = set()
        if gained:
            report.setdefault("reparse_gained_skus", []).append(
                f"PO {po_num}: re-applied, parse now resolves "
                f"{len(gained)} SKU(s) it previously dropped "
                f"({', '.join(sorted(v for v, _w in gained))})."
            )

        if pend_rev is not None and not gained and not _po_doc_is_newer(
                new_rev, new_received, pend_rev, pend_received,
                new_sender, pend_sender):
            report["po_revisions_skipped"].append(
                f"PO {po_num} rev {new_rev or '(none)'} "
                f"({new_received or 'no date'}): not newer than pending rev "
                f"{pend_rev or '(none)'} ({pend_received or 'no date'}) - "
                f"skipped {len(grp)} event(s)."
            )
            continue

        if active_idx and not incoming_is_newer and not gained:
            # Idempotent skip: we've already booked this PO at the same-or-
            # higher revision. Guard is `active_idx`, not `existing_rev_int`,
            # so POs that don't expose a revision (e.g. Cheney) — which parse
            # to rev_int 0 — still skip correctly on replay.
            report["po_revisions_skipped"].append(
                f"PO {po_num} rev {new_rev or '(none)'} "
                f"({new_received or 'no date'}): not newer than applied rev "
                f"{active_rev or '(none)'} ({active_received or 'no date'}) - "
                f"skipped {len(grp)} event(s)."
            )
            continue

        # The copy reads as NEWER than the booking (otherwise it was skipped
        # just above) -- but if it has the same lines and quantities as what
        # is already booked (pending or arrived), it is the same document,
        # whatever its timestamp says.
        # Two copies of one email carry different stamps depending on who
        # read them -- the MIME Date header vs Graph receivedDateTime, JD@
        # vs info@ -- and before 2026-10-08 two ingest paths stamped them
        # differently. Ordering by stamp then read the other path's booking
        # as an older document and reversed + re-booked it: operator ship
        # dates lost, an arrived PO sent back to pending.
        # Bounded to stamps within _SAME_DOC_WINDOW of each other: USF re-cuts
        # an unshipped PO under the same number and content WEEKS later
        # (Houston 393072B2, 08/10 -> 09/28), and that re-issue must still
        # re-open an "arrived" booking.
        _booked_received = pend_received if pend_rev is not None else active_received
        if not gained and (pend_rev is not None or active_idx) \
                and _same_send_window(new_received, _booked_received):
            _booked = _booked_content_for_po(inv, usage, po_num)
            if _booked and _same_content(_group_content(grp), _booked):
                report.setdefault("po_identical_skipped", []).append(
                    f"PO {po_num} rev {new_rev or '(none)'} "
                    f"({new_received or 'no date'}): same lines and "
                    f"quantities as the booked copy - skipped {len(grp)} "
                    f"event(s).")
                continue

        _absorbed_before = len(report.get("reversals_absorbed") or [])

        # A parser gain on a PO that has ALREADY ARRIVED (rollover rows live,
        # nothing pending, incoming copy not newer): book ONLY the gained
        # lines. Re-booking the whole document used to put every line back
        # on order next to its live rollover rows -- a second delivery on the
        # next rollover. The gained line was on the same truck as its
        # siblings, so it inherits their arrival date; when a count has
        # already absorbed that arrival it is recorded as absorbed, not added.
        if active_idx and not incoming_is_newer and gained:
            _arrival = max((_rollover_arrival(usage[_i]) for _i in active_idx
                            if usage[_i].get("source") == "on_order_rollover"),
                           default="")
            _gained_events = [e for e in grp
                              if ((e.item.variety or "").strip().lower(),
                                  (e.item.warehouse or "").strip().lower()) in gained]
            for evt in _gained_events:
                key = _find_local_key(inv, evt.item)
                item = inv.get(key) if key else None
                if item is None:
                    report["unmatched"].append(
                        evt.item.name or f"{evt.item.variety}@{evt.item.warehouse}")
                    continue
                from core.util import dock_local_day as _dld2
                count_date = _dld2(item.get("last_count_at") or "",
                                   item.get("warehouse") or "")
                qty = float(evt.item.quantity or 0)
                if _arrival and count_date and _arrival <= count_date:
                    report.setdefault("gained_absorbed", []).append(
                        f"PO {po_num}: {item['name']} {qty:g} cs resolved late; "
                        f"the PO arrived {_arrival}, inside the {count_date} "
                        f"count -- recorded, not added to on-hand.")
                    if not dry_run:
                        usage.append({
                            "item_key": key, "item_name": item["name"], "amount": 0,
                            "unit": item.get("unit", "cs"),
                            "note": (f"PO {po_num} line resolved after arrival "
                                     f"({_arrival}); already inside the {count_date} "
                                     f"count - {qty:g} cs not re-added"),
                            "timestamp": now, "po_number": po_num,
                            "po_revision": new_rev, "arrival_date": _arrival,
                            "source": "on_order_absorbed",
                            "absorbed_qty": qty,
                            "source_received_at": new_received,
                            "source_sender": new_sender,
                            "warehouse": item.get("warehouse", ""),
                            "variety": (item.get("name", "") or "").split(" Bagel")[0],
                        })
                else:
                    _apply_email_event(evt, inv, usage, now, report, dry_run)
                    if _arrival and not dry_run:
                        for _p in (item.get("on_order") or []):
                            if _p.get("po_number") == po_num and not _p.get("arrival_date"):
                                _p["arrival_date"] = f"{_arrival}T00:00:00"
                                _p["eta"] = f"{_arrival}T00:00:00"
                                _p["arrival_source"] = "sibling-lines"
                    report.setdefault("gained_booked", []).append(
                        f"PO {po_num}: {item['name']} {qty:g} cs resolved late; "
                        f"booked with the PO's arrival {_arrival or '(unknown)'}.")
            continue

        if active_idx and incoming_is_newer:
            # Higher revision arriving for a PO we've already booked - reverse
            # prior entries before posting the new ones.
            _reverse_po_entries(po_num, new_rev, active_idx, inv, usage, now,
                                report, dry_run)
            report["po_revisions_superseded"].append(
                f"PO {po_num}: rev {active_rev or '(none)'} "
                f"({active_received or 'no date'}) superseded by rev "
                f"{new_rev or '(none)'} ({new_received or 'no date'}) "
                f"({len(active_idx)} line(s) reversed)."
            )

        # Operator-entered ship / arrival dates live on the pending rows that
        # are about to be dropped. A gained-SKU re-apply drops the SAME-rev
        # rows too (so nothing is left for _apply_po_on_order to copy from),
        # and every pending PO lost its dates the moment a new mfg code was
        # added. Snapshot them per SKU and put them back on the re-booked
        # rows below.
        _carry_dates: dict = {}
        # The "confirm before it rolls" flag must survive a re-apply too
        # (parser gain / re-sent copy), or the hold silently lifts.
        _carry_rebooked: dict = {}
        for _key, _item in inv.items():
            for _p in (_item.get("on_order") or []):
                if _p.get("po_number") != po_num:
                    continue
                if _p.get("rebooked_after_count"):
                    _carry_rebooked[_key] = _p["rebooked_after_count"]
                if _p.get("ship_date") or _p.get("arrival_date"):
                    _carry_dates[_key] = {
                        k: _p.get(k) for k in
                        ("ship_date", "arrival_date", "eta", "arrival_source")
                        if _p.get(k)}

        # Always clear pending on_order rows tagged with this PO before
        # posting new ones. Covers the case where the prior revision never
        # finished its lead time (so nothing is in usage yet).
        _remove_on_order_by_po(po_num, new_rev, inv, now, report, dry_run,
                               new_received=new_received,
                               new_sender=new_sender,
                               drop_same_rev=bool(gained))

        for evt in grp:
            _apply_email_event(evt, inv, usage, now, report, dry_run)

        _absorbed_now = len(report.get("reversals_absorbed") or []) - _absorbed_before
        if not dry_run:
            for _key, _item in inv.items():
                for _p in (_item.get("on_order") or []):
                    if _p.get("po_number") != po_num:
                        continue
                    if _key in _carry_dates and not _p.get("ship_date"):
                        _p.update(_carry_dates[_key])
                    if _key in _carry_rebooked and not _p.get("rebooked_after_count"):
                        _p["rebooked_after_count"] = _carry_rebooked[_key]
                    if _absorbed_now:
                        # The previous booking of this PO was delivered and a
                        # physical count already absorbed it. Re-booking the
                        # same cases as pending means they land in on-hand
                        # a second time when this entry rolls over -- unless
                        # the vendor really did re-issue it as a new shipment
                        # (Houston 393072B2: the first copy never shipped).
                        # The system cannot tell those apart; flag it so an
                        # operator confirms before it rolls.
                        _p["rebooked_after_count"] = (
                            _item.get("last_count_at") or "")[:10]
        if _absorbed_now:
            report.setdefault("warnings", []).append(
                f"PO {po_num}: re-booked as pending although a count on "
                f"{(next((i.get('last_count_at') for i in inv.values() for p in (i.get('on_order') or []) if p.get('po_number') == po_num), '') or '')[:10]} "
                f"already absorbed its earlier delivery ({_absorbed_now} line(s)). "
                f"If this is NOT a new shipment, remove it with /api/admin/remove-po "
                f"before it rolls into on-hand."
            )

    # A count that lands just after a confirmed delivery but before the
    # distributor's screen shows it must not swallow the receipt.
    # A report that mostly repeats the previous count days later is held,
    # not applied (see _hold_implausible_counts).
    non_po_events = _hold_implausible_counts(non_po_events, inv, report)

    _mark_counts_that_missed_deliveries(non_po_events, inv, usage, report, now)

    # Apply non-PO events (on_hand, usage_rate, body usage) oldest-count
    # first, so when several reports for the same warehouse land in one scan
    # the NEWEST report's date is written last and wins for last_count_at.
    # Events without a count_date sort first (treated as oldest).
    for evt in sorted(non_po_events,
                      key=lambda e: getattr(e, "count_date", "") or ""):
        _apply_email_event(evt, inv, usage, now, report, dry_run)

    # Count-usage warehouses (Houston): refresh weekly_usage from the counts
    # now that this batch's counts / deliveries are in.
    _cu_audit = []
    if not dry_run:
        try:
            from integrations.count_usage import (
                apply_count_usage, audit_rows, count_usage_warehouses)
            _cu_whs = count_usage_warehouses()
            if any((inv.get(_find_local_key(inv, e.item) or "") or {})
                   .get("warehouse") in _cu_whs for e in (events or [])):
                from inventory_tracker import load_inventory_audit
                _cu = apply_count_usage(inv, usage, load_inventory_audit(0), now,
                                        warehouses=_cu_whs)
                _cu_audit = audit_rows(_cu, now)
                if _cu_audit:
                    report["count_usage_updated"] = len(_cu_audit)
        except Exception as exc:  # noqa: BLE001 -- never block an ingest on this
            print("[apply_events] count-usage refresh failed: "
                  + type(exc).__name__, file=sys.stderr)

    if not dry_run:
        save_inventory_and_usage(inv, usage)
        # Append an audit trail of every applied change (roadmap #9) so a bad
        # ingest can be diffed / rolled back. Best-effort; never blocks a save.
        try:
            from inventory_tracker import append_inventory_audit
            append_inventory_audit([
                {
                    "ts": now, "source": source,
                    "name": c.get("name"), "warehouse": c.get("warehouse"),
                    "event_type": c.get("event_type"),
                    "old_quantity": c.get("old_quantity"),
                    "new_quantity": c.get("new_quantity"),
                    "delta": c.get("delta"),
                    # Which PO / how many cases on order / which email: the
                    # Activity Log needs them, and they were being dropped.
                    **{k: c[k] for k in ("po_number", "po_revision",
                                         "on_order_delta", "eta", "subject")
                       if c.get(k) not in (None, "")},
                }
                for c in (report.get("changes") or []) if isinstance(c, dict)
            ] + _cu_audit)
        except Exception:  # noqa: BLE001 — audit is best-effort
            pass
    return report


def scan_email(dry_run: bool = False,
               client: EmailInboxClient | None = None) -> dict:
    """Scan the mailbox and apply extracted events. Returns a report dict.

    Thin wrapper: fetch a ScanResult via EmailInboxClient.scan() and delegate
    the apply pipeline to _apply_events(). External callers that fetch mail
    themselves (e.g. a Cowork routine with delegated Outlook MCP access) can
    call _apply_events directly or POST to /api/email/ingest-events.
    """
    client = client or EmailInboxClient()
    try:
        scan = client.scan()
    except NotConfiguredError as exc:
        return {
            "distributor": "Email Inbox",
            "source": client.source(),
            "status": "not_configured",
            "fetched": 0, "updated": 0, "unchanged": 0,
            "unmatched": [], "changes": [],
            "error": str(exc),
            "messages_seen": 0, "messages_parsed": 0,
            "by_event_type": {"on_hand": 0, "restock": 0, "usage": 0},
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "distributor": "Email Inbox",
            "source": client.source(),
            "status": "error",
            "fetched": 0, "updated": 0, "unchanged": 0,
            "unmatched": [], "changes": [],
            "error": str(exc),
            "messages_seen": 0, "messages_parsed": 0,
            "by_event_type": {"on_hand": 0, "restock": 0, "usage": 0},
        }

    report = _apply_events(
        events=list(scan.events),
        messages_seen=scan.messages_seen,
        messages_parsed=scan.messages_parsed,
        errors=list(scan.errors or []),
        dry_run=dry_run,
        source=client.source(),
    )
    # Chefs Warehouse POs ride alongside events but land in their own
    # data file. Surface the summary on the same report so the UI can
    # show "N CW POs ingested" without a second round-trip.
    cw_pos = list(getattr(scan, "cw_pos", None) or [])
    if cw_pos:
        cw_report = _apply_cw_pos(cw_pos, dry_run=dry_run, source=client.source())
        report["chefs_warehouse"] = cw_report
    return report


def _print_report(reports: list[dict], dry_run: bool):
    print()
    print("=" * 72)
    print(f"  {'INVENTORY SYNC' + (' (DRY RUN)' if dry_run else ''):^68}")
    print("=" * 72)
    for r in reports:
        print(f"\n  {r['distributor']} [{r['source']}]: {r['status']}")
        if r["status"] == "not_configured":
            print(f"    {r['error']}")
            continue
        if r.get("error"):
            print(f"    error     : {r['error']}")
        print(f"    fetched   : {r['fetched']}")
        print(f"    updated   : {r['updated']}")
        print(f"    unchanged : {r['unchanged']}")
        print(f"    unmatched : {len(r['unmatched'])}")
        for u in r["unmatched"]:
            print(f"      - {u}")
        for c in r["changes"][:20]:
            # Email reports mix quantity changes with PO / CW-PO rows that
            # carry no name/old/new/delta -- print what each row has.
            delta = c.get("delta")
            if not isinstance(delta, (int, float)) or c.get("name") is None:
                label = c.get("name") or c.get("po_number") or "?"
                print(f"      {str(label):<48} {c.get('event_type', '')}")
                continue
            sign = "+" if delta >= 0 else ""
            print(f"      {c['name']:<48} {float(c.get('old_quantity') or 0):>7.1f} -> "
                  f"{float(c.get('new_quantity') or 0):>7.1f}  ({sign}{delta})")
        if len(r["changes"]) > 20:
            print(f"      ... and {len(r['changes']) - 20} more")
    print()


def main():
    args = sys.argv[1:]
    dry_run = "--dry-run" in args
    only_cheney = "--cheney" in args
    only_usfoods = "--usfoods" in args
    only_email = "--email" in args

    reports: list[dict] = []

    if only_email:
        reports.append(scan_email(dry_run=dry_run))
    else:
        clients: list[DistributorClient] = []
        if only_cheney or not only_usfoods:
            clients.append(CheneyBrothersClient())
        if only_usfoods or not only_cheney:
            clients.append(USFoodsClient())
        seen = set()
        clients = [c for c in clients if not (c.name in seen or seen.add(c.name))]
        reports.extend(sync_all(clients, dry_run=dry_run))
        # Always offer email as an optional pass; it's silent when unconfigured.
        if "--with-email" in args:
            reports.append(scan_email(dry_run=dry_run))
    _print_report(reports, dry_run)


if __name__ == "__main__":
    main()
