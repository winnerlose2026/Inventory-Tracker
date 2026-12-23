"""Shared CSV helpers for SFTP inbox parsers."""

import csv
import io
import re
from datetime import date, datetime
from typing import Iterator

# Header aliases. Values are lowercased; the loader lowercases incoming
# headers before lookup. Add more aliases here when new distributor
# exports surface.
HEADER_ALIASES: dict[str, list[str]] = {
    "variety":         ["variety", "item description", "description",
                        "product description", "item name", "product"],
    "warehouse":       ["warehouse", "dc", "ship from", "ship-from",
                        "ship from dc", "warehouse name", "dc name",
                        "location", "branch"],
    "warehouse_code":  ["dc code", "warehouse code", "branch code",
                        "ship from code"],
    "distributor_sku": ["distributor_sku", "item #", "item number",
                        "sku", "product code", "item code"],
    "quantity":        ["quantity", "qty", "on hand", "on_hand",
                        "cases on hand", "cases", "case qty",
                        "cs_qty", "cs qty",
                        "shipped qty", "qty shipped"],
    "weeks_remaining": ["weeks_remaining", "weeks remaining",
                        "wks_remaining", "weeks_of_stock", "wos"],
    "unit":            ["unit", "uom", "unit of measure", "pack"],
    "case_size":       ["case_size", "case size", "pack size",
                        "units per case"],
    "case_cost":       ["case_cost", "case cost", "cost", "unit cost",
                        "extended unit cost"],
    "price":           ["price", "unit price"],
    "extended_cost":   ["extended cost", "ext cost", "line total",
                        "amount"],
    "po_number":       ["po", "po #", "po number", "purchase order",
                        "purchase order #", "purchase order number",
                        "order #", "order number"],
    "po_revision":     ["po revision", "po rev", "revision",
                        "rev"],
    "order_date":      ["order date", "ship date", "invoice date",
                        "date", "delivery date"],
    "weekly_usage":    ["weekly_usage", "weekly usage", "avg weekly",
                        "4wk avg", "8wk avg", "13wk avg",
                        "moving average"],
    "as_of":           ["as_of", "as of", "snapshot timestamp",
                        "timestamp", "snapshot", "count date",
                        "inventory date", "report date", "as of date"],
}


_FILENAME_DATE_RES = (
    # 2026-11-30 / 2026_11_30 / 20261130
    (re.compile(r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)"), "ymd"),
    # 11-30-2026 / 11_30_2026
    (re.compile(r"(?<!\d)(\d{1,2})[-_.](\d{1,2})[-_.](20\d{2})(?!\d)"), "mdy"),
)


def parse_date_iso(raw: str) -> str:
    """Normalise a date / timestamp cell to ISO-8601, or "" if unreadable.

    A value with a time of day keeps it ("2026-11-30T06:15:00", offset kept
    when given); a bare date stays a bare date ("2026-11-30"), which the apply
    path reads as a local calendar day."""
    s = (raw or "").strip()
    if not s:
        return ""
    t = s[:-1] + "+00:00" if s[-1:] in ("Z", "z") else s
    try:
        dt = datetime.fromisoformat(t)
        return dt.isoformat() if ("T" in t or " " in t.strip()) else dt.date().isoformat()
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p",
                "%m/%d/%y %H:%M", "%m/%d/%y %I:%M %p"):
        try:
            return datetime.strptime(s, fmt).isoformat()
        except ValueError:
            continue
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%Y/%m/%d", "%d-%b-%Y",
                "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def date_from_filename(name: str) -> str:
    """ISO date embedded in a file name (inventory_20261130.csv), or ""."""
    base = (name or "").rsplit("/", 1)[-1]
    for rx, order in _FILENAME_DATE_RES:
        m = rx.search(base)
        if not m:
            continue
        a, b, c = m.groups()
        y, mo, d = (a, b, c) if order == "ymd" else (c, a, b)
        try:
            return date(int(y), int(mo), int(d)).isoformat()
        except ValueError:
            continue
    return ""


def _norm_header(h: str) -> str:
    return (h or "").strip().lower().replace("﻿", "")


def _resolve(row: dict, key: str) -> str:
    # Try the canonical key first, then any registered aliases. This
    # guards against alias maps that document friendly variants but
    # forget to include the canonical name itself.
    candidates = [key, *HEADER_ALIASES.get(key, [])]
    seen: set[str] = set()
    for a in candidates:
        if a in seen:
            continue
        seen.add(a)
        if a in row:
            v = row[a]
            if v:
                return v.strip()
    return ""


def iter_rows(content: bytes) -> Iterator[dict]:
    """Yield dicts of {normalized_header: value_str} from a CSV blob.

    Tries UTF-8, falls back to latin-1 (cPanel exports sometimes go
    through Excel and pick up a BOM or cp1252 punctuation).
    """
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    for raw in reader:
        if raw is None:
            continue
        yield {_norm_header(k): (v or "").strip() for k, v in raw.items() if k}


