"""Production blueprint — production-run records: list, lots-by-pair FIFO,
summary, ingest, the MS365 production-PDF scan, variety renormalize /
reclassify admin ops, and delete. Extracted from app.py (refactor — see
REFACTOR_PLAN.md). Shared helpers come from core/."""
import os
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

from core.auth import (admin_required, production_sender_allowed,
                       raise_production_sender_refused)
from core.cache import _AGG_CACHE, _data_sig
from core.errors import _log_exc, _safe_err
from core.util import with_data_lock
from inventory_tracker import load_inventory, load_usage

production_bp = Blueprint("production", __name__)


@production_bp.route("/api/production")
def api_production_list():
    """List production records. Optional query params: distributor,
    warehouse, since (ISO date). Returns newest-first."""
    from inventory_tracker import load_production
    from integrations.production_pdf_parser import ledger_warehouse_for
    records = load_production()
    dist = (request.args.get("distributor") or "").strip()
    wh   = (request.args.get("warehouse") or "").strip()
    since = (request.args.get("since") or "").strip()
    out = []
    for r in records:
        # Chefs Warehouse sheets say "Chefs Warehouse, NY"; the PO ledger says
        # "Bronx, NY". Expose the ledger name (read-time only, the stored
        # record is untouched) and accept either in the filter.
        lwh = ledger_warehouse_for(r.get("warehouse") or "", r.get("distributor") or "")
        if dist and (r.get("distributor") or "") != dist:
            continue
        if wh and wh not in ((r.get("warehouse") or ""), lwh):
            continue
        if since and (r.get("production_date") or "") < since:
            continue
        out.append(dict(r, ledger_warehouse=lwh))
    out.sort(key=lambda r: (r.get("production_date") or "", r.get("po_number") or ""),
             reverse=True)
    return jsonify(out)


@production_bp.route("/api/production/lots-by-pair")
def api_production_lots_by_pair():
    """Lot-level breakdown grouped by (warehouse, variety) with FIFO state.

    Returns a dict keyed by ``"<warehouse>|<variety>"`` whose values are
    **oldest-first** lists of:

        {lot, cs, cs_produced, cs_consumed, cs_remaining,
         is_active, is_next_out,
         production_date, po_number, received_at}

    The FIFO rule (consume earliest lot first) is computed centrally in
    ``compute_lot_fifo_state``; this endpoint just enumerates the pairs and
    delegates so the front-end and any future server-side consumers see the
    same numbers. ``cs`` is preserved as an alias for ``cs_produced`` for
    backward compatibility with older JS revisions.
    """
    # canceled_pos / status overrides / CW store decide which lots are on a
    # canceled PO (excluded), so they are part of the cache signature too.
    sig = _data_sig("production.json", "usage.json", "inventory.json",
                    "canceled_pos.json", "po_status_overrides.json",
                    "chefs_warehouse_pos.json")
    _c = _AGG_CACHE.get("lots-by-pair")
    if _c and _c[0] == sig:
        return jsonify(_c[1])
    from inventory_tracker import (
        load_production, load_usage, load_inventory, compute_lot_fifo_state,
    )
    from integrations.production_store import canceled_po_keys
    records = load_production()
    usage = load_usage()
    inv_snapshot = load_inventory()
    canceled = canceled_po_keys()

    # Discover all distinct (warehouse, variety) pairs we have lots for.
    pairs: set = set()
    for r in records:
        wh = r.get("warehouse") or ""
        if not wh:
            continue
        for L in r.get("lines", []):
            lot = (L.get("lot_number") or "").strip()
            if not lot:
                continue
            variety = L.get("variety") or ""
            if not variety:
                continue
            pairs.add((wh, variety))

    out: dict = {}
    for (wh, variety) in pairs:
        lots = compute_lot_fifo_state(
            wh, variety,
            production_records=records,
            usage_records=usage,
            inventory_snapshot=inv_snapshot,
            canceled_pos=canceled,
        )
        # Surface cs as an alias for cs_produced so any older client that
        # still reads L.cs keeps working until it is redeployed.
        for L in lots:
            L["cs"] = L["cs_produced"]
        out[f"{wh}|{variety}"] = lots
    _AGG_CACHE["lots-by-pair"] = (sig, out)
    return jsonify(out)


@production_bp.route("/api/production/summary")
def api_production_summary():
    """Roll-up across production records.

    Query params:
      period  = "day" | "week" | "month"  (default "week")

    Returns:
      {
        "period": "week",
        "buckets": [
          { "key": "2026-W19", "start": "2026-05-04", "end": "2026-05-10",
            "total_cs": 1232,
            "by_distributor": {"Cheney Brothers": 224, "US Foods": 1008, ...},
            "by_variety": {"Plain": 176, "Everything": 184, ...},
            "header_total_cs": 1240,       # what the sheets' headers printed
            "header_mismatches": 1         # sheets whose header != line sum
          }, ...
        ]
      }

    total_cs, by_distributor and by_variety all add the sheets' LINES, so
    the three always reconcile; the printed header totals are reported
    separately (a header that disagrees means a line was dropped or
    mis-keyed -- see the record's own warning).
        ]
      }
    """
    from datetime import datetime, timedelta
    from inventory_tracker import load_production
    records = load_production()
    period = (request.args.get("period") or "week").lower()

    def bucket_key(iso_date: str) -> tuple:
        try:
            dt = datetime.fromisoformat(iso_date)
        except (TypeError, ValueError):
            return ("", "", "")
        if period == "day":
            return (iso_date, iso_date, iso_date)
        if period == "month":
            start = dt.replace(day=1)
            # Last day of month: jump to next month then back one day
            if start.month == 12:
                nxt = start.replace(year=start.year + 1, month=1)
            else:
                nxt = start.replace(month=start.month + 1)
            end = nxt - timedelta(days=1)
            return (f"{start.year:04d}-{start.month:02d}",
                    start.date().isoformat(), end.date().isoformat())
        # default "week" — ISO weeks (Monday-start)
        iso = dt.isocalendar()
        start = dt - timedelta(days=dt.weekday())
        end = start + timedelta(days=6)
        return (f"{iso.year:04d}-W{iso.week:02d}",
                start.date().isoformat(), end.date().isoformat())

    buckets: dict = {}

    def _blank(key, start, end):
        return {"key": key, "start": start, "end": end,
                "total_cs": 0, "by_distributor": {}, "by_variety": {},
                "header_total_cs": 0, "header_mismatches": 0}

    for r in records:
        key, start, end = bucket_key(r.get("production_date") or "")
        if not key:
            continue
        b = buckets.setdefault(key, _blank(key, start, end))
        line_total = 0
        for line in (r.get("lines") or []):
            v = line.get("variety") or "Unknown"
            cs = int(line.get("cs_count") or 0)
            line_total += cs
            b["by_variety"][v] = b["by_variety"].get(v, 0) + cs
        b["total_cs"] += line_total
        d = r.get("distributor") or "Unassigned"
        b["by_distributor"][d] = b["by_distributor"].get(d, 0) + line_total
        header = int(r.get("total_cases") or 0)
        b["header_total_cs"] += header
        if header and header != line_total:
            b["header_mismatches"] += 1

    # "This week" must be THIS week. buckets[0] used to be the last period
    # that HAD data, so ten weeks without a sheet still showed a healthy
    # "This week" card. Emit the current period (the bakery's calendar) and
    # every empty period back to the newest one with data, zero-filled.
    from core.util import business_today
    today = business_today()
    cur_key, cur_start, cur_end = bucket_key(today.isoformat())
    newest_start = max((b["start"] for b in buckets.values() if b["start"] <= cur_start),
                       default="")
    cursor, guard = today, 0
    while cur_key and guard < 120:
        guard += 1
        key, start, end = bucket_key(cursor.isoformat())
        if not key or (newest_start and start <= newest_start):
            break
        if key not in buckets:
            # Daily view: only business days get an empty row.
            if period != "day" or cursor.weekday() < 5 or cursor == today:
                buckets[key] = dict(_blank(key, start, end), empty=True)
        if not newest_start:
            break                          # no data at all: just the current one
        cursor = datetime.fromisoformat(start).date() - timedelta(days=1)
    if cur_key in buckets:
        buckets[cur_key]["current"] = True
    return jsonify({
        "period": period,
        "current_key": cur_key,
        "buckets": sorted(buckets.values(), key=lambda x: x["start"], reverse=True),
        "health": production_health(records),
    })


