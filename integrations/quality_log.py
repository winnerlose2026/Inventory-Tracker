"""Quality checks per production lot (Production Log tab, "Lots & quality").

Replaces JD's "Quality Control Log - Packaging Bagels.xlsx": same fields and
1-5 ratings, plus an issue (type, severity, hold, cases, what was done, open /
resolved). A lot number is the H&H item code + the bake date, MMDDYYYY
(115012212026 = par-bake Plain, 12/21/26; the older MMDDYY form, 1150122126, still reads), so a check joins to the Daily
Production sheets' lots and, through them, to the POs and DCs that got it.

Lots come from both sides: the sheets cover distributor POs, while many checks
are on full-bake lots that never appear on one.

Records live in data/qc_log.json. A hold here is a flag for people; it does
not move stock or stop a PO.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime

from integrations.hh_mfg_codes import HH_MFG_CODE_TO_VARIETY

# Full-bake item codes, as used on the QC spreadsheet.
FULL_BAKE_CODES = {"1160": "Plain", "1163": "Sesame", "1165": "Cinnamon Raisin",
                   "1168": "Everything", "1170": "Everything", "1172": "Asiago"}
VARIETIES = sorted(set(HH_MFG_CODE_TO_VARIETY.values()))
BAKE_TIMES = ["Morning", "Afternoon", "Overnight"]
BAKE_TYPES = ["ParBake", "Full Bake"]
COLORS = ["Pale", "Light Color", "Golden Brown", "Dark Brown", "Burnt"]
RATINGS = ["appearance", "crust", "crumb", "flavor"]
REVIEWERS = ["JD", "Gabo", "Jessica"]
ISSUE_TYPES = ["Shape / size", "Color / bake", "Underweight", "Overweight",
               "Seed / topping coverage", "Texture", "Odor / flavor", "Foreign material",
               "Mold / shelf life", "Packaging / label", "Other"]
SEVERITIES = ["Minor", "Major", "Critical"]
_ALIASES = {"poppy": "Poppy Seed", "cheddar jalapeno": "Jalapeno Cheddar"}
# <item><MMDDYYYY> (12 digits, current) or <item><MMDDYY> (10 digits, legacy).
_LOT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{4}|\d{2})$")
MAX_TEXT = 2000


def norm_variety(v) -> str:
    s = " ".join(str(v or "").split())
    low = s.lower()
    if low in _ALIASES:
        return _ALIASES[low]
    return next((x for x in VARIETIES if x.lower() == low), s)


def parse_lot(lot) -> dict:
    """{variety, bake_type, bake_date} a lot number spells out ('' if not)."""
    m = _LOT_RE.match(str(lot or "").strip())
    out = {"variety": "", "bake_type": "", "bake_date": ""}
    if not m:
        return out
    code, mm, dd, yy = m.groups()
    year = int(yy) if len(yy) == 4 else 2000 + int(yy)
    if code in HH_MFG_CODE_TO_VARIETY:
        out.update(variety=HH_MFG_CODE_TO_VARIETY[code], bake_type="ParBake")
    elif code in FULL_BAKE_CODES:
        out.update(variety=FULL_BAKE_CODES[code], bake_type="Full Bake")
    try:
        out["bake_date"] = date(year, int(mm), int(dd)).isoformat()
    except ValueError:
        pass
    return out


def _iso_date(v) -> str:
    """A stored sheet date as ISO, or '' (the parser can keep a raw MM/DD/YYYY)."""
    try:
        return date.fromisoformat(str(v or "").strip()[:10]).isoformat()
    except ValueError:
        return ""


def _lot(v) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v if v is not None else "").strip().upper()
    return "" if s in ("N/A", "NA", "NONE", "-") else s


def _pick(value, allowed: list, label: str, errors: list) -> str:
    s = " ".join(str(value or "").split())
    if not s:
        return ""
    hit = next((a for a in allowed if a.lower() == s.lower()), None)
    if hit is None:
        errors.append(f"{label} '{s[:40]}' is not one of the choices")
        return ""
    return hit


def clean_entry(body: dict, today: "date | None" = None) -> tuple:
    """(entry, errors) from a form or a spreadsheet row. Never guesses: a
    value it cannot read is an error, not a blank."""
    errors: list = []
    e: dict = {}
    raw = str(body.get("date") or "")[:10]
    try:
        d = date.fromisoformat(raw)
        if d > (today or date.today()):
            errors.append("the date is in the future")
        e["date"] = d.isoformat()
    except ValueError:
        errors.append("a check date is required")
        e["date"] = ""
    e["lot"] = _lot(body.get("lot"))
    if e["lot"] and not re.fullmatch(r"[A-Z0-9][A-Z0-9 ./_-]{2,23}", e["lot"]):
        errors.append("the lot number has characters a lot number cannot have")
    info = parse_lot(e["lot"])
    e["variety"] = norm_variety(body.get("variety")) or info["variety"]
    if e["variety"] not in VARIETIES:
        errors.append("pick a bagel variety")
    elif info["variety"] and info["variety"] != e["variety"]:
        errors.append(f"lot {e['lot']} is {info['variety']}, not {e['variety']}")
    e["bake_type"] = _pick(body.get("bake_type"), BAKE_TYPES, "Bagel type", errors) \
        or info["bake_type"]
    e["bake_time"] = _pick(body.get("bake_time"), BAKE_TIMES, "Bake time", errors)
    e["color"] = _pick(body.get("color"), COLORS, "Color", errors)
    for k in RATINGS:
        v = body.get(k)
        if v in (None, ""):
            e[k] = None
            continue
        try:
            f = float(v)
            if isinstance(v, bool) or f != int(f) or not 1 <= f <= 5:
                raise ValueError
            e[k] = int(f)
        except (TypeError, ValueError):
            e[k] = None
            errors.append(f"{k} must be 1 to 5")
    weights = body.get("weights")
    if isinstance(weights, str):
        weights = [w for w in re.split(r"[\s,;/+]+", weights) if w]
    e["weights"] = []
    for w in (weights if isinstance(weights, list) else []):
        try:
            f = float(w)
            if not 0.5 <= f <= 20:
                raise ValueError
            e["weights"].append(round(f, 2))
        except (TypeError, ValueError):
            errors.append(f"weight '{str(w)[:12]}' is not a bagel weight in ounces")
    for k in ("notes", "tag", "action"):
        e[k] = str(body.get(k) or "").strip()[:MAX_TEXT]
    e["reviewer"] = str(body.get("reviewer") or "").strip()[:60]
    e["issue_type"] = _pick(body.get("issue_type"), ISSUE_TYPES, "Issue", errors)
    if e["issue_type"]:
        e["severity"] = _pick(body.get("severity"), SEVERITIES, "Severity", errors) or "Minor"
        e["issue_status"] = "resolved" if body.get("issue_status") == "resolved" else "open"
        e["hold"] = bool(body.get("hold")) and e["issue_status"] == "open"
        c = body.get("cases_affected")
        e["cases_affected"] = None
        if c not in (None, ""):
            try:
                f = float(c)
                if not 0 <= f <= 100000:
                    raise ValueError
                e["cases_affected"] = int(round(f))
            except (TypeError, ValueError, OverflowError):
                errors.append("cases affected must be a number")
    else:
        if body.get("hold"):
            errors.append("say what the issue is before putting a lot on hold")
        e.update(severity="", issue_status="", hold=False, cases_affected=None)
    if not errors and not (any(e[k] for k in RATINGS) or e["issue_type"] or e["notes"]):
        errors.append("add ratings, an issue or a note")
    return e, errors


def score(e: dict) -> "int | None":
    """Out of 20, as on the spreadsheet; None until all four are rated."""
    vals = [e.get(k) for k in RATINGS]
    return sum(vals) if all(vals) else None


def view(e: dict) -> dict:
    w = e.get("weights") or []
    return dict(e, score=score(e), avg_weight=round(sum(w) / len(w), 2) if w else None)


# ---------------------------------------------------------------------------
# Spreadsheet import
# ---------------------------------------------------------------------------
_COLS = {"date": "date", "bake time of day": "bake_time", "lot # if available": "lot",
         "bagel variety": "variety", "bagel type": "bake_type", "color": "color",
         "appearance (1-5)": "appearance", "crust (1-5)": "crust", "crumb (1-5)": "crumb",
         "flavor (1-5)": "flavor", "avg. weight (oz)": "weights", "notes/issues": "notes",
         "reviewed": "reviewer"}


def _weights(v) -> list:
    """'=SUM(4.3+4.3+4.4)/3' keeps its three weighings."""
    if v is None or v == "":
        return []
    if isinstance(v, (int, float)):
        return [v]
    m = re.fullmatch(r"=\s*(?:SUM|AVERAGE)\(([\d.+,\s]+)\)\s*(?:/\s*\d+)?", str(v).strip(), re.I)
    if m:
        return [x for x in re.split(r"[+,\s]+", m.group(1)) if x]
    return [str(v)]


def read_workbook(stream, today: "date | None" = None) -> tuple:
    """(entries, problems) from the QC spreadsheet, one sheet per weekday.
    Each entry's id is a hash of its row, so importing twice adds nothing."""
    import openpyxl
    wb = openpyxl.load_workbook(stream, read_only=False, data_only=False)
    entries, problems, seen = [], [], {}
    found = False
    for ws in wb.worksheets:
        head = [str(c.value or "").strip().lower() for c in ws[1]]
        if "bagel variety" not in head or "date" not in head:
            continue
        found = True
        for n, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
            body, tag = {}, ""
            for i, v in enumerate(row):
                key = _COLS.get(head[i]) if i < len(head) else None
                if key:
                    body[key] = v
                elif v not in (None, "") and (i >= len(head) or not head[i]):
                    tag = str(v)                   # "New Recipe" beside the table
            if not any(body.get(k) not in (None, "") for k in ("date", "variety", "notes")):
                continue
            if isinstance(body.get("date"), (datetime, date)):
                body["date"] = body["date"].isoformat()[:10]
            body["weights"], body["tag"] = _weights(body.get("weights")), tag
            e, errs = clean_entry(body, today)
            if errs:
                problems.append(f"{ws.title} row {n}: {'; '.join(errs)}")
                continue
            sig = "|".join(str(e[k]) for k in ("date", "bake_time", "lot", "variety", "bake_type",
                                               "color", *RATINGS, "weights", "notes"))
            seen[sig] = seen.get(sig, 0) + 1
            e["id"] = "xl-" + hashlib.sha256(f"{sig}|{seen[sig]}".encode()).hexdigest()[:16]
            e["source"] = "spreadsheet"
            entries.append(e)
    if not found:
        problems.append("no sheet with Date and Bagel Variety columns was found")
    return entries, problems


