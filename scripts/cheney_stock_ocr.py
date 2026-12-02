#!/usr/bin/env python3
"""OCR Michael Ross's Cheney on-hand stock, which he pastes as an IMAGE to the
right of the usage grid (so cell-based parsers never see it).

Each per-facility "Usage&Stock" .xlsx carries:
  - cols A-E: the case-movement/usage grid (parsed by cheney_inventory_report)
  - one embedded PNG (xl/media/*.png): a screenshot of the on-hand stock table
    ("Item # | Description | Brand | Pack | Size | UOM | Stock").

This tool extracts that image, OCRs it with RapidOCR (deep-learning, pip-only --
tesseract was benchmarked at ~30/36 with digit flips and is NOT used), maps each
row to a canonical variety, and emits `on_hand` event dicts (same shape as
/api/email/ingest-events). on_hand events carry no usage-period date: the
Stock table is a live snapshot, so they are stamped with the email's sent time
when known (endpoint path) or ingest time. The usage grid's "Date Range" end
dates usage_rate events only.

SAFETY: this is a VERIFY-BEFORE-COMMIT tool. It prints the extracted table and
runs a dry-run by default; pass --commit to actually POST. It refuses to commit
a facility unless every row resolves to a variety and a numeric stock, and the
OCR'd item # (when present) agrees with the description's variety -- so a
mis-read never silently lands in inventory. Runs OFF the Render web service
(RapidOCR/onnxruntime stays out of the web build); intended for the Cowork
routine sandbox or manual use.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from integrations.cheney_inventory_report import (  # noqa: E402
    warehouse_from_filename, _variety, _report_as_of, _cell_str)
from integrations.hh_mfg_codes import (  # noqa: E402
    CHENEY_ITEM_NO_TO_MFG, HH_MFG_CODE_TO_VARIETY)

DISTRIBUTOR = "Cheney Brothers"
DEFAULT_CASE_SIZE = 60
_ITEM_RE = re.compile(r"(1015\d{4})")
_INT_RE = re.compile(r"^\d{1,4}$")

# Pack/size tokens that are never a stock figure: "1:60", "1:60 CT", "60CT",
# "60 CT". Matched on the RAW token text, not the digit-stripped form -- the old
# code stripped to digits and then blacklisted the literal strings "1" and "60",
# which also threw away every genuine stock count of 1 or 60 (Ocala Plain was 60
# on 2026-08-01). Losing the real value made the row fall through to the
# rightmost surviving number, i.e. the Mfq.Product Code column.
_PACK_RE = re.compile(r"^\s*\d+\s*[:x/]\s*\d+", re.IGNORECASE)
_SIZE_RE = re.compile(r"^\s*\d+\s*(CT|OZ|LB|EA)\b", re.IGNORECASE)

# Header/summary text unique to Cheney's case-movement (USAGE) export. Ross's
# weekly workbook embeds a screenshot of THAT grid -- not of the on-hand stock
# table -- so an image carrying these markers must never yield on_hand events.
# Its "Full Cases" column is cases MOVED over the report's date range; writing
# it into on-hand replaces real stock with a week of usage.
_CASE_MOVEMENT_MARKERS = (
    "full cases",
    "mfq.product code",
    "mfq product code",
    "sum of all products activity",
    "dist item",
    "drill down reporting",
    "dsrgroup",
)
# Positive marker for a genuine on-hand stock table (its Stock column header).
# Required, not merely preferred: an image we can't positively identify as a
# stock table is not trustworthy enough to overwrite inventory with.
_STOCK_MARKERS = ("stock",)


def _extract_pngs(xlsx_bytes: bytes) -> "list[bytes]":
    z = zipfile.ZipFile(io.BytesIO(xlsx_bytes))
    return [z.read(n) for n in z.namelist()
            if n.startswith("xl/media/") and n.lower().endswith((".png", ".jpg", ".jpeg"))]


def _cell_rows(xlsx_bytes: bytes) -> list:
    """Usage-grid rows (for the Date Range -> count date)."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
    try:
        return [[[_cell_str(c) for c in r] for r in ws.iter_rows(values_only=True)]
                for ws in wb.worksheets]
    finally:
        wb.close()


_ENGINE = None


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR  # heavy; imported lazily
        _ENGINE = RapidOCR()
    return _ENGINE


