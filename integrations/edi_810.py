"""Parser for ANSI X12 EDI 810 (Invoice) documents.

Cheney Brothers (Walt Wilcox, 2026-07-06) sends daily EDI 810 invoices in place
of the weekly shipment history we asked for. This extracts, per invoice:
invoice #/date, PO #/date, ship-from DC, ship-to store, money totals, and line
items (Cheney item #, cases, unit price, extended cost, tax, description).

Delimiters are read from the ISA envelope when present (element sep = ISA[3],
component sep = ISA[104], segment terminator = ISA[105]); otherwise sensible
X12 defaults are used, and newline-delimited segments are tolerated.

MONEY CONVENTION — settled 2026-08-04 against Cheney's first real drop
(7 invoices, ``vendor_feeds/cheney/2026-08-04_sample_drop/edi_810/``):

    * TDS (invoice total) and SAC05 (charges) arrive with **implied 2 decimals**
      and no decimal point: ``TDS*167619`` == $1,676.19, ``SAC*C*D270***700``
      == $7.00.
    * TXI (tax) and CTP08 (extended cost) arrive with an **explicit** decimal
      point: ``TXI*LS*6.24`` == $6.24.

Per X12, TDS01 and SAC05 are N2 (implied 2 decimals) while IT104, CTP08
and TXI02 are R (real: the decimal point is written when there is a
fraction, so "30" means $30, not $0.30). ``_money_n2()`` parses the N2
fields (honouring a stray explicit decimal point), ``_money()`` the R
fields at face value. That reproduces all 7 sample invoices exactly:

    total == sum(line extended) + sum(line tax) + sum(charges)

Reading TDS at face value (the pre-2026-08-04 behaviour) overstated every
invoice total by 100x.

QUANTITY CONVENTION — catch-weight lines (``TP*Y``, e.g. sliced fish, cheese,
deli meat) are invoiced in **pounds**, not cases. Converting them needs BOTH
segments of the line:

    IT1*000030*40.000*LB*2.73*...*VU*5      VU = 5 lb per *unit* (per piece)
    PO4*004*5*LB                            PO4 = 4 units to a case

so the case weight is 4 x 5 = 20 lb and 40 lb is **2 cases**. Cheney's order
guide confirms the same pack ("004 5LB"). Note VU is the per-unit weight, NOT
the case weight -- dividing by VU alone overstates cases by the pack count
(2x, 4x, 8x). PO4's size element is rounded to whole pounds ("008 2LB" for a
1.5 lb unit), so we take the **pack count** from PO4 and the **precise unit
weight** from VU. Where PO4 is absent, pack count falls back to 1 and the line
carries ``case_weight_estimated=True``.

Cross-checked over all 11 catch-weight items in the first drop: 164011 40 lb
-> 2.0 cases, 224012 20 lb -> 2.0, 10127838 12 lb -> 1.0. Partial values are
genuine (238600 at 14.3 lb is one case that weighed under its 16 lb average).
``cases`` is the true case count; ``qty``/``uom`` keep the raw invoiced amount.
Treating LB as cases (the pre-2026-08-04 behaviour) overstated cases 3-10x.

CREDIT MEMOS — BIG07 carries the document type: ``DI`` = invoice,
``CR`` = credit memo (a return). Credits are reported with ``is_credit=True``
and ``sign=-1``; callers MUST apply ``sign`` before adding cases or dollars to
a ledger, or returns will read as deliveries. 2 of the 7 samples are credits.
"""
from __future__ import annotations

import re
from datetime import datetime

# Product-ID qualifiers (IT1 pairs), in the order we prefer them as "item_no".
_ITEM_ID_PREFERENCE = ("VN", "VP", "IN", "BP", "CB", "UK", "UP", "UA")

# Implied decimal places for X12 amounts sent without a decimal point.
_IMPLIED_PLACES = 2

# UOMs that are a weight/volume rather than a shipping unit. On these lines
# IT102 is that measure, and VU (unit weight) converts it back to cases.
_WEIGHT_UOMS = {"LB", "OZ", "KG", "GR", "G", "GA", "GL", "QT", "PT", "LT"}

# BIG07 document-type codes that mean "this reverses a shipment".
_CREDIT_DOC_TYPES = {"CR", "CN", "RT"}


def _delims(text: str):
    if text[:3] == "ISA" and len(text) >= 106:
        return text[3], text[104], text[105]
    return "*", ">", "~"


