"""Parser for Michael Ross's per-facility Cheney Brothers inventory & usage
spreadsheets — one ``.xlsx`` per Florida warehouse (e.g.
``H&HRVBMay272026.xlsx``, ``H&HOcalaMay272026.xlsx``,
``H&HPuntaGordaMay272026.xlsx``).

The warehouse is identified by the FILENAME (RVB/Riviera Beach, Ocala, Punta
Gorda), not by the sender (always Ross) or anything inside the sheet. Each data
row becomes an ``on_hand`` EmailEvent carrying ``weekly_usage`` for the
(variety x warehouse) SKU — the exact payload shape the SFTP inventory-CSV path
emits, so it flows through ``/api/email/ingest-events`` unchanged.

Variety resolution order: H&H Mfg# column (the same internal code Cheney prints
on POs — see ``hh_mfg_codes``), then the shared ``canonical_variety`` on the
description, then a Cheney-description keyword fallback. Header columns are
matched fuzzily because Ross's export headers aren't contract-fixed; if a sheet
yields nothing recognizable, the parser returns an explanatory error (with the
headers it saw) rather than silently ingesting nothing.
"""
from __future__ import annotations

import io
import re
from datetime import date
from typing import Optional

try:  # package import
    from .hh_mfg_codes import HH_MFG_CODE_TO_VARIETY, CHENEY_ITEM_NO_TO_MFG
    from .parsers._common import (canonical_variety, normalize_to_cases,
                                  opt_float, opt_int, usage_to_cases)
    from .parsers.inventory_csv import _build_name
except ImportError:  # pragma: no cover - standalone/test
    from hh_mfg_codes import HH_MFG_CODE_TO_VARIETY, CHENEY_ITEM_NO_TO_MFG  # type: ignore
    from parsers._common import (canonical_variety, normalize_to_cases,  # type: ignore
                                 opt_float, opt_int, usage_to_cases)
    from parsers.inventory_csv import _build_name  # type: ignore

DISTRIBUTOR = "Cheney Brothers"
DEFAULT_CASE_SIZE = 60

# Cheney-description keyword fallback (compound varieties first so
# "WHOLE WHEAT EVERYTHING" doesn't get tagged "Everything"). Used only when
# the H&H Mfg# is absent and canonical_variety() can't resolve the text.
_DESC_KEYWORDS = [
    ("whole wheat everything", "Whole Wheat Everything"),
    ("ww everything", "Whole Wheat Everything"),
    ("evthg whl wheat", "Whole Wheat Everything"),
    ("whole wheat", "Whole Wheat"),
    ("whl wheat", "Whole Wheat"),
    ("cinnamon raisin", "Cinnamon Raisin"),
    ("cinnamon", "Cinnamon Raisin"),
    ("cin rais", "Cinnamon Raisin"),
    ("raisin", "Cinnamon Raisin"),
    ("jalapeno", "Jalapeno Cheddar"),
    ("jalap", "Jalapeno Cheddar"),
    ("jlp", "Jalapeno Cheddar"),
    ("asiago", "Asiago"),
    ("asigo", "Asiago"),
    ("blueberry", "Blueberry"),
    ("poppy", "Poppy Seed"),
    ("sesame", "Sesame"),
    ("onion", "Onion"),
    ("everything", "Everything"),
    ("pumpernickel", "Pumpernickel"),
    ("egg", "Egg"),
    ("plain", "Plain"),
]


def warehouse_from_filename(name: str) -> str:
    """Map a Cheney per-facility filename to our canonical 'City, FL' label."""
    s = (name or "").lower()
    # Ross types the facility by hand: "Riviers" (11/15/2026), "Rivera",
    # "Riveria" all mean Riviera Beach -- a typo used to drop the whole file.
    if "rvb" in s or "riviera" in s or re.search(r"r[iy]v[aeiy]{1,3}r", s):
        return "Riviera Beach, FL"
    if "ocala" in s:
        return "Ocala, FL"
    if "puntagorda" in s or "punta gorda" in s or "punta" in s or "pgd" in s:
        return "Punta Gorda, FL"
    return ""


def _cell_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else str(v)
    return str(v).strip()


def _clean_code(v: str) -> str:
    s = (v or "").strip()
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s.replace(" ", "")


def _is_section_label(*cells: str) -> bool:
    """A grid label row ("FROZEN GROCERY") sitting in a code column: letters
    only, no digit anywhere -- every real Cheney item # / Mfg# has digits."""
    text = " ".join(c for c in cells if c).strip()
    return bool(text) and not re.search(r"\d", text)


