"""Purchase-order lifecycle blueprint — on-order ship-date edits, the Pending
POs status workflow (reopen / status-overrides / set-status), Chefs Warehouse
PO ingest + ship-date + cancel, and the arrived-POs view. Extracted from
app.py (refactor — see docs/REFACTOR_PLAN.md). Shared helpers come from core/."""
from datetime import datetime

from flask import Blueprint, jsonify, request

# Cross-blueprint (acyclic): the Pending POs view surfaces freight-verified
# ship dates. freight imports only core/, so no cycle.
from blueprints.freight import _freight_ship_date_index
from core.errors import _log_exc, _safe_err
from core.util import _norm_po_key, rollover_row_live, absorbed_row_live, absorbed_row_qty
from core.util import NOT_ARRIVED_STATUSES
from core.util import with_data_lock
from inventory_tracker import save_inventory_and_usage
from inventory_tracker import (
    load_inventory, load_usage, save_inventory, save_usage,
)

pos_bp = Blueprint("pos", __name__)


def _json_body():
    """(body dict, None) or (None, 400 response). A JSON array / string body
    used to 500 on ``body.get``."""
    body = request.get_json(silent=True)
    if body is None:
        return {}, None
    if not isinstance(body, dict):
        return None, (jsonify({"ok": False,
                               "error": "request body must be a JSON object"}), 400)
    return body, None


def _str_field(body: dict, name: str, default: str = ""):
    """(stripped string, None) or (None, 400 response). Numbers are accepted
    as their text (a PO number sent as 1202942); lists / objects are not."""
    v = body.get(name)
    if v is None or v == "":
        return default, None
    if isinstance(v, bool) or not isinstance(v, (str, int)):
        return None, (jsonify({"ok": False,
                               "error": f"{name} must be a string"}), 400)
    return str(v).strip(), None


def _finite_float(v):
    """float(v) when it is a finite number, else None (NaN / Infinity /
    junk are refused -- they poisoned on-hand sums)."""
    import math
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None



_ALLOWED_PO_STATUSES = {
    "open", "overdue", "in_transit", "in_production", "arrived", "cancelled",
}


def _unmatched_by_po(cache: dict) -> dict:
    """{po_key: [notes]}: Lineage / DC dates on a thread that no PO could be
    matched to, listed under every PO on that thread."""
    out: dict = {}
    for th in (cache.get("threads") or {}).values():
        for note in th.get("unmatched") or []:
            for p in dict.fromkeys(th.get("po_numbers") or []):
                out.setdefault(p, []).append(note)
    return out


def _unmatched_for(trk: dict, notes: list, now) -> list:
    """The notes still worth showing for a held PO: from the last 14 days and
    newer than the last thing the tracker recorded for it."""
    from datetime import timedelta
    from integrations import po_delivery as _pd
    if trk.get("status") not in _pd.HOLD_STATUSES:
        return []
    last = _pd.parse_dt(((trk.get("events") or [{}])[-1].get("evidence") or {}).get("sent")
                        or "")
    out = []
    for n in notes:
        sent = _pd.parse_dt(n.get("sent") or "")
        if sent is None or sent < now - timedelta(days=14) or (last and sent <= last):
            continue
        out.append({k: n.get(k, "") for k in ("sender", "sent", "quote", "subject")})
    return out


def _cw_po_summary(record: dict) -> dict:
    """Shape a stored CW PO record into the same group dict the
    Pending POs frontend uses for on_order groups (so the merge in
    loadPendingPOs is shape-compatible)."""
    lines = record.get("lines") or []
    def _ln(L):
        return {
            "variety": L.get("variety") or "",
            "qty":     float(L.get("qty") or 0),
            "unit":    L.get("unit") or "cs",
            "name":    (L.get("description") or "").title(),
            "sliced":  bool(L.get("sliced")),
            "cw_item": L.get("cw_item") or "",
        }
    total_cs = float(record.get("total_cs")
                     or sum(float(L.get("qty") or 0) for L in lines))
    # Stored records written before the parser fix carry the SUBJECT's tag
    # (PO 1226111 = Opa Locka shown as "(MD)"); derive it from the ship-to.
    from integrations.chefs_warehouse_po_parser import cw_dc_code
    dc = cw_dc_code(record.get("ship_to_id") or "", record.get("warehouse") or "",
                    fallback=record.get("dc_code") or "")
    return {
        "po_number":    record.get("po_number") or "",
        "po_revision":  record.get("po_revision") or "",
        "distributor":  "Chefs Warehouse",
        "warehouse":    record.get("warehouse") or "",
        "dc_code":      dc,
        "ordered_at":   record.get("ordered_at") or "",
        "eta":          record.get("eta") or "",
        "ship_date":    record.get("ship_date") or "",
        "arrival_date": record.get("arrival_date") or "",
        "buyer_name":   record.get("buyer_name") or "",
        "ship_to_name": record.get("ship_to_name") or "",
        "total_cs":     round(total_cs, 2),
        "total_usd":    record.get("total_usd"),
        "lines":        [_ln(L) for L in lines],
        "source":       record.get("source") or "",
        "source_subject": record.get("source_subject") or "",
    }


def _booked_eta(entry: dict, distributor: str, warehouse: str = "") -> str:
    """The ETA the PO was booked with -- sync_inventory._apply_po_on_order's
    rule: the later of the PO date and the day its email arrived, plus the
    entry's lead_days (30 for US Foods / Cheney, none for everyone else, who
    wait for a ship date). Used when a ship date is cleared."""
    from datetime import timedelta
    from sync_inventory import _AUTO_ETA_DISTRIBUTORS, _po_lead_days
    from integrations.po_revision import parse_dt
    if entry.get("reopened"):
        return ""                           # un-rolled: waits for a real date
    if "lead_days" in entry:
        lead = int(entry.get("lead_days") or 0)
    else:                                   # legacy row without the field
        lead = _po_lead_days() if distributor in _AUTO_ETA_DISTRIBUTORS else 0
    if lead <= 0:
        return ""
    try:
        anchor = _naive_dt(entry.get("ordered_at") or "")
    except ValueError:
        return ""                           # no usable date: wait for an operator
    rcv = parse_dt(entry.get("source_received_at") or "")
    if rcv is not None:
        # The day the email arrived AT THE DOCK (else the business zone), as
        # _apply_po_on_order anchors it -- not the UTC day, which made a PO
        # mailed at 9 pm Eastern a day late when its ship date was cleared.
        from core.util import _dock_tz, business_tz
        tz = _dock_tz(warehouse) or business_tz()
        rcv_day = rcv.astimezone(tz).date()
        if rcv_day > anchor.date():
            anchor = datetime.combine(rcv_day, datetime.min.time())
    return (anchor + timedelta(days=lead)).isoformat()


SHIP_DATE_MAX_PAST_DAYS = 60
SHIP_DATE_MAX_FUTURE_DAYS = 180


def _implausible_dates(ship_dt, arrival_dt, now=None) -> str:
    """Why an operator-typed ship / arrival date looks like a typo, or "".
    A wrong year (2025 for 2026) or a swapped pair silently moves stock: a
    ship date far in the past derives an arrival in the past and the PO rolls
    into on-hand on the next read. ``force`` on the request skips this."""
    from datetime import timedelta
    now = now or datetime.now()
    for label, dt in (("ship_date", ship_dt), ("arrival_date", arrival_dt)):
        if dt is None:
            continue
        if dt < now - timedelta(days=SHIP_DATE_MAX_PAST_DAYS):
            return (f"{label} {dt.date().isoformat()} is more than "
                    f"{SHIP_DATE_MAX_PAST_DAYS} days in the past -- check the "
                    "year; send force=true if it is right")
        if dt > now + timedelta(days=SHIP_DATE_MAX_FUTURE_DAYS):
            return (f"{label} {dt.date().isoformat()} is more than "
                    f"{SHIP_DATE_MAX_FUTURE_DAYS} days in the future -- check "
                    "the year; send force=true if it is right")
    if ship_dt is not None and arrival_dt is not None and arrival_dt.date() < ship_dt.date():
        return (f"arrival_date {arrival_dt.date().isoformat()} is before ship_date "
                f"{ship_dt.date().isoformat()}; send force=true if it is right")
    return ""


@pos_bp.route("/api/on-order/ship-date", methods=["POST"])
@with_data_lock
def api_on_order_ship_date():
    """Set (or clear) a ship_date on all pending on_order entries for a PO.

    Body:
      po_number   (required)
      ship_date   ISO date or empty/null to clear
      item_key    (optional) limit the update to a single SKU; default
                  is to update every SKU's on_order list that carries
                  this PO. Per-PO is the common case because a PO ships
                  as a whole — every line item arrives together.
      arrival_date (optional) the real delivery date, ISO. Overrides the
                  ship_date + 7 day guess and also sets eta, so the
                  Pending POs tab shows the date the operator was
                  actually given. Ignored when clearing ship_date.

    Behavior:
      - Stores ship_date on each matching entry.
      - Computes arrival_date = ship_date + 7 days and stores it, UNLESS
        an explicit arrival_date is supplied. The +7 is only a transit
        guess, and a wrong guess silently moves stock: on 2026-08-03 a
        7/27 ship date derived an 8/3 arrival and auto-promoted PO
        2055126H's 112 cs into Alcoa's on-hand a day before the truck
        actually landed (8/4). An operator who knows the real date has
        to be able to say so.
      - Clearing ship_date (empty string / null) also clears
        arrival_date, returning the entry to the default 30-day-from-
        ordered_at rollover.
      - inventory.load_inventory()'s rollover pass picks up the new
        arrival_date on its next call, so a ship_date that's already in
        the past promotes the entry immediately (after the +7).
    """
    from datetime import datetime, timedelta
    from inventory_tracker import load_inventory, save_inventory

    body, err = _json_body()
    if err:
        return err
    po_number, err = _str_field(body, "po_number")
    if err:
        return err
    if not po_number:
        return jsonify({"ok": False, "error": "po_number required"}), 400
    item_key, err = _str_field(body, "item_key")
    if err:
        return err
    item_key = item_key.lower() or None
    ship_raw = body.get("ship_date")
    arrival_raw = body.get("arrival_date")
    arrival_explicit = False

    # Empty value clears.
    if ship_raw is None or (isinstance(ship_raw, str) and not ship_raw.strip()):
        ship_iso = ""
        arrival_iso = ""
    else:
        try:
            ship_dt = _naive_dt(str(ship_raw).strip())
        except ValueError:
            return jsonify({
                "ok": False,
                "error": "ship_date must be ISO 8601 (YYYY-MM-DD or full datetime)",
            }), 400
        ship_iso = ship_dt.isoformat()
        arrival_iso = (ship_dt + timedelta(days=7)).isoformat()
        if arrival_raw is not None and str(arrival_raw).strip():
            try:
                arrival_iso = _naive_dt(str(arrival_raw).strip()).isoformat()
            except ValueError:
                return jsonify({
                    "ok": False,
                    "error": "arrival_date must be ISO 8601 (YYYY-MM-DD or full datetime)",
                }), 400
            arrival_explicit = True
        if not body.get("force"):
            why = _implausible_dates(
                ship_dt, _naive_dt(arrival_iso) if arrival_explicit else None)
            if why:
                return jsonify({"ok": False, "error": why,
                                "needs_force": True}), 400

    # No explicit arrival: estimate it from this location's learned transit
    # (integrations/lead_times.py) instead of a flat 7 days.
    model = {}
    if ship_iso and not arrival_explicit:
        try:
            from blueprints.freight import current_lead_time_model
            model = current_lead_time_model()["model"]
        except Exception as exc:  # noqa: BLE001 -- defaults still apply
            _log_exc(exc, "lead-time model")
    from integrations import lead_times as LT
    from integrations.planning_config import transit_days_for

    inv = load_inventory()
    updated = 0
    touched_items = []
    transit_days, transit_basis = None, ""
    for key, item in inv.items():
        if item_key and key != item_key:
            continue
        pending = item.get("on_order") or []
        for entry in pending:
            # Normalised, like every other PO match ("hhb-7500000o" used to
            # update nothing and still answer ok).
            if _norm_po_key(entry.get("po_number") or "") != _norm_po_key(po_number):
                continue
            entry["ship_date"] = ship_iso
            if ship_iso:
                # An operator giving the ship date is the confirmation a
                # re-sent-after-count PO waits for (see _rollover_on_order).
                entry.pop("rebooked_after_count", None)
            if ship_iso and not arrival_explicit:
                arrival_iso, transit_days, transit_basis = LT.estimate_arrival(
                    ship_iso, item.get("distributor") or "",
                    item.get("warehouse") or "", model, transit_days_for)
                entry["arrival_source"] = "ship+transit"
                entry["transit_days"] = transit_days
                entry["transit_basis"] = transit_basis
            elif not ship_iso:
                for k in ("transit_days", "transit_basis"):
                    entry.pop(k, None)
                # Clearing must undo what setting did. Setting overwrote `eta`
                # with the ship+transit (or operator) arrival and stamped
                # arrival_source="operator"; leaving both meant a cleared PO
                # still rolled into on-hand on the cleared date, and the
                # operator stamp bypassed the Lineage hold for good. Restore
                # the booking-time ETA (Lineage-set dates are left alone).
                _src = entry.get("arrival_source") or ""
                if _src in LT.DERIVED_SOURCES or _src == "operator":
                    entry.pop("arrival_source", None)
                    entry["eta"] = _booked_eta(entry, item.get("distributor") or "",
                                               item.get("warehouse") or "")
            entry["arrival_date"] = arrival_iso
            if ship_iso and not arrival_explicit:
                entry["eta"] = arrival_iso
            if arrival_explicit:
                # Surface the operator's date as the ETA too -- the ledger
                # reads eta off the on_order entry for the Pending POs tab.
                entry["eta"] = arrival_iso
                entry["arrival_source"] = "operator"
            # A date typed here is an expectation, never a receipt: it must
            # not keep (or grant) the Arrived release of the Lineage hold.
            entry.pop("arrival_confirmed", None)
            updated += 1
            if item.get("name") not in touched_items:
                touched_items.append(item.get("name") or key)
    if not updated:
        # Nothing matched: saying ok with entries_updated 0 read as "saved".
        return jsonify({"ok": False, "po_number": po_number, "entries_updated": 0,
                        "error": f"no pending lines found for PO {po_number}"
                                 + (f" on {item_key}" if item_key else "")
                                 + " -- it may have arrived already (use Adjust) "
                                   "or the number is wrong"}), 404
    save_inventory(inv)
    return jsonify({
        "ok": True,
        "po_number": po_number,
        "ship_date": ship_iso,
        "arrival_date": arrival_iso,
        "arrival_source": "operator" if arrival_explicit else "ship+transit",
        "transit_days": transit_days,
        "transit_basis": transit_basis,
        "entries_updated": updated,
        "items": touched_items,
    })