def _iso_date(v: str) -> str:
    """X12 date (CCYYMMDD or YYMMDD) -> ISO 'YYYY-MM-DD', else ''."""
    s = re.sub(r"\D", "", (v or ""))
    try:
        if len(s) == 8:
            return datetime.strptime(s, "%Y%m%d").strftime("%Y-%m-%d")
        if len(s) == 6:
            return datetime.strptime(s, "%y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""
    return ""


def _num(v: str):
    """Parse a plain X12 numeric (quantities, weights). Respects an explicit
    decimal point; returns None when empty/non-numeric. No implied scaling --
    quantities never carry implied decimals in Cheney's feed."""
    s = (v or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        m = re.search(r"-?\d+(\.\d+)?", s)
        return float(m.group(0)) if m else None


def _money(v: str, *, implied: bool = False):
    """Parse an X12 R (real) monetary amount -- IT104, CTP08, TXI02 -- at face
    value: "30" is $30.00, "6.24" is $6.24. Implied decimals apply ONLY to N2
    fields (see _money_n2); applying them here turned a whole-dollar unit
    price "30" into $0.30.
    """
    s = (v or "").strip().replace(",", "")
    if not s:
        return None
    # X12 permits a leading OR trailing sign.
    neg = s.startswith("-") or s.endswith("-")
    s = s.strip("-")
    s = s.lstrip("$")
    if "." in s or not implied:
        if not re.fullmatch(r"\d+(?:\.\d*)?|\.\d+", s):
            return None
        val = float(s)
    else:
        m = re.fullmatch(r"\D*(\d+)\D*", s)
        if not m:
            return None
        val = int(m.group(1)) / (10 ** _IMPLIED_PLACES)
    return round(-val if neg else val, 2)


def _money_n2(v: str):
    """Parse an X12 N2 amount -- TDS01, SAC05: implied 2 decimals
    ("167619" -> 1676.19); a stray explicit decimal point is honoured."""
    return _money(v, implied=True)


def _seg_at(row, i):
    return row[i].strip() if i < len(row) else ""


def _is_weight_uom(uom: str) -> bool:
    return (uom or "").upper() in _WEIGHT_UOMS


def _recompute_cases(line: dict) -> None:
    """Set ``cases`` (and ``case_weight``) on a weight-UOM line.

    case weight = pack count (PO4) x unit weight (VU). Called after IT1 and
    again once PO4 arrives, since PO4 follows IT1 in the segment stream.

    Refuses to convert -- leaving ``cases`` None -- when VU is missing or when
    PO4 states its pack in a different UOM than the line was invoiced in (a
    320 OZ line against a "004 5LB" pack can't be divided safely). Better to
    surface an unknown than to invent a case count; ``summarize()`` names every
    such line.

    With no PO4 at all, the pack count falls back to 1 and
    ``case_weight_estimated`` is set. That fallback is only right for
    single-unit packs; for a 4-unit pack it overstates cases 4x, which is why
    ``summarize()`` reports estimated-pack lines separately instead of letting
    them pass as clean. All 117 real sample lines carry a PO4.
    """
    qty, uom, vu = line["qty"], line["uom"], line["unit_weight"]
    if qty is None or not _is_weight_uom(uom):
        return
    pack_uom = (line["pack_uom"] or "").upper()
    if not vu or (pack_uom and pack_uom != uom):
        line["cases"] = None
        line["case_weight"] = None
        return
    pack = line["pack_count"] or 1
    case_weight = pack * vu
    line["case_weight"] = round(case_weight, 4)
    line["case_weight_estimated"] = not line["pack_count"]
    line["cases"] = round(qty / case_weight, 3) if case_weight else None


def _parse_it1(row):
    """IT1 baseline item -> line dict. IT101 line, IT102 qty, IT103 UOM,
    IT104 unit price; IT106+ are (qualifier, value) product-ID pairs."""
    line_no = _seg_at(row, 1)
    qty = _num(_seg_at(row, 2))
    uom = _seg_at(row, 3).upper()
    unit_price = _money(_seg_at(row, 4))
    ids: dict[str, str] = {}
    i = 6
    while i + 1 < len(row):
        qual = _seg_at(row, i).upper()
        val = _seg_at(row, i + 1)
        if qual and val:
            ids.setdefault(qual, val)
        i += 2
    item_no = ""
    for q in _ITEM_ID_PREFERENCE:
        if ids.get(q):
            item_no = ids[q]
            break
    if not item_no and ids:
        item_no = next(iter(ids.values()))
    unit_weight = _num(ids.get("VU", ""))
    extended = None
    if qty is not None and unit_price is not None:
        extended = round(qty * unit_price, 2)
    line = {
        "line_no": line_no,
        "qty": qty,                      # as invoiced (cases OR pounds)
        "uom": uom,
        # Weight lines get their real case count once PO4 supplies the pack
        # count; plain case lines are already cases.
        "cases": None if _is_weight_uom(uom) else qty,
        "unit_price": unit_price,
        "extended": extended,            # computed qty * unit_price
        "extended_reported": None,       # CTP08, when Cheney states it
        "tax": None,                     # TXI on this line
        "item_no": item_no,
        "description": "",               # PID
        "pack": "",                      # PO4 as "004 5LB"
        "pack_count": None,              # PO401: units per case
        "pack_uom": "",                  # PO403: UOM the pack is stated in
        "case_weight": None,             # pack_count x unit_weight
        "case_weight_estimated": False,  # True when PO4 was missing
        "brand": ids.get("BL", ""),
        "mfg_name": ids.get("MF", ""),
        "mfg_code": ids.get("MG", ""),
        "catch_weight": (ids.get("TP", "").upper() == "Y"),
        "unit_weight": unit_weight,      # VU: lb per UNIT (not per case)
        "product_ids": ids,
    }
    _recompute_cases(line)
    return line


def _new_invoice() -> dict:
    return {
        "invoice_number": "", "invoice_date": "", "po_number": "", "po_date": "",
        "doc_type": "", "is_credit": False, "sign": 1,
        "ship_from": "", "ship_from_code": "",
        "ship_to": "", "ship_to_account": "",
        "lines": [],
        "subtotal": None, "tax": None, "charges": None, "total": None,
        "charge_details": [], "unit_count": None, "line_count": None,
    }


def _finalize(inv: dict) -> None:
    """Compute subtotal/tax rollups and check the invoice against its own TDS."""
    lines = inv["lines"]
    inv["subtotal"] = round(sum(l["extended"] or 0.0 for l in lines), 2)
    line_tax = round(sum(l["tax"] or 0.0 for l in lines), 2)
    # A summary TXI (after TDS) restates the line tax; prefer it when present.
    if inv["tax"] is None:
        inv["tax"] = line_tax
    inv["charges"] = round(sum(c["amount"] or 0.0 for c in inv["charge_details"]), 2)
    if inv["total"] is not None:
        expected = round(inv["subtotal"] + (inv["tax"] or 0.0) + inv["charges"], 2)
        inv["variance"] = round(inv["total"] - expected, 2)
        inv["reconciles"] = abs(inv["variance"]) <= 0.02
    else:
        inv["variance"] = None
        inv["reconciles"] = False


def parse_810(text: str) -> list[dict]:
    """Parse one or more X12 810 transactions -> list of invoice dicts.

    Each dict: invoice_number, invoice_date, po_number, po_date, doc_type,
    is_credit, sign, ship_from(+_code), ship_to(+_account), lines[], subtotal,
    tax, charges, total, charge_details[], unit_count, line_count, reconciles,
    variance. See the module docstring for the money/quantity conventions.
    """
    # A UTF-8 BOM before "ISA" hid the envelope from _delims (and str.strip
    # doesn't remove it), so the real delimiters were never read.
    text = (text or "").lstrip("\ufeff").strip().lstrip("\ufeff")
    if not text:
        return []
    elem, _comp, seg = _delims(text)
    segs = text.split(seg) if seg in text else text.splitlines()
    rows = [s.replace("\r", "").replace("\n", "").split(elem)
            for s in segs if s.strip()]

    invoices: list[dict] = []
    cur = None
    in_summary = False   # True once TDS is seen: later TXI is invoice-level
    for row in rows:
        tag = _seg_at(row, 0).upper()
        if tag == "ST" and _seg_at(row, 1) == "810":
            cur = _new_invoice()
            in_summary = False
            invoices.append(cur)
        elif cur is None:
            continue
        elif tag == "BIG":
            cur["invoice_date"] = _iso_date(_seg_at(row, 1))
            cur["invoice_number"] = _seg_at(row, 2)
            cur["po_date"] = _iso_date(_seg_at(row, 3))
            cur["po_number"] = _seg_at(row, 4)
            doc = _seg_at(row, 7).upper()
            cur["doc_type"] = doc
            cur["is_credit"] = doc in _CREDIT_DOC_TYPES
            cur["sign"] = -1 if cur["is_credit"] else 1
        elif tag == "N1":
            qual = _seg_at(row, 1).upper()
            name = _seg_at(row, 2)
            code = _seg_at(row, 4)
            # SF = ship-from DC, SU/WH = supplier/warehouse fallbacks.
            if qual in ("SF", "SU", "WH") and name and not cur["ship_from"]:
                cur["ship_from"] = name
                cur["ship_from_code"] = code
            # ST = ship-to (which H&H store this invoice belongs to).
            elif qual == "ST" and name and not cur["ship_to"]:
                cur["ship_to"] = name
                cur["ship_to_account"] = code
        elif tag == "IT1":
            cur["lines"].append(_parse_it1(row))
        elif tag == "PID" and cur["lines"]:
            # PID*F****<description>
            desc = _seg_at(row, 5)
            if desc and not cur["lines"][-1]["description"]:
                cur["lines"][-1]["description"] = desc
        elif tag == "PO4" and cur["lines"]:
            # PO4*004*5*LB -> pack "004 5LB", 4 units per case. The pack COUNT
            # is what we trust; PO4's size is rounded to whole units, so the
            # precise per-unit weight stays with VU (see module docstring).
            line = cur["lines"][-1]
            # PO4 carries no line reference, so lines[-1] is the only anchor.
            # Take only the FIRST PO4 of a line: a later one would silently
            # overwrite a correct pack count.
            if line["pack_count"] is None and not line["pack"]:
                pack, size, puom = (_seg_at(row, 1), _seg_at(row, 2),
                                    _seg_at(row, 3).upper())
                if pack or size:
                    line["pack"] = f"{pack} {size}{puom}".strip()
                line["pack_uom"] = puom
                n = _num(pack)
                if n:
                    line["pack_count"] = int(n)
                _recompute_cases(line)
        elif tag == "CTP" and cur["lines"]:
            # CTP08 is the monetary amount ("CTP**SUM******32.96"); CTP07 is
            # the price multiplier. Reading [7] left this always None.
            amt = _money(_seg_at(row, 8) or _seg_at(row, 7))
            if amt is not None:
                cur["lines"][-1]["extended_reported"] = amt
        elif tag == "TXI":
            amt = _money(_seg_at(row, 2))
            if in_summary:
                cur["tax"] = amt
            elif cur["lines"] and amt is not None:
                cur["lines"][-1]["tax"] = amt
        elif tag == "SAC":
            # SAC01 C=charge / A=allowance, SAC02 code, SAC05 amount.
            ind = _seg_at(row, 1).upper()
            amt = _money_n2(_seg_at(row, 5))
            if amt is not None:
                if ind == "A":
                    amt = -amt
                cur["charge_details"].append(
                    {"indicator": ind, "code": _seg_at(row, 2), "amount": amt})
        elif tag == "TDS":
            cur["total"] = _money_n2(_seg_at(row, 1))
            in_summary = True
        elif tag == "ISS":
            cur["unit_count"] = _num(_seg_at(row, 1))
        elif tag == "CTT":
            n = _num(_seg_at(row, 1))
            cur["line_count"] = int(n) if n is not None else None
        elif tag == "SE":
            _finalize(cur)
            cur = None
    for inv in invoices:
        if "reconciles" not in inv:   # document ended without SE
            _finalize(inv)
    return invoices


def _signed(value, is_credit: bool):
    """Apply credit direction to an amount.

    A credit is clamped negative, so it stays a reduction whether the sender
    states its amounts positive (Cheney's convention today) or already-negative.
    A non-credit amount is passed through UNCHANGED -- a negative line on an
    invoice is a legitimate netted return and must keep its sign.
    """
    v = value or 0.0
    return -abs(v) if is_credit else v


def summarize(invoices: list[dict]) -> dict:
    """Roll a batch of parsed invoices into one summary, credits subtracted.

    Returns totals plus the integrity signals a daily feed should be watched
    on: invoices that failed to reconcile against their own TDS, lines that
    could not be converted to cases, and lines whose case count rests on an
    assumed pack size. Note reconciliation is a MONEY check -- it says nothing
    about whether the case counts are right, which is why the case-side
    signals are reported separately.
    """
    net = round(sum(_signed(i["total"], i["is_credit"]) for i in invoices), 2)
    cases = round(sum(_signed(l["cases"], i["is_credit"])
                      for i in invoices for l in i["lines"]), 3)
    return {
        "invoices": len(invoices),
        "credits": sum(1 for i in invoices if i["is_credit"]),
        "net_total": net,
        "net_cases": cases,
        "lines": sum(len(i["lines"]) for i in invoices),
        "unreconciled": [i["invoice_number"] for i in invoices if not i["reconciles"]],
        "lines_without_cases": [
            f"{i['invoice_number']}:{l['line_no']} ({l['item_no']} {l['qty']} {l['uom']})"
            for i in invoices for l in i["lines"] if l["cases"] is None
        ],
        # Weight lines with no PO4: cases assume a 1-unit pack and are too high
        # by the real pack count. Never let these read as clean.
        "lines_with_estimated_pack": [
            f"{i['invoice_number']}:{l['line_no']} ({l['item_no']} {l['qty']} "
            f"{l['uom']} -> {l['cases']} cs assuming 1/pack)"
            for i in invoices for l in i["lines"] if l["case_weight_estimated"]
        ],
        "line_count_mismatch": [
            i["invoice_number"] for i in invoices
            if i["line_count"] is not None and i["line_count"] != len(i["lines"])
        ],
        "unit_count_mismatch": [
            i["invoice_number"] for i in invoices
            if i["unit_count"] is not None
            and abs(i["unit_count"] - sum(l["qty"] or 0.0 for l in i["lines"])) > 0.02
        ],
    }


__all__ = ["parse_810", "summarize"]