def opt_float(s: str) -> float | None:
    if not s:
        return None
    s = s.replace(",", "").replace("$", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def opt_int(s: str) -> int | None:
    f = opt_float(s)
    return int(f) if f is not None else None


# Map distributor-specific DC codes / city names to our canonical
# "City, ST" warehouse form used in the seed.
USF_DC_ALIASES = {
    # USF DC codes seen in our data
    "5o": "Manassas, VA",
    "2125": "Manassas, VA",
    "5g": "Tampa, FL",         # not currently a stocking DC for us
    "4c": "Phoenix, AZ",
    "manassas": "Manassas, VA",
    "zebulon": "Zebulon, NC",
    "la mirada": "La Mirada, CA",
    "chicago": "Chicago, IL",
    "aurora": "Chicago, IL",
    "bensenville": "Chicago, IL",
    "plainfield": "Chicago, IL",   # replaces Bensenville (2026-12)
    "3t": "Chicago, IL",
    "3y": "Chicago, IL",
    "b5": "Chicago, IL",
    "alcoa": "Alcoa, TN",
    "houston": "Houston, TX",
    "b2": "Houston, TX",       # NW Houston DC code (PO numbers end in B2)
}

CHENEY_DC_ALIASES = {
    "riviera": "Riviera Beach, FL",
    "riviera beach": "Riviera Beach, FL",
    "ocala": "Ocala, FL",
    "punta gorda": "Punta Gorda, FL",
}


def canonical_warehouse(distributor: str, raw: str, raw_code: str = "") -> str:
    """Normalize a distributor-supplied location to our canonical form.

    Tries the alias maps first, then falls back to the raw value if
    it already looks like 'City, ST'. Returns empty string if it can't
    figure it out — caller decides whether to skip the row.
    """
    aliases = USF_DC_ALIASES if distributor == "US Foods" else CHENEY_DC_ALIASES
    for candidate in (raw_code.lower().strip(), raw.lower().strip()):
        if not candidate:
            continue
        if candidate in aliases:
            return aliases[candidate]
        # Strip ", ST" and try again
        head = candidate.split(",", 1)[0].strip()
        if head in aliases:
            return aliases[head]
    # Already in "City, ST" form?
    if raw and "," in raw and len(raw.split(",", 1)[1].strip()) <= 3:
        return raw.strip()
    return ""


# Variety normalization: USF/Cheney often use abbreviations or extra
# words ("Plain Bagel 4oz", "BAGEL PLAIN 4 OZ FROZEN"). Map the most
# common shapes back to our canonical seed varieties.
_KNOWN_VARIETIES = [
    "Whole Wheat Everything", "Whole Wheat",
    "Cinnamon Raisin", "Jalapeno Cheddar",
    "Plain", "Everything", "Sesame", "Poppy Seed",
    "Blueberry", "Egg", "Onion", "Asiago",
    # October LTO (H&H mfg 1154), on the SKU list since 2026-08-28.
    "Pumpernickel",
]


# Whole-wheat spellings seen on distributor exports ("WW", "W/W",
# "WHL WHT", "WHOLE WHT", "WHL WHEAT").
_WW_RE = re.compile(r"\b(?:ww|w/w|w\.w\.?|wh?l\.? ?wh?e?a?t|whole ?wh?e?a?t|whole wht)\b")
_EVERYTHING_RE = re.compile(r"every ?thing|evthg|evrythg|evrything|evry")
_PUMPERNICKEL_RE = re.compile(r"pumper ?nick(?:el|le|l)|pmprnkl|prnkl|pumpernik")


def canonical_variety(raw: str) -> str:
    if not raw:
        return ""
    s = " ".join(raw.lower().split())
    # Compound varieties first so "WW Everything" doesn't land on
    # "Everything" alone (the generic loop below matches "everything" in
    # "ww everything" before it ever reaches the abbreviation checks).
    ww = bool(_WW_RE.search(s)) or "wweverything" in s
    if ww and _EVERYTHING_RE.search(s):
        return "Whole Wheat Everything"
    if _PUMPERNICKEL_RE.search(s):
        return "Pumpernickel"
    for v in _KNOWN_VARIETIES:
        if v.lower() in s:
            return v
    # Common abbreviations
    if "cin rais" in s or "cinn rais" in s:
        return "Cinnamon Raisin"
    if "jal ched" in s or "jalapeno ched" in s:
        return "Jalapeno Cheddar"
    if "poppy" in s:
        return "Poppy Seed"
    if ww:
        return "Whole Wheat"
    return ""


def usage_to_cases(weekly_usage, source_unit: str, unit_norm: str,
                   case_size) -> "float | None":
    """A row's weekly usage in the same unit as its normalized quantity.

    normalize_to_cases divides an each quantity by the case size; the usage
    figure on the same row is in the same unit, so it must be divided too or
    a converted row carries cases on hand next to eaches a week."""
    if weekly_usage is None:
        return None
    u = (source_unit or "").strip().lower()
    if unit_norm == "cs" and u not in ("cs", "case", "cases", "ca") \
            and case_size and case_size > 0:
        return round(float(weekly_usage) / case_size, 2)
    return weekly_usage


def normalize_to_cases(qty: float, source_unit: str,
                      case_size: int | None) -> tuple[float, str]:
    """Convert a (qty, unit) reading into cases when our SKU is
    tracked in ``cs``.

    Returns (qty_in_cases, "cs") when a conversion is possible. If we
    can't convert, returns the input unchanged so the caller can decide
    whether to drop the row or pass it through.

    Cases pass through unchanged. Eaches divide by case_size. Anything
    else is left as-is (caller surfaces a warning).
    """
    u = (source_unit or "").strip().lower()
    if u in ("cs", "case", "cases", "ca"):
        return qty, "cs"
    if u in ("each", "ea", "eaches", "unit", "units", "pc", "pcs", "piece",
             "pieces", ""):
        if case_size and case_size > 0:
            # Round to 2 decimals — fractional cases are valid (we'll
            # render them as e.g. 2.4 cs in the UI). Inventory writes
            # round on display, not here.
            return round(qty / case_size, 2), "cs"
        # Unknown case_size: keep eaches; SKU resolver may still match
        # but the apply path will store the raw number.
        return qty, "each"
    # lb, oz, etc. — out of scope. Leave as-is.
    return qty, u