def _desc_keyword(desc: str) -> str:
    s = (desc or "").lower()
    for sub, var in _DESC_KEYWORDS:
        if sub in s:
            return var
    return ""


def _variety(mfg: str, desc: str, sku: str = "") -> str:
    # Cheney's on-hand stock export has no Mfg# column; fall back to the
    # Cheney catalog # -> H&H mfg crosswalk before description heuristics.
    via_sku = HH_MFG_CODE_TO_VARIETY.get(
        CHENEY_ITEM_NO_TO_MFG.get(_clean_code(sku), ""))
    return (HH_MFG_CODE_TO_VARIETY.get(_clean_code(mfg))
            or via_sku
            or canonical_variety(desc) or _desc_keyword(desc))


def resolve_variety(mfg: str, desc: str, sku: str = "", *,
                    has_code_column: bool = True) -> "tuple[str, bool]":
    """(variety, unmapped) for one grid row.

    A code is an identity; a description is a guess. So:
      * the row carries an Mfg# or a Cheney item # -> ONLY the crosswalk may
        resolve it. A code that is not in the crosswalk is an unmapped item
        (variety "", unmapped True) and the row is skipped -- it used to fall
        through to the description, where another vendor's "BAGEL PLAIN ..."
        or a new pack of the same flavour was booked as our Plain.
      * the grid has a code column but this row's cell is blank -> a total or
        spacer row: no variety, not an error.
      * the grid has NO code column at all -> description fallback, as before.
    """
    mfg_c, sku_c = _clean_code(mfg), _clean_code(sku)
    if mfg_c or sku_c:
        v = (HH_MFG_CODE_TO_VARIETY.get(mfg_c)
             or HH_MFG_CODE_TO_VARIETY.get(CHENEY_ITEM_NO_TO_MFG.get(sku_c, "")))
        return (v or "", not v)
    if has_code_column:
        return "", False
    return (canonical_variety(desc) or _desc_keyword(desc)), False


def _drop_duplicate_varieties(grid_events: list, errors: list, where: str) -> list:
    """One grid lists each variety once. Two rows resolving to the same
    variety (a second pack size, a mis-keyed code) cannot both be the count:
    drop them all and say so, rather than let whichever is last win."""
    seen: dict = {}
    for e in grid_events:
        seen.setdefault(e["item"]["variety"], []).append(e)
    dupes = {v for v, es in seen.items() if len(es) > 1}
    for v in sorted(dupes):
        qtys = [e["item"].get("quantity") if e["event_type"] == "on_hand"
                else e["item"].get("weekly_usage") for e in seen[v]]
        errors.append(f"{where}: duplicate variety {v!r} ({len(seen[v])} rows: "
                      f"{qtys}) -- none applied, the previous figure stands")
    return [e for e in grid_events if e["item"]["variety"] not in dupes]


# --- header role detection (fuzzy; headers aren't contract-fixed) -----------
# Words that make an "on hand" heading coverage or money, not a case count:
# "Weeks On Hand", "Days On Hand", "On Hand Value", "On Hand $", "Cost".
# NOT the bare "day" / "week": "On Hand Today", "Cases On Hand Today", "On
# Hand Monday" and "On Hand (Sunday)" are counts; only real coverage headings
# (_DAYS_OF_SUPPLY) are excluded.
_NOT_QTY = ("order", "usage", "weekly", "value", "$", "cost", "amount",
            "price", "dollar")
_DAYS_OF_SUPPLY = re.compile(
    r"\b(?:days?|weeks?|wks?)\s*(?:on[\s-]*hand|oh|of\s+supply|supply)\b"
    r"|\bdoh\b")
# Exact case-count headings: preferred over a fuzzy match elsewhere on the row.
_QTY_EXACT = ("stock", "cases on hand", "on hand quantity", "on hand",
              "qty on hand", "current on hand", "on-hand", "cs oh")


def _is_qty(h: str) -> bool:
    if any(w in h for w in _NOT_QTY) or _DAYS_OF_SUPPLY.search(h):
        return False
    return ("on hand" in h or "on-hand" in h or "qoh" in h or "cs oh" in h
            or "cases on hand" in h or "cs_qty" in h or "cs qty" in h
            or h == "stock"
            or h in ("quantity", "qty", "cases", "case qty", "on hand quantity",
                     "qty on hand", "oh", "current on hand"))


