"""Parser for distributor "Bagel Inventory and Weekly Usage" worksheets.

A warehouse rep emails an ``.xlsx`` worksheet that lists, per bagel variety,
the current cases on hand (``CS OH``) and the average weekly usage
(``WKLY USE``) at their distribution center. Unlike a PO -- which announces a
restock -- this is a point-in-time on-hand snapshot plus a usage reference, so
the email scanner turns each line into an ``on_hand`` event whose ``SyncItem``
also carries ``weekly_usage``.

Worksheet layout (one sheet, e.g. "H&H Bagel Inventory")::

    DATE   |   |            | 6.1.26 |        | 6.8.26 |        | ...
    USF #  |MFG#|DESCRIPTION | CS OH  |WKLY USE| CS OH  |WKLY USE| ...
    1055064|1159| BAGEL, ...|   48   |   6    |        |        |
    ...

The rep adds one ``CS OH`` / ``WKLY USE`` column-pair per week and fills the
column for the current week. We read the LATEST-dated pair that actually has
data, so a sheet that accumulates weeks and a sheet that carries a single week
both resolve to "this week's snapshot".

The worksheet never names the warehouse -- the *sending rep's email address*
identifies it. ``REP_EMAIL_TO_WAREHOUSE`` maps each known rep to their
``(distributor, canonical warehouse)``. Add new reps here as each warehouse
rep comes online; an unknown sender is surfaced as an error rather than
guessed.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

try:
    from .hh_mfg_codes import HH_MFG_CODE_TO_VARIETY as _HH_MFG_MAP
except ImportError:  # standalone / test use
    from hh_mfg_codes import HH_MFG_CODE_TO_VARIETY as _HH_MFG_MAP  # type: ignore


# Rep email address (lowercased) -> (distributor, canonical warehouse).
# Derived from the one rep registry (integrations/rep_registry.py) -- add a
# worksheet rep THERE (parser="worksheet"), not here. The canonical warehouse
# string must match seed_bagels.py exactly so the reconstructed SKU name
# ("<Variety> Bagel 4oz [USF - Chicago]") matches the seeded inventory key.
try:
    from .rep_registry import sender_map as _registry_sender_map
except ImportError:  # standalone / test use
    from rep_registry import sender_map as _registry_sender_map  # type: ignore

REP_EMAIL_TO_WAREHOUSE: dict[str, tuple[str, str]] = _registry_sender_map(
    "worksheet")

# Cases per case is fixed at 60 (5 doz) across both distributors -- same value
# seed_bagels.py stamps on every SKU.
CASE_SIZE = 60


def warehouse_for_sender(from_header: str) -> tuple[Optional[str], Optional[str]]:
    """Resolve a sender's From: header to (distributor, warehouse).

    Returns (None, None) if the sender is not a known inventory-worksheet rep.
    Resolves the header's real address, never its display name (see
    rep_map.sender_address).
    """
    from integrations.rep_map import sender_address, sender_overrides
    email_addr = sender_address(from_header)
    if not email_addr:
        return None, None
    ov = sender_overrides()
    if email_addr in ov:
        return ov[email_addr]
    return REP_EMAIL_TO_WAREHOUSE.get(email_addr, (None, None))


@dataclass
class WorksheetLine:
    """One bagel row from an inventory worksheet."""
    mfg_code: str
    usf_item_no: str
    description: str
    variety: Optional[str]          # canonical H&H variety (None = unmapped)
    cases_on_hand: float
    weekly_usage: Optional[float]


@dataclass
class InventoryWorksheet:
    """A parsed inventory-and-usage worksheet for one warehouse."""
    distributor: str = ""
    warehouse: str = ""
    snapshot_label: str = ""        # the column's date label, e.g. "6.1.26"
    lines: list = field(default_factory=list)
    unmapped_codes: list = field(default_factory=list)
    # Rows skipped because CS OH held something that is not a number.
    bad_cells: list = field(default_factory=list)
    # Parsed only in part (CS OH read, no usage column beside it).
    warnings: list = field(default_factory=list)


_FULL_NUM_RE = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[-+]?\.\d+")


def _to_float(v) -> Optional[float]:
    """The cell as a number, or None when it is not exactly one. A cell such
    as "12 (3 on hold)" used to be read as 12; it is now refused and reported
    (InventoryWorksheet.bad_cells)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    s = str(v).strip()
    if not _FULL_NUM_RE.fullmatch(s):
        return None
    return float(s.replace(",", ""))


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
     "nov", "dec"), start=1)}