def _rollover_still_in_onhand(row: dict, item: dict) -> bool:
    """Is this rollover's qty still a SEPARATE addend sitting on top of on-hand?

    A reported on-hand count is absolute, not a delta. Once a count dated
    at-or-after the receipt's arrival has been synced, on-hand IS that count and
    the delivery is baked into it -- ``sync_inventory._receipts_after_count``
    only re-adds receipts that postdate the count. Subtracting the rollover in
    that state double-removes the cases and clamps the SKU toward zero.

    2026-08-03 is the case in point: Alcoa sat at 93 cs on a 17:46 count while
    PO 2055126H's 112 cs were still in transit (real arrival 8/4). An
    unconditional reopen would have driven the whole warehouse to ~0.
    """
    from sync_inventory import _rollover_arrival
    from core.util import receipt_inside_count
    count_at = item.get("last_count_at") or ""
    if not count_at[:10]:
        return True          # never counted -> the rollover is all on-hand has
    return not receipt_inside_count(row, count_at, _rollover_arrival(row),
                                    warehouse=item.get("warehouse") or "")


def _future_iso(raw: str, now: datetime) -> str:
    """``raw`` as naive-local ISO when it is a date AFTER ``now``, else ''."""
    from inventory_tracker import _parse_sane_dt
    dt = _parse_sane_dt(raw or "")
    return dt.isoformat() if (dt is not None and dt > now) else ""


def _unroll_po(po_number: str, inv: dict, usage: list, *, now_iso: str,
               keep_dates: bool, include_absorbed: bool = False,
               ship_iso: "str | None" = None, arrival_iso: "str | None" = None,
               why: str = "") -> dict:
    """Move an ARRIVED inventory PO back on order. Mutates ``inv``/``usage``.

    Each live on_order_rollover row of the PO is retired (``reversed``) and a
    pending on_order entry is re-created for its cases. On-hand drops by the
    cases only while they are still a separate addend on it
    (_rollover_still_in_onhand) -- once a count superseded the rollover, the
    count is what is on the shelf and nothing moves. With
    ``include_absorbed`` the PO's on_order_absorbed rows (zero-amount: a count
    "contained" the arrival) come back on order too, again without moving
    on-hand.

    keep_dates=False is Reopen: the PO returns as Open with no dates.
    keep_dates=True keeps the PO's ship date and any arrival still in the
    FUTURE (an operator who says "it ships 10/30" has also said it is not
    here). ``ship_iso`` / ``arrival_iso`` replace them when given. A ship date
    with no usable arrival gets ship + the location's learned transit, but only
    when that lands in the future -- a past arrival would roll the PO straight
    back in on the next read. With no future arrival the entry carries no
    trigger at all and waits on order for a ship date.

    Returns {restored_lines, removed_cs, lines: [...], delivery_reopened}.
    """
    from integrations import lead_times as LT
    from integrations.planning_config import transit_days_for
    now = datetime.now()
    key_norm = _norm_po_key(po_number)
    restored = 0
    removed_cs = 0.0
    new_rows, lines = [], []
    warnings: list = []
    model = None
    for e in usage:
        absorbed = include_absorbed and absorbed_row_live(e)
        # Superseded rows were already un-rolled by the revision that replaced
        # them; un-rolling them again would subtract the cases twice.
        if not (rollover_row_live(e) or absorbed):
            continue
        if _norm_po_key(e.get("po_number") or "") != key_norm:
            continue
        ik = e.get("item_key") or ""
        item = inv.get(ik)
        qty = absorbed_row_qty(e) if absorbed else abs(float(e.get("amount") or 0))
        e["reversed"] = True
        e["reversed_at"] = now_iso
        if item is None or qty <= 0:
            continue
        # Pull the auto-added cases back out of on-hand -- but only while they
        # are still a separate addend there. If a count has since superseded the
        # rollover, on-hand already excludes these cases and subtracting would
        # remove them twice. See _rollover_still_in_onhand.
        still_in_onhand = (not absorbed) and _rollover_still_in_onhand(e, item)
        taken = 0.0
        if still_in_onhand:
            # On-hand can't go below zero, so what actually comes out may be
            # less than the PO line. The audit row used to record the FULL
            # quantity, and the ledger then no longer added up to on-hand.
            before_q = float(item.get("quantity") or 0)
            item["quantity"] = max(0.0, before_q - qty)
            taken = round(before_q - item["quantity"], 4)
            removed_cs += taken
        clamped = still_in_onhand and taken + 1e-9 < qty
        item["updated"] = now_iso
        entry = {
            "qty":          qty,
            "po_number":    e.get("po_number") or po_number,
            "po_revision":  e.get("po_revision") or "",
            "unit":         e.get("unit") or item.get("unit") or "cs",
            "ordered_at":   e.get("ordered_at") or "",
            "eta":          "",
            "ship_date":    "",
            "arrival_date": "",
            # Keep the document identity so the next re-scan of the same
            # email is recognised as a replay, not a newer revision.
            "source_received_at": e.get("source_received_at") or "",
            "source_sender":      e.get("source_sender") or "",
            # A reopened / un-rolled PO waits for a real date: without this
            # _booked_eta treated the entry as a legacy row and gave it
            # ordered_at + 30 days, so clearing a ship date later rolled it
            # straight back into on-hand.
            "lead_days":    0,
            "reopened":     True,
        }
        if keep_dates:
            ship = ship_iso if ship_iso is not None else (e.get("ship_date") or "")
            arr, src = "", ""
            if arrival_iso:
                arr, src = _future_iso(arrival_iso, now), "operator"
            if not arr:
                arr = _future_iso(e.get("arrival_date") or "", now)
                # A future arrival on an ARRIVED row can only have been typed
                # by an operator (/api/pos/arrived/adjust).
                src = "operator" if (arr and e.get("adjusted_at")) else ""
            if not arr and ship:
                if model is None:
                    try:
                        from blueprints.freight import current_lead_time_model
                        model = current_lead_time_model()["model"]
                    except Exception as exc:  # noqa: BLE001 -- defaults apply
                        _log_exc(exc, "lead-time model")
                        model = {}
                est, tdays, tbasis = LT.estimate_arrival(
                    ship, item.get("distributor") or "",
                    item.get("warehouse") or "", model, transit_days_for)
                arr = _future_iso(est, now)
                if arr:
                    src = "ship+transit"
                    entry["transit_days"] = tdays
                    entry["transit_basis"] = tbasis
            entry["ship_date"] = ship
            entry["arrival_date"] = arr
            entry["eta"] = arr
            if src:
                entry["arrival_source"] = src
            if ship and e.get("ship_date_source") and ship_iso is None:
                entry["ship_date_source"] = e["ship_date_source"]
            entry["unrolled_at"] = now_iso
        item.setdefault("on_order", []).append(entry)
        # Audit row (positive = reverses the original -qty restock). When a
        # count already superseded the rollover nothing moves, so the row
        # records 0 and says why -- the reversal is metadata-only.
        label = why or f"Reopened PO {po_number}"
        new_rows.append({
            "item_key":   ik,
            "item_name":  e.get("item_name") or item.get("name") or ik,
            "amount":     taken if still_in_onhand else 0.0,
            **({"clamped_at_zero": True, "requested_amount": qty,
                "warning": (f"only {taken:g} of {qty:g} cs were on hand to take "
                            f"back -- on-hand stopped at 0; reconcile this SKU")}
               if clamped else {}),
            "unit":       e.get("unit") or item.get("unit") or "",
            "note":       ((f"{label} -- un-rolled from Arrived"
                            + (f" (only {taken:g} of {qty:g} cs were on hand; "
                               f"on-hand stopped at 0)" if clamped else ""))
                           if still_in_onhand else
                           (f"{label} -- on-hand left on the "
                            f"{(item.get('last_count_at') or '')[:10]} count, "
                            f"which already excludes these {qty:g} cs")),
            "timestamp":  now_iso,
            "source":     "reversal",
            "po_number":  e.get("po_number") or po_number,
            "warehouse":  item.get("warehouse") or "",
            "reverses_timestamp": e.get("timestamp") or "",
        })
        if clamped:
            warnings.append(f"{item.get('name') or ik}: only {taken:g} of {qty:g} cs "
                            f"were on hand to take back -- on-hand stopped at 0")
        lines.append({"item_key": ik, "name": item.get("name") or ik,
                      "warehouse": item.get("warehouse") or "",
                      "qty": qty, "onhand_delta": -taken if still_in_onhand else 0.0,
                      "ship_date": entry["ship_date"],
                      "arrival_date": entry["arrival_date"]})
        restored += 1
    delivery_status = None
    if restored:
        usage.extend(new_rows)
        # A Lineage-CONFIRMED delivery would roll the restored lines straight
        # back on the next read (_delivery_gate -> "delivered"): Reopen
        # reported "back to pending" and silently did nothing. Reopening the
        # PO reopens its delivery record too, so the gate HOLDS until a new
        # confirmation or an operator arrival date.
        from datetime import timezone as _tz
        from inventory_tracker import load_po_delivery, save_po_delivery
        from integrations.po_delivery import norm_po, reopen_delivered
        try:
            tracking = load_po_delivery() or {}
        except Exception as exc:  # noqa: BLE001 -- never block a reopen on it
            _log_exc(exc, "reopen: po_delivery")
            tracking = {}
        trk = tracking.get(norm_po(po_number))
        if trk and trk.get("status") == "delivered":
            tracking[norm_po(po_number)] = reopen_delivered(
                trk, datetime.now(_tz.utc),
                note=f"{why or 'Reopened from Pending POs'} ({restored} line(s))")
            delivery_status = tracking[norm_po(po_number)].get("status")
            save_po_delivery(tracking)
    return {"restored_lines": restored, "removed_cs": round(removed_cs, 2),
            "lines": lines, "delivery_reopened": delivery_status,
            "warnings": warnings}