def _is_wu(h: str) -> bool:
    return ("usage" in h
            or ("weekly" in h and ("avg" in h or "average" in h
                                   or "demand" in h or "use" in h))
            or h in ("wkly use", "weekly usage", "avg weekly",
                     "weekly average demand", "weekly avg"))


def _is_mfg(h: str) -> bool:
    return ("mfg" in h
            or ("manufacturer" in h and ("number" in h or "product" in h or "#" in h)))


def _is_var(h: str) -> bool:
    return ("description" in h or "variety" in h
            or h in ("product", "product description", "item description", "item name"))


def _is_cs(h: str) -> bool:
    return ("case size" in h or "pack size" in h or "units per case" in h
            or h == "case_size")


def _is_sku(h: str) -> bool:
    return (("cheney" in h and "item" in h)
            or h in ("item #", "item number", "item no", "catalog", "product #", "sku"))


def _find_header(rows: list) -> Optional[tuple]:
    """Return (header_row_index, roles) for the first row that looks like a
    data-grid header (a quantity column + a variety-or-Mfg column)."""
    for i, row in enumerate(rows[:80]):
        hnorms = [(_cell_str(c) or "").lower() for c in row]
        roles: dict = {}
        for j, h in enumerate(hnorms):
            if not h:
                continue
            if _is_qty(h) and ("quantity" not in roles or (
                    h.strip() in _QTY_EXACT
                    and roles["_qtyhdr"].strip() not in _QTY_EXACT)):
                roles["quantity"] = j
                roles["_qtyhdr"] = h
            if "weekly_usage" not in roles and _is_wu(h):
                roles["weekly_usage"] = j
            if "mfg" not in roles and _is_mfg(h):
                roles["mfg"] = j
            if "variety" not in roles and _is_var(h):
                roles["variety"] = j
            if "case_size" not in roles and _is_cs(h):
                roles["case_size"] = j
            if "distributor_sku" not in roles and _is_sku(h):
                roles["distributor_sku"] = j
        if "quantity" in roles and ("variety" in roles or "mfg" in roles):
            return i, roles
    return None


_DATE_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})")


def _span_days(rows: list) -> tuple:
    """Find the 'Date Range >= lo AND <= hi' line; return
    (span_days, lo, hi, note). span_days counts both endpoints; defaults to 30
    when no usable range is present."""
    for r in rows:
        for c in r:
            if c and "date range" in c.lower():
                found = _DATE_RE.findall(c)
                if len(found) >= 2:
                    try:
                        mo, dy, yr = (int(x) for x in found[0].split("/"))
                        lo = date(yr, mo, dy)
                        mo, dy, yr = (int(x) for x in found[1].split("/"))
                        hi = date(yr, mo, dy)
                        span = (hi - lo).days + 1
                        if span > 0:
                            return span, found[0], found[1], ""
                    except ValueError:
                        pass
    return 30, "", "", "no usable date range found; defaulted span to 30 days"


_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_FN_NUM_DATE = re.compile(r"(\d{1,2})[-/.](\d{1,2})[-/.](20\d{2})")
_FN_MON_DATE = re.compile(
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*"
    r"(\d{1,2})\D{0,4}(20\d{2})", re.IGNORECASE)


def _range_end_date(rows: list):
    """Return the end (``<= hi``) date from a 'Date Range' line, or None."""
    for r in rows:
        for c in r:
            if c and "date range" in c.lower():
                found = _DATE_RE.findall(c)
                if len(found) >= 2:
                    try:
                        mo, dy, yr = (int(x) for x in found[1].split("/"))
                        return date(yr, mo, dy)
                    except ValueError:
                        pass
    return None


def _filename_date(name: str):
    """Best-effort report date from a Cheney filename. Prefers the LAST date
    token (the range end). Handles 'M-D-YYYY' and 'MonthDDYYYY'."""
    cand = None
    for m in _FN_NUM_DATE.finditer(name or ""):
        try:
            cand = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            pass
    for m in _FN_MON_DATE.finditer(name or ""):
        mo = _MONTHS.get(m.group(1).lower())
        if mo:
            try:
                cand = date(int(m.group(3)), mo, int(m.group(2)))
            except ValueError:
                pass
    return cand


def _report_as_of(rows_by_sheet: list, filename: str) -> str:
    """Report 'as of' end date as ISO (YYYY-MM-DD), or ''. Prefers the
    case-movement 'Date Range' end; falls back to the filename date."""
    best = None
    for rows in rows_by_sheet:
        d = _range_end_date(rows)
        if d and (best is None or d > best):
            best = d
    if best is None:
        best = _filename_date(filename)
    return best.isoformat() if best else ""


