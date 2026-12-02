"""Parse a weekly shipment history CSV from a distributor.

Each line item becomes a ``restock`` EmailEvent tagged with the
shipment's PO number, so it flows through the existing PO
revision-replace pipeline (idempotent if the same shipment file is
re-ingested). The receiving end will park each line in
``on_order`` with an ETA = order_date + PO_LEAD_DAYS, then auto-roll
into ``quantity`` when the ETA passes.

If we see a ``po_revision`` column we honor it; otherwise we set
``po_revision = ""`` and the server does line-add (not revision
supersede) semantics.

For aggregation: shipment lines are sometimes split across multiple
rows (e.g. partial fills). They are SUMMED here into one event per
(PO, revision, variety, warehouse): the apply path collapses a PO's lines
to one per SKU (max qty -- it cannot tell a split line from the same line
read twice), so two partial-fill rows of 10 + 6 used to book 10.

The ``order_date`` column maps to ``po_order_date`` so the lead-time clock
starts at the order, not at ingest.
"""

from ._common import (
    canonical_variety,
    canonical_warehouse,
    iter_rows,
    parse_date_iso,
    normalize_to_cases,
    opt_float,
    opt_int,
    _resolve,
)


DISTRIBUTOR_TAG = {"Cheney Brothers": "CB", "US Foods": "USF"}

_ORDER_DATE_HEADERS = ("order_date", "order date", "po date", "po order date",
                       "date ordered", "ordered")


def _short(warehouse: str) -> str:
    return warehouse.split(",", 1)[0].strip() if warehouse else ""


def _build_name(distributor: str, variety: str, warehouse: str) -> str:
    tag = DISTRIBUTOR_TAG.get(distributor, distributor)
    return f"{variety} Bagel 4oz [{tag} - {_short(warehouse)}]"


def parse_shipments_csv(distributor: str, filename: str,
                        content: bytes) -> tuple[list[dict], list[str]]:
    events: list[dict] = []
    errors: list[str] = []
    by_line: dict[tuple, dict] = {}
    for idx, row in enumerate(iter_rows(content), start=1):
        variety_raw = _resolve(row, "variety")
        wh_raw      = _resolve(row, "warehouse")
        wh_code     = _resolve(row, "warehouse_code")
        qty_raw     = _resolve(row, "quantity")
        po_number   = _resolve(row, "po_number")
        po_revision = _resolve(row, "po_revision")

        variety = canonical_variety(variety_raw)
        warehouse = canonical_warehouse(distributor, wh_raw, wh_code)
        qty = opt_float(qty_raw)

        if not variety or not warehouse or qty is None or qty <= 0:
            if not (variety and warehouse and qty is not None):
                errors.append(
                    f"row {idx}: missing required fields "
                    f"(variety={variety_raw!r}, warehouse={wh_raw!r}|{wh_code!r}, "
                    f"quantity={qty_raw!r}) — skipped"
                )
            continue

        if not str(po_number or "").strip():
            # A shipment row with no PO number used to be booked under a
            # synthesised "SFTP-<file>-<row>" PO: a pending order nobody
            # placed, which rolled into on-hand 30 days later and could never
            # be matched to a real PO, a revision or a delivery. Refuse it.
            errors.append(
                f"row {idx}: no PO number ({variety} {qty:g} for {warehouse}) "
                f"-- skipped; a shipment line cannot be booked without its PO")
            continue

        cs = opt_int(_resolve(row, "case_size"))
        unit_raw = _resolve(row, "unit") or "cs"
        qty_norm, unit_norm = normalize_to_cases(qty, unit_raw, cs)
        if unit_norm not in ("cs", "each"):
            errors.append(
                f"row {idx}: {variety} {qty:g} {unit_raw!r} for {warehouse} "
                f"is not a case or each quantity -- skipped")
            continue

        po_key = str(po_number).strip()
        line_key = (po_key, (po_revision or "").strip(), variety, warehouse)
        prior = by_line.get(line_key)
        if prior is not None:
            if prior["item"]["unit"] != unit_norm:
                prior["_unit_conflict"] = True
            prior["item"]["quantity"] = round(
                float(prior["item"]["quantity"]) + float(qty_norm), 4)
            continue

        item: dict = {
            "quantity": qty_norm,
            "distributor": distributor,
            "name": _build_name(distributor, variety, warehouse),
            "variety": variety,
            "warehouse": warehouse,
            "unit": unit_norm,
        }
        if cs is not None:
            item["case_size"] = cs
        cc = opt_float(_resolve(row, "case_cost"))
        if cc is not None:
            item["case_cost"] = cc
        sku = _resolve(row, "distributor_sku")
        if sku:
            item["distributor_sku"] = sku

        evt = {
            "event_type": "restock",
            "item": item,
            "source_message_id": f"sftp:{filename}#{idx}",
            "source_subject": f"SFTP shipment history: {filename}",
            "po_number": po_key,
            "po_revision": po_revision or "",
        }
        # Only an explicit ORDER date: the "order_date" alias list also
        # matches ship / delivery / invoice dates, which would start the
        # lead-time clock at the wrong end.
        order_date = parse_date_iso(next(
            (row[h] for h in _ORDER_DATE_HEADERS if row.get(h)), ""))[:10]
        if order_date:
            evt["po_order_date"] = order_date
        by_line[line_key] = evt
        events.append(evt)

    out = []
    for evt in events:
        if evt.pop("_unit_conflict", False):
            it = evt["item"]
            errors.append(
                f"PO {evt['po_number']}: {it['variety']} for {it['warehouse']} "
                f"has rows in both cases and eaches with no case size -- "
                f"skipped; cannot sum them")
            continue
        out.append(evt)
    return out, errors
