"""Parser for the US Foods "Weekly Bagel Inventory & Usage Report".

A US Foods warehouse rep (e.g. Zebulon, NC) emails a point-in-time inventory
and usage report *pasted directly into the message body* as an HTML table --
there is no attachment. JD standardized the columns with the rep so each row
carries the H&H MFG code and item name for a sanity check::

    ITEM     Vendor#  Description                CURRENT ON HAND  ON ORDER ETA 6/10  Forecast 5/31/2026  Forecast 6/7/2026 ...
    1055010  1184     BAGEL, EGG 4.06 Z UNSL...  23               16                 5.39                5.54              ...
    7095637  1150     BAGEL, PLN 4.25 Z UNSL...  81               96                 22.28               22.9              ...

Column meanings:
  - ``ITEM``            -- US Foods catalog item number (informational SKU).
  - ``Vendor#``         -- H&H's own internal MFG code (the same code USF and
                           Cheney print on POs -- see hh_mfg_codes). Variety is
                           resolved from this.
  - ``CURRENT ON HAND`` -- cases currently on hand at the rep's DC.
  - ``ON ORDER ...``    -- cases on an open PO (informational only; NOT applied
                           to inventory here -- the PO is ingested separately
                           from its own confirmation, so applying it again
                           would double count. The report body itself excludes
                           the open PO from CURRENT ON HAND).
  - ``Forecast <date>`` -- expected weekly usage (cases) for each of the next
                           ~13 weeks. We take the nearest week (the earliest-
                           dated forecast column) as the ``weekly_usage``
                           reference, mirroring the .xlsx worksheet parser.

Like the .xlsx worksheet, this report is a current-on-hand snapshot plus a
usage reference, so each mapped line becomes one ``on_hand`` event whose
``SyncItem`` also carries ``weekly_usage`` -- the apply path refreshes both the
on-hand quantity and the usage rate (sync_inventory._apply_email_event).

Two delivery shapes are understood, both handled here:

  - **Body table** (e.g. Zebulon, NC) -- the rep pastes the report into the
    message as an HTML table (``parse_report_html``; text/plain fallback
    ``parse_report_text``). ``Forecast <week>`` columns give the usage.
  - **.xlsx attachment** -- the rep attaches a spreadsheet, read by
    ``parse_report_xlsx``. Three layouts are seen, all self-detected by header:
    Manassas "Product Usage" (``Product Number`` / ``Cases`` used in a one-week
    frame / ``Cases On Hand``), La Mirada "SM Inventory" (``SKU`` /
    ``US Foods Number`` / ``CURR OH`` / ``Forecast``), and the Alcoa/Knoxville
    "Assortment Management Tool" export (``APN`` / ``Manufacturer Product
    Number`` / ``On Hand Quantity`` / ``On Order Quantity`` / ``Weekly Average
    Demand``, since renamed ``8 Week Average Shipped``), whose grid may sit on
    a later sheet behind a stack of single-cell summary sheets. All three differ from the CS OH / WKLY USE worksheet
    handled by ``bagel_inventory_worksheet``.

The report never names the warehouse; the *sending rep's email address*
identifies it (``REPORT_SENDER_TO_WAREHOUSE``, derived from
``integrations/rep_registry.py``). Add each rep to the registry as they come
online -- an unknown sender is surfaced as an error rather than guessed.

No third-party HTML library is used: the table is extracted with the stdlib
``html.parser`` so the Render worker keeps its minimal dependency set.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Optional

try:
    from .hh_mfg_codes import HH_MFG_CODE_TO_VARIETY as _HH_MFG_MAP
except ImportError:  # standalone / test use
    from hh_mfg_codes import HH_MFG_CODE_TO_VARIETY as _HH_MFG_MAP  # type: ignore


# Report-sender email (lowercased) -> (distributor, canonical warehouse).
# Derived from the one rep registry (integrations/rep_registry.py) -- add or
# move a rep THERE, not here. The canonical warehouse string matches
# seed_bagels.py exactly.
try:
    from .rep_registry import sender_map as _registry_sender_map
except ImportError:  # standalone / test use
    from rep_registry import sender_map as _registry_sender_map  # type: ignore

REPORT_SENDER_TO_WAREHOUSE: dict[str, tuple[str, str]] = _registry_sender_map(
    "usf-report")

# Fallback: US Foods catalog item # -> H&H MFG code. Only used when a report
# arrives WITHOUT the Vendor# column (the original format JD asked the rep to
# augment). Seeded from the first MFG-coded report; extend if USF adds SKUs.
USF_ITEM_NO_TO_MFG: dict[str, str] = {
    "1055010": "1184",  # Egg
    "1055061": "1171",  # Blueberry
    "1055064": "1159",  # Asiago
    "1055066": "1154",  # Pumpernickel (October LTO)
    "1055074": "1189",  # Jalapeno Cheddar
    "1137644": "1157",  # Whole Wheat Everything
    "1198923": "1156",  # Whole Wheat
    "1528283": "1152",  # Poppy Seed
    "2954526": "1155",  # Cinnamon Raisin
    "6950804": "1153",  # Sesame
    "7095637": "1150",  # Plain
    "7309056": "1158",  # Everything
    "7928199": "1151",  # Onion
}

# Cases per case is fixed at 60 (5 doz) -- same value seed_bagels.py stamps on
# every SKU and the .xlsx worksheet parser uses.
CASE_SIZE = 60


def warehouse_for_sender(from_header: str) -> tuple[Optional[str], Optional[str]]:
    """Resolve a sender's From: header to (distributor, warehouse).

    Returns (None, None) if the sender is not a known report rep. Resolves the
    header's real address, never its display name (see rep_map.sender_address).
    """
    from integrations.rep_map import sender_address, sender_overrides
    email_addr = sender_address(from_header)
    if not email_addr:
        return None, None
    ov = sender_overrides()
    if email_addr in ov:
        return ov[email_addr]
    return REPORT_SENDER_TO_WAREHOUSE.get(email_addr, (None, None))


@dataclass
class ReportLine:
    """One bagel row from an inventory & usage report."""
    usf_item_no: str
    mfg_code: str
    description: str
    variety: Optional[str]          # canonical H&H variety (None = unmapped)
    cases_on_hand: float
    on_order: Optional[float]
    weekly_usage: Optional[float]


@dataclass
class InventoryReport:
    """A parsed inventory & usage report for one warehouse."""
    distributor: str = ""
    warehouse: str = ""
    week_label: str = ""            # the forecast column used, e.g. "5/31/2026"
    lines: list = field(default_factory=list)
    unmapped_codes: list = field(default_factory=list)
    # Rows skipped because the on-hand cell held something that is not a
    # number ("12 (3 on hold)", "N/A"): ["<item>: on hand '<cell>'", ...].
    bad_cells: list = field(default_factory=list)
    # The report parsed only in part -- e.g. on hand was read but no usage /
    # forecast column was recognised (USF renames columns without notice, and
    # on-hand alone used to parse with no diagnostic at all).
    warnings: list = field(default_factory=list)
    # Rows refused for ambiguity (MFG disagrees with item #, duplicate
    # variety) -- reported in warnings; counted so a report whose every row
    # was refused is still returned and its warnings surfaced.
    rows_blocked: int = 0


# ---------------------------------------------------------------------------
# Table extraction
# ---------------------------------------------------------------------------

class _TableExtractor(HTMLParser):
    """Collect every <table> in the document as a list of rows of cell text."""

    def __init__(self):
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._table: Optional[list] = None
        self._row: Optional[list] = None
        self._cell: Optional[list] = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _extract_tables_html(html: str) -> list[list[list[str]]]:
    p = _TableExtractor()
    try:
        p.feed(html or "")
    except Exception:  # noqa: BLE001 -- malformed HTML shouldn't crash a scan
        pass
    return p.tables


_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4})")
_BARE_DATE_RE = re.compile(r"\s*\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\s*")


def _norm(s) -> str:
    """Collapse a header cell to lowercase alphanumerics for matching.

    Coerces non-string cells (datetime, int) to str first -- the Assortment
    Management Tool grid carries a datetime "Date Updated" column and integer
    APNs, which are scanned while hunting for the header row.
    """
    return re.sub(r"[^a-z0-9]", "", str(s if s is not None else "").lower())


# A cell that IS a number, whole: optional sign, digits (thousands commas
# allowed), optional decimals. Nothing else.
_FULL_NUM_RE = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[-+]?\.\d+")


def _to_float(v) -> Optional[float]:
    """The cell as a number, or None when it is not exactly one.

    This used to take the FIRST number found anywhere in the cell, so
    "12 (3 on hold)" became 12, "N/A 5" became 5 and "6/10" became 6 --
    silently. A cell must now be a number and nothing else; callers report a
    non-blank cell that is not (see InventoryReport.bad_cells).
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    s = str(v).strip()
    if not _FULL_NUM_RE.fullmatch(s):
        return None
    return float(s.replace(",", ""))