#: No Daily Production sheet for this many business days = red banner.
PRODUCTION_STALE_BUSINESS_DAYS = 3
#: How far back the "Needs attention" block looks (by received date).
NEEDS_ATTENTION_DAYS = 45


def production_health(records=None) -> dict:
    """Is the Production tab current? Newest sheet date, business days since,
    the last catch-up scan / webhook result (core.feed_health) and the sheets
    a person needs to look at (unreadable, or lines that don't add up)."""
    from datetime import datetime as _dt, timedelta as _td
    from core import feed_health
    from core.util import business_days_between, business_today
    from integrations.production_store import (
        is_stub, newest_production_date, stub_attempt_days, STUB_RETRY_DAYS,
    )
    if records is None:
        from inventory_tracker import load_production
        records = load_production()
    today = business_today()
    newest = newest_production_date(records)
    since = None
    if newest:
        try:
            since = business_days_between(_dt.fromisoformat(newest).date(), today)
        except ValueError:
            since = None
    feeds = (feed_health.snapshot() or {}).get("feeds") or {}
    scan = dict(feeds.get("production-scan") or {})
    hook = dict(feeds.get("production-webhook") or {})
    reasons = []
    if not newest:
        reasons.append("No Daily Production sheet has been read yet.")
    elif since is not None and since >= PRODUCTION_STALE_BUSINESS_DAYS:
        reasons.append(f"No Daily Production sheet for {since} business days "
                       f"(newest is {newest}).")
    if scan and scan.get("complete") is False:
        reasons.append("The last mailbox scan for production sheets did not finish"
                       + (f": {scan.get('detail')}" if scan.get("detail") else "."))
    elif scan and scan.get("ok") is False:
        reasons.append("The last mailbox scan for production sheets failed"
                       + (f": {scan.get('detail')}" if scan.get("detail") else "."))
    cutoff = (today - _td(days=NEEDS_ATTENTION_DAYS)).isoformat()
    attention = []
    for r in records or []:
        if (r.get("received_at") or "")[:10] < cutoff:
            continue
        if is_stub(r):
            n = len(stub_attempt_days(r))
            attention.append({
                "kind": "unreadable", "source_message_id": r.get("source_message_id") or "",
                "subject": r.get("source_subject") or "", "received_at": r.get("received_at") or "",
                "detail": r.get("parse_error") or "could not be read",
                "attempts": n, "will_retry": n < STUB_RETRY_DAYS})
        elif r.get("warning"):
            attention.append({
                "kind": "warning", "source_message_id": r.get("source_message_id") or "",
                "subject": r.get("source_subject") or "", "received_at": r.get("received_at") or "",
                "detail": r.get("warning"), "po_number": r.get("po_number") or "",
                "warehouse": r.get("warehouse") or "",
                "production_date": r.get("production_date") or "",
                "total_cases": r.get("total_cases") or 0})
    attention.sort(key=lambda a: a.get("received_at") or "", reverse=True)
    return {
        "newest_production_date": newest,
        "business_days_since_last_sheet": since,
        "stale_after_business_days": PRODUCTION_STALE_BUSINESS_DAYS,
        "stale": bool(reasons),
        "reasons": reasons,
        "scan": scan, "webhook": hook,
        "needs_attention": attention,
    }


@production_bp.route("/api/production/health")
def api_production_health():
    """Freshness of the Daily Production feed for the Production and Planner
    tabs' banner. Read-only."""
    try:
        return jsonify({"ok": True, **production_health()})
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "production health")
        return jsonify({"ok": False, "error": "internal error"}), 500