def _parse_date_label(label, default_year: Optional[int] = None) -> Optional[date]:
    """Parse a week's date label into a date for ordering.

    Accepts 'M.D.YY', 'M/D/YYYY', 'M-D-YY', a yearless 'M/D' / 'M.D', and a
    month name ('June 15', 'Jun 15, 2026', '15 June'). A label with no year
    takes ``default_year`` (the caller passes the year the sheet's other
    labels carry); with none it is unparseable.

    Returns None when the label can't be parsed; the caller then picks the
    rightmost populated pair, never an older dated one.
    """
    if label is None:
        return None
    if hasattr(label, "year") and hasattr(label, "month"):  # datetime/date
        try:
            return date(label.year, label.month, label.day)
        except (TypeError, ValueError):
            return None
    text = str(label).strip().lower()
    mo = dy = yr = None
    iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ t][\d:.]+)?", text)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})[./\-](\d{1,2})(?:[./\-](\d{2,4}))?\.?", text)
    if m:
        mo, dy = int(m.group(1)), int(m.group(2))
        yr = int(m.group(3)) if m.group(3) else None
    else:
        m = (re.fullmatch(r"([a-z]{3})[a-z]*\.?\s*(\d{1,2})(?:st|nd|rd|th)?"
                          r"(?:,?\s*(\d{2,4}))?", text)
             or None)
        if m and m.group(1) in _MONTHS:
            mo, dy = _MONTHS[m.group(1)], int(m.group(2))
            yr = int(m.group(3)) if m.group(3) else None
        else:
            m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?[\s\-]*([a-z]{3})[a-z]*\.?"
                             r"(?:,?[\s\-]*(\d{2,4}))?", text)
            if m and m.group(2) in _MONTHS:
                mo, dy = _MONTHS[m.group(2)], int(m.group(1))
                yr = int(m.group(3)) if m.group(3) else None
    if mo is None:
        return None
    if yr is None:
        if default_year is None:
            return None
        yr = default_year
    if yr < 100:
        yr += 2000
    try:
        return date(yr, mo, dy)
    except ValueError:
        return None


def _norm(v) -> str:
    return " ".join(str(v).split()).lower() if v is not None else ""


# The usage column beside each CS OH column. The Chicago rep headed it
# "WKLY USE" until mid-July 2026, then just "USE" -- both mean the same thing.
_USE_HEADERS = frozenset({"wkly use", "use", "weekly use", "wkly usage",
                          "weekly usage", "usage"})