def _is_blank(v) -> bool:
    return v is None or str(v).strip() == ""


def _clean_code(v) -> str:
    s = str(v or "").strip()
    return s[:-2] if s.endswith(".0") else s


def _parse_header_date(label: str) -> Optional[date]:
    m = _DATE_RE.search(label or "")
    if not m:
        return None
    mo, dy, yr = (int(x) for x in m.groups())
    if yr < 100:
        yr += 2000
    try:
        return date(yr, mo, dy)
    except ValueError:
        return None


# --- Column recognition by meaning ------------------------------------------
# US Foods relabels report columns without notice ("Cases On Hand" became
# "Hand On Case" on Manassas's 11/16/2026 report and the count went unread;
# "Weekly Average Demand" became "8 Week Average Shipped" before that). So a
# column is recognised by what its heading MEANS, not one exact spelling.
_ON_HAND_EXACT = ("currentonhand", "casesonhand", "caseonhand", "curroh", "onhand",
                  "onhandquantity", "handoncase", "handoncases", "onhandcases",
                  "onhandcase", "qoh", "oh", "stock", "instock", "casesinstock")
# words that make an "...on hand" heading something else: La Mirada's "Pot
# Forecast on Hand", "Pot weeks OH", "WOH plus next PO"; projections; orders.
# "Weeks On Hand" (any "week") and the days-of-supply headings below are
# coverage, not a count. NOT the bare "day": "On Hand Today", "Cases On Hand
# Today", "On Hand Monday" and "On Hand (Sunday)" are counts.
_NOT_ON_HAND = ("pot", "forecast", "week", "woh", "plus", "order", "avg",
                "average", "usage", "projected", "after", "next")