@production_bp.route("/api/production/ingest", methods=["POST"])
def api_production_ingest():
    """Parse a Daily Production Sheet PDF and store as a record.

    Body:
      pdf_b64       base64-encoded PDF bytes (required)
      subject       email subject (optional, used as a fallback PO source)
      sender        email From address (optional, kept for audit)
      message_id    Graph internetMessageId or RFC822 Message-Id. Optional:
                    without one a stable id is synthesized from the PDF's
                    content hash, so re-posting the same PDF is a no-op.
      received_at   ISO timestamp (optional)

    Returns 200 with {ok, status, record, error}. status is one of
    ingested | replaced | duplicate | superseded | tombstoned | parse_error
    (see integrations.production_store.ingest_production_record).
    parse_error is surfaced for image-only scan PDFs so the operator can
    re-request a text PDF.
    """
    import base64
    from datetime import datetime
    from integrations.production_pdf_parser import parse_production_pdf
    from integrations.production_store import (
        record_from_sheet, store_parsed, synth_message_id,
    )

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400
    for f in ("pdf_b64", "subject", "sender", "message_id", "received_at", "ocr_text"):
        if body.get(f) is not None and not isinstance(body.get(f), str):
            return jsonify({"ok": False, "error": f"{f} must be a string"}), 400
    pdf_b64 = body.get("pdf_b64") or ""
    if not pdf_b64:
        return jsonify({"ok": False, "error": "pdf_b64 required"}), 400
    subject    = (body.get("subject") or "").strip()
    sender     = (body.get("sender") or "").strip()
    message_id = (body.get("message_id") or "").strip()
    received_at = (body.get("received_at") or "").strip() or datetime.now().isoformat()

    try:
        pdf_bytes = base64.b64decode(pdf_b64)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": _safe_err(exc, "pdf_b64")}), 400
    # A record with no message id used to be re-appended by every scan
    # (2 -> 4 -> 8 copies); a content-hash id makes the same PDF the same row.
    if not message_id:
        message_id = synth_message_id(pdf_bytes)

    ocr_text = (body.get("ocr_text") or "").strip()
    sheet = parse_production_pdf(pdf_bytes, subject=subject, received_at=received_at)
    if ocr_text and sheet.error and not sheet.lines:
        # An image-only scan (Gabo's 11/5 Riviera Beach sheet): the text was
        # read by OCR off the same PDF (scripts/production_ocr.py, run by the
        # 6-hour cron). Parsed by the very same rules; flagged so the
        # Production tab shows it was machine-read.
        from integrations.production_pdf_parser import parse_production_text
        sheet = parse_production_text(ocr_text, subject=subject, received_at=received_at)
        ocr_used = True
    else:
        ocr_used = False
    record = record_from_sheet(sheet, message_id=message_id, subject=subject,
                               sender=sender, received_at=received_at)
    if ocr_used and record.get("lines"):
        from integrations.production_store import OCR_NOTE as note
        record["ocr"] = True
        record["warning"] = f"{record['warning']}; {note}" if record.get("warning") else note
    [(status, stored)] = store_parsed(
        [(record, getattr(sheet, "po_body", ""), getattr(sheet, "po_subject", ""))])
    out = {"ok": True, "status": status, "record": stored}
    if status == "parse_error":
        out["error"] = sheet.error
    return jsonify(out)


@production_bp.route("/api/production/unreadable")
def api_production_unreadable():
    """Production sheets stored as unreadable (image-only scans) in the last
    ``days`` (default 30), each with its PDF(s) fetched from the mailbox, for
    the cron's OCR step (scripts/production_ocr.py). ``meta_only=1`` skips
    the download -- the cron's cheap "anything to do?" check.

    Returns {ok, count, sheets:[{message_id, key, subject, sender,
    received_at, parse_error, pdfs:[{name, b64}]}], errors:[str]}."""
    import base64 as _b64
    import json as _json
    import urllib.parse
    from datetime import timezone
    from integrations.production_store import is_stub, load_tombstones
    from inventory_tracker import load_production
    try:
        days = max(1, min(int(request.args.get("days") or 30), 120))
    except (TypeError, ValueError):
        days = 30
    meta_only = (request.args.get("meta_only") or "0") == "1"
    # selftest=1: list sheets ALREADY read by OCR instead (with their stored
    # lines), so the cron can prove its OCR on Render by re-reading them --
    # dry run, compared, nothing stored.
    selftest = (request.args.get("selftest") or "0") == "1"
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()[:19]
    tomb = load_tombstones() or {}
    sheets = []
    for r in load_production() or []:
        key = r.get("source_message_id") or ""
        if not key or key in tomb:
            continue
        if selftest:
            if not r.get("ocr"):
                continue
        elif not is_stub(r) or r.get("lines") or "image-only" not in (r.get("parse_error") or ""):
            continue
        if (r.get("received_at") or "")[:19] < since:
            continue
        mid, _, n = key.partition("#")
        sheets.append({"message_id": mid, "key": key, "pdf_index": int(n or 1),
                       "subject": r.get("source_subject") or "",
                       "sender": r.get("source_sender") or "",
                       "received_at": r.get("received_at") or "",
                       "parse_error": r.get("parse_error") or "", "pdfs": [],
                       **({"stored_lines": [{"variety": l.get("variety"),
                                             "cs_count": l.get("cs_count"),
                                             "lot_number": l.get("lot_number")}
                                            for l in r.get("lines") or []],
                           "stored_po": r.get("po_number") or ""} if selftest else {})})
    errors = []
    if sheets and not meta_only:
        from integrations.email_scanner import EmailInboxClient, GRAPH_BASE
        client = EmailInboxClient()
        try:
            token = client._ms365_token()
        except Exception as exc:  # noqa: BLE001
            _log_exc(exc, "production unreadable token")
            return jsonify({"ok": False, "error": _safe_err(exc, "ms365 token"),
                            "sheets": []}), 200
        users = [u.strip() for u in os.environ.get("MS365_USER", "").split(",") if u.strip()]
        for sh in sheets:
            filt = urllib.parse.quote(f"internetMessageId eq '{sh['message_id']}'")
            for user in users:
                uq = urllib.parse.quote(user)
                try:
                    raw, _ = client._graph_get(
                        f"{GRAPH_BASE}/users/{uq}/messages?$filter={filt}&$select=id", token)
                    found = (_json.loads(raw.decode("utf-8")) or {}).get("value") or []
                    if not found:
                        continue
                    gid = found[0]["id"]
                    raw, _ = client._graph_get(
                        f"{GRAPH_BASE}/users/{uq}/messages/{gid}/attachments", token)
                    atts = [a for a in (_json.loads(raw.decode("utf-8")) or {}).get("value") or []
                            if (a.get("name") or "").lower().endswith(".pdf")
                            or (a.get("contentType") or "").lower() == "application/pdf"]
                    a = atts[sh["pdf_index"] - 1] if len(atts) >= sh["pdf_index"] else None
                    if a is None:
                        errors.append(f"{sh['subject'][:60]!r}: PDF #{sh['pdf_index']} not on the email")
                        break
                    data = a.get("contentBytes")
                    if not data:
                        raw, _ = client._graph_get(
                            f"{GRAPH_BASE}/users/{uq}/messages/{gid}/attachments/{a['id']}", token)
                        data = (_json.loads(raw.decode("utf-8")) or {}).get("contentBytes") or ""
                    _b64.b64decode(data)          # must be real base64
                    sh["pdfs"].append({"name": a.get("name") or "sheet.pdf", "b64": data})
                    break
                except Exception as exc:  # noqa: BLE001
                    _log_exc(exc, "production unreadable fetch")
                    errors.append(f"{sh['subject'][:60]!r}: could not download "
                                  f"({_safe_err(exc, 'graph fetch')})")
                    break
            else:
                errors.append(f"{sh['subject'][:60]!r}: not found in the scanned mailboxes")
    return jsonify({"ok": True, "count": len(sheets), "sheets": sheets, "errors": errors})