@pos_bp.route("/api/pending/reopen", methods=["POST"])
@with_data_lock
def api_pending_reopen():
    """Reopen an Arrived PO back into the active pipeline.

    Body: { po_number (required), source: 'inventory'|'arrived'|'chefs_warehouse' }

    - Chefs Warehouse: clear ship_date + arrival_date so the date-driven
      status reverts to pending.
    - Inventory (reconstructed from a rollover): reverse the
      on_order_rollover usage rows for the PO -- removing the cases that
      were auto-added to on-hand when it rolled over (it hasn't actually
      arrived) -- and re-create the pending on_order entries so the PO
      returns to the tab as Open, awaiting a ship date.

    Freight-verified POs are locked in the UI and never reach here.
    """
    body, err = _json_body()
    if err:
        return err
    po_number, err = _str_field(body, "po_number")
    if err:
        return err
    source, err = _str_field(body, "source", "inventory")
    if err:
        return err
    if not po_number:
        return jsonify({"ok": False, "error": "po_number required"}), 400
    # Freight-verified POs are locked in the UI; the server enforces it too.
    locked = _freight_lock(po_number, body)
    if locked:
        return locked
    now_iso = datetime.now().isoformat()

    if source == "chefs_warehouse":
        from inventory_tracker import (
            load_chefs_warehouse_pos, save_chefs_warehouse_pos,
        )
        recs = load_chefs_warehouse_pos()
        hit = False
        for r in recs:
            if (r.get("po_number") or "").strip() == po_number:
                r["ship_date"] = ""
                r["arrival_date"] = ""
                hit = True
        if not hit:
            return jsonify({"ok": False, "error": "CW PO not found"}), 404
        save_chefs_warehouse_pos(recs)
        return jsonify({"ok": True, "po_number": po_number, "source": source,
                        "restored_lines": 0, "removed_cs": 0})

    # Inventory / reconstructed-arrived: un-roll the rollover.
    from inventory_tracker import (
        load_inventory, save_inventory, load_usage, save_usage,
    )
    inv = load_inventory()
    usage = load_usage()
    # include_absorbed: a PO a count absorbed is just as arrived; without it
    # Reopen on an all-absorbed PO answered "No rolled-over lines".
    un = _unroll_po(po_number, inv, usage, now_iso=now_iso, keep_dates=False,
                    include_absorbed=True)
    restored = un["restored_lines"]
    removed_cs = un["removed_cs"]
    delivery_status = un["delivery_reopened"]
    if restored:
        save_inventory_and_usage(inv, usage)
    return jsonify({
        "ok": restored > 0,
        "po_number": po_number,
        "source": source,
        "restored_lines": restored,
        "removed_cs": round(removed_cs, 2),
        "delivery_reopened": delivery_status,
        "warnings": un.get("warnings") or [],
        "error": None if restored else "No rolled-over lines found for this PO",
    })


@pos_bp.route("/api/pos/absorb-pending", methods=["POST"])
@with_data_lock
def api_pos_absorb_pending():
    """A PO still PENDING (held for a Lineage confirmation that never came,
    or with no date) whose cases the last count already contains: record it
    as arrived-and-absorbed WITHOUT touching on-hand.

    The sibling of /api/admin/absorb-po-into-count, which handles a PO that
    already rolled into on-hand on top of such a count (cases come OFF).
    Here on-hand is already right -- the count is the shelf -- so each
    pending line just becomes the ``on_order_absorbed`` row the rollover
    would have written had the delivery been confirmed on time.

    Body: {po_number, count_at, arrived_on (YYYY-MM-DD, on/before the count's
           day at the dock), reason, dry_run=true, force=false}
    Only lines whose SKU still carries last_count_at == count_at are
    absorbed. Refused (409) unless the ledger row carries ``suggest_absorb``
    for that count (the figures say the count contains the PO) or force=true.
    Undo: /api/pending/reopen brings absorbed lines back with
    include_absorbed (admin restore-absorbed-po).
    """
    from datetime import timezone as _tz
    from core.util import dock_local_day
    from inventory_tracker import (
        _po_doc_identity, append_inventory_audit, load_inventory, load_po_delivery,
        load_usage, save_inventory, save_po_delivery, save_usage,
    )
    from integrations import po_delivery as _pd
    body, err = _json_body()
    if err:
        return err
    fields = {}
    for f in ("po_number", "count_at", "arrived_on", "reason"):
        fields[f], err = _str_field(body, f)
        if err:
            return err
    po_number, count_at = fields["po_number"], fields["count_at"]
    arrived_on, reason = fields["arrived_on"][:10], fields["reason"]
    dry_run = body.get("dry_run", True) is not False
    force = bool(body.get("force"))
    if not po_number or not count_at or not arrived_on:
        return jsonify({"ok": False,
                        "error": "po_number, count_at and arrived_on required"}), 400
    try:
        datetime.strptime(arrived_on, "%Y-%m-%d")
    except ValueError:
        return jsonify({"ok": False, "error": "arrived_on must be YYYY-MM-DD"}), 400
    if not dry_run and not reason:
        return jsonify({"ok": False, "error": "reason required for a live run"}), 400

    key_norm = _norm_po_key(po_number)
    row = next((r for r in build_po_ledger()
                if _norm_po_key(r.get("po_number") or "") == key_norm), None)
    sug = (row or {}).get("suggest_absorb")
    supported = bool(sug) and sug.get("count_at") == count_at
    inv = load_inventory()
    usage = load_usage()
    picked, skipped = [], []
    for key, item in inv.items():
        for e in (item.get("on_order") or []):
            if _norm_po_key(e.get("po_number") or "") != key_norm:
                continue
            if (item.get("last_count_at") or "") != count_at:
                skipped.append(f"{item.get('name', key)}: last count is "
                               f"{item.get('last_count_at') or 'none'}, not {count_at}")
                continue
            wh = item.get("warehouse") or ""
            if arrived_on > dock_local_day(count_at, wh):
                skipped.append(f"{item.get('name', key)}: arrived_on {arrived_on} is "
                               f"after the count's day -- it could not contain it")
                continue
            picked.append((key, item, e))
    if not picked:
        return jsonify({"ok": False, "po_number": po_number,
                        "error": "no pending lines of this PO on that count",
                        "skipped": skipped}), 404
    if not supported and not force:
        return jsonify({"ok": False, "po_number": po_number,
                        "error": "the counted figures do not show that this count "
                                 "contains the PO (no suggest_absorb for it); pass "
                                 "force=true to absorb anyway",
                        "suggest_absorb": sug}), 409

    now = datetime.now().isoformat()
    lines, audit = [], []
    for key, item, e in picked:
        qty = float(e.get("qty") or 0)
        lines.append({"name": item.get("name", key), "item_key": key, "qty": qty,
                      "counted": item.get("last_count_qty"),
                      "quantity": item.get("quantity")})
        if dry_run:
            continue
        item["on_order"] = [o for o in (item.get("on_order") or []) if o is not e]
        item["updated"] = now
        usage.append({
            "item_key": key, "item_name": item.get("name", key), "amount": 0,
            "unit": item.get("unit", "") or e.get("unit") or "cs",
            "note": (f"PO {e.get('po_number') or po_number} arrived {arrived_on} - "
                     f"absorbed by the {dock_local_day(count_at, item.get('warehouse') or '')} "
                     f"count - {qty:g} cs already on hand, not re-added "
                     f"(operator {now[:10]}: {reason})"),
            "timestamp": now,
            "po_number": e.get("po_number") or po_number,
            "po_revision": e.get("po_revision", "") or "",
            "ordered_at": e.get("ordered_at", "") or "",
            "ship_date": e.get("ship_date", "") or "",
            "arrival_date": arrived_on + "T00:00:00",
            "source": "on_order_absorbed",
            "absorbed_qty": qty,
            "absorbed_into_count_at": count_at,
            "absorbed_at": now,
            "absorbed_reason": reason,
            "absorbed_from": "pending",
            **_po_doc_identity(e, item),
        })
        audit.append({"ts": now, "source": "absorb-pending-po",
                      "name": item.get("name", key),
                      "warehouse": item.get("warehouse", ""),
                      "event_type": "po_absorbed",
                      "old_quantity": item.get("quantity"),
                      "new_quantity": item.get("quantity"), "delta": 0,
                      "absorbed_cs": qty, "po_number": po_number,
                      "count_at": count_at, "reason": reason})
    delivery_released = False
    if not dry_run:
        save_inventory_and_usage(inv, usage)
        try:
            append_inventory_audit(audit)
        except Exception:  # noqa: BLE001 -- audit is best-effort
            pass
        # Nothing left pending -> stop holding / chasing it with Lineage.
        still = any(_norm_po_key(o.get("po_number") or "") == key_norm
                    for it_ in inv.values() for o in (it_.get("on_order") or []))
        if not still:
            try:
                tracking = load_po_delivery() or {}
                tk = _pd.norm_po(po_number)
                trk = tracking.get(tk)
                if trk and trk.get("status") in _pd.HOLD_STATUSES:
                    rec, _chg, err = _pd.apply_event(trk, {
                        "po_number": trk.get("po_number") or po_number,
                        "event": "released",
                        "evidence": {"quote": f"absorbed into the {count_at} count "
                                              f"by an operator: {reason}"[:600]}},
                        datetime.now(_tz.utc))
                    if not err:
                        rec["closed_reason"] = "absorbed into a count (operator)"
                        rec["closed_at"] = datetime.now(_tz.utc).isoformat()
                        tracking[tk] = rec
                        save_po_delivery(tracking)
                        delivery_released = True
            except Exception as exc:  # noqa: BLE001 -- the absorb itself stands
                _log_exc(exc, "absorb-pending: po_delivery")
        try:
            from core import feed_health
            feed_health.clear_issue(f"po-stuck:{po_number}")
        except Exception:  # noqa: BLE001
            pass
    return jsonify({"ok": True, "dry_run": dry_run, "po_number": po_number,
                    "count_at": count_at, "arrived_on": arrived_on,
                    "forced": bool(force and not supported),
                    "absorbed_cs": round(sum(l["qty"] for l in lines), 2),
                    "lines": lines, "skipped": skipped,
                    "delivery_released": delivery_released,
                    "suggest_absorb": sug})


def _naive_dt(raw: str) -> datetime:
    """datetime.fromisoformat that returns NAIVE LOCAL time.

    A tz-aware value ("2026-10-20T00:00:00Z", what JS toISOString() and
    datetime.now(timezone.utc) produce) stored on an on_order entry made
    `trigger > now` raise TypeError inside every load_inventory() -- every
    endpoint 500'd until the JSON was hand-edited."""
    raw = (raw or "").strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"          # Python < 3.11 rejects a bare Z
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _parse_iso_date(raw, field):
    """Parse an ISO date/datetime, returning (iso_string, error_response)."""
    try:
        return _naive_dt(str(raw).strip()).isoformat(), None
    except ValueError:
        return None, (jsonify({
            "ok": False,
            "error": f"{field} must be ISO 8601 (YYYY-MM-DD or full datetime)",
        }), 400)