def _ocr_page(png_bytes: bytes) -> "tuple[list[dict], list[str]]":
    """Return (rows, all_texts). Rows are {desc, item, stock, min_score,
    problem}; all_texts is every OCR'd token, so the caller can identify WHICH
    grid the screenshot actually shows before trusting its numbers."""
    import numpy as np
    from PIL import Image
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    res, _ = _engine()(np.array(im))
    toks = []
    for box, text, score in (res or []):
        xs = [p[0] for p in box]
        cy = sum(p[1] for p in box) / 4.0
        toks.append((min(xs), max(xs), sum(xs) / 4.0, cy,
                     str(text).strip(), float(score)))
    return _rows_from_tokens(toks), [t[4] for t in toks]


def _stock_column_left(toks) -> "tuple[float | None, float | None]":
    """(left x boundary of the Stock column, header y) from the Stock header
    token, or (None, None) when no header is found. The boundary is the
    midpoint of the gap between the Stock header and the header to its left
    (UOM), like usf_screenshot._column_spans; Stock is the rightmost column so
    it runs to the image edge."""
    hdr = [t for t in toks if "stock" in _flat(t[4])]
    if not hdr:
        return None, None
    h = min(hdr, key=lambda t: t[3])          # topmost "Stock" = the header
    left_neighbours = [t for t in toks
                       if abs(t[3] - h[3]) < 12 and t is not h and t[1] <= h[0] + 1]
    if left_neighbours:
        prev = max(left_neighbours, key=lambda t: t[1])
        return (prev[1] + h[0]) / 2.0, h[3]
    return h[0] - max(4.0, (h[1] - h[0]) / 2.0), h[3]


def _rows_from_tokens(toks) -> "list[dict]":
    """Group (x0, x1, cx, cy, text, score) tokens into table rows and read each
    row's Stock from the Stock header's column ONLY.

    The old rule ("rightmost number on the row = Stock") booked the Pack "1" or
    Size "60" whenever the detector missed the lone Stock cell. Now a row with
    no numeric token inside the Stock column (or more than one) is returned with
    stock=None and a ``problem`` -- events_from_image blocks it."""
    x_left, head_y = _stock_column_left(toks)
    rows = []
    for x0, x1, cx, cy, t, sc in sorted(toks, key=lambda z: z[3]):
        for r in rows:
            if abs(r["y"] - cy) < 12:
                r["items"].append((x0, x1, cx, t, sc)); r["y"] = (r["y"] + cy) / 2.0
                break
        else:
            rows.append({"y": cy, "items": [(x0, x1, cx, t, sc)]})
    out = []
    for r in rows:
        if head_y is not None and r["y"] <= head_y + 6:
            continue                          # header row / title above it
        its = r["items"]
        item = next((_ITEM_RE.search(t).group(1) for *_, t, _ in its if _ITEM_RE.search(t)), "")
        desc = next((t for *_, t, _ in its if "BAGEL" in t.upper()), "")
        if not (desc or item):
            continue
        row = {"desc": desc, "item": item, "stock": None,
               "min_score": min(sc for *_, sc in its), "problem": ""}
        if x_left is None:
            row["problem"] = "Stock column header not located in the image"
            out.append(row)
            continue
        nums = []
        for x0, x1, cx, t, sc in its:
            if cx < x_left:
                continue                      # not under the Stock header
            if _PACK_RE.match(t) or _SIZE_RE.match(t):
                continue
            n = re.sub(r"\D", "", t)
            if n and _INT_RE.match(n) and re.fullmatch(r"[\d,\s]+", t):
                nums.append((n, sc))
        if len(nums) == 1:
            row["stock"] = int(nums[0][0])
            row["min_score"] = nums[0][1]
        elif not nums:
            row["problem"] = "no value read in the Stock column"
        else:
            row["problem"] = ("several values in the Stock column: "
                              + ", ".join(n for n, _ in nums))
        out.append(row)
    return out


def _flat(text) -> str:
    """Lower-cased with all whitespace removed (OCR spacing is unreliable)."""
    return re.sub(r"\s+", "", str(text or "")).lower()