def _graph_page(url: str, token: str, *, attempts: int = 3, timeout: int = 45):
    """GET one Graph page, retrying transient failures.

    Why this exists: the production scan used to do a single bare urlopen and,
    on ANY exception, append "page N: parse error" and `break` out of that
    mailbox entirely. A momentary 429 or 503 on JD@ -- the only mailbox the
    production sheets arrive in -- therefore skipped the whole inbox for that
    run, reported a message that named the wrong layer (nothing had been
    parsed yet), and logged nothing at all server-side. That combination is
    why a ten-week ingestion gap was invisible.

    Retries 429/5xx/timeouts with backoff, honouring Retry-After. Raises
    RuntimeError with a CLASSIFIED, exception-text-free message on give-up;
    the caller logs the real exception to stderr.
    """
    import time as _time
    import urllib.error as _uerr
    import urllib.request as _ureq
    last = ""
    for attempt in range(1, attempts + 1):
        req = _ureq.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/json")
        req.add_header("ConsistencyLevel", "eventual")
        try:
            with _ureq.urlopen(req, timeout=timeout) as resp:
                return _json_loads(resp.read().decode("utf-8"))
        except _uerr.HTTPError as exc:
            last = f"HTTP {exc.code}"
            retryable = exc.code == 429 or 500 <= exc.code < 600
            wait = 0.0
            if retryable:
                try:
                    wait = float(exc.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
        except Exception as exc:  # noqa: BLE001  (timeout, DNS, decode)
            last = type(exc).__name__
            retryable = True
            wait = 0.0
        if not retryable or attempt == attempts:
            raise RuntimeError(last)
        _time.sleep(wait or min(2 ** attempt, 8))
    raise RuntimeError(last or "unknown")


def _json_loads(txt):
    import json as _json
    return _json.loads(txt)


#: Mail folders a Daily Production sheet is never ingested from. Everything
#: else is scanned: sheets filed by an Outlook rule into a sub-folder (or
#: dragged out of the Inbox) used to be invisible to the catch-up scan.
_SCAN_EXCLUDED_FOLDERS = ("sentitems", "drafts", "deleteditems")
# Also left out when they resolve (the webhook skips them too); a failed
# lookup of one of these does not fall back to Inbox-only.
_SCAN_EXCLUDED_OPTIONAL = ("junkemail", "outbox")


def _excluded_folder_ids(client, token, user_q: str) -> "set | None":
    """Graph ids of Sent / Drafts / Deleted for one mailbox, or None when any
    lookup fails (the caller then scans the Inbox only, as before)."""
    from integrations.email_scanner import GRAPH_BASE
    ids = set()
    for name in _SCAN_EXCLUDED_FOLDERS + _SCAN_EXCLUDED_OPTIONAL:
        required = name in _SCAN_EXCLUDED_FOLDERS
        try:
            raw, _ = client._graph_get(
                f"{GRAPH_BASE}/users/{user_q}/mailFolders/{name}?$select=id", token)
            fid = (_json_loads(raw.decode("utf-8")) or {}).get("id")
        except Exception as exc:  # noqa: BLE001
            if not required:
                continue
            _log_exc(exc, f"production scan folder {name}")
            return None
        if not fid:
            if not required:
                continue
            return None
        ids.add(fid)
    return ids


def _pdf_key(msg_id: str, n: int) -> str:
    """Store key for the n-th (1-based) PDF on an email. The first keeps the
    bare message id so records stored before multi-PDF support still dedupe."""
    return msg_id if n <= 1 else f"{msg_id}#{n}"


@production_bp.route("/api/production/scan", methods=["POST"])
def api_production_scan():
    """Wide-lookback scan of mailbox(es) for Daily Production sheet emails.

    Mirrors the existing /api/email/scan flow but routes recognized
    Daily Production emails (sender in PRODUCTION_SENDERS, subject contains
    "Daily Production") through the production PDF parser into
    data/production.json instead of the on_order pipeline.

    Body:
      lookback_days  int   how far back to look (defaults to 365)
      max_messages   int   per-mailbox cap on qualified messages
                           (defaults to 200, hard cap 2000)
      dry_run        bool  parse but don't persist

    Returns {ok, scanned, ingested, parse_errors, records:[brief]}.
    """
    import base64
    import traceback as _tb
    from datetime import datetime, timezone, timedelta
    try:
        from integrations.email_scanner import (
            EmailInboxClient, _distributor_from_sender, GRAPH_BASE,
        )
        from integrations.production_pdf_parser import parse_production_pdf
        from integrations.production_store import (
            load_tombstones, record_from_sheet, seen_message_ids, store_parsed,
        )
        from inventory_tracker import load_production
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": _safe_err(exc, "import"),
                        "traceback": ""}), 500

    body = request.json or {}
    try:
        lookback_days = int(body.get("lookback_days") or 365)
    except (TypeError, ValueError):
        lookback_days = 365
    try:
        until_days = int(body.get("until_days") or 0)
    except (TypeError, ValueError):
        until_days = 0
    try:
        max_messages = int(body.get("max_messages") or 200)
    except (TypeError, ValueError):
        max_messages = 200
    max_messages = max(1, min(max_messages, 2000))
    dry_run = bool(body.get("dry_run", False))
    refresh = bool(body.get("refresh", False))

    since = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    since_iso = since.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    until_iso = None
    if until_days > 0:
        until = datetime.now(timezone.utc) - timedelta(days=until_days)
        until_iso = until.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    client = EmailInboxClient()
    try:
        token = client._ms365_token()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": _safe_err(exc, "ms365 token")}), 500

    import os, json as _json, urllib.parse, urllib.request, urllib.error
    users = [u.strip() for u in os.environ.get("MS365_USER", "").split(",") if u.strip()]
    folder = urllib.parse.quote(os.environ.get("MS365_FOLDER", "Inbox"))

    scanned = 0
    qualifying_count = 0
    ingested = 0
    parse_errors = []
    # Kept apart from parse_errors on purpose. A fetch failure means messages
    # went UNREAD; a parse failure means a sheet was read and couldn't be
    # understood. Lumping them together is what let "page 1: parse error"
    # masquerade as a parsing problem for ten weeks.
    fetch_errors = []
    # Production emails whose attachments held no PDF. This used to be a bare
    # `continue`, so a sheet sent as .xlsx only vanished with no trace.
    skipped_no_pdf = []
    brief_records = []
    # Everything already accounted for: stored ids, emails a newer sheet
    # replaced, and deleted (tombstoned) records -- a delete used to be undone
    # by the next 14-day-lookback scan.
    _stored = load_production()
    seen_msg_ids = seen_message_ids(_stored, load_tombstones())
    # How many PDFs each already-stored email carried (set the first time its
    # attachments are listed), so a fully-ingested email is skipped without
    # another Graph call.
    known_pdf_counts = {r.get("source_message_id"): int(r.get("pdf_count") or 0)
                        for r in _stored if r.get("source_message_id")}
    new_pdf_counts: dict = {}
    # Parsed sheets are collected here and stored in ONE locked write after
    # all Graph I/O is done (never hold data_lock across the network).
    to_store = []   # [(record, po_body, po_subject, brief)]
    # Mailboxes where the page / message cap was hit with more mail left.
    truncated = []
    notes = []
    all_folders = (os.environ.get("PRODUCTION_SCAN_FOLDERS", "all").strip().lower()
                   != "inbox")

    for upn in users:
        user = urllib.parse.quote(upn)
        # Build a date filter; narrow to a window if `until_days` was given.
        date_filter = f"receivedDateTime ge {since_iso}"
        if until_iso:
            date_filter += f" and receivedDateTime lt {until_iso}"
        qs = urllib.parse.urlencode({
            "$top": "100",
            "$select": ("id,subject,from,toRecipients,receivedDateTime,"
                        "hasAttachments,internetMessageId,parentFolderId"),
            "$filter": f"hasAttachments eq true and {date_filter}",
        })
        # Every folder except Sent / Drafts / Deleted. If those three can't be
        # identified, fall back to the Inbox-only scan rather than risk
        # ingesting a forwarded copy out of Sent Items.
        excluded = _excluded_folder_ids(client, token, user) if all_folders else None
        if all_folders and excluded is None:
            notes.append(f"{upn}: could not identify Sent/Drafts/Deleted - "
                         f"scanned the Inbox only on this run.")
        if excluded is not None:
            next_url = f"{GRAPH_BASE}/users/{user}/messages?{qs}"
        else:
            next_url = f"{GRAPH_BASE}/users/{user}/mailFolders/{folder}/messages?{qs}"
        pages = 0
        per_mailbox = 0
        aborted = hit_cap = False
        while next_url and pages < 40 and per_mailbox < max_messages:
            pages += 1
            try:
                page = _graph_page(next_url, token)
            except Exception as exc:  # noqa: BLE001
                # Say which mailbox stopped, at which page, and why -- and
                # make clear the REST of that inbox went unread, because a
                # silent partial scan reads as "nothing new".
                _log_exc(exc, f"production scan {upn} page {pages}")
                fetch_errors.append(
                    f"{upn}: aborted at page {pages} after retries "
                    f"({_safe_err(exc, 'graph fetch')}) - the rest of this "
                    f"mailbox was NOT scanned on this run."
                )
                aborted = True
                break
            for m in page.get("value", []):
                scanned += 1
                if per_mailbox >= max_messages:
                    hit_cap = True
                    break
                subject = m.get("subject") or ""
                sender = (((m.get("from") or {}).get("emailAddress") or {})
                          .get("address") or "")
                # Production emails: sender in PRODUCTION_SENDERS (the
                # bakery's named senders, core.auth) + subject says "Daily
                # Production" (case-flex). Any hhbagels.com From used to do.
                if "daily production" not in subject.lower():
                    continue
                # Folder first, as the webhook does: JD's own sent copy, a
                # draft, deleted mail or junk is not inbound and must not
                # raise production-sender-refused.
                if excluded and (m.get("parentFolderId") or "") in excluded:
                    continue
                if not production_sender_allowed(sender):
                    raise_production_sender_refused(sender, subject,
                                                    "production scan")
                    continue
                qualifying_count += 1
                msg_id = m.get("internetMessageId") or m.get("id") or ""
                n_known = known_pdf_counts.get(msg_id) or 0
                if (msg_id and not refresh and n_known
                        and all(_pdf_key(msg_id, i) in seen_msg_ids
                                for i in range(1, n_known + 1))):
                    continue  # every PDF on this email is already ingested
                # Pull the attachments list
                att_url = f"{GRAPH_BASE}/users/{user}/messages/{m.get('id')}/attachments"
                try:
                    araw, _ = client._graph_get(att_url, token)
                    apage = _json.loads(araw.decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    _log_exc(exc, f"production scan list-att {subject[:60]!r}")
                    fetch_errors.append(
                        f"{subject[:60]!r}: could not list attachments "
                        f"({_safe_err(exc, 'graph fetch')})")
                    continue
                pdf_atts = [a for a in apage.get("value", [])
                            if (a.get("name") or "").lower().endswith(".pdf")
                            or (a.get("contentType") or "").lower() == "application/pdf"]
                if not pdf_atts:
                    if msg_id in seen_msg_ids and not refresh:
                        continue
                    names = [a.get("name") or "?" for a in apage.get("value", [])]
                    skipped_no_pdf.append({
                        "subject": subject[:90],
                        "received_at": m.get("receivedDateTime") or "",
                        "attachments": names[:6],
                    })
                    continue
                if msg_id and known_pdf_counts.get(msg_id) != len(pdf_atts):
                    new_pdf_counts[msg_id] = len(pdf_atts)
                received_at = m.get("receivedDateTime") or ""
                took_any = False
                # EVERY PDF on the email is a sheet (two DCs' sheets are
                # sometimes sent together); only the first used to be read.
                for n, a in enumerate(pdf_atts, start=1):
                    key = _pdf_key(msg_id, n)
                    if key and key in seen_msg_ids and not refresh:
                        continue  # already ingested
                    acid = a.get("id")
                    fetch_url = f"{GRAPH_BASE}/users/{user}/messages/{m.get('id')}/attachments/{acid}"
                    try:
                        fraw, _ = client._graph_get(fetch_url, token)
                        apayload = _json.loads(fraw.decode("utf-8"))
                        pdf_bytes = base64.b64decode(apayload.get("contentBytes") or "")
                    except Exception as exc:  # noqa: BLE001
                        _log_exc(exc, f"production scan fetch-att {subject[:60]!r}")
                        fetch_errors.append(
                            f"{subject[:60]!r}: could not download the PDF "
                            f"({_safe_err(exc, 'graph fetch')})")
                        continue
                    sheet = parse_production_pdf(pdf_bytes, subject=subject,
                                                 received_at=received_at)
                    took_any = True
                    if sheet.error and not sheet.lines:
                        parse_errors.append(f"{subject[:60]!r}: {sheet.error}")
                        if dry_run:
                            continue
                        # Persist a stub so the operator sees it in the UI. Its
                        # id is NOT treated as seen until it has failed on 3
                        # different days (production_store.STUB_RETRY_DAYS).
                        record = record_from_sheet(sheet, message_id=key, subject=subject,
                                                   sender=sender, received_at=received_at)
                        seen_msg_ids.add(key)      # once per run is enough
                        to_store.append((record, "", "", {
                            "subject": subject, "po_number": "", "warehouse": "",
                            "total_cases": 0, "parse_error": sheet.error}))
                        continue
                    if dry_run:
                        continue
                    record = record_from_sheet(sheet, message_id=key, subject=subject,
                                               sender=sender, received_at=received_at)
                    seen_msg_ids.add(key)
                    brief = {
                        "subject": subject, "po_number": sheet.po_number,
                        "warehouse": sheet.warehouse, "production_date": sheet.production_date,
                        "total_cases": sheet.total_cases,
                    }
                    if sheet.warning:
                        brief["warning"] = sheet.warning
                    to_store.append((record, sheet.po_body, sheet.po_subject, brief))
                if took_any:
                    per_mailbox += 1
            next_url = page.get("@odata.nextLink")
        if (next_url or hit_cap) and not aborted:
            # Stopped at the page / message cap with mail still unread. That
            # is NOT a complete scan, however clean the pages that were read.
            truncated.append(
                f"{upn}: stopped after {pages} page(s) / {per_mailbox} sheet email(s) "
                f"with more mail left - raise max_messages or narrow lookback_days.")

    if not dry_run and to_store:
        # One locked load -> ingest -> save against the CURRENT file (a
        # concurrent webhook or admin edit is never clobbered). The old
        # end-of-run merge re-appended every record that had no message id,
        # doubling it on each daily run.
        results = store_parsed([(rec, b, s) for rec, b, s, _brief in to_store],
                               refresh=refresh, source="", pdf_counts=new_pdf_counts)
        for (status, stored), (_rec, _b, _s, brief) in zip(results, to_store):
            if status in ("ingested", "replaced", "refreshed"):
                ingested += 1
            if status in ("ingested", "replaced", "refreshed", "parse_error"):
                brief = dict(brief, status=status)
                if stored and stored.get("po_number"):
                    brief["po_number"] = stored["po_number"]
                brief_records.append(brief)

    elif not dry_run and new_pdf_counts:
        store_parsed([], source="", pdf_counts=new_pdf_counts)

    complete = not fetch_errors and not truncated
    if not dry_run:
        # Persist what this run did, success or not, so "the scan stopped" and
        # "the scan runs but can't finish" both show on the Production tab.
        try:
            from core import feed_health
            from integrations.production_store import newest_production_date
            problems = (fetch_errors + truncated)
            detail = (f"{ingested} new sheet(s), {len(parse_errors)} unreadable"
                      if complete else
                      f"incomplete: {problems[0][:200]}"
                      + (f" (+{len(problems) - 1} more)" if len(problems) > 1 else ""))
            feed_health.record(
                "production-scan", complete, detail,
                complete=complete, ingested=ingested,
                parse_errors=len(parse_errors), fetch_errors=len(fetch_errors),
                truncated=len(truncated), messages_qualifying=qualifying_count,
                newest_production_date=newest_production_date(load_production()))
        except Exception as exc:  # noqa: BLE001
            _log_exc(exc, "production scan health")

    return jsonify({
        "ok": True, "dry_run": dry_run,
        "lookback_days": lookback_days, "mailboxes": users,
        "folders": "all except Sent/Drafts/Deleted" if all_folders else "inbox",
        "messages_scanned": scanned,
        "messages_qualifying": qualifying_count,
        "ingested": ingested,
        "parse_errors": parse_errors,
        "fetch_errors": fetch_errors,
        "truncated": truncated,
        "notes": notes,
        "skipped_no_pdf": skipped_no_pdf,
        "complete": complete,
        "records": brief_records,
    })


@production_bp.route("/api/admin/production/renormalize-varieties", methods=["POST"])
@admin_required
@with_data_lock
def api_admin_production_renormalize_varieties():
    """Re-run _normalize_variety on every stored production line.

    Useful after extending _VARIETY_ALIASES or _VARIETY_SHORTHAND so
    historical records (which kept their original best-effort variety
    label) get aggregated into the canonical buckets. Lines whose
    canonical changes also have their lot_number re-paired against
    the updated variety (a lot whose H&H mfg code -- its first 4 digits,
    HH_MFG_CODE_TO_VARIETY -- maps to the new variety, taken from the
    sheet's own lots) so the Distributors / Traceability tabs stay
    consistent. A line left without a matching lot is marked
    ``lot_unpaired`` rather than keeping another variety's lot.

    Body: { dry_run: bool }
    """
    from inventory_tracker import load_production, save_production
    from integrations.hh_mfg_codes import HH_MFG_CODE_TO_VARIETY
    from integrations.production_pdf_parser import (
        ASSORTED_SPLIT, _normalize_variety, is_non_item_label, split_assorted,
    )
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400
    dry_run = bool(body.get("dry_run", False))
    records = load_production()
    changed_lines = 0
    changed_records = 0
    dropped_footer_lines = 0
    dropped_footer_cases = 0.0
    expanded_assorted = 0
    repaired_lots = 0
    unpaired_lots = 0
    samples = []

    def _lot_variety(lot):
        return HH_MFG_CODE_TO_VARIETY.get(str(lot or "")[:4]) if lot else None

    def _split_rank(v):
        try:
            return ASSORTED_SPLIT.index(v)
        except ValueError:
            return None

    for r in records:
        any_changed = False
        record_dropped_footer = False
        new_lines = []
        #: lines whose variety changed and need their lot re-paired,
        #: keyed by id(); real lines are paired before derived ones.
        needs_lot: dict = {}

        # DERIVED lines (today: the assorted split) are re-derived as a GROUP
        # from their shared original, never re-resolved individually.
        #
        # Re-resolving them individually is precisely the bug this replaced:
        # raw_variety on every one of them is still "ASSORTED", so the
        # "canonical changed" branch happily rewrote all four back to
        # Assorted and destroyed the split -- 96 lines on 2026-08-28.
        # Re-splitting the group's own total instead is idempotent AND
        # self-healing: it reproduces the same split whether the lines are
        # intact or collapsed.
        #
        # A group is ONE original sheet row: a contiguous run of lines with
        # the same derived_from whose split varieties appear in
        # ASSORTED_SPLIT order. Two "ASSORTED" rows on one sheet are two
        # groups (keying on derived_from alone merged them into one).
        derived_groups: list = []
        cur, cur_src, cur_rank = None, None, -1
        for L in r.get("lines") or []:
            src = L.get("derived_from")
            if not src:
                cur = None
                continue
            rank = _split_rank(L.get("variety"))
            if (cur is None or src != cur_src
                    or (rank is not None and rank <= cur_rank)):
                cur, cur_src, cur_rank = [], src, -1
                derived_groups.append((src, cur))
            cur.append(L)
            if rank is not None:
                cur_rank = rank
        for src, group in derived_groups:
            total = int(sum(float(x.get("cs_count") or 0) for x in group))
            before = [(x.get("variety"), x.get("cs_count")) for x in group]
            after = [(v, part) for v, part in split_assorted(total) if part]
            if before == after:
                new_lines.extend(group)      # untouched: keeps every lot
                continue
            own = {}
            for x in group:
                own.setdefault(x.get("variety"), x)
            rebuilt = []
            for v, part in after:
                mine = own.get(v)
                line = {**(mine or group[0]), "variety": v, "cs_count": part,
                        "raw_variety": group[0].get("raw_variety") or src,
                        "derived_from": src}
                if mine is None or _lot_variety(line.get("lot_number")) not in (None, v):
                    line["lot_number"] = ""
                    needs_lot[id(line)] = (line, True)
                rebuilt.append(line)
            changed_lines += len(rebuilt)
            any_changed = True
            if len(samples) < 30:
                samples.append({"raw": src, "old": before[:2],
                                "new": f"re-split {total} cs",
                                "po": r.get("po_number") or ""})
            new_lines.extend(rebuilt)

        for L in r.get("lines") or []:
            if L.get("derived_from"):
                continue          # handled as a group above
            raw_v = L.get("raw_variety") or L.get("variety") or ""
            old_can = L.get("variety") or ""

            # A "TOTAL" footer row is a rollup of the sheet, not an item.
            # Stored as a line it double-counts the whole sheet.
            if is_non_item_label(raw_v):
                dropped_footer_lines += 1
                dropped_footer_cases += float(L.get("cs_count") or 0)
                record_dropped_footer = True
                any_changed = True
                if len(samples) < 30:
                    samples.append({"raw": raw_v, "old": old_can,
                                    "new": "(dropped - footer row)",
                                    "cs": L.get("cs_count"),
                                    "po": r.get("po_number") or ""})
                continue

            new_can, _recognized = _normalize_variety(raw_v)

            # Assorted expands into ASSORTED_SPLIT. Already-derived lines are
            # left alone so re-running stays idempotent.
            if new_can == "Assorted":
                cs = int(float(L.get("cs_count") or 0))
                for v, part in split_assorted(cs):
                    if not part:
                        continue
                    share = {**L, "variety": v, "cs_count": part,
                             "raw_variety": raw_v,
                             "derived_from": raw_v.strip().upper()}
                    if _lot_variety(share.get("lot_number")) != v:
                        share["lot_number"] = ""
                        needs_lot[id(share)] = (share, True)
                    new_lines.append(share)
                expanded_assorted += 1
                changed_lines += 1
                any_changed = True
                if len(samples) < 30:
                    samples.append({"raw": raw_v, "old": old_can,
                                    "new": f"split {cs} cs across "
                                           f"{len(split_assorted(cs))} varieties",
                                    "po": r.get("po_number") or ""})
                continue

            if new_can != old_can:
                if len(samples) < 30:
                    samples.append({
                        "raw": raw_v,
                        "old": old_can,
                        "new": new_can,
                        "po":  r.get("po_number") or "",
                        "date": r.get("production_date") or "",
                    })
                L["variety"] = new_can
                changed_lines += 1
                any_changed = True
                if _lot_variety(L.get("lot_number")) != new_can:
                    needs_lot[id(L)] = (L, False)
            new_lines.append(L)

        # Re-pair lots for lines whose variety changed, from the sheet's own
        # lots (``sheet_lots``, stored since this fix; older records fall
        # back to the lots already on their lines). Real lines claim first,
        # as at ingest (parse_production_text).
        if needs_lot:
            pool = list(r.get("sheet_lots") or []) or [
                x.get("lot_number") for x in (r.get("lines") or [])
                if x.get("lot_number")]
            for derived_pass in (False, True):
                for line, is_derived in list(needs_lot.values()):
                    if is_derived != derived_pass:
                        continue
                    want = line.get("variety")
                    claimed = {x.get("lot_number") for x in new_lines
                               if x is not line and x.get("lot_number")}
                    pick = next((lot for lot in pool
                                 if lot not in claimed
                                 and _lot_variety(lot) == want), "")
                    if pick:
                        if pick != line.get("lot_number"):
                            repaired_lots += 1
                        line["lot_number"] = pick
                        line.pop("lot_unpaired", None)
                    else:
                        if line.get("lot_number"):
                            repaired_lots += 1     # another variety's lot
                        line["lot_number"] = ""
                        if not is_derived:
                            line["lot_unpaired"] = True
                            unpaired_lots += 1
                    any_changed = True

        # Re-resolve the STORED unmapped list on every record, changed or
        # not. It is a snapshot taken at ingest, so a record whose lines were
        # already canonical kept flagging labels that a later alias had long
        # since fixed -- 75 of the 85 flags on 2026-08-28 were stale, which
        # buries the handful that are real.
        fresh_unmapped = sorted({
            (x.get("raw_variety") or "") for x in new_lines
            if not _normalize_variety(x.get("raw_variety") or "")[1]
        } - {""})
        if fresh_unmapped != (r.get("unmapped_varieties") or []):
            r["unmapped_varieties"] = fresh_unmapped
            any_changed = True

        if any_changed:
            r["lines"] = new_lines
            # The header total is the sheet's OWN printed figure -- keep it,
            # so a line the parser missed still shows up as a discrepancy
            # rather than being silently papered over. Recompute only when
            # there was no header total, or when THIS record shed a footer
            # row (whose cases were inflating it).
            if not r.get("total_cases") or record_dropped_footer:
                r["total_cases"] = int(
                    sum(float(x.get("cs_count") or 0) for x in new_lines))
            changed_records += 1

    if not dry_run:
        save_production(records)
    return jsonify({
        "ok": True,
        "dry_run": dry_run,
        "records_scanned": len(records),
        "records_changed": changed_records,
        "lines_changed": changed_lines,
        "assorted_lines_expanded": expanded_assorted,
        "footer_lines_dropped": dropped_footer_lines,
        "footer_cases_removed": round(dropped_footer_cases, 2),
        "lots_repaired": repaired_lots,
        "lines_without_lot": unpaired_lots,
        "samples": samples,
    })


@production_bp.route("/api/admin/production/reclassify", methods=["POST"])
@admin_required
@with_data_lock
def api_admin_production_reclassify():
    """Re-run the warehouse classifier on every stored production record.

    Useful after we add new entries to _WAREHOUSE_TO_CANONICAL or extend
    _classify_warehouse — historical records ingested under the old
    rules keep their warehouse/distributor unchanged unless we ask the
    parser to look at them again. This walks data/production.json,
    re-classifies each row using its existing warehouse_raw and -- when that
    is blank or unmatched -- the DC named in its subject line (Houston
    393072B2 was stored as "US FOODS HOUSTON"; 64 sheets / 14,285 cs had a
    blank warehouse but a DC in the subject), and persists the updates.
    A blank label with no DC in the subject still means In-House Inventory.

    Body: { dry_run: bool }
    """
    from inventory_tracker import load_production, save_production
    from integrations.production_pdf_parser import classify_warehouse_with_subject

    body = request.json or {}
    dry_run = bool(body.get("dry_run", False))
    records = load_production()
    changed_count = 0
    samples = []
    for r in records:
        raw = r.get("warehouse_raw") or ""
        new_wh, new_dist = classify_warehouse_with_subject(
            raw, r.get("source_subject") or "")
        old_wh   = r.get("warehouse") or ""
        old_dist = r.get("distributor") or ""
        if new_wh == old_wh and new_dist == old_dist:
            continue
        changed_count += 1
        if len(samples) < 25:
            samples.append({
                "warehouse_raw": raw,
                "old_warehouse": old_wh,
                "new_warehouse": new_wh,
                "old_distributor": old_dist,
                "new_distributor": new_dist,
            })
        if not dry_run:
            r["warehouse"] = new_wh
            r["distributor"] = new_dist
    if not dry_run:
        save_production(records)
    return jsonify({
        "ok": True, "dry_run": dry_run,
        "total_records": len(records),
        "changed": changed_count,
        "samples": samples,
    })


@production_bp.route("/api/admin/production/repair", methods=["POST"])
@admin_required
def api_admin_production_repair():
    """One idempotent pass that re-judges every stored production record with
    today's rules (dry_run defaults to TRUE -- pass {"dry_run": false} to
    write):

      * warehouse from the subject's DC when blank/unmatched (K2);
      * PDF-header PO vs subject PO resolved against the PO ledger (C3),
        e.g. the CWC 7/1 sheet moves from CWFL's 1135526 to 1135525;
      * production date = the most common plausible lot date (C1), e.g.
        Riviera 014511751616 moves from 2026-03-10 to 2026-09-10;
      * duplicate sheets for the same (warehouse, PO, date) collapse to the
        newest email (C2), e.g. Ocala 054511751617 back to 112 cs.

    Returns per-record before/after, the removed duplicates, and a summary.
    A real run writes one inventory-audit row.
    """
    from datetime import datetime
    import inventory_tracker as it
    from integrations.production_store import (
        ledger_po_index, repair_production_records,
    )
    body = request.json or {}
    dry_run = body.get("dry_run", True) is not False
    index = ledger_po_index()          # outside the lock (reads only)
    with it.data_lock():
        records = it.load_production()
        new_records, changes, removed, summary = repair_production_records(records, index)
        if not dry_run and (changes or removed):
            it.save_production(new_records)
            it.append_inventory_audit([{
                "ts": datetime.now().isoformat(), "event_type": "production_repair",
                "name": "production.json", "warehouse": "",
                "old_quantity": len(records), "new_quantity": len(new_records),
                "delta": len(new_records) - len(records),
                "source": "admin/production-repair",
                "detail": summary,
            }])
    return jsonify({"ok": True, "dry_run": dry_run, "summary": summary,
                    "changes": changes, "removed_duplicates": removed})


@production_bp.route("/api/production/<source_message_id>", methods=["DELETE"])
@with_data_lock
def api_production_delete(source_message_id):
    """Drop a production record by its source_message_id.

    Leaves a tombstone for the email (and any it had replaced): the daily
    scan's 14-day lookback used to re-ingest a deleted sheet that same night.
    """
    from datetime import datetime
    from inventory_tracker import load_production, save_production
    from integrations.production_store import load_tombstones, save_tombstones
    records = load_production()
    gone = [r for r in records if r.get("source_message_id") == source_message_id]
    kept = [r for r in records if r.get("source_message_id") != source_message_id]
    removed = len(records) - len(kept)
    if removed:
        save_production(kept)
        stones = load_tombstones()
        now = datetime.now().isoformat()
        for r in gone:
            for mid in [source_message_id] + list(r.get("replaced") or []):
                if mid:
                    stones[mid] = {"deleted_at": now,
                                   "po_number": r.get("po_number") or "",
                                   "warehouse": r.get("warehouse") or "",
                                   "production_date": r.get("production_date") or ""}
        save_tombstones(stones)
        try:   # a deleted sheet no longer "needs a look"
            from core import feed_health
            from integrations.production_store import sheet_issue_key
            feed_health.clear_issue(sheet_issue_key(source_message_id))
        except Exception as exc:  # noqa: BLE001
            _log_exc(exc, "production delete health")
    return jsonify({"ok": True, "removed": removed})