@pos_bp.route("/api/pos/arrived/adjust", methods=["POST"])
@with_data_lock
def api_arrived_po_adjust():
    """Adjust an ARRIVED inventory PO in place, without reopening it.

    Every other PO write path edits ``item["on_order"]``. Once a PO rolls over
    those rows are consumed and the PO survives only as on_order_rollover usage
    rows, so ship-date / po-order-date / remove-po all silently no-op on it and
    the only recourse was Reopen -- which un-rolls every line and blanks the
    dates, forcing a full re-key to fix one field.

    Body:
      po_number        required.
      arrival_date     ISO -- the date the truck ACTUALLY landed.
      ship_date        ISO -- record only, never moves on-hand.
      lines            [{item_key, qty}] -- quantities actually RECEIVED.
      reason           free text, recorded on every row touched.
      override_freight bool -- required to change a freight-verified ship date.

    On-hand movement follows the count-absorption rule (the same one
    _receipts_after_count and _rollover_still_in_onhand use), because a
    receipt's cases are only a separate addend on on-hand while no count has
    superseded them:

      * Moving an arrival from before a count to AFTER it means the count never
        saw those cases -> add them. This is the 2026-08-28 Chicago case: PO
        2753463T carried ETA 08-23 but landed after the 08-24 08:53 count, and
        the counted figures (3/6/41 cs) plainly excluded its 56 cs/SKU.
      * Moving an arrival from after a count to BEFORE it means the count
        already contains them -> subtract, or they are counted twice.
      * Correcting a received quantity moves on-hand only while the receipt is
        still live. Once a count has absorbed it the count IS the truth, so the
        edit is recorded against the PO but on-hand is left alone.

    Returns a per-line breakdown naming which changes moved on-hand and which
    were record-only, so the operator is never guessing.
    """
    body, err = _json_body()
    if err:
        return err
    po_number, err = _str_field(body, "po_number")
    if err:
        return err
    if not po_number:
        return jsonify({"ok": False, "error": "po_number required"}), 400

    reason, err = _str_field(body, "reason")
    if err:
        return err
    override_freight = bool(body.get("override_freight"))
    now_iso = datetime.now().isoformat()

    arrival_iso = ship_iso = None
    if body.get("arrival_date"):
        arrival_iso, err = _parse_iso_date(body["arrival_date"], "arrival_date")
        if err:
            return err
    if body.get("ship_date"):
        ship_iso, err = _parse_iso_date(body["ship_date"], "ship_date")
        if err:
            return err

    qty_by_key = {}
    lines_in = body.get("lines") or []
    if not isinstance(lines_in, list):
        return jsonify({"ok": False, "error": "lines must be a list"}), 400
    for L in lines_in:
        if not isinstance(L, dict):
            return jsonify({"ok": False,
                            "error": "every line must be an object"}), 400
        k, err = _str_field(L, "item_key")
        if err:
            return err
        k = k.lower()
        if not k:
            return jsonify({"ok": False,
                            "error": "every line needs an item_key"}), 400
        q = _finite_float(L.get("qty"))
        if q is None:
            return jsonify({"ok": False,
                            "error": f"qty for {k} must be a number"}), 400
        if q < 0:
            return jsonify({"ok": False,
                            "error": f"qty for {k} cannot be negative"}), 400
        # SUMMED per SKU: the Pending tab sends one input per ledger line, and
        # a split-line PO (Riviera Beach 014511649940 Poppy 48 + 32) has two
        # lines for one SKU. Last-wins kept 32 and wrote it onto BOTH rows.
        qty_by_key[k] = qty_by_key.get(k, 0.0) + q

    if arrival_iso is None and ship_iso is None and not qty_by_key:
        return jsonify({"ok": False,
                        "error": "nothing to change - supply arrival_date, "
                                 "ship_date or lines"}), 400
    if (arrival_iso or ship_iso) and not body.get("force"):
        # Same typo guard as the ship-date editor: a wrong year moves stock
        # across a count (or un-rolls the PO) on one keystroke.
        why = _implausible_dates(_naive_dt(ship_iso) if ship_iso else None,
                                 _naive_dt(arrival_iso) if arrival_iso else None)
        if why:
            return jsonify({"ok": False, "error": why, "needs_force": True}), 400

    # The freight invoice is the trusted source for a ship date, so changing a
    # verified one is deliberate and has to say why.
    if ship_iso is not None:
        key_norm = _norm_po_key(po_number)
        if key_norm in (_freight_ship_date_index() or {}):
            if not override_freight:
                return jsonify({
                    "ok": False, "freight_verified": True,
                    "error": "This ship date is verified by a Lineage freight "
                             "invoice. Re-send with override_freight and a "
                             "reason to change it anyway.",
                }), 409
            if not reason:
                return jsonify({
                    "ok": False,
                    "error": "override_freight requires a reason",
                }), 400

    inv = load_inventory()
    usage = load_usage()
    key_norm = _norm_po_key(po_number)
    rows = [e for e in usage
            if rollover_row_live(e)
            and _norm_po_key(e.get("po_number") or "") == key_norm]
    has_absorbed = any(absorbed_row_live(e)
                       and _norm_po_key(e.get("po_number") or "") == key_norm
                       for e in usage)
    _no_arrived = (jsonify({"ok": False, "error": "No arrived lines found for this "
                                                  "PO - it may still be pending, "
                                                  "or already reopened"}), 404)
    if not rows and not has_absorbed:
        return _no_arrived

    # A ship date after today or an arrival still ahead says the truck has
    # not landed: the PO is not "arrived with different dates", it is on
    # order. Recording those dates on the rollover rows (the old behaviour)
    # left the cases in on-hand with nothing on order -- La Mirada 7135734C,
    # 10/22: ship 10/30, arrival 11/06, 336 cs counted as already there.
    _now = datetime.now()
    _future_arrival = bool(arrival_iso and _future_iso(arrival_iso, _now))
    _future_ship = bool(ship_iso and ship_iso[:10] > _now.date().isoformat())
    if _future_arrival or _future_ship:
        if qty_by_key:
            return jsonify({"ok": False,
                            "error": "A future ship/arrival date means this PO "
                                     "has not been received yet, so received "
                                     "quantities can't be recorded. Save the "
                                     "date on its own."}), 400
        un = _unroll_po(po_number, inv, usage, now_iso=now_iso, keep_dates=True,
                        include_absorbed=True,
                        ship_iso=ship_iso, arrival_iso=arrival_iso,
                        why=(f"PO {po_number} has not arrived "
                             f"({'arrival ' + arrival_iso[:10] if _future_arrival else 'ships ' + ship_iso[:10]})"
                             + (f" ({reason})" if reason else "")))
        if un["restored_lines"]:
            if ship_iso is not None:
                for item in inv.values():
                    for entry in (item.get("on_order") or []):
                        if (_norm_po_key(entry.get("po_number") or "") == key_norm
                                and entry.get("unrolled_at") == now_iso):
                            entry["ship_date_source"] = ("operator-override"
                                                         if override_freight else "operator")
            save_inventory_and_usage(inv, usage)
        return jsonify({
            "ok": un["restored_lines"] > 0,
            "po_number": po_number,
            "unrolled": True,
            "arrival_date": arrival_iso,
            "ship_date": ship_iso,
            "lines_touched": un["restored_lines"],
            "onhand_delta_cs": -un["removed_cs"],
            "delivery_reopened": un["delivery_reopened"],
            "changes": [dict(l, record_only=False,
                             note="moved back on order -- not arrived yet")
                        for l in un["lines"]],
            "error": None if un["restored_lines"] else "No arrived lines to move",
        })

    if not rows:
        # Only absorbed lines: a count already contains them, so there is no
        # receipt on on-hand to adjust in place.
        return _no_arrived

    unknown = sorted(qty_by_key) and [
        k for k in qty_by_key
        if not any((e.get("item_key") or "") == k for e in rows)
    ]
    if unknown:
        return jsonify({"ok": False,
                        "error": f"not lines on this PO: {', '.join(unknown)}"
                                 " - adding new lines is a PO revision, not "
                                 "an adjustment"}), 400

    # A received quantity is a per-SKU TOTAL. Move only the difference, onto
    # the newest live row of that SKU (spilling onto older rows only when a
    # reduction exceeds it, never below 0). Writing the same N onto every row
    # of a split-line SKU recorded 2N.
    new_row_qty: dict = {}
    for k, target in qty_by_key.items():
        krows = [e for e in rows if (e.get("item_key") or "") == k]
        delta_k = target - sum(abs(float(e.get("amount") or 0)) for e in krows)
        newest_first = [e for _i, e in sorted(
            enumerate(krows), key=lambda t: (t[1].get("timestamp") or "", t[0]),
            reverse=True)]
        for e in newest_first:
            if abs(delta_k) < 1e-9:
                break
            q_old = abs(float(e.get("amount") or 0))
            q_new = max(0.0, q_old + delta_k)
            new_row_qty[id(e)] = q_new
            delta_k -= (q_new - q_old)

    changes = []
    audit_rows = []
    warnings: list = []
    onhand_delta_total = 0.0

    for e in rows:
        ik = e.get("item_key") or ""
        item = inv.get(ik)
        old_qty = abs(float(e.get("amount") or 0))
        name = e.get("item_name") or (item.get("name") if item else ik) or ik
        entry = {"item_key": ik, "name": name, "old_qty": old_qty,
                 "new_qty": old_qty, "onhand_delta": 0.0, "record_only": False,
                 "note": ""}
        delta = 0.0

        # 1) Arrival date. Evaluate absorption BEFORE and AFTER the move; only
        #    a change in absorption state moves stock.
        if arrival_iso is not None and item is not None:
            was_live = _rollover_still_in_onhand(e, item)
            e["arrival_date"] = arrival_iso
            now_live = _rollover_still_in_onhand(e, item)
            if now_live and not was_live:
                delta += old_qty
                entry["note"] = ("arrival moved after the "
                                 f"{(item.get('last_count_at') or '')[:10]} "
                                 "count, which never saw these cases")
            elif was_live and not now_live:
                delta -= old_qty
                entry["note"] = ("arrival moved on/before the "
                                 f"{(item.get('last_count_at') or '')[:10]} "
                                 "count, which already contains these cases")
        elif arrival_iso is not None:
            e["arrival_date"] = arrival_iso

        if ship_iso is not None:
            e["ship_date"] = ship_iso
            e["ship_date_source"] = "operator-override" if override_freight \
                else "operator"

        # 2) Received quantity, judged against the FINAL arrival date.
        if id(e) in new_row_qty:
            new_qty = new_row_qty[id(e)]
            entry["new_qty"] = new_qty
            e["amount"] = -new_qty
            e["qty_adjusted_from"] = old_qty
            if item is not None and new_qty != old_qty:
                if _rollover_still_in_onhand(e, item):
                    delta += (new_qty - old_qty)
                else:
                    entry["record_only"] = True
                    entry["note"] = (entry["note"] + "; " if entry["note"] else "") + (
                        "PO record corrected; on-hand left on the "
                        f"{(item.get('last_count_at') or '')[:10]} count, which "
                        "already measured what is physically there")

        if reason:
            e["adjust_reason"] = reason
        e["adjusted_at"] = now_iso

        clamped = False
        if item is not None and delta:
            # On-hand can't go below zero (a count may already be lower than
            # the receipt being taken back): move what is there and say so,
            # like _unroll_po.
            before_q = float(item.get("quantity") or 0)
            after_q = round(max(0.0, before_q + delta), 4)
            requested = delta
            delta = round(after_q - before_q, 4)
            clamped = delta - requested > 1e-9
            item["quantity"] = after_q
            item["updated"] = now_iso
            onhand_delta_total += delta
            if clamped:
                msg = (f"{name}: only {-delta:g} of {-requested:g} cs were on hand "
                       "to take back -- on-hand stopped at 0; reconcile this SKU")
                warnings.append(msg)
                entry["clamped_at_zero"] = True
                entry["requested_delta"] = round(requested, 4)
            audit_rows.append({
                "item_key": ik,
                "item_name": name,
                # usage-log convention: negative amount == stock added
                "amount": -delta,
                "unit": e.get("unit") or (item.get("unit") if item else "cs"),
                "note": (f"Adjusted arrived PO {po_number}: "
                         f"{entry['note'] or 'received quantity corrected'}"
                         + (f" ({reason})" if reason else "")
                         + (f" (only {-delta:g} of {-requested:g} cs were on "
                            "hand; on-hand stopped at 0)" if clamped else "")),
                "timestamp": now_iso,
                "po_number": po_number,
                "po_revision": e.get("po_revision") or "",
                "source": "arrived-po-adjust",
                **({"clamped_at_zero": True, "requested_amount": -requested,
                    "warning": msg} if clamped else {}),
            })
        entry["onhand_delta"] = round(delta, 4)
        changes.append(entry)

    if audit_rows:
        usage.extend(audit_rows)
    save_inventory_and_usage(inv, usage)

    return jsonify({
        "ok": True,
        "po_number": po_number,
        "arrival_date": arrival_iso,
        "ship_date": ship_iso,
        "lines_touched": len(rows),
        "onhand_delta_cs": round(onhand_delta_total, 4),
        "freight_overridden": bool(ship_iso is not None and override_freight),
        "changes": changes,
        "warnings": warnings,
    })


@pos_bp.route("/api/pending/status-overrides")
def api_pending_status_overrides():
    """Return the manual Pending-PO status overrides {normPOkey: status}."""
    from inventory_tracker import load_status_overrides
    return jsonify({"ok": True, "overrides": load_status_overrides()})