def weekly_from_period(cases: float, span_days: int) -> float:
    """Cases moved over a report period -> cases per week.

    A report covering a week or less (Ross's weekly grid runs Mon-Sat, 6 days)
    IS the week's usage: its Full Cases figure is used as-is. JD, 2026-10-07:
    the site must show the numbers in the image -- scaling 55 cs by 7/6 to
    64.17 overstated every FL variety by ~17%. Only longer (monthly) ranges are
    converted, total x 7 / span_days (the rule JD confirmed 2026-06-09)."""
    if span_days <= 7:
        return round(float(cases), 2)
    return round(float(cases) * 7.0 / span_days, 2)


def _find_cm_header(rows: list):
    """Locate a case-movement header: a 'Full Cases' column plus a
    'Dist Item #' or 'Mfq.Product Code' column. Returns
    (header_idx, col_cases, col_mfg, col_item) or None."""
    for i, row in enumerate(rows[:80]):
        h = [(_cell_str(c) or "").lower() for c in row]
        col_cases = next((k for k, x in enumerate(h) if "full cases" in x), None)
        if col_cases is None:
            continue
        col_mfg = next((k for k, x in enumerate(h)
                        if x.startswith("mfq") or x.startswith("mfg")), None)
        col_item = next((k for k, x in enumerate(h)
                         if "dist item" in x or x in ("item #", "item number")), None)
        if col_mfg is not None or col_item is not None:
            return i, col_cases, col_mfg, col_item
    return None


def _parse_case_movement(rows: list, warehouse: str, filename: str,
                         distributor: str) -> "tuple[list[dict], list[str]]":
    """Parse a Cheney case-movement (usage) sheet into usage_rate events.

    'Full Cases' totals the report's date range; see weekly_from_period (a
    weekly grid is used as-is, a monthly one becomes total * 7 / span_days).
    These events carry
    weekly_usage ONLY -- the apply path refreshes the usage reference without
    touching cases on hand or writing a movement ledger entry. Returns
    ([], []) when the sheet isn't a case-movement export, so the caller falls
    through to the on-hand grid parser."""
    hdr = _find_cm_header(rows)
    if not hdr:
        return [], []
    hi, col_cases, col_mfg, col_item = hdr
    span, _lo, _hi, note = _span_days(rows)
    events: list[dict] = []
    errors: list[str] = []
    if note:
        # No period => no rate. Scaling by a guessed 30-day span would book a
        # weekly grid at 7/30 of the true usage, which then drives the daily
        # burn. The OCR path refuses in the same situation.
        errors.append(f"{warehouse}: {note} -- usage_rate NOT emitted")
        return events, errors
    for r in rows[hi + 1:]:
        mfg = _clean_code(r[col_mfg]) if (col_mfg is not None and col_mfg < len(r)) else ""
        sku = _clean_code(r[col_item]) if (col_item is not None and col_item < len(r)) else ""
        cases = opt_float(r[col_cases]) if col_cases < len(r) else None
        if cases is None:
            continue
        variety = (HH_MFG_CODE_TO_VARIETY.get(mfg)
                   or HH_MFG_CODE_TO_VARIETY.get(CHENEY_ITEM_NO_TO_MFG.get(sku, "")))
        if not variety:
            # Total rows (e.g. "Sum of All Products Activity") carry no code --
            # skip silently; surface only rows that DO carry an unmapped code.
            if mfg or sku:
                errors.append(f"{warehouse}: unmapped case-movement row "
                              f"(mfg={mfg!r}, item={sku!r})")
            continue
        weekly = weekly_from_period(cases, span)
        events.append({  # (duplicates are dropped below)
            "event_type": "usage_rate",
            "item": {
                "quantity": 0.0,
                "distributor": distributor,
                "name": _build_name(distributor, variety, warehouse),
                "variety": variety,
                "warehouse": warehouse,
                "unit": "cs",
                "weekly_usage": weekly,
            },
            "source_message_id": f"cheney-xlsx:{filename}",
            "source_subject": f"Cheney case movement: {filename}",
            "po_number": "",
            "po_revision": "",
        })
    events = _drop_duplicate_varieties(events, errors, f"{warehouse} usage grid")
    return events, errors