def parse_worksheet_xlsx(xlsx_bytes: bytes, *, distributor: str,
                         warehouse: str) -> InventoryWorksheet:
    """Parse an inventory-worksheet .xlsx into an InventoryWorksheet.

    ``distributor`` and ``warehouse`` are resolved by the caller from the
    sending rep (see ``warehouse_for_sender``) because the file itself does
    not carry them.
    """
    import openpyxl  # local import; openpyxl is already a project dep

    ws_out = InventoryWorksheet(distributor=distributor, warehouse=warehouse)
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
    sheet = wb.active

    rows = [list(r) for r in sheet.iter_rows(values_only=True)]
    if not rows:
        return ws_out

    # Locate the header row (the one naming USF #, MFG #, DESCRIPTION) and the
    # DATE row that sits directly above it.
    header_idx = None
    for i, row in enumerate(rows):
        norm = [_norm(c) for c in row]
        if "mfg #" in norm and "description" in norm and "cs oh" in norm:
            header_idx = i
            break
    if header_idx is None:
        return ws_out

    header = [_norm(c) for c in rows[header_idx]]
    date_row = rows[header_idx - 1] if header_idx > 0 else []

    col_mfg = header.index("mfg #")
    col_desc = header.index("description")
    col_usf = header.index("usf #") if "usf #" in header else None

    # Build the (CS OH, WKLY USE) column pairs, with each pair's date label.
    # A yearless label ("6/15", "June 15") takes the year the sheet's other
    # labels carry, else the current year.
    cs_cols = [c for c, name in enumerate(header) if name == "cs oh"]
    raw_labels = {c: (date_row[c] if c < len(date_row) else None) for c in cs_cols}
    years = [d.year for d in (_parse_date_label(v) for v in raw_labels.values()) if d]
    # With no dated label to anchor on, start yearless labels in LAST year
    # when the sheet spans New Year (Dec then Jan); the left-to-right roll
    # below then moves January into the current year.
    ref_year = min(years) if years else date.today().year
    if not years:
        _first = next((_parse_date_label(raw_labels[c], ref_year)
                       for c in sorted(cs_cols)
                       if _parse_date_label(raw_labels[c], ref_year)), None)
        _today = date.today()
        if _first is not None and _first > _today:
            ref_year -= 1
    pairs = []  # (date_or_None, position_idx, cs_col, wk_col, label)
    prev = None
    for c in sorted(cs_cols):
        wk_col = c + 1 if (c + 1) < len(header) and header[c + 1] in _USE_HEADERS else None
        label = str(raw_labels[c]).strip() if raw_labels[c] is not None else ""
        d = _parse_date_label(raw_labels[c], ref_year)
        if (d is not None and _parse_date_label(raw_labels[c]) is None
                and prev is not None and d < prev):
            # A yearless label that would fall before the week to its left
            # crossed New Year ("12/28" then "1/4"): weeks run left to right,
            # so roll it into the next year instead of letting December win.
            try:
                d = d.replace(year=d.year + 1)
            except ValueError:
                d = None
        if d is not None:
            prev = d
        pairs.append((d, c, c, wk_col, label))

    if not pairs:
        return ws_out

    data_rows = rows[header_idx + 1:]

    def _pair_has_data(cs_col: int) -> bool:
        for r in data_rows:
            if cs_col < len(r) and _to_float(r[cs_col]) is not None:
                return True
        return False

    # Choose the active pair: the latest-dated pair that actually has CS OH
    # data. If ANY populated pair's label can't be parsed as a date, dates
    # can't order the pairs, so take the rightmost populated pair (the rep
    # adds each week to the right). The old sort ranked an unparseable label
    # BELOW every dated one, so this week's "6/15" lost to last week's
    # "6.8.26" and the stale count was re-applied.
    candidates = [p for p in pairs if _pair_has_data(p[2])]
    if not candidates:
        candidates = pairs  # nothing populated yet; still report the lines
    rightmost = max(candidates, key=lambda p: p[1])
    # A yearless label ("6/15", "12/28") can only be guessed into a year, and
    # around New Year any guess can misorder the weeks. Dates order the
    # columns only when EVERY populated label carries its own year; otherwise
    # take the rightmost populated pair (the rep adds each week to the right).
    def _has_year(c):
        return _parse_date_label(raw_labels.get(c)) is not None
    if any(p[0] is None or not _has_year(p[2]) for p in candidates):
        active = rightmost
    else:
        active = max(candidates, key=lambda p: (p[0], p[1]))
    if active is not rightmost:
        ws_out.warnings.append(
            f"read the {active[4] or '(undated)'!r} CS OH column, not the "
            f"rightmost filled one ({rightmost[4] or '(undated)'!r}) -- its "
            "date label is later; check the sheet's week headings")
    _, _, cs_col, wk_col, label = active
    ws_out.snapshot_label = label
    if wk_col is None:
        _next = header[cs_col + 1] if (cs_col + 1) < len(header) else ""
        ws_out.warnings.append(
            f"CS OH was read but the column beside it ({_next!r}) is not a "
            "usage column -- weekly usage not refreshed. Headers seen: "
            + " | ".join(h[:20] for h in header if h)[:300])

    for r in data_rows:
        mfg_raw = r[col_mfg] if col_mfg < len(r) else None
        if mfg_raw is None or str(mfg_raw).strip() == "":
            continue
        # MFG codes are integers in the sheet (e.g. 1159) -> normalize to str.
        mfg_code = str(mfg_raw).strip()
        if mfg_code.endswith(".0"):
            mfg_code = mfg_code[:-2]
        raw_oh = r[cs_col] if cs_col < len(r) else None
        cs_oh = _to_float(raw_oh)
        if cs_oh is None:
            if raw_oh is not None and str(raw_oh).strip() != "":
                ws_out.bad_cells.append(
                    f"{mfg_code}: CS OH {str(raw_oh)[:40]!r}")
            continue
        wkly = _to_float(r[wk_col]) if (wk_col is not None and wk_col < len(r)) else None
        usf_no = ""
        if col_usf is not None and col_usf < len(r) and r[col_usf] is not None:
            usf_no = str(r[col_usf]).strip()
            if usf_no.endswith(".0"):
                usf_no = usf_no[:-2]
        desc = str(r[col_desc]).strip() if col_desc < len(r) and r[col_desc] is not None else ""
        variety = _HH_MFG_MAP.get(mfg_code)
        if variety is None:
            ws_out.unmapped_codes.append(mfg_code)
        ws_out.lines.append(WorksheetLine(
            mfg_code=mfg_code,
            usf_item_no=usf_no,
            description=desc,
            variety=variety,
            cases_on_hand=cs_oh,
            weekly_usage=wkly,
        ))

    # One worksheet lists each variety once. Two rows resolving to the same
    # variety (a second pack, a mis-keyed MFG #) cannot both be the count:
    # drop them all and say so rather than let the last row win.
    seen: dict = {}
    for ln in ws_out.lines:
        if ln.variety:
            seen.setdefault(ln.variety, []).append(ln)
    dupes = {v for v, ls in seen.items() if len(ls) > 1}
    for v in sorted(dupes):
        ws_out.warnings.append(
            f"duplicate variety {v!r} ({len(seen[v])} rows: MFG "
            + ", ".join(ln.mfg_code for ln in seen[v])
            + ", CS OH " + str([ln.cases_on_hand for ln in seen[v]])
            + ") -- none applied, the previous count stands")
    if dupes:
        ws_out.lines = [ln for ln in ws_out.lines if ln.variety not in dupes]

    return ws_out


__all__ = [
    "REP_EMAIL_TO_WAREHOUSE",
    "CASE_SIZE",
    "warehouse_for_sender",
    "WorksheetLine",
    "InventoryWorksheet",
    "parse_worksheet_xlsx",
]