@pos_bp.route("/api/pending/set-status", methods=["POST"])
@with_data_lock
def api_pending_set_status():
    """Set or clear a manual status override for a PO.

    Body: { po_number (required), status }
      status in {open, overdue, in_transit, in_production, arrived,
      cancelled}; empty / "auto" clears the override (back to computed).

    The override forces the tag shown on the Pending POs tab (winning over
    the 30-day ETA / freight rules), and since 2026-10-23 it also keeps the
    Inventory tab in step with it:

      * Open / Overdue / In Production / In Transit (NOT_ARRIVED_STATUSES):
        the PO has not arrived. If it already rolled into on-hand (typically
        on its automatic 30-day ETA), it is moved back on order -- its ship
        date and any future arrival kept -- and the cases come back out of
        on-hand unless a count already superseded them. While it carries no
        dated arrival, _rollover_on_order will not roll it again.
        La Mirada 7135734C: rolled 10/22 on the 30-day ETA, marked In
        Production / ship 10/30, and kept 336 cs in on-hand with nothing on
        order because this used to be a label only.
      * Arrived + ``arrival_date``: stamps that arrival on the PO's pending
        lines (arrival_source="operator"); the next read rolls them into
        on-hand under the usual count-absorption rule. Without an
        arrival_date, Arrived stays a label.
    """
    from inventory_tracker import (
        load_status_overrides, save_status_overrides,
        load_inventory, save_inventory, load_usage, save_usage,
    )
    body, err = _json_body()
    if err:
        return err
    po_number, err = _str_field(body, "po_number")
    if err:
        return err
    status, err = _str_field(body, "status")
    if err:
        return err
    status = status.lower()
    if not po_number:
        return jsonify({"ok": False, "error": "po_number required"}), 400
    if status in ("", "auto"):
        status = ""
    elif status not in _ALLOWED_PO_STATUSES:
        return jsonify({"ok": False,
                        "error": f"status must be one of {sorted(_ALLOWED_PO_STATUSES)} or empty"}), 400
    arrival_iso = None
    if status == "arrived" and body.get("arrival_date"):
        arrival_iso, err = _parse_iso_date(body["arrival_date"], "arrival_date")
        if err:
            return err
        if not body.get("force"):
            why = _implausible_dates(None, _naive_dt(arrival_iso))
            if why:
                return jsonify({"ok": False, "error": why, "needs_force": True}), 400
    key = _norm_po_key(po_number)
    pending_cs = sum(float(e.get("qty") or 0)
                     for item in load_inventory().values()
                     for e in (item.get("on_order") or [])
                     if _norm_po_key(e.get("po_number") or "") == key)
    if status == "arrived" and not arrival_iso and pending_cs > 0:
        # A bare "Arrived" label on lines still on order said arrived on the
        # ledger (chases stopped) while the rollover held them forever.
        return jsonify({
            "ok": False, "po_number": po_number, "needs_arrival_date": True,
            "error": (f"PO {po_number} still has {pending_cs:g} cs on order; "
                      "marking it Arrived needs the arrival date (the day the "
                      "truck landed) so its cases move into on-hand."),
            "pending_cs": round(pending_cs, 2)}), 400
    if status == "cancelled":
        # "Cancelled" was a label only: the PO's pending lines stayed on
        # order and still rolled into on-hand on their date. Cancelling a PO
        # that has pending lines has to remove them and put the PO on the
        # ignore list (so a re-scan can't re-book it) -- that is
        # /api/admin/remove-po, which records what it removed and can be
        # undone with /api/admin/uncancel-po. Refuse here rather than leave a
        # cancelled PO that silently becomes stock.
        if pending_cs > 0:
            return jsonify({
                "ok": False, "po_number": po_number,
                "error": (f"PO {po_number} still has {pending_cs:g} cs on order; "
                          "marking it Cancelled would leave them to roll into "
                          "on-hand. Use Cancel PO (POST /api/admin/remove-po "
                          "{po_number, reason}) to remove them."),
                "use_endpoint": "/api/admin/remove-po",
                "pending_cs": round(pending_cs, 2)}), 400
    if status in NOT_ARRIVED_STATUSES and _has_arrived_rows(key):
        # Moving a freight-invoiced PO back on order contradicts the invoice:
        # same rule as the arrived-PO editor (the UI lock is not enough).
        locked = _freight_lock(po_number, body)
        if locked:
            return locked
    overrides = load_status_overrides()
    if status:
        overrides[key] = status
    else:
        overrides.pop(key, None)
    save_status_overrides(overrides)
    out = {"ok": True, "po_number": po_number, "key": key,
           "status": status or None}

    if status in NOT_ARRIVED_STATUSES or not status:
        inv = load_inventory()
        usage = load_usage()
        now_iso = datetime.now().isoformat()
        un = {"restored_lines": 0}
        if status:
            label = status.replace("_", " ").title()
            un = _unroll_po(po_number, inv, usage, now_iso=now_iso, keep_dates=True,
                            include_absorbed=True,
                            why=f"PO {po_number} set to {label}"
                                + (f" ({str(body.get('reason') or '').strip()})"
                                   if str(body.get("reason") or "").strip() else ""))
        # Not arrived (or back to computed): an earlier "Arrived" stamp on
        # lines that are still on order no longer stands -- it would keep
        # releasing the Lineage hold and roll the PO on that date.
        cleared = _clear_status_arrival(inv, key)
        if un["restored_lines"] or cleared:
            save_inventory_and_usage(inv, usage)
        if cleared:
            out["arrival_cleared_lines"] = cleared
        if un["restored_lines"]:
            out["moved_back_on_order"] = {
                "lines": un["restored_lines"],
                "cs": round(sum(l["qty"] for l in un["lines"]), 2),
                "onhand_removed_cs": un["removed_cs"],
                "delivery_reopened": un["delivery_reopened"],
                "detail": un["lines"],
                "warnings": un.get("warnings") or [],
            }
    elif arrival_iso:
        from datetime import timezone as _tz
        from core.util import dock_local_day
        inv = load_inventory()
        stamped = confirmed = 0
        now_utc = datetime.now(_tz.utc).isoformat()
        for item in inv.values():
            today_dock = dock_local_day(now_utc, item.get("warehouse") or "")
            for entry in (item.get("on_order") or []):
                if _norm_po_key(entry.get("po_number") or "") != key:
                    continue
                entry["arrival_date"] = arrival_iso
                entry["eta"] = arrival_iso
                entry["arrival_source"] = "operator"
                entry["arrival_from_status"] = True
                # The operator says it IS here: the one operator date that
                # releases a Lineage-tracked PO (_delivery_gate). A date still
                # ahead at the dock is an expectation, not a receipt -- like
                # the ship-date editor, it keeps the hold.
                if arrival_iso[:10] <= today_dock:
                    entry["arrival_confirmed"] = True
                    confirmed += 1
                else:
                    entry.pop("arrival_confirmed", None)
                entry.pop("rebooked_after_count", None)
                for k in ("transit_days", "transit_basis"):
                    entry.pop(k, None)
                stamped += 1
        if stamped:
            save_inventory(inv)
        out["arrival_stamped_lines"] = stamped
        out["arrival_confirmed"] = bool(stamped) and confirmed == stamped
        out["arrival_date"] = arrival_iso
        if stamped and confirmed < stamped:
            out["note"] = ("arrival date is in the future: recorded as the "
                           "expected arrival; the PO stays on order (and any "
                           "Lineage hold stays) until that day")
    return jsonify(out)


def _has_arrived_rows(key_norm: str) -> bool:
    """Does the PO have live rollover / absorbed rows (would un-roll)?"""
    return any((rollover_row_live(e) or absorbed_row_live(e))
               and _norm_po_key(e.get("po_number") or "") == key_norm
               for e in (load_usage() or []))


def _freight_lock(po_number: str, body: dict):
    """None when the PO is not freight-verified or the caller overrode it with
    a reason; else the refusal response. The freight invoice says the PO
    shipped and landed, so moving it back on order must be deliberate."""
    if _norm_po_key(po_number) not in (_freight_ship_date_index() or {}):
        return None
    if not body.get("override_freight"):
        return jsonify({
            "ok": False, "freight_verified": True,
            "error": "This PO is verified by a Lineage freight invoice. Re-send "
                     "with override_freight and a reason to move it back on "
                     "order anyway."}), 409
    if not str(body.get("reason") or "").strip():
        return jsonify({"ok": False,
                        "error": "override_freight requires a reason"}), 400
    return None


def _clear_status_arrival(inv: dict, key_norm: str) -> int:
    """Undo a set-status Arrived stamp on the PO's still-pending lines:
    drop the operator arrival / confirmation and restore the booked ETA (or
    the ship + transit estimate when a ship date is known). Returns the
    number of lines changed. Mutates ``inv``."""
    n = 0
    model = None
    for item in inv.values():
        for entry in (item.get("on_order") or []):
            if _norm_po_key(entry.get("po_number") or "") != key_norm:
                continue
            if not (entry.get("arrival_confirmed") or entry.get("arrival_from_status")):
                continue
            for k in ("arrival_confirmed", "arrival_from_status", "arrival_source",
                      "transit_days", "transit_basis"):
                entry.pop(k, None)
            entry["arrival_date"] = ""
            entry["eta"] = _booked_eta(entry, item.get("distributor") or "",
                                       item.get("warehouse") or "")
            ship = (entry.get("ship_date") or "").strip()
            if ship:
                from integrations import lead_times as LT
                from integrations.planning_config import transit_days_for
                if model is None:
                    try:
                        from blueprints.freight import current_lead_time_model
                        model = current_lead_time_model()["model"]
                    except Exception as exc:  # noqa: BLE001 -- defaults apply
                        _log_exc(exc, "lead-time model")
                        model = {}
                arr, tdays, tbasis = LT.estimate_arrival(
                    ship, item.get("distributor") or "", item.get("warehouse") or "",
                    model, transit_days_for)
                entry.update(arrival_date=arr, eta=arr, arrival_source="ship+transit",
                             transit_days=tdays, transit_basis=tbasis)
            n += 1
    return n


@pos_bp.route("/api/chefs-warehouse/pos")
def api_chefs_warehouse_pos():
    """List all Chefs Warehouse POs (active + arrived).

    Query params:
      ``status``  filter to "pending" (default), "arrived", "canceled",
                  or "all".

    A CW PO is "pending" until an operator sets a ship_date or
    arrival_date that's in the past, or marks it canceled. The Pending
    POs tab fetches the default (pending only).
    """
    from inventory_tracker import load_chefs_warehouse_pos, load_canceled_pos
    from integrations import po_delivery as _pd
    records = load_chefs_warehouse_pos()
    canceled = load_canceled_pos()
    try:
        from inventory_tracker import load_po_delivery
        tracking = load_po_delivery() or {}
    except Exception:  # noqa: BLE001 -- tracking is an overlay; never fatal
        tracking = {}

    status_filter = (request.args.get("status") or "pending").lower()
    freight_idx = _freight_ship_date_index()

    out = []
    now = datetime.now()
    for r in records:
        po_num = (r.get("po_number") or "").strip()
        if r.get("canceled") or po_num in canceled:
            status = "canceled"
        else:
            # Auto-ETA rule (2026-05-27): CW POs only auto-flip to
            # "arrived" off an OPERATOR-set arrival_date. The parser-set
            # eta (from the PDF's printed delivery date or a 30-day
            # fallback) is ignored for status — the vendor's promise of
            # when they'll deliver is not the same as confirmation that
            # the truck showed up. Operator types ship_date -> the
            # ship-date endpoint stores arrival_date = ship_date + 7d,
            # and that's what flips us to "arrived" past its date.
            #
            # Since the ship-date endpoint learned transit times it stores the
            # ship + transit ESTIMATE as arrival_date (arrival_source
            # "ship+transit"); that passing is not a delivery either. Only an
            # operator-given arrival (or a legacy record from before
            # arrival_source existed) or Lineage's confirmed delivery flips it.
            arrival_str = (r.get("arrival_date") or "").strip()
            arrival_dt = None
            if arrival_str:
                try:
                    arrival_dt = _naive_dt(arrival_str)
                except ValueError:
                    arrival_dt = None
            src_ok = cw_arrival_source_ok(
                r.get("arrival_source") if "arrival_source" in r else None,
                arrival_str)
            trk_st = (tracking.get(_pd.norm_po(po_num)) or {}).get("status") or ""
            if trk_st == "delivered" or (
                    arrival_dt and arrival_dt <= now and src_ok
                    and trk_st not in _pd.HOLD_STATUSES):
                status = "arrived"
            else:
                status = "pending"

        if status_filter != "all" and status != status_filter:
            continue

        item = _cw_po_summary(r)
        item["status"] = status
        # Backfill a missing ship date on ARRIVED CW POs from the freight
        # invoice index (links by PO #). Display-only; never persisted and
        # never recomputes arrival, so the computed status is untouched.
        if status == "arrived" and not (item.get("ship_date") or "").strip():
            sd = freight_idx.get(_norm_po_key(po_num))
            if sd:
                item["ship_date"] = sd
                item["ship_date_source"] = "freight"
        out.append(item)

    out.sort(key=lambda x: (x.get("ordered_at") or "", x.get("po_number") or ""))
    return jsonify({"ok": True, "count": len(out), "pos": out})


@pos_bp.route("/api/chefs-warehouse/ingest-pos", methods=["POST"])
@with_data_lock
def api_chefs_warehouse_ingest_pos():
    """Accept externally-parsed CW PO records and apply them.

    Used by the Cowork scheduled routine that fetches Graph mail
    directly: it pulls CW PDFs, parses them with the same parser, and
    POSTs the dict-form records here. Mirrors /api/email/ingest-events
    but for the CW-only channel.

    Request body:
        {
          "dry_run": false,
          "source":  "cowork-routine",
          "cw_pos":  [ <ChefsWarehousePO as dict>, ... ]
        }
    """
    import traceback as _tb
    try:
        from sync_inventory import _apply_cw_pos
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False,
                        "error": _safe_err(exc, "import")}), 500
    body, err = _json_body()
    if err:
        return err
    dry_run = bool(body.get("dry_run", False))
    source = str(body.get("source") or "external").strip() or "external"
    cw_pos_raw = body.get("cw_pos") or []
    if not isinstance(cw_pos_raw, list):
        return jsonify({"ok": False, "error": "cw_pos must be a list"}), 400
    try:
        report = _apply_cw_pos(cw_pos_raw, dry_run=dry_run, source=source)
    except Exception as exc:  # noqa: BLE001
        return jsonify({
            "ok": False,
            "error": _safe_err(exc),
            "traceback": "",
        }), 500
    return jsonify({"ok": True, "dry_run": dry_run, "report": report})