# ---------------------------------------------------------------------------
# Lots
# ---------------------------------------------------------------------------

def lot_status(checks: list) -> str:
    if any(c.get("hold") for c in checks):
        return "hold"
    if any(c.get("issue_status") == "open" for c in checks):
        return "issue"
    if any(c.get("issue_status") == "resolved" for c in checks):
        return "resolved"
    return "checked" if checks else "unchecked"


def build_lots(production: list, log: list) -> list:
    """One row per lot number, newest bake first."""
    lots: dict = {}

    def get(lot):
        if lot not in lots:
            info = parse_lot(lot)
            lots[lot] = {"lot": lot, "variety": info["variety"], "bake_type": info["bake_type"],
                         "bake_date": info["bake_date"], "produced": set(), "cases": 0.0,
                         "shipments": [], "checks": []}
        return lots[lot]

    for r in production or []:
        for line in r.get("lines") or []:
            lot = _lot(line.get("lot_number"))
            if not lot:
                continue
            row = get(lot)
            row["variety"] = row["variety"] or line.get("variety") or ""
            pd = _iso_date(r.get("production_date"))
            if pd:
                row["produced"].add(pd)
            try:
                cs = float(line.get("cs_count") or 0)
            except (TypeError, ValueError):
                cs = 0.0
            row["cases"] += cs
            row["shipments"].append({"po_number": r.get("po_number") or "",
                                     "warehouse": r.get("warehouse") or "",
                                     "distributor": r.get("distributor") or "", "cs": cs})
    for e in log or []:
        if e.get("lot"):
            row = get(e["lot"])
            row["variety"] = row["variety"] or e.get("variety") or ""
            row["bake_type"] = row["bake_type"] or e.get("bake_type") or ""
            row["checks"].append(e)
    out = []
    for row in lots.values():
        checks = sorted(row.pop("checks"), key=lambda c: c.get("date") or "", reverse=True)
        produced = sorted(row.pop("produced"))
        scores = [s for s in (score(c) for c in checks) if s is not None]
        # A mistyped lot ("1150011242" on a 12/3/25 sheet spells 2042): trust the
        # sheet's date and say the number looks wrong.
        row["lot_date_odd"] = bool(
            produced and row["bake_date"]
            and min(abs((date.fromisoformat(row["bake_date"])
                         - date.fromisoformat(p)).days) for p in produced) > 45)
        if row["lot_date_odd"]:
            row["bake_date"] = produced[-1]
        row["bake_date"] = row["bake_date"] or (produced[-1] if produced else "") \
            or (checks[0]["date"] if checks else "")
        row.update(production_dates=produced, on_sheet=bool(row["shipments"]),
                   checks=len(checks), last_check=checks[0]["date"] if checks else "",
                   avg_score=round(sum(scores) / len(scores), 1) if scores else None,
                   status=lot_status(checks),
                   issues=[c["issue_type"] for c in checks if c.get("issue_type")])
        out.append(row)
    out.sort(key=lambda r: (r["bake_date"], r["lot"]), reverse=True)
    return out


__all__ = ["clean_entry", "read_workbook", "build_lots", "lot_status", "parse_lot",
           "norm_variety", "score", "view"]