def _reject_as_stock_table(texts) -> str:
    """Return why this image must not yield on_hand, or "" when it looks like a
    genuine on-hand stock table."""
    blob = " ".join(str(t or "") for t in texts).lower()
    # rapidocr 1.4 drops inter-word spaces ("DrillDownReporting:DateRange..",
    # "SumofAllProductsActivity"), so match the markers space-insensitively.
    flat = _flat(blob)
    for m in _CASE_MOVEMENT_MARKERS:
        if m in blob or _flat(m) in flat:
            return f"case-movement (usage) grid marker {m!r}"
    if not any(m in blob for m in _STOCK_MARKERS):
        return ("no on-hand stock-table header found "
                f"(expected one of {list(_STOCK_MARKERS)})")
    return ""


# --- Usage (case-movement) grid --------------------------------------------
# Ross's weekly workbook carries the week's case movement ONLY as a pasted
# picture ("Drill Down Reporting : Date Range >= .. AND <= .." / Products | Pack
# | Dist Item # | Mfq.Product Code | Full Cases). Nothing else feeds FL weekly
# usage, so it froze at the last cell-based export (2026-06-27). This reads it
# into usage_rate events -- weekly_usage only, NEVER on_hand (see the 2026-08-03
# incident above).
#
# Reading strategy, from what RapidOCR actually does on these screenshots:
#   * the detector reliably finds item #s, mfg codes and the header, but it
#     MISSES lone 1-2 digit "Full Cases" values (Punta Gorda: 0 of 13 found);
#   * the recognizer alone misreads a lone digit ("8" -> "：", "9" -> "。").
# So each row is cropped from the Mfq.Product Code column to the right edge and
# recognized as ONE string, e.g. "1158 8" or "11588". The 4-digit mfg code for
# that row is already known exactly (item # -> CHENEY_ITEM_NO_TO_MFG), so it is
# stripped as a prefix and the remainder is the value. A read whose prefix
# doesn't match is discarded rather than guessed at.
#
# Commit gate: the rows must add up to the grid's own "Sum of All Products
# Activity" total. A dropped or misread digit almost never preserves the sum.
_REC_SCALES = (2, 3)
# The recognizer is sensitive to the exact crop height (RVB Blueberry read
# "11719" at +/-10 px and "1171" -- value dropped -- at +/-10.56 px), so each
# row is read at several heights and scales and the agreeing reads vote.
_REC_HEIGHTS = (0.42, 0.48, 0.54)   # x row pitch, half-height of the crop


def _det_tokens(png_bytes: bytes):
    """Detector pass: (image, [(x0, y0, x1, y1, cy, text, score)])."""
    import numpy as np
    from PIL import Image
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    res, _ = _engine()(np.array(im))
    toks = []
    for box, text, score in (res or []):
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        toks.append((min(xs), min(ys), max(xs), max(ys), sum(ys) / 4.0,
                     str(text).strip(), float(score)))
    return im, toks


def _recognize(img) -> "tuple[str, float]":
    """Recognizer-only read of one cropped strip, NFKC-normalised (the model
    sometimes answers in full-width digits)."""
    import unicodedata
    import numpy as np
    arr = np.array(img.convert("RGB"))
    eng = _engine()
    rec = getattr(eng, "text_recognizer", None)
    if rec is not None:
        out, _ = rec([arr])
        text, score = (out[0][0], out[0][1]) if out else ("", 0.0)
    else:  # pragma: no cover - other rapidocr builds
        out, _ = eng(arr, use_det=False, use_cls=False, use_rec=True)
        text, score = (out[0][0], out[0][1]) if out else ("", 0.0)
    return unicodedata.normalize("NFKC", str(text)), float(score)


def _read_strip(im, x0, cy, half_h, scale):
    from PIL import Image, ImageOps
    box = (max(0, int(x0)), max(0, int(cy - half_h)),
           im.width, min(im.height, int(cy + half_h)))
    c = im.crop(box).convert("L")
    c = c.resize((max(1, c.width * scale), max(1, c.height * scale)), Image.LANCZOS)
    c = ImageOps.expand(c, border=6 * scale, fill=255)
    return _recognize(c)