_DAYS_OF_SUPPLY_RAW = re.compile(
    r"\b(?:days?|weeks?|wks?)\s*(?:on[\s-]*hand|oh|of\s+supply|supply)\b"
    r"|\bdoh\b", re.IGNORECASE)
_DAYS_OF_SUPPLY_NORM = re.compile(
    r"^(?:days?|weeks?|wks?)(?:onhand|oh|ofsupply|supply)|^doh$")


def _days_of_supply(n: str, raw=None) -> bool:
    """A coverage heading ("Days On Hand", "Days OH", "DOH", "Days of
    Supply", "Days Supply", "Weeks On Hand", "Wks On Hand"). Read on the raw
    heading's words when there is one ("Today's OH" is a count)."""
    if raw is not None and str(raw).strip():
        return bool(_DAYS_OF_SUPPLY_RAW.search(str(raw)))
    return bool(_DAYS_OF_SUPPLY_NORM.search(n))
_USAGE_WORDS = ("usage", "forecast", "shipped", "demand", "movement", "sold",
                "average", "avg", "perweek", "weekly", "wkly", "used")
# A heading in money ("On Hand $", "OH $", "On Hand Value", "Average Cost",
# "Avg Price", "Last Week Sold $") is never a case count or a case rate. "$"
# is checked on the RAW heading because _norm strips it ("On Hand $" ->
# "onhand", an exact on-hand match).
# "Sales" alone is NOT money: "Weekly Sales", "Weekly Sales (Cases)" and
# "Avg Weekly Sales" are USF's case-usage columns. A sales heading is money
# only with $ / dollar / amount / value / revenue, and never when it names a
# case unit (cases / cs / units).
_MONEY_WORDS = ("cost", "price", "value", "amount", "dollar", "revenue",
                "margin")
_CASE_UNIT_RAW = re.compile(r"\b(?:cases?|cs|units?)\b", re.IGNORECASE)


def _is_money(n: str, raw=None) -> bool:
    if "sales" in n and (_CASE_UNIT_RAW.search(str(raw or ""))
                         or "case" in n or "units" in n):
        return False
    return "$" in str(raw or "") or any(w in n for w in _MONEY_WORDS)


def looks_on_hand(n: str, raw=None) -> bool:
    if _is_money(n, raw):
        return False
    if n in _ON_HAND_EXACT:
        return True
    return (("hand" in n or n.endswith("qoh"))
            and not any(w in n for w in _NOT_ON_HAND)
            and not _days_of_supply(n, raw))


def _on_hand_rank(n: str) -> int:
    """0 for an exact on-hand heading ("Stock", "Cases On Hand", "On Hand
    Quantity", "On Hand"), 1 for a fuzzy match -- the exact one wins."""
    return 0 if n in _ON_HAND_EXACT else 1


def looks_usage(n: str, raw=None) -> bool:
    if _is_money(n, raw):
        return False
    if n in ("cases", "forecast") or n.startswith("weeklyaveragedemand"):
        return True
    if re.match(r"^\d+week(ly)?average", n) or "averageshipped" in n:
        return True
    if "hand" in n or "order" in n or n.startswith("pot") or "woh" in n:
        return False
    return any(w in n for w in _USAGE_WORDS)


def _usage_rank(n: str) -> int:
    """Lower = more certainly a weekly case-usage rate."""
    if (n.startswith("weeklyaveragedemand") or re.match(r"^\d+week(ly)?average", n)
            or "averageshipped" in n):
        return 0
    if n in ("cases", "forecast"):
        return 1
    if any(w in n for w in ("weekly", "perweek", "wkly", "wk")):
        return 2
    return 3