@pos_bp.route("/api/chefs-warehouse/ship-date", methods=["POST"])
@with_data_lock
def api_chefs_warehouse_ship_date():
    """Set / clear ship_date (and the derived arrival_date) on a CW PO.

    Body: ``{"po_number": "...", "ship_date": "YYYY-MM-DD" | ""}``.
    arrival_date is set to ship_date + 7 days (CW transit lead) to
    match the on_order convention; clearing ship_date also clears it.
    """
    from datetime import timedelta
    from inventory_tracker import (
        load_chefs_warehouse_pos, save_chefs_warehouse_pos,
    )
    body, err = _json_body()
    if err:
        return err
    fields = {}
    for f in ("po_number", "ship_date", "arrival_date"):
        fields[f], err = _str_field(body, f)
        if err:
            return err
    po_number, ship_iso = fields["po_number"], fields["ship_date"]
    if not po_number:
        return jsonify({"ok": False, "error": "po_number required"}), 400

    arrival_raw = fields["arrival_date"]
    if ship_iso:
        try:
            ship_dt = _naive_dt(ship_iso)
        except ValueError:
            return jsonify({"ok": False,
                            "error": "ship_date must be YYYY-MM-DD"}), 400
        ship_iso = ship_dt.isoformat()
        try:
            from blueprints.freight import current_lead_time_model
            _model = current_lead_time_model()["model"]
        except Exception as exc:  # noqa: BLE001 -- defaults still apply
            _log_exc(exc, "lead-time model")
            _model = {}
        from integrations import lead_times as LT
        from integrations.planning_config import transit_days_for
        _rec = next((r for r in load_chefs_warehouse_pos()
                     if (r.get("po_number") or "").strip() == po_number), {})
        arrival_iso, transit_days, transit_basis = LT.estimate_arrival(
            ship_iso, "Chefs Warehouse", _rec.get("warehouse") or "", _model,
            transit_days_for)
        arrival_source = "ship+transit"
        if arrival_raw:
            # A CW truck that lands on day 5 or day 9 could not be recorded;
            # status flipped at ship+7 regardless. Mirror /api/on-order/ship-date.
            try:
                arrival_iso = _naive_dt(arrival_raw).isoformat()
            except ValueError:
                return jsonify({"ok": False,
                                "error": "arrival_date must be YYYY-MM-DD"}), 400
            arrival_source, transit_days, transit_basis = "operator", None, ""
        if not body.get("force"):
            why = _implausible_dates(
                ship_dt, _naive_dt(arrival_iso) if arrival_raw else None)
            if why:
                return jsonify({"ok": False, "error": why, "needs_force": True}), 400
    else:
        ship_iso = ""
        arrival_iso = ""
        arrival_source, transit_days, transit_basis = "", None, ""

    records = load_chefs_warehouse_pos()
    found = False
    for r in records:
        if (r.get("po_number") or "").strip() != po_number:
            continue
        r["ship_date"]    = ship_iso
        r["arrival_date"] = arrival_iso
        r["arrival_source"] = arrival_source
        r["transit_days"] = transit_days
        r["transit_basis"] = transit_basis
        r["updated_at"]   = datetime.now().isoformat()
        found = True
    if not found:
        return jsonify({"ok": False,
                        "error": f"PO {po_number} not found in CW POs"}), 404
    save_chefs_warehouse_pos(records)
    return jsonify({
        "ok": True,
        "po_number": po_number,
        "ship_date": ship_iso,
        "arrival_date": arrival_iso,
        "arrival_source": arrival_source,
        "transit_days": transit_days,
        "transit_basis": transit_basis,
    })


@pos_bp.route("/api/chefs-warehouse/cancel", methods=["POST"])
@with_data_lock
def api_chefs_warehouse_cancel():
    """Mark a CW PO canceled. Removes it from the default Pending POs
    list and adds the PO# to the shared canceled-POs ignore list so a
    re-scan of the same source email doesn't re-add it.
    """
    from inventory_tracker import (
        load_chefs_warehouse_pos, save_chefs_warehouse_pos,
        load_canceled_pos, save_canceled_pos,
    )
    body, err = _json_body()
    if err:
        return err
    po_number, err = _str_field(body, "po_number")
    if err:
        return err
    reason, err = _str_field(body, "reason", "canceled by distributor")
    if err:
        return err
    if not po_number:
        return jsonify({"ok": False, "error": "po_number required"}), 400

    records = load_chefs_warehouse_pos()
    found = False
    for r in records:
        if (r.get("po_number") or "").strip() != po_number:
            continue
        r["canceled"]        = True
        r["canceled_at"]     = datetime.now().isoformat(timespec="seconds")
        r["canceled_reason"] = reason
        found = True
    if found:
        # Never write the file back when nothing changed: a torn read that
        # came up empty would otherwise be saved over the real list.
        save_chefs_warehouse_pos(records)

    canceled = load_canceled_pos()
    canceled[po_number] = {
        "canceled_at": datetime.now().isoformat(timespec="seconds"),
        "reason":      reason,
        "distributor": "Chefs Warehouse",
    }
    save_canceled_pos(canceled)

    return jsonify({
        "ok": True,
        "po_number": po_number,
        "found_in_cw_file": found,
        "added_to_ignore_list": True,
    })


@pos_bp.route("/api/arrived-pos")
def api_arrived_pos():
    """List arrived inventory-side POs reconstructed from the usage log.

    Groups usage rows with source=="on_order_rollover" by po_number and
    enriches each group with the distributor / warehouse pulled from the
    SKU's current inventory record. Chefs Warehouse POs are intentionally
    excluded here — they're served (arrived + active) by
    /api/chefs-warehouse/pos.

    Each group matches the shape the Pending POs frontend expects:
      po_number, po_revision, distributor, warehouse, ordered_at (best
      effort), eta, ship_date, arrival_date, total_cs, lines[], status.
    """
    import re as _re
    from inventory_tracker import load_inventory, load_usage

    inv = load_inventory()
    meta = {}
    for key, item in inv.items():
        meta[key] = {
            "distributor": item.get("distributor") or "",
            "warehouse":   item.get("warehouse") or "",
            "name":        item.get("name") or key,
        }

    groups: dict = {}
    for e in (load_usage() or []):
        absorbed = absorbed_row_live(e)
        if not (rollover_row_live(e) or absorbed):
            continue
        po = (e.get("po_number") or "").strip()
        if not po:
            continue
        m = meta.get(e.get("item_key") or "", {})
        g = groups.get(po)
        if g is None:
            g = groups[po] = {
                "po_number":    po,
                "po_revision":  e.get("po_revision") or "",
                "distributor":  m.get("distributor") or "",
                "warehouse":    m.get("warehouse") or "",
                "ordered_at":   e.get("ordered_at") or "",
                "eta":          "",
                "ship_date":    e.get("ship_date") or "",
                # Filled below: the max rollover trigger, else the max row
                # timestamp. Seeding it with the first row's timestamp hid
                # every trigger earlier than that timestamp.
                "arrival_date": "",
                "_trig": "",
                "_ts": "",
                "rolled_at":    "",
                "total_cs":     0.0,
                "lines":        [],
                "status":       "arrived",
            }
        qty = absorbed_row_qty(e) if absorbed else abs(float(e.get("amount") or 0))
        g["total_cs"] += qty
        name = m.get("name") or e.get("item_name") or ""
        variety = name.split(" Bagel")[0] if " Bagel" in name else name
        g["lines"].append({
            "variety":  variety,
            "name":     name,
            "qty":      qty,
            "unit":     e.get("unit") or "cs",
            "item_key": e.get("item_key") or "",
        })
        # arrival_date = the date the PO was treated as delivered (the
        # rollover trigger), which is what the count-absorption rule and
        # /api/pos/arrived/adjust evaluate. The rollover row's timestamp is
        # when the pass happened to run (lazily, on a read) -- keep it as
        # rolled_at.
        trig = (e.get("arrival_date") or "").strip()
        ts = e.get("timestamp") or ""
        if trig > g["_trig"]:
            g["_trig"] = trig
        if ts > g["_ts"]:
            g["_ts"] = ts
        g["arrival_date"] = g["_trig"] or g["_ts"]
        if ts > (g.get("rolled_at") or ""):
            g["rolled_at"] = ts
        # First non-empty distributor / warehouse wins (lines may map to
        # SKUs that lost their metadata; keep the first useful one).
        if not g["distributor"] and m.get("distributor"):
            g["distributor"] = m["distributor"]
        if not g["warehouse"] and m.get("warehouse"):
            g["warehouse"] = m["warehouse"]
        # The rollover note carries "(ETA YYYY-MM-DD)" — surface it.
        if not g["eta"]:
            mm = _re.search(r"ETA (\d{4}-\d{2}-\d{2})", e.get("note") or "")
            if mm:
                g["eta"] = mm.group(1)

    out = list(groups.values())
    for g in out:
        g["total_cs"] = round(g["total_cs"], 2)
        g.pop("_trig", None)
        g.pop("_ts", None)

    # Backfill missing ship dates from the Lineage freight invoices,
    # linked by PO number. Display-only enrichment — nothing is persisted.
    freight_idx = _freight_ship_date_index()
    backfilled = 0
    for g in out:
        if (g.get("ship_date") or "").strip():
            continue
        sd = freight_idx.get(_norm_po_key(g.get("po_number") or ""))
        if sd:
            g["ship_date"] = sd
            g["ship_date_source"] = "freight"
            backfilled += 1

    # Newest arrivals first.
    out.sort(key=lambda x: (x.get("arrival_date") or "", x.get("po_number") or ""),
             reverse=True)
    return jsonify({"ok": True, "count": len(out),
                    "ship_date_backfilled": backfilled, "pos": out})


def _present_po_numbers() -> set:
    """Every PO number visible on the Pending POs dashboard: on_order (pending
    USF/Cheney) + on_order_rollover usage rows (arrived USF/Cheney) + the Chefs
    Warehouse store (all statuses). Read-only."""
    from inventory_tracker import (
        load_inventory, load_usage, load_chefs_warehouse_pos,
    )
    present = set()
    for item in load_inventory().values():
        for o in (item.get("on_order") or []):
            po = str(o.get("po_number") or "").strip()
            if po:
                present.add(po)
    for e in (load_usage() or []):
        if rollover_row_live(e) or absorbed_row_live(e):
            po = str(e.get("po_number") or "").strip()
            if po:
                present.add(po)
    for r in load_chefs_warehouse_pos():
        po = str(r.get("po_number") or "").strip()
        if po:
            present.add(po)
    return present


@pos_bp.route("/api/pos/reconcile", methods=["POST"])
def api_pos_reconcile():
    """Read-only PO gap check / reconciliation (missing-PO alert).

    POST {"pos": [{"po_number", "distributor", "warehouse", "date"}, ...]} -- the
    EXPECTED set of POs (e.g. parsed from H&H's net-chef invoice PDFs). Returns
    which expected POs are already on the Pending POs dashboard (pending,
    arrived, or in the Chefs Warehouse store) and which are MISSING (slipped
    through). Ingests nothing and never modifies data -- it only flags gaps so
    they can be reconciled.
    """
    from inventory_tracker import reconcile_po_list
    body, err = _json_body()
    if err:
        return err
    expected = body.get("pos") or []
    if not isinstance(expected, list):
        return jsonify({"ok": False, "error": "pos must be a list"}), 400
    present_set = _present_po_numbers()
    present, missing = reconcile_po_list(expected, present_set)
    return jsonify({
        "ok": True,
        "expected_count": len(expected),
        "present_count": len(present),
        "missing_count": len(missing),
        "missing": missing,
        "dashboard_po_count": len(present_set),
    })


# ---------------------------------------------------------------------------
# Canonical PO ledger (Phase 2 of the data consolidation / production planner).
# ONE record per PO assembled from every source the dashboard unions today:
# pending USF/Cheney (inventory on_order), arrived USF/Cheney (usage rollover),
# and the Chefs Warehouse store -- plus canceled/override status, freight
# actual ship dates, provenance, and the warehouse transfer group. Read-only;
# the single source-of-truth VIEW the planner consumes. Write paths are
# unchanged (Phase 2b will migrate them onto this ledger and retire the
# fragments).
# ---------------------------------------------------------------------------

def _ledger_variety(name: str) -> str:
    name = name or ""
    return name.split(" Bagel")[0].strip() if " Bagel" in name else name


def _date_le(iso_s: str, now, warehouse: str = "") -> bool:
    """Has the stamp ``iso_s`` been reached by ``now`` (naive server-local)?

    A DATE (bare "YYYY-MM-DD", or a naive stamp at exactly 00:00 -- what the
    ship-date / arrival routes store) is a day AT THE WAREHOUSE'S DOCK: it is
    reached at the dock's midnight, not the server's. Render runs in UTC, so
    from ~7 pm Eastern a ship date of "tomorrow" (dock) was already "today"
    on the server clock and the ledger called a PO that had not shipped yet
    in_transit. Timed stamps are compared as instants, as before."""
    iso_s = (iso_s or "").strip()
    if not iso_s:
        return False
    try:
        dt = _naive_dt(iso_s)
    except (ValueError, TypeError):
        return False
    is_date = (len(iso_s) == 10 or (
        "+" not in iso_s[10:] and not iso_s.upper().endswith("Z")
        and "-" not in iso_s[10:]
        and (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0)))
    if is_date and warehouse:
        try:
            from core.util import dock_midnight_naive
            dt = dock_midnight_naive(dt, warehouse)
        except Exception:  # noqa: BLE001 -- unknown zone: the day's own 00:00
            pass
    try:
        return dt <= now
    except TypeError:
        return False


