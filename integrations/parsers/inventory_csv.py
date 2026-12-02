"""Parse a daily on-hand inventory CSV from a distributor.

Output: list of EmailEvent payload dicts ready to POST to
/api/email/ingest-events. Each row of CSV becomes one ``on_hand``
event for a specific (variety, warehouse) SKU at the given
distributor.

Required columns (after alias resolution): variety, warehouse (or
warehouse_code), quantity. Everything else is optional and refines
the SKU (case_size, case_cost, distributor_sku, weekly_usage).
"""

from ._common import (
    canonical_variety,
    canonical_warehouse,
    date_from_filename,
    parse_date_iso,
    iter_rows,
    normalize_to_cases,
    usage_to_cases,
    opt_float,
    opt_int,
    _resolve,
)


DISTRIBUTOR_TAG = {"Cheney Brothers": "CB", "US Foods": "USF"}

#: parser_source tag on every on_hand event this parser emits
#: (sync_inventory._onhand_source_rank / audit).
PARSER_SOURCE = "inventory-csv"


def _short(warehouse: str) -> str:
    return warehouse.split(",", 1)[0].strip() if warehouse else ""


def _build_name(distributor: str, variety: str, warehouse: str) -> str:
    tag = DISTRIBUTOR_TAG.get(distributor, distributor)
    return f"{variety} Bagel 4oz [{tag} - {_short(warehouse)}]"


def parse_inventory_csv(distributor: str, filename: str,
                        content: bytes,
                        received_at: str = "") -> tuple[list[dict], list[str]]:
    events: list[dict] = []
    errors: list[str] = []
    # The count's "as of" moment: a per-row as_of / snapshot column, else --
    # when the caller knows it -- the time the file was RECEIVED
    # (``received_at``, the SFTP drop's MDTM time, ISO UTC: the row goes out
    # undated with source_received_at set and the apply path's fallback dates
    # the count by that instant), else a date in the file name. Only a row with none of the
    # three is skipped: without its date the apply path cannot tell which
    # deliveries it already includes.
    received_at = str(received_at or "").strip()
    file_date = date_from_filename(filename)
    undated = 0
    for idx, row in enumerate(iter_rows(content), start=1):
        variety_raw = _resolve(row, "variety")
        wh_raw      = _resolve(row, "warehouse")
        wh_code     = _resolve(row, "warehouse_code")
        qty_raw     = _resolve(row, "quantity")

        variety = canonical_variety(variety_raw)
        warehouse = canonical_warehouse(distributor, wh_raw, wh_code)
        qty = opt_float(qty_raw)

        if not variety or not warehouse or qty is None:
            errors.append(
                f"row {idx}: missing required fields "
                f"(variety={variety_raw!r}, warehouse={wh_raw!r}|{wh_code!r}, "
                f"quantity={qty_raw!r}) — skipped"
            )
            continue

        # A received instant beats the filename's bare day (00:00Z), which
        # would make this snapshot look older than an earlier same-day count.
        count_date = (parse_date_iso(_resolve(row, "as_of"))
                      or ("" if received_at else file_date))
        if not count_date and not received_at:
            undated += 1
            continue

        cs = opt_int(_resolve(row, "case_size"))
        unit_raw = _resolve(row, "unit") or "cs"
        qty_norm, unit_norm = normalize_to_cases(qty, unit_raw, cs)
        if unit_norm not in ("cs", "each"):
            # lb / oz / anything else: never a case count. (Eaches without a
            # case size pass through as "each"; the apply path converts them
            # with the SKU's case size or refuses them.)
            errors.append(
                f"row {idx}: {variety} {qty:g} {unit_raw!r} for {warehouse} "
                f"is not a case or each quantity -- skipped")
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
            item["price"] = cc      # mirror so reports stay consistent
        else:
            pr = opt_float(_resolve(row, "price"))
            if pr is not None:
                item["price"] = pr
        sku = _resolve(row, "distributor_sku")
        if sku:
            item["distributor_sku"] = sku
        wu = usage_to_cases(opt_float(_resolve(row, "weekly_usage")),
                            unit_raw, unit_norm, cs)
        if wu is not None:
            item["weekly_usage"] = wu

        events.append({
            "event_type": "on_hand",
            "item": item,
            "source_message_id": f"sftp:{filename}#{idx}",
            "source_subject": f"SFTP inventory snapshot: {filename}",
            "po_number": "",
            "po_revision": "",
            "count_date": count_date or "",
            "parser_source": f"{PARSER_SOURCE}:{filename}",
        })
        if received_at:
            events[-1]["source_received_at"] = received_at

    if undated:
        errors.append(
            f"{filename}: {undated} row(s) carry no as-of date (no as_of / "
            f"snapshot column and no date in the file name) -- skipped; an "
            f"undated count cannot be applied")
    return events, errors