def parse_report_xlsx(xlsx_bytes: bytes, filename: str, *,
                      distributor: str = DISTRIBUTOR) -> "tuple[list[dict], list[str]]":
    events: list[dict] = []
    errors: list[str] = []
    warehouse = warehouse_from_filename(filename)
    if not warehouse:
        errors.append(f"could not determine Cheney warehouse from filename {filename!r}")
        return events, errors
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001
        # Exception text goes to the server log only: scan errors are now
        # returned on /api/email/scan and /api/scan/health (CodeQL
        # py/stack-trace-exposure).
        import sys as _sys
        print(f"[cheney xlsx] {filename}: {type(exc).__name__}: {exc}", file=_sys.stderr)
        errors.append(f"{filename}: cannot open xlsx (corrupt or not a workbook) "
                      "-- see server log")
        return events, errors
    try:
        rows_by_sheet = [
            [[_cell_str(c) for c in row] for row in ws.iter_rows(values_only=True)]
            for ws in wb.worksheets
        ]
    finally:
        try:
            wb.close()
        except Exception:  # noqa: BLE001
            pass

    # Ross's "Usage&Stock" export carries BOTH a case-movement (usage) grid and
    # an on-hand stock grid. They may sit on separate sheets OR be stacked on a
    # single sheet. Parse EVERY sheet for BOTH so neither is dropped:
    #   - usage grid  -> usage_rate events (detected by a "Full Cases" column)
    #   - stock grid  -> on_hand events    (detected by a Stock / Cases-On-Hand
    #                                        column, a distinct header)
    # (Previously the parser returned after the usage grid, so a combined file
    # never yielded on_hand and last_count_at froze at the prior week's date.)
    as_of_iso = _report_as_of(rows_by_sheet, filename)
    headers_seen: list[str] = []
    weekly_usage_grid = False   # a <=7-day case-movement grid (the weekly workbook)
    idx = 0
    for rows in rows_by_sheet:
        # Usage (case-movement) block on this sheet -> usage_rate events.
        cm_events, cm_errors = _parse_case_movement(rows, warehouse, filename, distributor)
        events.extend(cm_events)
        errors.extend(cm_errors)
        if cm_events:
            _span, _lo, _hi, _note = _span_days(rows)
            if not _note and _span <= 7:
                weekly_usage_grid = True

        # On-hand stock grid on this sheet -- attempted even when a usage block
        # was found above, since the two can be stacked in one workbook/sheet.
        hdr = _find_header(rows)
        if not hdr:
            for r in rows[:6]:
                if any(r):
                    headers_seen.append(" | ".join(x for x in r if x)[:120])
                    break
            continue
        hi, roles = hdr
        qhdr = roles.get("_qtyhdr", "")
        unit_raw = "each" if any(t in qhdr for t in ("each", "eaches", " ea", "unit")) else "cs"

        def cell(role: str) -> str:
            j = roles.get(role)
            return r[j] if (j is not None and j < len(r)) else ""

        has_code_col = "mfg" in roles or "distributor_sku" in roles
        grid_events: list = []
        blanks = 0
        for r in rows[hi + 1:]:
            if not any(r):
                blanks += 1
                if blanks >= 5:
                    break
                continue
            blanks = 0
            mfg = cell("mfg")
            desc = cell("variety")
            variety, unmapped = resolve_variety(
                mfg, desc, cell("distributor_sku"), has_code_column=has_code_col)
            qty = opt_float(cell("quantity"))
            if unmapped and qty is None and not desc and _is_section_label(
                    mfg, cell("distributor_sku")):
                # Cheney's stock grid opens each category with a label row
                # in the Item # column ("FROZEN GROCERY") -- no quantity, no
                # description, no digits. Not an item: skip it quietly.
                continue
            if unmapped:
                errors.append(
                    f"{warehouse}: unmapped item # (mfg={_clean_code(mfg)!r}, "
                    f"item={_clean_code(cell('distributor_sku'))!r}, "
                    f"desc={desc!r}) -- row skipped; add the code to "
                    "hh_mfg_codes (CHENEY_ITEM_NO_TO_MFG / HH_MFG_CODE_TO_VARIETY)")
                continue
            if not variety:
                if not has_code_col and (qty is not None or desc):
                    errors.append(f"{warehouse}: unmapped row "
                                  f"(mfg={_clean_code(mfg)!r}, desc={desc!r})")
                continue
            if qty is None:
                continue
            cs = opt_int(cell("case_size")) or DEFAULT_CASE_SIZE
            qty_norm, unit_norm = normalize_to_cases(qty, unit_raw, cs)
            idx += 1
            item: dict = {
                "quantity": qty_norm,
                "distributor": distributor,
                "name": _build_name(distributor, variety, warehouse),
                "variety": variety,
                "warehouse": warehouse,
                "unit": unit_norm,
                "case_size": cs,
            }
            wu = usage_to_cases(opt_float(cell("weekly_usage")),
                                unit_raw, unit_norm, cs)
            if wu is not None:
                item["weekly_usage"] = wu
            sku = cell("distributor_sku")
            if sku:
                item["distributor_sku"] = sku
            grid_events.append({
                "event_type": "on_hand",
                "item": item,
                "source_message_id": f"cheney-xlsx:{filename}#{idx}",
                "source_subject": f"Cheney inventory & usage: {filename}",
                "po_number": "",
                "po_revision": "",
            })
        events.extend(_drop_duplicate_varieties(
            grid_events, errors, f"{warehouse} on-hand grid"))

    # The two grids are dated differently:
    #   - usage_rate: the case-movement period end (the "<= 10/03/2026" of its
    #     Date Range, else the filename) -> last_usage_report_at.
    #   - on_hand: NOT the period end. The Stock column is a live snapshot Ross
    #     pulls minutes before he sends (the 10/5/2026 workbooks were created
    #     12:35-12:48 ET and mailed at 12:51), so stamping it with Saturday's
    #     usage-period end both mis-dated the count (shown as "Counted Oct 2")
    #     and let _receipts_after_count re-add a Sun/Mon delivery the snapshot
    #     already includes. Left unset so the caller stamps the email's sent
    #     time (email_scanner / cowork_graph_scan both do).
    if as_of_iso:
        for e in events:
            if e["event_type"] == "usage_rate":
                e["count_date"] = as_of_iso

    # A WEEKLY usage grid with no on-hand grid beside it: since Aug 2026
    # Ross's weekly workbook carries the stock in cells, so its absence means
    # the Stock header was renamed or the grid moved -- the count would
    # silently go stale while usage kept refreshing. (The older stand-alone
    # monthly case-movement export has no stock grid by design.)
    if weekly_usage_grid \
            and not any(e["event_type"] == "on_hand" for e in events):
        seen = ("; ".join(headers_seen)) or "no other header rows"
        errors.append(
            f"partial parse: {filename} ({warehouse}): the usage grid was read "
            f"but NO on-hand (Stock) grid was found -- the count was not "
            f"refreshed. First rows seen: {seen}"
            + (f" [period end {as_of_iso}]" if as_of_iso else ""))

    if not events and not errors:
        seen = ("; ".join(headers_seen)) or "no non-empty rows"
        errors.append(f"{filename}: no recognizable inventory grid "
                      f"(warehouse={warehouse}). First rows seen: {seen}")
    return events, errors