# Since 10/22 every operator-entered Chefs Warehouse ship date stored its
# ship + transit ESTIMATE as arrival_source "ship+transit", and those used to
# flip to arrived once the date passed. Requiring a confirmation for them
# retroactively would turn every such CW PO without a Lineage "delivered"
# record back to pending / in transit. Estimates dated BEFORE this cutoff keep
# the old "passed date = arrived" rule; from the cutoff on, a ship + transit
# estimate needs the operator's arrival or Lineage's confirmed delivery.
CW_ESTIMATE_ARRIVAL_CUTOFF = "2026-12-02"


def cw_arrival_source_ok(source, arrival_date) -> bool:
    """May a Chefs Warehouse record's PASSED arrival_date call it arrived?

    ``source`` is the record's arrival_source, or None for a legacy record
    written before arrival_source existed. True for an operator-given
    arrival, a legacy record, or a ship + transit estimate dated before
    CW_ESTIMATE_ARRIVAL_CUTOFF (grandfathered). A re-ingest of the PO keeps
    the stored arrival_source (sync_inventory._apply_cw_pos), so an
    estimate never turns into a "legacy" record."""
    if source is None or (source or "") == "operator":
        return True
    if (source or "") == "ship+transit":
        day = str(arrival_date or "").strip()[:10]
        return bool(day) and day < CW_ESTIMATE_ARRIVAL_CUTOFF
    return False


def _entry_would_roll(entry: dict, item: dict, tracking: dict, tracking_ok: bool,
                      overrides: dict, now) -> bool:
    """Would inventory_tracker._rollover_on_order promote this pending entry
    right now? Mirrors its hold checks (Lineage hold / unreadable hold,
    not-arrived status with no real date, re-booked after a count, no
    trigger, trigger not yet reached at the dock). The ledger may only call
    a still-pending PO arrived when this is true for its lines -- a passed
    date alone said "arrived" for POs the rollover kept holding, which
    stopped the chases and hid the po-stuck alert."""
    from inventory_tracker import (_delivery_gate, _delivery_time_known,
                                   _lineage_hold_check, _rollover_trigger)
    from core.util import dock_midnight_naive
    wh = item.get("warehouse") or ""
    try:
        if _lineage_hold_check(entry, tracking, tracking_ok) == "hold":
            return False
        # The SKU's warehouse fixes the day of a date-only confirmation
        # exactly as the rollover does -- without it the ledger and the
        # rollover could disagree on which day a delivery landed.
        gate, delivered_at = _delivery_gate(entry, tracking, wh)
        exact = (gate == "delivered" and delivered_at is not None
                 and _delivery_time_known(entry, tracking))
    except Exception:  # noqa: BLE001 -- unknown means held
        return False
    if gate == "hold":
        return False
    if (gate != "delivered" and not (entry.get("arrival_date") or "").strip()
            and overrides.get(_norm_po_key(entry.get("po_number") or ""))
            in NOT_ARRIVED_STATUSES):
        return False
    if entry.get("rebooked_after_count") and gate != "delivered":
        return False
    trigger = delivered_at if (gate == "delivered" and delivered_at is not None) \
        else _rollover_trigger(entry)
    if trigger is None:
        return False
    if not exact and (trigger.hour, trigger.minute, trigger.second) == (0, 0, 0):
        trigger = dock_midnight_naive(trigger, wh)
    return trigger <= now


def build_po_ledger() -> list:
    """Assemble one canonical record per PO across all sources. Pure read."""
    from inventory_tracker import (
        load_inventory, load_usage, load_chefs_warehouse_pos,
        load_canceled_pos, load_status_overrides, load_po_delivery,
    )
    from integrations.planning_config import transfer_group_for
    from integrations import po_delivery as _pd

    now = datetime.now()
    canceled = load_canceled_pos() or {}
    # Same normalised matching as sync_inventory._apply_events' canceled filter.
    canceled_norm = {_norm_po_key(k): v for k, v in canceled.items()}
    tracking_ok = True
    try:
        tracking = load_po_delivery()
        if not isinstance(tracking, dict):
            raise TypeError("po_delivery.json is not an object")
    except Exception:  # noqa: BLE001 -- tracking is an overlay; never fatal
        tracking, tracking_ok = {}, False
    try:
        from inventory_tracker import load_po_delivery_threads
        _unmatched = _unmatched_by_po(load_po_delivery_threads() or {})
    except Exception:  # noqa: BLE001 -- an overlay too
        _unmatched = {}
    overrides = load_status_overrides() or {}
    freight_idx = _freight_ship_date_index()
    recs: dict = {}

    def _rec(po):
        return recs.setdefault(po, {
            "po_number": po, "po_revision": "", "distributor": "", "warehouse": "",
            "ordered_at": "", "eta": "", "ship_date": "", "ship_date_source": "",
            "arrival_date": "", "total_cs": 0.0, "lines": [], "sources": set(),
            "dc_code": "",
            "_pending": False, "_arrived": False, "_canceled": False,
        })

    # 1) pending USF/Cheney -- inventory on_order
    inv = load_inventory()
    for key, item in inv.items():
        for o in (item.get("on_order") or []):
            po = (o.get("po_number") or "").strip()
            if not po:
                continue
            r = _rec(po); r["sources"].add("on_order"); r["_pending"] = True
            r["distributor"] = r["distributor"] or (item.get("distributor") or "")
            r["warehouse"] = r["warehouse"] or (item.get("warehouse") or "")
            r["po_revision"] = r["po_revision"] or (o.get("po_revision") or "")
            r["ordered_at"] = r["ordered_at"] or (o.get("ordered_at") or "")
            r["eta"] = r["eta"] or (o.get("eta") or "")
            if o.get("ship_date") and not r["ship_date"]:
                r["ship_date"] = o["ship_date"]; r["ship_date_source"] = "operator"
            if o.get("arrival_date") and not r["arrival_date"]:
                r["arrival_date"] = o["arrival_date"]
                r["_arrival_source"] = o.get("arrival_source") or ""
                if o.get("transit_days") is not None:
                    r["transit_days"] = o.get("transit_days")
                    r["transit_basis"] = o.get("transit_basis") or ""
            qty = float(o.get("qty") or 0); r["total_cs"] += qty
            r["lines"].append({"variety": _ledger_variety(item.get("name") or key),
                               "qty": qty, "unit": o.get("unit") or "cs",
                               "item_key": key})
            if o.get("rebooked_after_count"):
                # Held out of on-hand until confirmed (_rollover_on_order).
                r["rebooked_after_count"] = o["rebooked_after_count"]
            if not _entry_would_roll(o, item, tracking, tracking_ok, overrides, now):
                r["_held_line"] = True

    # 2) arrived USF/Cheney -- usage rollover rows grouped by PO
    meta = {k: {"distributor": it.get("distributor") or "",
                "warehouse": it.get("warehouse") or "",
                "name": it.get("name") or k} for k, it in inv.items()}
    arr: dict = {}
    for e in (load_usage() or []):
        # Skips superseded arrivals too, or a revised PO renders its old and
        # new lines side by side -- 2753463T showed 6 lines / 336 cs for a
        # 3-line, 168 cs PO.
        #
        # An ABSORBED line (arrived, but a count already contained it, so it
        # never moved on-hand) is still an arrived PO line. Leaving it out made
        # a fully-absorbed PO disappear from the ledger and the Pending POs
        # tab altogether (Houston 393072B2, 2026-10-20).
        absorbed = absorbed_row_live(e)
        if not (rollover_row_live(e) or absorbed):
            continue
        po = (e.get("po_number") or "").strip()
        if not po:
            continue
        m = meta.get(e.get("item_key") or "", {})
        g = arr.setdefault(po, {"distributor": "", "warehouse": "",
                                "ordered_at": e.get("ordered_at") or "",
                                "arrival_date": "", "ship_date": "", "eta": "",
                                "rolled_at": "",
                                "total_cs": 0.0, "lines": []})
        qty = absorbed_row_qty(e) if absorbed else abs(float(e.get("amount") or 0))
        g["total_cs"] += qty
        line = {"variety": _ledger_variety(m.get("name") or ""),
                "qty": qty, "unit": e.get("unit") or "cs",
                "item_key": e.get("item_key") or ""}
        if absorbed:
            line["absorbed"] = True
        g["lines"].append(line)
        if not g["warehouse"] and e.get("warehouse"):
            g["warehouse"] = e["warehouse"]
        if not g["ordered_at"] and e.get("ordered_at"):
            g["ordered_at"] = e["ordered_at"]
        g["distributor"] = g["distributor"] or m.get("distributor") or ""
        g["warehouse"] = g["warehouse"] or m.get("warehouse") or ""
        ts = e.get("timestamp") or ""
        trig = (e.get("arrival_date") or "").strip()
        # arrival_date = the rollover TRIGGER (the date the PO was treated as
        # delivered), the same date the count-absorption rule and
        # /api/pos/arrived/adjust evaluate; the row timestamp is only when a
        # read happened to run the rollover pass.
        if trig > g.get("_trig", ""):
            g["_trig"] = trig
        if ts > g.get("_ts", ""):
            g["_ts"] = ts
        g["arrival_date"] = g.get("_trig") or g.get("_ts") or ""
        if ts > (g.get("rolled_at") or ""):
            g["rolled_at"] = ts
        # The rollover row carries the ship date the PO was booked with, and the
        # trigger date it arrived on. Without these the Pending POs tab renders
        # an arrived PO with an arrival date but a blank Ship column, even though
        # /api/arrived-pos has always surfaced both from the same rows.
        if not g["ship_date"] and e.get("ship_date"):
            g["ship_date"] = e["ship_date"]
        if not g["eta"]:
            g["eta"] = trig
    for po, g in arr.items():
        r = _rec(po); r["sources"].add("usage_rollover"); r["_arrived"] = True
        r["distributor"] = r["distributor"] or g["distributor"]
        r["warehouse"] = r["warehouse"] or g["warehouse"]
        r["ordered_at"] = r["ordered_at"] or g["ordered_at"]
        r["arrival_date"] = r["arrival_date"] or g["arrival_date"]
        r["eta"] = r["eta"] or g["eta"]
        if g["ship_date"] and not r["ship_date"]:
            r["ship_date"] = g["ship_date"]; r["ship_date_source"] = "operator"
        r["rolled_at"] = g.get("rolled_at") or ""
        if not r["_pending"]:   # use the arrived snapshot only if not still pending
            r["total_cs"] = g["total_cs"]; r["lines"] = g["lines"]
        else:
            # Part of the PO rolled over, part is still pending (a revision
            # added a SKU after arrival, or a per-SKU ship date). Show BOTH
            # halves, and let the pending half decide the status below.
            r["partial"] = True
            r["total_cs"] += g["total_cs"]
            r["lines"] = list(r["lines"]) + [dict(l, arrived=True) for l in g["lines"]]

    # 3) Chefs Warehouse store
    for cw in load_chefs_warehouse_pos():
        sm = _cw_po_summary(cw)
        po = (sm.get("po_number") or "").strip()
        if not po:
            continue
        r = _rec(po); r["sources"].add("cw_store")
        r["distributor"] = "Chefs Warehouse"
        r["warehouse"] = r["warehouse"] or sm.get("warehouse") or ""
        r["po_revision"] = r["po_revision"] or sm.get("po_revision") or ""
        r["ordered_at"] = r["ordered_at"] or sm.get("ordered_at") or ""
        r["eta"] = r["eta"] or sm.get("eta") or ""
        if sm.get("ship_date") and not r["ship_date"]:
            r["ship_date"] = sm["ship_date"]; r["ship_date_source"] = "operator"
        if sm.get("arrival_date") and not r["arrival_date"]:
            r["arrival_date"] = sm["arrival_date"]
            r["_arrival_source"] = cw.get("arrival_source") or ""
            # None = a legacy record written before arrival_source existed.
            r["_cw_src"] = cw.get("arrival_source") if "arrival_source" in cw else None
            if cw.get("transit_days") is not None:
                r["transit_days"] = cw.get("transit_days")
                r["transit_basis"] = cw.get("transit_basis") or ""
        r["total_cs"] = sm.get("total_cs") or r["total_cs"]
        r["lines"] = sm.get("lines") or r["lines"]
        r["dc_code"] = r["dc_code"] or (sm.get("dc_code") or "")
        if cw.get("canceled"):
            r["_canceled"] = True

    # 4) freight actual ship dates (authoritative) + status + transfer group
    out = []
    for po, r in recs.items():
        sd = freight_idx.get(_norm_po_key(po))
        if sd:
            r["ship_date"] = sd; r["ship_date_source"] = "freight"; r["sources"].add("freight")
        # Lineage delivery tracking (blueprints/delivery.py): the appointment
        # Lineage booked is the arrival to show, a confirmed delivery is the
        # real arrival, and until that confirmation a passed date does NOT
        # make the PO arrived -- the rollover holds it too.
        held = False
        trk = tracking.get(_pd.norm_po(po))
        if trk and trk.get("status") != "released":
            from datetime import timezone as _tz
            dsum = _pd.summary(trk, datetime.now(_tz.utc))
            dsum["unmatched"] = _unmatched_for(trk, _unmatched.get(_pd.norm_po(po)) or [],
                                               datetime.now(_tz.utc))
            r["delivery"] = dsum
            if dsum["status"] == "scheduled" and dsum["delivery_appt_local"]:
                r["arrival_date"] = dsum["delivery_appt_local"]
                r["eta"] = dsum["delivery_appt_local"]
            elif dsum["status"] == "delivered" and dsum["delivered_local"]:
                r["arrival_date"] = dsum["delivered_local"]
            if dsum["pickup_at"] and r.get("ship_date_source") != "freight":
                r["ship_date"] = _pd.wall_time(dsum["pickup_at"])
                r["ship_date_source"] = "lineage"
            held = dsum["status"] in _pd.HOLD_STATUSES
        # How the Arrival date was obtained, for the Pending tab to say so.
        dst = (r.get("delivery") or {}).get("status")
        _asrc = r.pop("_arrival_source", "")
        if dst == "delivered":
            r["arrival_kind"] = "delivered"
        elif dst == "scheduled" and (r.get("delivery") or {}).get("delivery_appt_local"):
            r["arrival_kind"] = "lineage_appt"
        elif r.get("_arrived"):
            r["arrival_kind"] = "arrived"
        elif _asrc in ("operator", "lineage", "lineage-delivered", "sibling-lines"):
            r["arrival_kind"] = "operator" if _asrc == "operator" else "lineage_appt"
        elif r.get("arrival_date") and r.get("ship_date"):
            r["arrival_kind"] = "estimate"
        elif r.get("arrival_date"):
            r["arrival_kind"] = "eta"
        else:
            r["arrival_kind"] = ""
        if r["arrival_kind"] != "estimate":
            r.pop("transit_days", None)
            r.pop("transit_basis", None)
        ov = overrides.get(_norm_po_key(po)) or overrides.get(po)
        _cx = canceled.get(po)
        if _cx is None:
            _cx = canceled_norm.get(_norm_po_key(po))
        if _cx is not None and not isinstance(_cx, dict):
            _cx = {}                    # legacy entry: canceled, no details
        # "In transit" means it has SHIPPED: a ship date still in the future
        # (Chicago 7402733Y / Alcoa 7236706H on 10-22, shipping 10-23) is
        # pending. The Pending tab computes its own In Production / In Transit
        # display; this is what the planner and the ledger API read.
        _shipped = _date_le(r.get("ship_date"), now, r.get("warehouse") or "")
        _ov_cx = ov in ("cancelled", "canceled")
        _cw_src = r.pop("_cw_src", None)
        _held_line = r.pop("_held_line", False) or held
        if r["_canceled"] and not r["_arrived"]:
            status = "canceled"
        elif (_cx is not None or _ov_cx or r["_canceled"]) and r["_arrived"]:
            # Canceled after part (or all) of it ARRIVED. The arrived lines are
            # real cases in on-hand -- calling the PO "canceled" said they were
            # not. Show it as arrived with only its arrived lines (remove-po
            # dropped the pending ones) and flag the canceled remainder. The
            # same holds for a Cancelled status set on an arrived PO.
            status = "arrived"
            _cxd = _cx or {}
            _rm = _cxd.get("removed_rows") or []
            r["canceled_remainder"] = {
                "canceled_at": _cxd.get("canceled_at") or "",
                "reason": _cxd.get("reason") or (
                    "marked Cancelled on the Pending POs tab" if _ov_cx else ""),
                "removed_entries": _cxd.get("removed_entries"),
                "removed_cs": round(sum(float((x.get("entry") or {}).get("qty") or 0)
                                        for x in _rm), 2) if _rm else None,
            }
        elif _cx is not None or _ov_cx:
            status = "canceled"
        elif ov and not (ov == "arrived" and r["_pending"]):
            # An "Arrived" label on a PO whose lines are still on order is not
            # an arrival: the rollover keeps them pending (no arrival date, or
            # a hold), so the ledger must too -- else chases stop and nothing
            # ever flags it.
            status = ov
        elif r["_pending"] and (r["_arrived"] or _held_line
                                or not _date_le(r.get("arrival_date"), now,
                                              r.get("warehouse") or "")):
            # Lines the rollover still holds (Lineage hold or an unreadable
            # one, re-booked after a count, a not-arrived status, a trigger
            # not reached at the dock) are NOT arrived, whatever their dates
            # say. Partially-rolled POs land here too.
            status = "in_transit" if _shipped else "pending"
        elif r["_arrived"] or r["_pending"] or (
                not held and _date_le(r.get("arrival_date"), now,
                                     r.get("warehouse") or "")
                # A Chefs Warehouse record flips only on an arrival the
                # operator gave (or a legacy record), or Lineage's confirmed
                # delivery -- a ship + transit estimate passing is not one.
                and (dst == "delivered"
                     or cw_arrival_source_ok(_cw_src, r.get("arrival_date")))):
            status = "arrived"
        elif _shipped:
            status = "in_transit"
        else:
            status = "pending"
        r["status"] = status
        r["override"] = ov or ""
        _ss = r["sources"]
        r["source_kind"] = ("chefs_warehouse" if "cw_store" in _ss
                             else "arrived" if ("usage_rollover" in _ss and "on_order" not in _ss)
                             else "inventory")
        r["transfer_group"] = transfer_group_for(r.get("warehouse") or "")
        # How long it has been held, whether a person needs to look, and
        # whether the last count already contains it (integrations/po_health).
        try:
            from datetime import timezone as _tz2
            from integrations import po_health as _ph
            _now_utc = datetime.now(_tz2.utc)
            _live_trk = trk if (trk and trk.get("status") != "released") else None
            r.update(_ph.hold_state(r, _live_trk, _now_utc,
                                    pending=r["_pending"] or not r["_arrived"]))
            r["suggest_absorb"] = (_ph.suggest_absorb(r, inv, _live_trk, _now_utc)
                                   if r["_pending"] else None)
        except Exception as exc:  # noqa: BLE001 -- an overlay; never fatal
            _log_exc(exc, "ledger hold_state")
            r.setdefault("held_days", 0)
            r.setdefault("stuck", False)
            r.setdefault("stuck_reason", "")
            r.setdefault("hold_kind", "")
            r["suggest_absorb"] = None
        r["total_cs"] = round(float(r.get("total_cs") or 0), 2)
        r["sources"] = sorted(r["sources"])
        for k in ("_pending", "_arrived", "_canceled"):
            r.pop(k, None)
        out.append(r)
    # What the bakery has already baked for each PO (Daily Production
    # sheets): {baked_cs, by_variety, dates, last_date, lots}. The planner
    # nets it out of the to-bake queue and the Pending POs row shows it.
    try:
        from integrations.production_store import baked_for_ledger
        _baked = baked_for_ledger()
    except Exception:  # noqa: BLE001 -- an overlay; never fatal to the ledger
        _baked = {}
    try:
        from core.util import business_today
        from integrations.po_shipping import shipped_verdict
        _today = business_today()
    except Exception:  # noqa: BLE001
        shipped_verdict = None
    for r in out:
        r["production"] = _baked.get(_norm_po_key(r.get("po_number") or ""))
        # The Planner's "really shipped?" rule, so both tabs agree.
        if shipped_verdict is not None:
            try:
                r["shipping"] = shipped_verdict(r, _today)
            except Exception:  # noqa: BLE001 -- an overlay; never fatal
                r["shipping"] = None
    out.sort(key=lambda x: (x.get("status") or "", x.get("ordered_at") or "", x.get("po_number") or ""))
    return out