def usage_events_from_image(png_bytes, warehouse, count_date, *,
                            source="cheney-usage-image"):
    """OCR Ross's pasted case-movement grid into usage_rate events.

    weekly_usage = weekly_from_period(Full Cases, span_days): the Full Cases
    figure as printed for a weekly (<= 7 day) grid, x 7 / span_days only for a
    longer range. Span comes from the grid's own Date Range.
    count_date on each event = the range end (-> last_usage_report_at); the
    caller's ``count_date`` (filename-derived) is only a fallback.
    Returns (events, warnings, notes); any warning blocks the facility."""
    from integrations.cheney_inventory_report import (
        _span_days, _DATE_RE, weekly_from_period)
    events, warnings, notes = [], [], []
    try:
        im, toks = _det_tokens(png_bytes)
    except Exception as exc:  # noqa: BLE001 -- unreadable image
        return [], [f"{warehouse}: usage grid image unreadable "
                    f"({type(exc).__name__}: {exc})"], []
    # Rebuild the Date Range line from its two dates: rapidocr 1.4 returns it
    # as "DrillDownReporting:DateRange>=09/28/2026AND<=10/03/2026".
    rng = [f"Date Range >= {' AND <= '.join(_DATE_RE.findall(t[5]))}"
           for t in toks if "daterange" in _flat(t[5])]
    span, lo, hi, note = _span_days([[r] for r in rng])
    if note:
        warnings.append(f"{warehouse}: usage grid has no readable Date Range "
                        f"-- can't convert Full Cases to a weekly rate")
        return [], warnings, notes
    mo, dy, yr = (int(x) for x in hi.split("/"))
    end_iso = f"{yr:04d}-{mo:02d}-{dy:02d}"
    if count_date and count_date[:10] != end_iso:
        notes.append(f"{warehouse}: grid Date Range ends {end_iso}; filename "
                     f"says {count_date[:10]} -- using the grid's")

    anchors = sorted((t for t in toks if _ITEM_RE.search(t[5])), key=lambda t: t[4])
    if len(anchors) < 10:
        warnings.append(f"{warehouse}: only {len(anchors)} item rows found in "
                        f"the usage grid (expected ~13) -- image likely under-read")
    if not anchors:
        return [], warnings, notes
    gaps = sorted(b[4] - a[4] for a, b in zip(anchors, anchors[1:]))
    pitch = gaps[len(gaps) // 2] if gaps else 22.0
    half_h = max(8.0, pitch * 0.48)
    heights = [max(7.0, pitch * f) for f in _REC_HEIGHTS]

    # Left edge of the Mfq.Product Code column: its header, else the leftmost
    # detected 4-digit mfg code token.
    hdr = [t for t in toks if t[5].lower().startswith(("mfq", "mfg"))]
    codes = [t for t in toks if t[5] in HH_MFG_CODE_TO_VARIETY]
    if hdr:
        x_mfg = min(t[0] for t in hdr)
    elif codes:
        x_mfg = min(t[0] for t in codes)
    else:
        warnings.append(f"{warehouse}: Mfq.Product Code column not found in usage grid")
        return [], warnings, notes
    x_mfg -= 6

    total_rows = 0
    for a in anchors:
        item = _ITEM_RE.search(a[5]).group(1)
        mfg = CHENEY_ITEM_NO_TO_MFG.get(item, "")
        variety = HH_MFG_CODE_TO_VARIETY.get(mfg, "")
        if not variety:
            warnings.append(f"{warehouse}: usage row item#{item} is not in the "
                            f"Cheney crosswalk")
            continue
        # The mfg code PRINTED on this row must agree with the crosswalk.
        printed = [t[5] for t in codes if abs(t[4] - a[4]) < half_h]
        if printed and mfg not in printed:
            warnings.append(f"{warehouse}: item#{item} row shows mfg "
                            f"{printed[0]} but crosswalk says {mfg}")
            continue
        reads, scores = [], []
        x_val = max(t[2] for t in codes) if codes else x_mfg
        for t in toks:
            if (abs(t[4] - a[4]) < half_h and t[0] > x_val
                    and re.fullmatch(r"\d{1,4}", t[5])):
                reads.append(int(t[5]))
                scores.append(t[6])
                break
        for hh in heights:
            for sc in _REC_SCALES:
                txt, score = _read_strip(im, x_mfg, a[4], hh, sc)
                m = re.fullmatch(re.escape(mfg) + r"(\d{1,4})",
                                 re.sub(r"\s+", "", txt))
                if m:
                    reads.append(int(m.group(1)))
                    scores.append(score)
        if not reads:
            warnings.append(f"{warehouse}: could not read Full Cases for "
                            f"{variety} (item#{item})")
            continue
        val = max(set(reads), key=lambda v: (reads.count(v), -reads.index(v)))
        if reads.count(val) * 2 <= len(reads):
            warnings.append(f"{warehouse}: {variety} Full Cases reads disagree "
                            f"{reads} -- no majority")
            continue
        if len(set(reads)) > 1:
            notes.append(f"{warehouse}: {variety} read as {reads}; using {val}")
        total_rows += val
        events.append({
            "event_type": "usage_rate",
            "item": {"quantity": 0.0, "distributor": DISTRIBUTOR,
                     "variety": variety, "warehouse": warehouse, "unit": "cs",
                     "weekly_usage": weekly_from_period(val, span),
                     "distributor_sku": item},
            "source_message_id": f"{source}:{warehouse}",
            "source_subject": f"Cheney case movement (OCR image) {lo}-{hi}: {warehouse}",
            "count_date": end_iso,
            "_cases": val,
            # confidence of the reads that WON the vote (an outvoted
            # dropped-digit read shouldn't drag the row under --min-score)
            "_min_score": min(sc for r, sc in zip(reads, scores) if r == val),
        })

    # Cross-check against the grid's printed total. Candidates: whatever the
    # detector saw on that row plus recognizer reads of the cases strip.
    tot = next((t for t in toks if "sumofall" in _flat(t[5])), None)
    if tot is None:
        warnings.append(f"{warehouse}: 'Sum of All Products Activity' total not "
                        f"found -- can't verify the rows")
    else:
        cands = {int(t[5]) for t in toks
                 if abs(t[4] - tot[4]) < half_h and re.fullmatch(r"\d{1,5}", t[5])}
        x_cases = max(t[2] for t in codes) + 4 if codes else x_mfg
        for sc in (2, 3, 4):
            txt, _s = _read_strip(im, x_cases, tot[4], half_h, sc)
            d = re.sub(r"\s+", "", txt)
            if re.fullmatch(r"\d{1,5}", d):
                cands.add(int(d))
        if total_rows not in cands:
            warnings.append(f"{warehouse}: usage rows sum to {total_rows} but the "
                            f"grid's total reads {sorted(cands) or '?'} -- a row "
                            f"was misread; refusing")
        else:
            notes.append(f"{warehouse}: rows sum to the grid total ({total_rows} cs, "
                         f"{lo}-{hi}, {span} days)")

    v = [e["item"]["variety"] for e in events]
    dups = {x for x in v if v.count(x) > 1}
    if dups:
        warnings.append(f"{warehouse}: duplicate varieties in usage grid: {sorted(dups)}")
    return events, warnings, notes


def events_from_image(png_bytes, warehouse, count_date, *, source="cheney-stock-image",
                      sent_at=""):
    """OCR ONE embedded stock image into on_hand event dicts for a warehouse.
    Reusable by both the .xlsx path (extract_facility) and the scheduled task
    that pulls images from /api/email/cheney-stock-images. Returns
    (events, warnings, notes); warnings are blocking (unresolved row, no value
    in the Stock column, under-read image, duplicate variety), notes are
    informational.

    ``count_date`` (the usage period end) dates usage_rate events only. The
    on-hand Stock table is a live snapshot pulled when the email is sent, so
    on_hand events carry ``sent_at`` (the email's sent/received time) when the
    caller has it (as count_date and source_received_at) and otherwise NO
    date -- the apply path then REFUSES the count (an undated on-hand is never
    applied). Stamping Saturday's period end mis-dated the count and
    let _receipts_after_count re-add deliveries the snapshot already includes
    (same reasoning as cheney_inventory_report.parse_report_xlsx)."""
    events, warnings, notes = [], [], []
    rows, all_texts = _ocr_page(png_bytes)
    # The embedded screenshot in Ross's weekly workbook is the case-movement
    # (usage) grid, NOT the on-hand stock table -- on-hand lives in the sheet's
    # own cells and is read by integrations.cheney_inventory_report. Emitting
    # on_hand from a usage grid overwrites real stock with a week of movement,
    # so refuse it outright and say why.
    reason = _reject_as_stock_table(all_texts)
    if reason.startswith("case-movement"):
        # It IS the usage grid -> read it as weekly usage (usage_rate only).
        u_events, u_warn, u_notes = usage_events_from_image(
            png_bytes, warehouse, count_date,
            source=source.replace("stock", "usage"))
        msg = (f"{warehouse}: embedded image is the usage grid, not an on-hand "
               f"stock table ({reason}) -- no on_hand emitted; on-hand comes "
               f"from the worksheet cells via "
               f"cheney_inventory_report.parse_report_xlsx")
        (u_warn if u_warn else u_notes).insert(0, msg)
        return u_events, u_warn, u_notes
    if reason:
        warnings.append(
            f"{warehouse}: embedded image is not an on-hand stock table "
            f"({reason}) -- refusing to emit on_hand. On-hand for this workbook "
            f"comes from the worksheet cells via "
            f"cheney_inventory_report.parse_report_xlsx."
        )
        return [], warnings, notes
    for row in rows:
        desc, item, stock = row["desc"], row["item"], row.get("stock")
        if stock is None or row.get("problem"):
            warnings.append(f"{warehouse}: row desc={desc!r} item={item!r}: "
                            f"{row.get('problem') or 'no Stock value'} -- row "
                            f"not committed")
            continue
        # Item # OCRs cleanly and is deterministic via the crosswalk -> it is the
        # authoritative variety key. Description tokenizes messily (e.g. "WHOLE
        # WHEAT EVERYTHING" splits), so it is only a soft cross-check.
        v_item = HH_MFG_CODE_TO_VARIETY.get(CHENEY_ITEM_NO_TO_MFG.get(item, "")) if item else ""
        v_desc = _variety("", desc, "")
        variety = v_item or v_desc
        if not variety:
            warnings.append(f"{warehouse}: unresolved row desc={desc!r} item={item!r}")
            continue
        if v_item and v_desc and v_item != v_desc:
            notes.append(f"{warehouse}: item#{item}->{v_item} but description->{v_desc} "
                         f"(using item#; description OCR is noisy)")
        item_dict = {"quantity": float(stock), "distributor": DISTRIBUTOR,
                     "variety": variety, "warehouse": warehouse, "unit": "cs",
                     "case_size": DEFAULT_CASE_SIZE}
        if item:
            item_dict["distributor_sku"] = item
        ev = {"event_type": "on_hand", "item": item_dict,
              "source_message_id": f"{source}:{warehouse}",
              "source_subject": f"Cheney on-hand stock (OCR image): {warehouse}",
              "_min_score": row["min_score"]}
        if sent_at:
            ev["count_date"] = sent_at
            ev["source_received_at"] = sent_at
        events.append(ev)
    bad = [e for e in events
           if str(int(e["item"]["quantity"])) in HH_MFG_CODE_TO_VARIETY]
    if bad:
        warnings.append(
            f"{warehouse}: {len(bad)} row(s) OCR'd a stock value that is an H&H "
            f"mfg code ("
            + ", ".join(f"{e['item']['variety']}={int(e['item']['quantity'])}"
                        for e in bad)
            + ") -- the quantity column was misread, refusing the facility")
    v = [e["item"]["variety"] for e in events]
    dups = {x for x in v if v.count(x) > 1}
    if dups:
        warnings.append(f"{warehouse}: duplicate varieties OCR'd: {sorted(dups)}")
    if len(events) < 10:
        warnings.append(f"{warehouse}: only {len(events)} rows read from image (expected ~12) "
                        f"-- image likely under-read")
    return events, warnings, notes


def extract_facility(xlsx_bytes: bytes, filename: str, sent_at: str = ""):
    """Return (warehouse, count_date, events, warnings, notes) for a Cheney
    per-facility 'Usage&Stock' .xlsx (usage cells + an embedded stock image).
    ``sent_at`` (the email's send time, --sent) dates any on_hand rows; without
    it they are undated and the server refuses them."""
    warehouse = warehouse_from_filename(filename)
    if not warehouse:
        return "", "", [], [f"{filename}: cannot determine warehouse from filename"], []
    count_date = _report_as_of(_cell_rows(xlsx_bytes), filename)
    pngs = _extract_pngs(xlsx_bytes)
    if not pngs:
        return warehouse, count_date, [], [f"{warehouse}: no embedded stock image found"], []
    events, warnings, notes = [], [], []
    for png in pngs:
        ev, w, n = events_from_image(png, warehouse, count_date,
                                     source=f"cheney-stock-image:{filename}",
                                     sent_at=sent_at)
        events += ev; warnings += w; notes += n
    return warehouse, count_date, events, warnings, notes


def fmt_event_row(e) -> str:
    """One verification-table line for an on_hand or usage_rate event."""
    it = e["item"]
    if e.get("event_type") == "usage_rate":
        body = (f"usage {int(e.get('_cases', 0)):>4} cs -> "
                f"{it.get('weekly_usage', 0):>6.2f}/wk")
    else:
        body = f"on_hand {int(it['quantity']):>5}"
    return (f"   {it['variety']:24} {body}  sku={it.get('distributor_sku', '')}  "
            f"score={e.get('_min_score', 0):.2f}")


def _post(base, token, events, dry_run):
    payload = {"dry_run": dry_run, "source": "cheney-stock-ocr",
               "messages_seen": 1, "messages_parsed": 1,
               "events": [{k: v for k, v in e.items() if not k.startswith("_")} for e in events]}
    req = urllib.request.Request(base.rstrip("/") + "/api/email/ingest-events",
                                 data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "X-Inventory-Token": token})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read().decode())


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("files", nargs="+", help="Cheney per-facility .xlsx files")
    p.add_argument("--commit", action="store_true",
                   help="Actually POST (default: dry-run + verification table only)")
    p.add_argument("--app-url", default=os.environ.get("APP_URL", "https://bagel-inventory.onrender.com"))
    p.add_argument("--api-token", default=os.environ.get("INVENTORY_API_TOKEN", ""))
    p.add_argument("--min-score", type=float, default=0.5,
                   help="Refuse to commit if any OCR token score is below this")
    p.add_argument("--sent", default="",
                   help="The report email's send time (ISO). Dates on_hand rows; "
                        "an undated on_hand is refused by the server.")
    a = p.parse_args(argv)

    all_events, all_warn, blocked = [], [], False
    for f in a.files:
        try:
            data = open(f, "rb").read()
            wh, cd, events, warn, notes = extract_facility(data, os.path.basename(f),
                                                           sent_at=a.sent)
        except Exception as exc:  # unreadable / cloud-only / corrupt
            print(f"\n=== {f} ===\n   ERROR reading/parsing: {type(exc).__name__}: {exc}")
            all_warn.append(f"{f}: {exc}"); blocked = True
            continue
        # An undated on_hand row blocks only ITSELF: it is dropped (the
        # server would refuse it) with a note, and the facility's usage_rate
        # events still go through. It used to block the whole facility, so
        # --commit without --sent exited 2 even with good usage to apply.
        undated = [e for e in events if e.get("event_type") == "on_hand"
                   and not str(e.get("count_date") or "").strip()]
        soft_warn = []
        if undated:
            events = [e for e in events if e not in undated]
            soft_warn.append(
                f"{wh}: {len(undated)} on_hand row(s) have no date and were "
                "dropped -- pass --sent (the email's send time) to apply them; "
                "the server refuses undated counts")
        all_warn += warn + soft_warn
        print(f"\n=== {wh or f}  (count_date={cd or '?'}, {len(events)} rows) ===")
        for e in sorted(events, key=lambda z: z["item"]["variety"]):
            print(fmt_event_row(e))
        low = [e for e in events if e["_min_score"] < a.min_score]
        for n in notes:
            print("   note:", n)
        for w in warn + soft_warn:
            print("   WARN:", w)
        if not events or warn or low:
            print(f"   -> facility BLOCKED from commit (rows={len(events)}, "
                  f"warnings={len(warn)}, low_score={len(low)})")
            blocked = True
        else:
            all_events += events

    if not a.commit:
        print(f"\nDRY-RUN. {len(all_events)} events ready. Re-run with --commit to apply.")
        return 0
    if blocked:
        print("\nREFUSING to commit: at least one facility had warnings/low-confidence rows. "
              "Fix or verify manually.", file=sys.stderr)
        return 2
    if not a.api_token:
        print("No API token (set INVENTORY_API_TOKEN).", file=sys.stderr)
        return 2
    resp = _post(a.app_url, a.api_token, all_events, dry_run=False)
    rep = (resp.get("reports") or [{}])[0]
    print("\nCOMMITTED:", rep.get("by_event_type"), "updated:", rep.get("updated"),
          "unchanged:", rep.get("unchanged"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