def extract_stock_image(xlsx_bytes: bytes, filename: str):
    """Return (warehouse, count_date_iso, image_bytes, content_type) for a
    Cheney per-facility 'Usage&Stock' workbook.

    Ross pastes the current on-hand counts as an IMAGE to the right of the usage
    grid, so the numbers live in xl/media/*, not in cells. This returns the
    LARGEST embedded raster (the stock-table screenshot; a small logo, if any,
    is ignored) for OCR downstream, plus the report period-end date taken from
    the usage grid's "Date Range" (falling back to the filename). Returns
    (warehouse, count_date, None, "") when the file has no embedded image.
    """
    warehouse = warehouse_from_filename(filename)
    count_date = ""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
        try:
            rows_by_sheet = [
                [[_cell_str(c) for c in row] for row in ws.iter_rows(values_only=True)]
                for ws in wb.worksheets
            ]
        finally:
            wb.close()
        count_date = _report_as_of(rows_by_sheet, filename)
    except Exception:  # noqa: BLE001 -- a bad workbook still may carry an image
        pass
    image, ctype = None, ""
    try:
        import zipfile
        z = zipfile.ZipFile(io.BytesIO(xlsx_bytes))
        media = [(n, z.read(n)) for n in z.namelist()
                 if n.lower().startswith("xl/media/")
                 and n.lower().endswith((".png", ".jpg", ".jpeg"))]
        if media:
            name, data = max(media, key=lambda kv: len(kv[1]))  # largest raster
            image = data
            ctype = "image/png" if name.lower().endswith(".png") else "image/jpeg"
    except Exception:  # noqa: BLE001
        pass
    return warehouse, count_date, image, ctype


__all__ = ["parse_report_xlsx", "warehouse_from_filename", "extract_stock_image",
           "resolve_variety", "DISTRIBUTOR"]