@pos_bp.route("/api/pos/ledger")
def api_pos_ledger():
    """Canonical PO ledger -- one record per PO across pending (on_order),
    arrived (usage rollover), and the Chefs Warehouse store, with status,
    provenance, freight-actual ship dates, and transfer group. Optional
    ?status= and ?distributor= filters. Read-only; gated by the auth hook."""
    ledger = build_po_ledger()
    by_status = {}
    by_distributor = {}
    for r in ledger:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        d = r.get("distributor") or "?"
        by_distributor[d] = by_distributor.get(d, 0) + 1
    status = (request.args.get("status") or "").strip().lower() or None
    dist = (request.args.get("distributor") or "").strip().lower() or None
    if status:
        ledger = [r for r in ledger if (r.get("status") or "").lower() == status]
    if dist:
        ledger = [r for r in ledger if (r.get("distributor") or "").lower() == dist]
    return jsonify({"ok": True, "count": len(ledger),
                    "by_status": by_status, "by_distributor": by_distributor,
                    "pos": ledger})


# ---------------------------------------------------------------------------
# Cheney 810 invoices as an independent usage check
# ---------------------------------------------------------------------------

@pos_bp.route("/api/ingest/cheney-810", methods=["POST"])
def api_ingest_cheney_810():
    """Store the H&H bagel lines of Cheney EDI 810 invoices
    (integrations/cheney_810_store.py). Idempotent by invoice + line.

    Body: the raw EDI text (text/plain), or JSON {"edi": "<text>"} /
    {"invoices": [<edi_810.parse_810 output>]}. Query: ?dry_run=1,
    ?filename=<name>. Token / session gated like every /api/ route. Never
    touches inventory -- it only feeds GET /api/usage/cheney-crosscheck.
    """
    from integrations import cheney_810_store as store
    from integrations.edi_810 import parse_810, summarize
    try:
        dry_run = (request.args.get("dry_run") or "0").lower() in ("1", "true", "yes")
        filename = (request.args.get("filename") or "").strip()[:200]
        invoices = None
        if request.is_json:
            body = request.get_json(silent=True) or {}
            if not isinstance(body, dict):
                return jsonify({"ok": False,
                                "error": "JSON body must be an object"}), 400
            dry_run = dry_run or bool(body.get("dry_run"))
            filename = filename or str(body.get("filename") or "")[:200]
            if isinstance(body.get("invoices"), list):
                invoices = body["invoices"]
            elif body.get("edi"):
                invoices = parse_810(str(body["edi"]))
        else:
            text = request.get_data(as_text=True) or ""
            if text.strip():
                invoices = parse_810(text)
        if invoices is None:
            return jsonify({"ok": False, "error": "send EDI 810 text as the body, or "
                            "JSON {edi: ...} / {invoices: [...]}"}), 400
        if not invoices:
            return jsonify({"ok": False, "error": "no invoices found in the EDI "
                            "(no ST*810 transaction sets)", "filename": filename}), 422
        s = summarize(invoices)
        out = store.ingest_invoices(invoices, filename=filename, dry_run=dry_run)
        return jsonify({"ok": True, "dry_run": dry_run, "filename": filename, **out,
                        "integrity": {k: s[k] for k in (
                            "unreconciled", "lines_without_cases",
                            "lines_with_estimated_pack", "line_count_mismatch",
                            "unit_count_mismatch")}})
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "ingest cheney-810")
        return jsonify({"ok": False, "error": _safe_err(exc)}), 500


@pos_bp.route("/api/usage/cheney-crosscheck")
def api_usage_cheney_crosscheck():
    """Per Cheney warehouse + variety: invoiced cases/week over the last 4
    full weeks (810 feed) vs the rep-reported weekly_usage, with ``diverges``
    when they differ by > 35% and > 5 cs/wk. Read-only. See
    integrations/cheney_810_store.py for what the invoices do and do not
    prove."""
    from integrations import cheney_810_store as store
    from inventory_tracker import load_inventory
    try:
        out = store.crosscheck(load_inventory())
        wh = (request.args.get("warehouse") or "").strip().lower()
        if wh:
            out["rows"] = [r for r in out["rows"] if r["warehouse"].lower() == wh]
            out["warehouses"] = [w for w in out["warehouses"]
                                 if w["warehouse"].lower() == wh]
        return jsonify({"ok": True, **out})
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "cheney crosscheck")
        return jsonify({"ok": False, "error": _safe_err(exc), "rows": []}), 500


@pos_bp.route("/api/feeds/cheney/heartbeat", methods=["POST"])
def api_feeds_cheney_heartbeat():
    """The Cheney feed bridge (scripts/sync_cheney_feeds.py) reports each run
    here -- it runs as a cron with no disk, so it cannot write
    feed_health itself. Body {ok, detail, files, last_file_at}.
    ``last_file_at`` (ISO) is only sent when the run handled a file; the
    stale-feed check (po_health) keys off it, so a feed that has never
    delivered anything is never called stale."""
    from core import feed_health
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400
    _files = _finite_float(body.get("files"))
    extra = {"files": int(_files) if _files is not None else 0}
    last = str(body.get("last_file_at") or "").strip()[:40]
    if last:
        extra["last_file_at"] = last
    feed_health.record("cheney-feed", bool(body.get("ok")),
                       str(body.get("detail") or "")[:500], **extra)
    return jsonify({"ok": True})
