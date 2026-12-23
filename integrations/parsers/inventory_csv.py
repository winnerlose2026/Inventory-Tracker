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


def _combine_dcs(events: list, sites: list, short: dict) -> tuple[list, list]:
    """Add up the DCs that share one warehouse label.

    US Foods' Aurora, Bensenville and Plainfield are all "Chicago, IL". An
    on_hand event REPLACES the stock, so one event per DC would leave only the
    last DC's count. ``sites`` is the raw DC of each event; ``short`` maps
    (variety, warehouse, day) to the DCs whose row could not be read. A repeated
    row for the SAME DC is left alone (the last one wins, as before). DCs are
    matched on the count's DAY: each may stamp its own time of day. The total
    carries the latest of those times.
    """
    groups: dict = {}
    for evt, site in zip(events, sites):
        it = evt["item"]
        key = (it["variety"], it["warehouse"], evt["count_date"][:10])
        by_site = groups.setdefault(key, {})
        # The DC's newest count that day; on a tie the last row.
        if site not in by_site or evt["count_date"] >= by_site[site]["count_date"]:
            by_site[site] = evt
    out, errors, done = [], [], set()
    for evt in events:
        it = evt["item"]
        key = (it["variety"], it["warehouse"], evt["count_date"][:10])
        by_site = groups[key]
        missing = short.get(key, set()) - set(by_site)
        if len(by_site) == 1 and not missing:
            out.append(evt)
            continue
        if key in done:
            continue
        done.add(key)
        rows = list(by_site.values())
        if missing or len({e["item"]["unit"] for e in rows}) > 1:
            why = (f"no readable count for {', '.join(sorted(missing))}"
                   if missing else "mixed units")
            errors.append(f"{key[0]} for {key[1]}: {why} -- not applied, a "
                          "partial total would understate the stock")
            continue
        total = dict(rows[0], item=dict(rows[0]["item"]))
        total["item"]["quantity"] = round(
            sum(float(e["item"]["quantity"]) for e in rows), 4)
        total["count_date"] = max(e["count_date"] for e in rows)
        usage = [e["item"].get("weekly_usage") for e in rows]
        total["item"].pop("weekly_usage", None)
        if None not in usage:      # half the usage is worse than none
            total["item"]["weekly_usage"] = round(sum(usage), 4)
        out.append(total)
    return out, errors


def parse_inventory_csv(distributor: str, filename: str,
                        content: bytes,
                        received_at: str = "") -> tuple[list[dict], list[str]]:
    events: list[dict] = []
    errors: list[str] = []
    sites: list[str] = []       # raw DC of each event, for _combine_dcs
    short: dict = {}            # (variety, warehouse, day) -> DCs with a bad row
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
        site = str(wh_code or wh_raw or "").strip().lower()
        # A received instant beats the filename's bare day (00:00Z), which
        # would make this snapshot look older than an earlier same-day count.
        count_date = (parse_date_iso(_resolve(row, "as_of"))
                      or ("" if received_at else file_date))

        if not variety or not warehouse or qty is None:
            errors.append(
                f"row {idx}: missing required fields "
                f"(variety={variety_raw!r}, warehouse={wh_raw!r}|{wh_code!r}, "
                f"quantity={qty_raw!r}) — skipped"
            )
            if variety and warehouse:
                short.setdefault(
                    (variety, warehouse, (count_date or "")[:10]), set()).add(site)
            continue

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
            short.setdefault(
                    (variety, warehouse, (count_date or "")[:10]), set()).add(site)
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

        sites.append(site)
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
    events, held = _combine_dcs(events, sites, short)
    return events, errors + held