_MONTH_PREFIX = re.compile(
    r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*(forecast|usage|cases)")


def _month_labelled(n: str) -> bool:
    """'SEPT FORECAST' / 'Oct Usage': a dated snapshot column kept beside the
    live one (La Mirada's report, since 12/2). Not a second candidate."""
    return bool(_MONTH_PREFIX.match(n))


def _pick_column(cands: list, rank, header: list, what: str, warnings: list):
    """One column out of several that look like ``what``: the best-ranked,
    leftmost on a tie. More than one candidate is reported -- values from
    different columns must never be averaged or silently swapped. A
    month-labelled snapshot column ('SEPT FORECAST') is dropped quietly when
    an unlabelled one exists."""
    if not cands:
        return None
    live = [c for c in cands if not _month_labelled(_norm(header[c]))]
    if live and len(live) < len(cands):
        cands = live
    best = min(cands, key=lambda c: (rank(_norm(header[c])), c))
    if len(cands) > 1:
        warnings.append(
            f"several {what} columns ("
            + ", ".join(repr(str(header[c]).strip()) for c in cands)
            + f") -- used {str(header[best]).strip()!r} only")
    return best


def _check_item_vs_mfg(usf_item: str, mfg: str, report) -> bool:
    """False (and a warning) when the row's Vendor#/MFG code disagrees with
    what its USF item # crosswalks to -- one of them is mis-keyed, so which
    variety the count belongs to is unknown."""
    expected = USF_ITEM_NO_TO_MFG.get(usf_item, "")
    if usf_item and mfg and expected and expected != mfg:
        report.warnings.append(
            f"item {usf_item} carries MFG {mfg} but item {usf_item} is MFG "
            f"{expected} -- row not applied, the previous count stands")
        report.rows_blocked += 1
        return False
    return True


def _drop_duplicate_varieties(report) -> None:
    """One report lists each variety once. Two rows resolving to the same
    variety cannot both be the count: drop them all and say so, rather than
    let whichever row is applied last win (same rule as Cheney's grids)."""
    seen: dict = {}
    for ln in report.lines:
        if ln.variety:
            seen.setdefault(ln.variety, []).append(ln)
    dupes = {v for v, ls in seen.items() if len(ls) > 1}
    for v in sorted(dupes):
        report.warnings.append(
            f"duplicate variety {v!r} ({len(seen[v])} rows: items "
            + ", ".join(ln.usf_item_no or ln.mfg_code for ln in seen[v])
            + ", on hand " + str([ln.cases_on_hand for ln in seen[v]])
            + ") -- none applied, the previous count stands")
    if dupes:
        report.rows_blocked += sum(len(seen[v]) for v in dupes)
        report.lines = [ln for ln in report.lines if ln.variety not in dupes]


def _header_date_label(cell) -> str:
    """A header cell that is ONLY a date, as "m/d/yyyy"; "" for anything else."""
    if isinstance(cell, (datetime, date)):
        return f"{cell.month}/{cell.day}/{cell.year}"
    s = str(cell or "").strip()
    return s if _BARE_DATE_RE.fullmatch(s) else ""


def _merge_two_row_header(rows: list, header_idx: int) -> list:
    """The header row with each bare-date heading joined to the word above it.

    Zebulon's workbook (Kathleen Waggener, since 12/21/2026) spreads the
    heading over two rows: "ON ORDER | Forecast | Forecast ..." and, below,
    only the dates. Read alone, the lower row has no usage column, so on hand
    was applied and usage silently stopped refreshing. Only date cells change;
    a blank above a date carries "Forecast" on from the left (a merged cell),
    never "ON ORDER"."""
    header = list(rows[header_idx])
    if header_idx == 0:
        return header
    above = rows[header_idx - 1]
    carry = ""
    for i, cell in enumerate(header):
        day = _header_date_label(cell)
        if not day:
            carry = ""
            continue
        word = above[i] if i < len(above) else None
        word = word.strip() if isinstance(word, str) else ""
        if not word:
            word = carry
        carry = word if _norm(word).startswith("forecast") else ""
        if word:
            header[i] = f"{word} {day}"
    return header


def item_col_by_content(rows: list, header_idx: int, skip=()) -> Optional[int]:
    """The column whose cells below the header are mostly known US Foods item
    numbers (USF_ITEM_NO_TO_MFG) -- for a report whose item heading is new."""
    best, best_hits = None, 0
    body = rows[header_idx + 1: header_idx + 60]
    width = max((len(r) for r in body), default=0)
    for c in range(width):
        if c in skip:
            continue
        hits = sum(1 for r in body if c < len(r)
                   and _clean_code(r[c]) in USF_ITEM_NO_TO_MFG)
        if hits > best_hits:
            best, best_hits = c, hits
    return best if best_hits >= 2 else None


def _is_report_header(row: list[str]) -> bool:
    norms = [_norm(c) for c in row]
    has_item = any(n == "item" for n in norms)
    has_on_hand = any(looks_on_hand(n, c) for n, c in zip(norms, row))
    return has_item and has_on_hand


def _build_report_from_table(table: list[list[str]],
                             distributor: str,
                             warehouse: str) -> Optional[InventoryReport]:
    """Turn one extracted <table> into an InventoryReport, or None if the
    table isn't an inventory & usage report."""
    if not table:
        return None
    # Find the header row (usually row 0, but tolerate a leading title row).
    header_idx = next((i for i, r in enumerate(table) if _is_report_header(r)),
                      None)
    if header_idx is None:
        return None

    header = table[header_idx]
    norms = [_norm(c) for c in header]

    col_item = col_mfg = col_desc = col_oo = None
    oh_cands: list = []
    week_cols: list[tuple[int, Optional[date]]] = []  # (col_idx, date|None)
    for idx, (raw, n) in enumerate(zip(header, norms)):
        if n == "item" and col_item is None:
            col_item = idx
        elif (n.startswith("vendor") or n.startswith("mfg")) and col_mfg is None:
            col_mfg = idx
        elif n == "description" and col_desc is None:
            col_desc = idx
        elif looks_on_hand(n, raw):
            oh_cands.append(idx)
        elif n.startswith("onorder") and col_oo is None:
            col_oo = idx
        elif (n.startswith("forecast") and not _is_money(n, raw)) \
                or _BARE_DATE_RE.fullmatch(raw or ""):
            # A usage week is headed "Forecast <date>" or just the date. Any
            # other heading that merely CONTAINS a date ("PO due 6/12",
            # "Updated 6/10/2026") is not a week of usage and used to be
            # averaged into weekly_usage.
            week_cols.append((idx, _parse_header_date(raw)))

    pick_warn: list = []
    col_oh = _pick_column(oh_cands, _on_hand_rank, header, "on-hand", pick_warn)
    if col_oh is None or (col_item is None and col_mfg is None):
        return None

    # Nearest week = earliest-dated forecast column (fall back to leftmost when
    # the dates don't parse). That is the current operating week's usage rate.
    week_col = None
    week_label = ""
    if week_cols:
        ordered = sorted(
            week_cols,
            key=lambda wc: (wc[1] is None, wc[1] or date.max, wc[0]),
        )
        week_col = ordered[0][0]
        week_label = header[week_col]

    report = InventoryReport(distributor=distributor, warehouse=warehouse,
                             week_label=week_label)
    report.warnings.extend(pick_warn)
    if not week_cols:
        report.warnings.append(
            "on hand was read but NO usage / forecast column was found -- "
            "weekly usage not refreshed. Headers seen: "
            + " | ".join(str(h)[:30] for h in header)[:300])

    for r in table[header_idx + 1:]:
        usf_item = _clean_code(r[col_item]) if (col_item is not None and col_item < len(r)) else ""
        mfg = _clean_code(r[col_mfg]) if (col_mfg is not None and col_mfg < len(r)) else ""
        # Qualify a data row: it must carry a numeric item or mfg code AND a
        # numeric on-hand value. Skips header repeats, blank, and total rows.
        if not (re.fullmatch(r"\d{3,}", usf_item) or re.fullmatch(r"\d{3,}", mfg)):
            continue
        if not _check_item_vs_mfg(usf_item, mfg, report):
            continue
        raw_oh = r[col_oh] if col_oh < len(r) else None
        on_hand = _to_float(raw_oh)
        if on_hand is None:
            if not _is_blank(raw_oh):
                report.bad_cells.append(
                    f"{mfg or usf_item}: on hand {str(raw_oh)[:40]!r}")
            continue
        on_order = _to_float(r[col_oo]) if (col_oo is not None and col_oo < len(r)) else None
        # weekly_usage = AVERAGE of all forecast-week columns -- a smoother
        # rate than any single week (JD: weeks remaining = on hand / avg usage).
        _wk_vals = []
        for _c, _ in week_cols:
            if _c < len(r):
                _v = _to_float(r[_c])
                if _v is not None:
                    _wk_vals.append(_v)
        weekly = round(sum(_wk_vals) / len(_wk_vals), 2) if _wk_vals else None
        desc = r[col_desc].strip() if (col_desc is not None and col_desc < len(r)) else ""

        # Variety via MFG code, falling back to USF item # -> MFG.
        code = mfg or USF_ITEM_NO_TO_MFG.get(usf_item, "")
        variety = _HH_MFG_MAP.get(code)
        if variety is None:
            report.unmapped_codes.append(mfg or usf_item)

        report.lines.append(ReportLine(
            usf_item_no=usf_item,
            mfg_code=code,
            description=desc,
            variety=variety,
            cases_on_hand=on_hand,
            on_order=on_order,
            weekly_usage=weekly,
        ))

    _drop_duplicate_varieties(report)
    return report if (report.lines or report.bad_cells or report.rows_blocked) else None


def looks_like_report(subject: str = "", body: str = "") -> bool:
    """Heuristic: does this message look like an inventory & usage report?

    Used to decide whether to surface an "unknown rep" error for a report from
    a sender that isn't yet mapped -- so a new DC rep's first report doesn't get
    silently dropped, while unrelated mail stays quiet.
    """
    s = (subject or "").lower()
    if "inventory" in s and ("usage" in s or "weekly" in s):
        return True
    b = (body or "").lower()
    return "current on hand" in b


def _own_html(html: str) -> str:
    """The reply's OWN part of an HTML body: everything above the first
    reply/forward quote marker (same markers as usf_screenshot.cids_above_quote,
    imported lazily -- that module imports this one)."""
    text = html or ""
    try:
        from integrations.usf_screenshot import _HTML_QUOTE_MARKERS
    except ImportError:  # standalone / test use
        from usf_screenshot import _HTML_QUOTE_MARKERS  # type: ignore
    m = _HTML_QUOTE_MARKERS.search(text)
    return text[:m.start()] if m else text


def _own_text(text: str) -> str:
    """The reply's own plain text, without the quoted thread below it."""
    try:
        from integrations.usf_screenshot import strip_quoted
    except ImportError:  # standalone / test use
        from usf_screenshot import strip_quoted  # type: ignore
    return strip_quoted(text or "")


def parse_report_html(html: str, *, distributor: str = "",
                      warehouse: str = "",
                      include_quoted: bool = False) -> Optional[InventoryReport]:
    """Parse the first inventory & usage report table in the reply's OWN part
    of an HTML body. Returns None if there is none.

    The body is cut at the reply/forward quote marker BEFORE any table is
    extracted. Taking "the first report table anywhere" used to read the
    QUOTED previous message whenever the new reply carried no table of its own
    -- so "running late, will send tomorrow" re-applied last week's count as a
    fresh one dated today, erasing a week of burn and any receipts since
    (review 2026-11-12). ``include_quoted=True`` restores the old whole-body
    read; it exists only so a caller can tell "no report" from "a report that
    is only in the quote" (see quoted_only_report).
    """
    for table in _extract_tables_html(html if include_quoted else _own_html(html)):
        report = _build_report_from_table(table, distributor, warehouse)
        if report is not None:
            return report
    return None


def quoted_only_report(html: str = "", text: str = "") -> bool:
    """True when the message carries a report table ONLY inside the quoted
    thread: nothing in the reply's own part, something below the marker."""
    if parse_report_html(html or "") is not None \
            or parse_report_text(text or "") is not None:
        return False
    return (parse_report_html(html or "", include_quoted=True) is not None
            or parse_report_text(text or "", include_quoted=True) is not None)


def parse_report_text(text: str, *, distributor: str = "",
                      warehouse: str = "",
                      include_quoted: bool = False) -> Optional[InventoryReport]:
    """Fallback parser for a plain-text body (no HTML table).

    Outlook flattens the table to one cell per line separated by blank lines.
    We rebuild rows by finding the ITEM header, treating every non-empty line
    up to the first all-digit item number as the header, then chunking the
    remaining cells into rows of that width.

    Like parse_report_html, only the reply's own text is read: everything from
    the first quote marker ("On ... wrote:", "From: ", "-----Original
    Message-----") down is the previous message, not this week's count.
    """
    if not include_quoted:
        text = _own_text(text)
    if not text:
        return None
    cells = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # Locate the header start ("ITEM") that is followed (somewhere) by a
    # "CURRENT ON HAND" cell.
    start = None
    for i, c in enumerate(cells):
        if _norm(c) == "item":
            window = cells[i:i + 25]
            if any("onhand" in _norm(w) for w in window):
                start = i
                break
    if start is None:
        return None
    # Header runs until the first cell that is a bare item number (>=4 digits).
    j = start + 1
    while j < len(cells) and not re.fullmatch(r"\d{4,}", cells[j]):
        j += 1
    header = cells[start:j]
    ncols = len(header)
    if ncols < 3:
        return None
    body_cells = cells[j:]
    # Chunk into rows; stop if a chunk doesn't start with a numeric item code
    # (signals we've run past the table into signature/quoted text).
    rows = [header]
    for k in range(0, len(body_cells) - ncols + 1, ncols):
        chunk = body_cells[k:k + ncols]
        if not re.fullmatch(r"\d{3,}", chunk[0]):
            break
        rows.append(chunk)
    return _build_report_from_table(rows, distributor, warehouse)


def parse_report_xlsx(xlsx_bytes: bytes, *, distributor: str = "",
                      warehouse: str = "") -> Optional[InventoryReport]:
    """Parse a US Foods inventory & usage .xlsx report into an InventoryReport.

    Three layouts are recognized, all self-detected by their header row:

      Manassas "Product Usage"::

        ... | Product Number | Product Description | Cases |  | Cases On Hand
        ... | 1055064        | BAGEL, ASIGO ...    | 3     |  | 22

      La Mirada "SM Inventory"::

        SKU   | US Foods Number | CURR OH | Forecast | Weeks on Hand | ...
        Plain | 7095637         | 173     | 60       | 2.88          | ...

      Alcoa/Knoxville "Assortment Management Tool" (DC 6H, market 2270)::

        ... | APN     | Description | Manufacturer Product Number | Sales Pack Size | On Hand Quantity | On Order Quantity | Weekly Average Demand (Last 4 Weeks)
        ... | 7095637 | BAGEL, PLAIN| 1150                        | 10/6/4.25 OZ    | 2                | 56                | 5

    The on-hand column is "Cases On Hand" / "CURR OH" / "On Hand Quantity"; the
    weekly usage column is "Cases" (cases used, one week), "Forecast"
    (predicted weekly cases), or "Weekly Average Demand". The item column is the
    USF catalog item # ("Product Number" / "US Foods Number" / "APN"). The
    Assortment Management Tool also carries the H&H mfg code in "Manufacturer
    Product Number"; the other two have no Vendor#/MFG column, so variety
    resolves through the ``USF_ITEM_NO_TO_MFG`` fallback. Every worksheet is
    scanned because the Assortment Management Tool puts its grid on a later
    sheet behind ~9 single-cell summary sheets (QOH, QOO, APN Count, ...).

    Returns None when the workbook isn't a recognizable report, so the caller
    can fall through to other parsers without raising.
    """
    try:
        import openpyxl  # local import; openpyxl is already a project dep
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True,
                                    read_only=True)
    except Exception:  # noqa: BLE001 -- a non-xlsx / corrupt file isn't a report
        return None

    # Item-number header across the USF report variants: Manassas "Product
    # Number", La Mirada "US Foods Number", Assortment Management Tool "APN".
    # (The Assortment Management Tool's leading "Market|APN" column normalizes
    # to "marketapn", so only the bare "APN" column is read as the item #.)
    _ITEM_HEADERS = ("productnumber", "productnum", "productno",
                     "usfoodsnumber", "usfnumber", "usfoodsnum", "item", "apn")

    def _find_header(sheet_rows):
        for i, row in enumerate(sheet_rows):
            cells = [c for c in row if c is not None]
            norms = [_norm(c) for c in cells]
            if not any(looks_on_hand(n, c) for n, c in zip(norms, cells)):
                continue
            if (any(n in _ITEM_HEADERS for n in norms)
                    or item_col_by_content(sheet_rows, i) is not None):
                return i
        return None

    # The report grid may not be on the active sheet. The Assortment Management
    # Tool workbook leads with ~9 single-cell summary sheets (QOH, QOO, APN
    # Count, OH $, ...) and puts the line items on a later sheet. Scan every
    # worksheet and use the first one that carries a recognizable report header.
    rows = []
    header_idx = None
    for ws in wb.worksheets:
        sheet_rows = [list(r) for r in ws.iter_rows(values_only=True)]
        idx = _find_header(sheet_rows)
        if idx is not None:
            rows = sheet_rows
            header_idx = idx
            break
    if header_idx is None:
        return None

    header = _merge_two_row_header(rows, header_idx)
    norms = [_norm(c) for c in header]
    col_item = col_mfg = col_desc = col_oo = None
    oh_cands: list = []
    col_use_list = []
    week_cols: list = []       # "Forecast <date>" columns, one per week
    week_label = ""
    for idx, (raw, n) in enumerate(zip(header, norms)):
        if n in _ITEM_HEADERS and col_item is None:
            col_item = idx
        elif (n.startswith("vendor") or n.startswith("mfg")
              or n.startswith("manufacturer")) and col_mfg is None:
            # Manassas/La Mirada have no MFG column; the Assortment Management
            # Tool carries "Manufacturer Product Number" (the H&H mfg code).
            col_mfg = idx
        elif "description" in n and col_desc is None:
            col_desc = idx
        elif looks_on_hand(n, raw):
            oh_cands.append(idx)
        elif n.startswith("onorder") and col_oo is None:
            # Informational only -- the open PO is ingested from its own
            # confirmation, so it is never applied to on hand here.
            col_oo = idx
        elif n.startswith("forecast") and _parse_header_date(str(raw)):
            week_cols.append(idx)
        elif looks_usage(n, raw):
            col_use_list.append(idx)
        if raw and "time frame" in str(raw).lower() and not week_label:
            week_label = str(raw).strip()

    pick_warn: list = []
    col_oh = _pick_column(oh_cands, _on_hand_rank, header, "on-hand", pick_warn)
    if col_item is None and col_oh is not None:
        # a renamed item heading: find the column by its contents
        col_item = item_col_by_content(rows, header_idx,
                                       skip={c for c in (col_mfg, col_desc, col_oh, col_oo)
                                             if c is not None} | set(col_use_list))
        if col_item is not None and col_item in col_use_list:
            col_use_list.remove(col_item)
    if col_oh is None or col_item is None:
        return None
    # ONE usage column. Every usage-looking heading used to be averaged
    # together, so "Average Cost" / "Avg Price" / "Last Week Sold $" were
    # blended into weekly_usage (148.17 cs/wk for a SKU that moves 5).
    col_use = _pick_column(col_use_list, _usage_rank, header, "usage", pick_warn)
    if len(week_cols) == 1 and col_use is None:
        col_use, week_cols = week_cols[0], []
    if week_cols:
        # One column per forecast week: weekly usage is their AVERAGE, the same
        # rule as the pasted-table layout (_build_report_from_table).
        col_use = None
        first = min(week_cols, key=lambda c: _parse_header_date(str(header[c])))
        week_label = week_label or str(header[first]).strip()
    # Fall back to the usage column's own header as the week label (the
    # Assortment Management Tool has no "time frame" cell).
    if not week_label and col_use is not None:
        week_label = str(header[col_use]).strip()

    report = InventoryReport(distributor=distributor, warehouse=warehouse,
                             week_label=week_label)
    report.warnings.extend(pick_warn)
    if col_use is None and not week_cols:
        report.warnings.append(
            "on hand was read but NO usage column was found (expected Cases / "
            "Forecast / Weekly Average Demand / <N> Week Average ...) -- "
            "weekly usage not refreshed. Headers seen: "
            + " | ".join(str(h)[:30] for h in header if h is not None)[:300])
    for r in rows[header_idx + 1:]:
        usf_item = _clean_code(r[col_item]) if col_item < len(r) else ""
        if not re.fullmatch(r"\d{3,}", usf_item):
            continue
        raw_oh = r[col_oh] if col_oh < len(r) else None
        on_hand = _to_float(raw_oh)
        if on_hand is None:
            if not _is_blank(raw_oh):
                report.bad_cells.append(
                    f"{usf_item}: on hand {str(raw_oh)[:40]!r}")
            continue
        on_order = (_to_float(r[col_oo])
                    if (col_oo is not None and col_oo < len(r)) else None)
        _wv = (_to_float(r[col_use])
               if (col_use is not None and col_use < len(r)) else None)
        if week_cols:
            _wks = [v for v in (_to_float(r[c]) for c in week_cols if c < len(r))
                    if v is not None]
            _wv = sum(_wks) / len(_wks) if _wks else None
        weekly = round(_wv, 2) if _wv is not None else None
        mfg = _clean_code(r[col_mfg]) if (col_mfg is not None and col_mfg < len(r)) else ""
        if not _check_item_vs_mfg(usf_item, mfg, report):
            continue
        desc = (str(r[col_desc]).strip()
                if (col_desc is not None and col_desc < len(r) and r[col_desc] is not None)
                else "")
        code = mfg or USF_ITEM_NO_TO_MFG.get(usf_item, "")
        variety = _HH_MFG_MAP.get(code)
        if variety is None:
            report.unmapped_codes.append(mfg or usf_item)
        report.lines.append(ReportLine(
            usf_item_no=usf_item,
            mfg_code=code,
            description=desc,
            variety=variety,
            cases_on_hand=on_hand,
            on_order=on_order,
            weekly_usage=weekly,
        ))

    _drop_duplicate_varieties(report)
    return report if (report.lines or report.bad_cells or report.rows_blocked) else None


__all__ = [
    "REPORT_SENDER_TO_WAREHOUSE",
    "USF_ITEM_NO_TO_MFG",
    "CASE_SIZE",
    "warehouse_for_sender",
    "ReportLine",
    "InventoryReport",
    "looks_like_report",
    "parse_report_html",
    "parse_report_text",
    "quoted_only_report",
    "parse_report_xlsx",
]
