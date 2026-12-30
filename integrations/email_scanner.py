"""Email inbox scanner for inventory and usage information.

Pulls messages from the user's mailbox and extracts three kinds of signals:

  - **on_hand**   — order confirmations / cycle counts that report current
                    stock at a distributor warehouse. Replaces the local
                    quantity (same semantics as the CSV sync).
  - **restock**   — shipment notifications / invoices that announce units
                    delivered. Written to the usage log as a restock event.
  - **usage**     — daily / weekly consumption reports. Written to the usage
                    log as a consumption event.

Three mailbox sources are supported, tried in this order:

  1. **Microsoft 365 (Graph API)** — PRIMARY. OAuth 2.0 client-credentials
     flow against Azure AD; reads MIME directly from Microsoft Graph so the
     existing `parse_message` parser works unchanged.
  2. **Generic IMAP**              — for non-Microsoft mailboxes (Gmail, etc.)
     with an app password.
  3. **Local `.eml` dump folder**  — zero-config fallback for testing;
     drop sample messages in `integrations/email_dumps/`.

Input formats understood (in priority order):

  1. **US Foods PO PDF attachment** — when a message from a usfoods.com
     sender carries a PDF attachment (typical filename
     ``US Foods PO Request - <po#> - Date <mmyyyy>.PDF``), the PDF is
     parsed via ``usfoods_po_parser.parse_po_pdf`` and each line item is
     emitted as a ``restock`` event keyed to the PO's ship-to warehouse.

  2. **CSV attachment** on the message — parsed via the shared csv_loader.
     The attachment filename hints at the event type:
        *on_hand*.csv, *inventory*.csv      -> on_hand
        *invoice*.csv, *restock*.csv, *po*.csv -> restock
        *usage*.csv, *consumption*.csv      -> usage
     Default if no hint: on_hand.

  3. **Structured body text** — a tag line `# event: on_hand|restock|usage`
     followed by lines like `Plain @ Ocala, FL: 480 each` or
     `Plain Bagel 4oz [CB - Ocala]: 72`.

  4. **Inventory & usage report in the message body** — a US Foods DC rep
     pastes a "Weekly Bagel Inventory & Usage Report" table (ITEM / Vendor# /
     Description / CURRENT ON HAND / Forecast <week>…) directly into the email
     with no attachment. Each mapped row becomes an ``on_hand`` event carrying
     ``weekly_usage`` (the nearest forecast week). The warehouse is resolved
     from the sending rep — see
     ``usfoods_inventory_report.REPORT_SENDER_TO_WAREHOUSE``.

Distributor is inferred from the sender's domain (cheneybrothers.com ->
"Cheney Brothers", usfoods.com -> "US Foods"). An explicit
`# distributor: <name>` line in the body overrides the inference.

Configuration
-------------

**Microsoft 365 (preferred):**
  MS365_TENANT_ID       Azure AD tenant ID (GUID or verified domain)
  MS365_CLIENT_ID       app registration (client) ID
  MS365_CLIENT_SECRET   app registration client secret
  MS365_USER            mailbox to scan (UPN / email) — requires
                        Mail.Read application permission granted admin consent.
                        May be a comma-separated list to scan multiple
                        mailboxes, e.g. "ops@foo.com,orders@foo.com".
  MS365_FOLDER          default "Inbox". Left at the default, EVERY folder is
                        scanned except Sent Items, Drafts, Deleted Items, Junk
                        Email and Outbox; set to another folder name to scan
                        just that folder.
  MS365_SCAN_ALL_FOLDERS  "off" to scan only MS365_FOLDER (default on)
  MS365_FILTER          optional Graph $filter, e.g.
                        "isRead eq false and receivedDateTime ge 2025-01-01T00:00:00Z"
  MS365_MARK_READ       "1" to mark processed messages as read

**Generic IMAP fallback:**
  EMAIL_IMAP_HOST, EMAIL_IMAP_PORT (default 993), EMAIL_IMAP_USER,
  EMAIL_IMAP_PASSWORD, EMAIL_IMAP_FOLDER (default INBOX),
  EMAIL_IMAP_SEARCH (default 'UNSEEN SINCE <7-days-ago>'),
  EMAIL_IMAP_MARK_READ ("1" to mark read)
"""

from __future__ import annotations

import copy
import email
import imaplib
import json
import os
import re
import ssl
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Literal, Optional

from .base import NotConfiguredError, SyncItem
from .csv_loader import read_csv, read_csv_bytes
from .usfoods_po_parser import (
    UsFoodsPO,
    UsFoodsPOLine,
    parse_po_pdf as _usfoods_parse_po_pdf,
)
from .cheney_po_parser import (
    CheneyPO,
    CheneyPOLine,
    parse_po_pdf as _cheney_parse_po_pdf,
)
from .chefs_warehouse_po_parser import (
    ChefsWarehousePO,
    parse_po_pdf as _cw_parse_po_pdf,
    dc_code_from_subject as _cw_dc_code_from_subject,
)
from .bagel_inventory_worksheet import (
    CASE_SIZE as _WORKSHEET_CASE_SIZE,
    parse_worksheet_xlsx as _parse_inventory_worksheet,
    warehouse_for_sender as _worksheet_warehouse_for_sender,
)
from .usfoods_inventory_report import (
    CASE_SIZE as _REPORT_CASE_SIZE,
    parse_report_html as _parse_report_html,
    parse_report_text as _parse_report_text,
    parse_report_xlsx as _parse_report_xlsx,
    quoted_only_report as _quoted_only_report,
    warehouse_for_sender as _report_warehouse_for_sender,
)


EventType = Literal["on_hand", "restock", "usage", "usage_rate"]

# Sender-domain -> our canonical distributor name. From the one rep registry
# (integrations/rep_registry.py); the same object, so a domain added there is
# live here.
from .rep_registry import DOMAIN_TO_DISTRIBUTOR  # noqa: E402

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
GRAPH_TOKEN_URL_FMT = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
GRAPH_DEFAULT_SCOPE = "https://graph.microsoft.com/.default"


# Well-known Graph folder names the all-folder scan leaves out, and the ones
# whose ids must resolve before it will scan anything but the Inbox.
_EXCLUDED_WELL_KNOWN_FOLDERS = ("sentitems", "drafts", "deleteditems",
                                "junkemail", "outbox")
_REQUIRED_EXCLUDED_FOLDERS = ("sentitems", "drafts", "deleteditems")


# _graph_get retry policy (see EmailInboxClient._graph_get).
_GRAPH_GET_RETRIES = 3
_GRAPH_RETRY_AFTER_CAP_S = 20.0
_GRAPH_RETRY_BUDGET_S = 60.0


def _sleep(seconds: float) -> None:   # module-level so tests can stub it
    import time as _time
    _time.sleep(seconds)


def _retry_after_seconds(headers) -> Optional[float]:
    """Seconds Graph asked us to wait (Retry-After), capped; None if absent."""
    try:
        raw = (headers.get("Retry-After") if headers is not None else None)
        if raw is None or str(raw).strip() == "":
            return None
        return max(0.0, min(float(str(raw).strip()), _GRAPH_RETRY_AFTER_CAP_S))
    except (TypeError, ValueError, AttributeError):
        return None


# Listing pages per mailbox per scan (x $top<=50 ~= 4000 messages screened).
_MAX_LIST_PAGES = 80


def _scan_all_folders_enabled() -> bool:
    """All-folder scanning: on unless MS365_SCAN_ALL_FOLDERS is off, or
    MS365_FOLDER names a folder other than the default Inbox (an explicit
    single-folder override)."""
    if os.environ.get("MS365_SCAN_ALL_FOLDERS", "on").strip().lower() in (
            "off", "0", "false", "no"):
        return False
    folder = (os.environ.get("MS365_FOLDER") or "").strip()
    return folder == "" or folder.lower() == "inbox"


# Graph's well-known mail folder names: usable directly in
# /mailFolders/{name}. Anything else in MS365_FOLDER is a display name (or an
# opaque folder id) and must be resolved -- Graph 404s on
# /mailFolders/Distributors, which broke both the scan and the subscription.
WELL_KNOWN_MAIL_FOLDERS = frozenset((
    "archive", "clutter", "conflicts", "conversationhistory", "deleteditems",
    "drafts", "inbox", "junkemail", "localfailures", "msgfolderroot", "outbox",
    "recoverableitemsdeletions", "scheduled", "searchfolders", "sentitems",
    "serverfailures", "syncissues",
))

# (mailbox lower, display name lower) -> folder id. Folder ids are stable, so
# a process-lifetime cache is fine; it saves one Graph call per mailbox scan.
_FOLDER_ID_CACHE: dict = {}


def _looks_like_folder_id(name: str) -> bool:
    """Graph folder ids are long opaque base64url strings (AAMkAG...=)."""
    return (len(name) >= 60 and " " not in name
            and bool(re.fullmatch(r"[A-Za-z0-9_\-=+/.]+", name)))


def resolve_mail_folder(folder: str, user: str, get_json) -> str:
    """The path segment to use in ``/users/{user}/mailFolders/{seg}``.

    A well-known name or a folder id is returned unchanged; a display name is
    looked up with ``mailFolders?$filter=displayName eq '...'`` (top-level
    folders, then Inbox children) and cached. ``get_json(url) -> dict`` does
    the authenticated GET. Raises LookupError when no folder has that name.
    """
    name = (folder or "").strip() or "Inbox"
    if name.lower() in WELL_KNOWN_MAIL_FOLDERS or _looks_like_folder_id(name):
        return name
    key = (str(user).lower(), name.lower())
    if key in _FOLDER_ID_CACHE:
        return _FOLDER_ID_CACHE[key]
    lit = name.replace("'", "''")
    q = urllib.parse.urlencode({"$filter": f"displayName eq '{lit}'",
                                "$select": "id,displayName"})
    u = urllib.parse.quote(str(user), safe="@")
    for base in (f"{GRAPH_BASE}/users/{u}/mailFolders",
                 f"{GRAPH_BASE}/users/{u}/mailFolders/inbox/childFolders"):
        rows = (get_json(f"{base}?{q}") or {}).get("value") or []
        for r in rows:
            if r.get("id"):
                _FOLDER_ID_CACHE[key] = r["id"]
                return r["id"]
    raise LookupError(f"no mail folder named {name!r} in {user}")


def _graph_error(verb: str, url: str, exc: "urllib.error.HTTPError") -> RuntimeError:
    """Turn an HTTPError from Graph into a RuntimeError that includes the
    response body's error code + message. urllib swallows the body otherwise,
    which makes 401/403 from Graph look identical to 401 from the token
    endpoint."""
    body = ""
    code = ""
    message = ""
    try:
        raw = exc.read()
        body = raw.decode("utf-8", errors="replace")
        try:
            j = json.loads(body)
            err = j.get("error") or {}
            code = err.get("code", "") or ""
            message = err.get("message", "") or ""
        except (ValueError, AttributeError):
            pass
    except Exception:  # noqa: BLE001
        pass
    path = url.split("?", 1)[0]
    detail = f"{code}: {message}" if code else body[:400]
    return RuntimeError(
        f"Microsoft Graph {verb} {path} failed ({exc.code} {exc.reason}). {detail}".strip()
    )


@dataclass
class EmailEvent:
    """One actionable signal pulled out of a message."""
    event_type: EventType
    item: SyncItem
    source_message_id: str = ""
    source_subject: str = ""
    # Populated only for events sourced from a distributor PO. The apply
    # path uses these to detect revisions: a later revision for the same
    # po_number fully supersedes earlier events (not line-by-line dedup).
    po_number: str = ""
    po_revision: str = ""
    # ISO date string (YYYY-MM-DD) of the PO's actual order date, parsed
    # from the PDF. Used by sync_inventory._apply_po_on_order to anchor
    # the on_order entry's ordered_at to when the PO was placed (not
    # when we happened to scan it), so the 30-day rollover into quantity
    # tracks the real lead time even for backlogged messages.
    po_order_date: str = ""
    # ISO datetime the SOURCE EMAIL was received. US Foods amends a PO without
    # bumping the revision number (re-sending it as "REVISED"/"REPRINT"), and
    # sometimes re-numbers DOWNWARD, so the revision token alone can't order
    # two copies -- see integrations/po_revision.is_newer. Populated by every
    # scan path.
    source_received_at: str = ""
    # From: header of the source email. Ordering two copies of a PO is by
    # received time, which makes a stale copy forwarded into JD@/info@ look
    # like the newest document. po_revision.is_newer uses this to refuse to let
    # an internally-forwarded copy supersede one the distributor sent.
    source_sender: str = ""
    # ISO datetime (or YYYY-MM-DD) of when the count was actually taken at the
    # warehouse -- in practice the report email's sent date. Lets
    # _apply_email_event stamp last_count_at / last_usage_report_at with the
    # true count date instead of the scan/ingest time, so the 7-day freshness
    # / chaser logic measures the real gap since the last warehouse count.
    count_date: str = ""
    # WHICH parser produced this event, e.g. "cheney-xlsx:<file>#3" (Stock read
    # from worksheet cells) vs "cheney-stock-endpoint:<wh>" (OCR of an embedded
    # screenshot). source_message_id carries the Graph message id -- useful for
    # dedup and audit, but it says nothing about how the number was extracted.
    # sync_inventory._onhand_source_rank uses this to stop a low-confidence
    # extraction overwriting a high-confidence one for the same count_date.
    parser_source: str = ""
    # Cases the distributor's own report shows ON ORDER for this SKU (the USF
    # weekly report's "ON ORDER" column). NEVER applied -- the PO is booked
    # from its own confirmation. Kept on the item (reported_on_order) so
    # integrations/ingest_health can cross-check it against our pending POs.
    reported_on_order: Optional[float] = None


@dataclass
class ScanResult:
    source: str = ""              # "ms365" | "imap" | "dumps"
    messages_seen: int = 0
    messages_parsed: int = 0
    events: list[EmailEvent] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Parallel channel for Chefs Warehouse POs. CW POs are routed to a
    # separate data store (data/chefs_warehouse_pos.json) and never
    # touch on-hand inventory, so they ride alongside `events` rather
    # than being modeled as EmailEvents. Each entry is the dict form
    # of a ChefsWarehousePO (see chefs_warehouse_po_parser).
    cw_pos: list[dict] = field(default_factory=list)
    # Distributor-sent messages that were recognized (sender is a known
    # distributor/rep) but produced ZERO events -- a likely format change or
    # parser gap. Surfaced on /api/scan/health so a silent miss can't hide.
    # Each entry: {id, mailbox, sender, subject, received}.
    unparsed: list[dict] = field(default_factory=list)
    # Problems a person must look at, each with a STABLE key so it alerts once
    # (core.feed_health.raise_issue): {key, message, severity}. The route
    # raises them; the scanner itself never writes health state.
    issues: list[dict] = field(default_factory=list)
    # Mailboxes whose listing stopped at the message budget or the page cap
    # with mail in the window still unread.
    truncated: list[str] = field(default_factory=list)
    # Issue keys this scan PROVED resolved whatever its window: a mailbox
    # whose folder ids resolved again, a message that downloaded after an
    # earlier fetch failure. The route clears them; before 2026-11-13 they
    # waited for a full, clean 14-day scan, so a one-off Graph 502 sat in the
    # morning digest for a day.
    resolved_keys: list[str] = field(default_factory=list)
    # internetMessageIds downloaded this scan (retires "fetch" queue entries).
    fetched_ids: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Scan error classes
# ---------------------------------------------------------------------------
# ScanResult.errors is a flat list of strings; the scan route and the cron key
# off these two classes (blueprints/email.py, scripts/cowork_graph_scan.py).
# Before 2026-10-22 every error collapsed to "N parse error(s)", status stayed
# "ok" and the cron logged errors=0 -- a mailbox that stopped answering or a
# PO dropped whole for an unknown ship-to was invisible.
#
# A WHOLE MAILBOX could not be read (permission revoked, Graph down).
MAILBOX_FAILURE_PREFIX = "mailbox scan failed: "

# A WHOLE PO document was dropped (unreadable PDF, no PO number, ship-to DC
# that doesn't resolve). Item-level gaps (one unmapped SKU) are not this.
_PO_FAILURE_RE = re.compile(
    r"PO PDF parse failed"
    r"|but no PO number found in the PDF -- skipped"
    r"|did not resolve -- \d+ line\(s\) skipped"
    r"|no PO# found in PDF -- skipped"
    r"|^PO PDF '.*': could not be read")

# Scan errors a PERSON must act on, by class. /api/email/scan turns each into
# a feed-health issue keyed "<class>:<hash of the text>" so it alerts ONCE
# (the cron exits non-zero only when a scan reports a failure it has not seen
# before), however many 6-hour scans re-read the same message. Errors that
# match nothing here are informational: returned and logged, never alerted.
_FAILURE_CLASSES = (
    ("po-failure", _PO_FAILURE_RE),
    ("report-held", re.compile(r"^report held: ")),
    ("unmapped", re.compile(r"\bunmapped\b", re.I)),
    ("unknown-rep", re.compile(r"\bunknown rep\b", re.I)),
    ("fetch-failed", re.compile(r"fetch failed|ms365 parse failed for", re.I)),
    ("truncated", re.compile(r"^scan truncated", re.I)),
    ("partial-parse", re.compile(r"^partial parse|NOT emitted", re.I)),
    ("bad-cell", re.compile(r"is not a number", re.I)),
    ("date-header", re.compile(r"Date header .* is implausible", re.I)),
    ("junk-mail", re.compile(r"is in the Junk Email folder", re.I)),
    ("folders", re.compile(r"scanned the Inbox only", re.I)),
    ("unreadable", re.compile(
        r"could not be read|parse failed|cannot open xlsx"
        r"|no recognizable inventory grid|could not determine Cheney warehouse",
        re.I)),
)


_PARTIAL_RE = re.compile(
    r"^partial parse: .*? \((?P<wh>[^()]+)\): .*\[period end (?P<end>\d{4}-\d{2}-\d{2})\]")


def drop_superseded_partials(errors: list, events: list) -> list:
    """Drop a "partial parse ... no on-hand grid" error once the same scan
    read an on-hand count for that warehouse from a report sent AFTER the
    partial file's period closed -- the rep resent it, or next week's came.

    Ross's 11/9/2026 Riviera Beach file had usage only; JD asked, Ross resent
    it with stock the same afternoon, and the first file still raised "the
    count was not refreshed" on every 6-hour scan for two weeks."""
    counted: dict = {}
    for e in events or []:
        if getattr(e, "event_type", "") != "on_hand":
            continue
        wh = (getattr(e.item, "warehouse", "") or "").strip()
        when = (getattr(e, "count_date", "") or getattr(e, "source_received_at", "")
                or "")[:10]
        if wh and when and when > counted.get(wh, ""):
            counted[wh] = when
    out = []
    for err in errors or []:
        m = _PARTIAL_RE.match(str(err))
        if m and counted.get(m.group("wh").strip(), "") > m.group("end"):
            continue
        out.append(err)
    return out


def failure_class(err) -> Optional[str]:
    """The alert class of a scan error, or None when it is informational.
    Mailbox failures are not classed here -- they fail every run on their own
    (is_mailbox_failure)."""
    text = str(err or "")
    if is_mailbox_failure(text):
        return None
    for slug, rx in _FAILURE_CLASSES:
        if rx.search(text):
            return slug
    return None


def scan_error_issue_key(err) -> Optional[str]:
    """The feed-health key an alert-class scan error is raised under
    (blueprints/email._collect_scan_issues), or None. One definition, so the
    scanner can name the key it has just proved resolved."""
    import hashlib
    text = str(err or "").replace("\r", " ").replace("\n", " ")[:400]
    slug = failure_class(text)
    if not slug:
        return None
    return f"{slug}:" + hashlib.sha1(
        text.encode("utf-8", "replace")).hexdigest()[:12]


def folders_error(upn: str) -> str:
    return (f"ms365 {upn}: could not resolve the Sent / Drafts / "
            "Deleted folder ids -- scanned the Inbox only (see server log)")


def fetch_failed_error(upn: str, subject: str, sender: str) -> str:
    return (f"fetch failed: {upn}:{(subject or '')[:80]!r} from "
            f"{sender or '?'} could not be downloaded -- see server log")


# A PDF that is a purchase order by its name / subject / own text. Used to
# tell a PO the parser read NOTHING from (must be flagged) from the invoices,
# statements and delivery paperwork the same senders also attach as PDFs.
_PO_HINT_RE = re.compile(
    r"(?<![A-Za-z])P\.?O\.?(?![A-Za-z])|purchase\s*order", re.I)
# No word boundaries: US Foods names Document Delivery paperwork as word runs
# ("WillCallInvoice", 2026-11-20), which a leading \b never matched, so a
# zero-line invoice PDF was raised as a dropped PO for two weeks. Spaces are
# optional for the same reason ("CreditMemo", "PastDue"), and "Invoices" /
# "Invoice_123" must still match.
_NOT_PO_HINT_RE = re.compile(
    r"invoice|statement|remittance|credit\s*memo|past\s*due|affidavit"
    r"|payment\s*advice|check\s*#", re.I)
# A PDF whose own text says it is a payment document, not an order. Cheney's
# accounts-payable "Check #  $0.00" mail (2026-11-13) attaches an ACH
# Remittance Advice whose table has a "PO Number" column -- _PO_TEXT_RE read
# that header as "this is a purchase order" and raised a dropped-PO error.
_PDF_NOT_PO_RE = re.compile(
    r"remittance\s+advice|remittance\s+address|not\s+intended\s+for\s+deposit"
    r"|pay\s+to\s+the\s+order\s+of|settled\s+the\s+items\s+listed", re.I)
_PO_TEXT_RE = re.compile(r"purchase\s+order|\bPO\s+request\b|\bP\.?O\.?\s*(#|number|no\.?)",
                         re.I)


_PO_EVIDENCE_RE = re.compile(
    r"(?:purchase\s+order|\bP\.?O\.?)\s*(?:request\b|#|number\b|no\b\.?|num\b|:|\d)"
    r"|\d\s*(?:cs|cases?|ctn)\b|\bbagels?\b|\b150345\b", re.I)


def _pdf_text_looks_like_po(pdf_bytes) -> bool:
    """Does the PDF's own first-page text call itself a purchase order?
    Best-effort: an unreadable PDF is simply "can't tell" (False)."""
    try:
        import io as _io
        from pypdf import PdfReader  # type: ignore
        reader = PdfReader(_io.BytesIO(pdf_bytes))
        text = ""
        for page in list(reader.pages)[:2]:
            text += (page.extract_text() or "") + "\n"
    except Exception:  # noqa: BLE001
        return False
    if _PDF_NOT_PO_RE.search(text):
        return False
    # A letter ABOUT purchase orders is not one. US Foods' Plainfield notice
    # (12/23/2026) says "purchase orders" three times and was raised as a lost
    # order for a week. An order carries a number, a case count or our product.
    return bool(_PO_TEXT_RE.search(text) and _PO_EVIDENCE_RE.search(text))


def _zero_line_po_error(po, pdf_bytes, subject, filename="") -> Optional[str]:
    """Error text when a distributor PDF that IS a purchase order produced no
    line at all, else None.

    Before 2026-11-12 such a PDF returned events=[] errors=[] and was queued
    nowhere: a layout change at US Foods or Cheney would have dropped every
    PO with status "ok". The wording matches _PO_FAILURE_RE, so the scan goes
    "partial", the cron reports it and the message enters the unparsed queue.
    """
    if getattr(po, "lines", None):
        return None
    blob = f"{subject or ''} {filename or ''}"
    if not getattr(po, "po_number", "") and _NOT_PO_HINT_RE.search(blob):
        return None   # a check copy / remittance / invoice, not an order
    is_po = bool(getattr(po, "po_number", "")) or (
        bool(_PO_HINT_RE.search(blob)) and not _NOT_PO_HINT_RE.search(blob)
    ) or _pdf_text_looks_like_po(pdf_bytes)
    if not is_po:
        return None
    label = (subject or filename or "?").replace("'", "`")[:120]
    return (f"PO PDF '{label}': could not be read -- 0 lines "
            f"(PO# {getattr(po, 'po_number', '') or 'not found'}). The PDF "
            "layout may have changed; this order is NOT on the Pending POs tab.")


# A report that was recognised but deliberately NOT applied (its table is only
# in the quoted thread; an implausible repeat of the last count). The scan
# turns each into a "report-held:<warehouse>:<message id>" issue.
REPORT_HELD_PREFIX = "report held: "


def is_report_held(err) -> bool:
    return str(err or "").startswith(REPORT_HELD_PREFIX)


def is_mailbox_failure(err) -> bool:
    return str(err or "").startswith(MAILBOX_FAILURE_PREFIX)


def is_po_failure(err) -> bool:
    return bool(_PO_FAILURE_RE.search(str(err or "")))


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_BODY_ITEM_RE = re.compile(
    r"""^\s*
        (?:(?P<variety>[A-Za-z][A-Za-z \-]{1,40}?)\s+Bagel\s+4oz\s*
              (?:\[[^\]]+\])?                               # optional [CB - Ocala]
           |(?P<variety2>[A-Za-z][A-Za-z \-]{1,40}?)\s*@\s*(?P<warehouse>[^:]+?))
        \s*:\s*(?P<qty>\d+(?:\.\d+)?)
        (?:\s*(?P<unit>[A-Za-z]+))?
        \s*$""",
    re.VERBOSE,
)

_BODY_EACH_WORDS = ("each", "ea", "eaches")

_TAG_RE = re.compile(r"^\s*#\s*(event|distributor|warehouse)\s*:\s*(.+?)\s*$",
                     re.IGNORECASE | re.MULTILINE)

_FILENAME_TO_EVENT = [
    ("usage",       "usage"),
    ("consumption", "usage"),
    ("invoice",     "restock"),
    ("po",          "restock"),
    ("shipment",    "restock"),
    ("restock",     "restock"),
    ("on_hand",     "on_hand"),
    ("onhand",      "on_hand"),
    ("inventory",   "on_hand"),
    ("cycle",       "on_hand"),
]


def _filename_words(name: str) -> list:
    """Lower-case words of a filename: split on anything that isn't a letter
    and on camelCase humps ("WeeklyUsage" -> weekly, usage; "PO_12345" -> po)."""
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name or "")
    stem = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", stem)
    return re.findall(r"[a-z]+", stem.lower())


def _infer_event_type_from_filename(name: str) -> EventType:
    """Event type from WHOLE words of the filename (a trailing plural "s" is
    allowed). Substring matching made "Inventory Report.csv" a restock --
    "report" contains "po" -- and a restock row carries no PO number, so it
    was added on top of on-hand on every rescan (review 2026-10-22)."""
    words = _filename_words(name)
    for needle, evt in _FILENAME_TO_EVENT:
        parts = _filename_words(needle)
        n = len(parts)
        for i in range(len(words) - n + 1):
            window = words[i:i + n]
            if window[:-1] == parts[:-1] and window[-1] in (parts[-1], parts[-1] + "s"):
                return evt  # type: ignore[return-value]
    return "on_hand"


def _distributor_from_sender(from_header: str) -> Optional[str]:
    # The header's REAL address, not the first "@" in it: a display name of
    # "po@usfoods.com" on someone else's mail used to route its PDF through
    # the US Foods PO parser (review 2026-10-22).
    from .rep_map import sender_address
    addr = sender_address(from_header)
    if not addr:
        return None
    domain = addr.rsplit("@", 1)[1]
    for known, name in DOMAIN_TO_DISTRIBUTOR.items():
        if domain == known or domain.endswith("." + known):
            return name
    return None


def _msg_event_candidate(m: dict) -> bool:
    """True if a Graph message-list entry is from/to a sender whose mail can
    produce events: a known distributor domain (US Foods, Cheney, Chefs
    Warehouse, Lineage) OR a mapped inventory-report / worksheet rep.

    Used by _scan_ms365_mailbox to bound MIME downloads on a wide lookback:
    only candidates get their full body fetched and parsed. Checks the sender,
    and -- only when the sender is @hhbagels.com -- every To/Cc recipient, so
    a distributor PDF riding along on an H&H reply still qualifies. Attachment-agnostic by design, so a DC rep's
    body-pasted weekly inventory report (no data attachment -- e.g. Zebulon)
    qualifies exactly like an attachment-bearing PO.
    """
    sender = (((m.get("from") or {}).get("emailAddress") or {}).get("address") or "")
    addresses = [sender] if sender else []
    # To/Cc only counts on mail WE sent (an H&H reply carrying a distributor
    # PDF along). From anyone else, addressing or cc'ing a rep used to be
    # enough to have the message downloaded and its CSV / "# event:" lines
    # applied (review 2026-11-12).
    from .rep_map import sender_address as _real
    if _is_internal_address(_real(sender)):
        for collection in ("toRecipients", "ccRecipients"):
            for r in (m.get(collection) or []):
                a = ((r.get("emailAddress") or {}).get("address") or "")
                if a:
                    addresses.append(a)
    for a in addresses:
        if _sender_is_known_source(a):
            return True
    return False


def _sender_is_known_source(from_header: str) -> bool:
    """A distributor domain or a mapped inventory-report / worksheet rep."""
    return bool(_distributor_from_sender(from_header)
                or _report_warehouse_for_sender(from_header)[1]
                or _worksheet_warehouse_for_sender(from_header)[1])


def _sender_may_send_raw_events(from_header: str) -> bool:
    """May this sender's CSV attachment / "# event:" body lines be applied?

    Those two formats carry no structure of their own -- any CSV with a
    quantity column, any line "Plain @ Ocala, FL: 480" -- so they are honoured
    only from @hhbagels.com (hand-keyed corrections, backfills) or from a
    known distributor / mapped rep address.
    """
    from .rep_map import sender_address as _real
    return bool(_is_internal_address(_real(from_header))
                or _sender_is_known_source(from_header))


# Data-file extensions that could plausibly carry a distributor report or PO.
_REPORT_ATTACHMENT_EXTS = (".xlsx", ".xls", ".xlsm", ".csv", ".tsv", ".pdf")
_IMAGE_ATTACHMENT_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif",
                          ".tiff")

# Body markers that mean "there is a report table pasted in here." Kept narrow
# so ordinary correspondence doesn't match: each is a column heading the DC
# reps' own report templates emit.
_REPORT_BODY_MARKERS = (
    "current on hand", "cases on hand", "case on hand", "curr oh",
    "on hand quantity", "product usage", "weekly usage", "cs oh", "wkly use",
)

_AUTO_REPLY_SUBJECT_RE = re.compile(
    r"^\s*(automatic reply|auto(matic)?[- ]?reply|out of office|undeliverable"
    r"|delivery status notification|read:)\b", re.I)


def _note_rep_absence(m: dict) -> None:
    """Remember a covering rep's out-of-office reply (integrations/rep_absence):
    who is away, until when, who covers. Best-effort."""
    try:
        subject = m.get("subject") or ""
        if not _AUTO_REPLY_SUBJECT_RE.match(subject):
            return
        from . import rep_absence
        rep_absence.note(
            ((m.get("from") or {}).get("emailAddress") or {}).get("address") or "",
            subject, m.get("bodyPreview") or "", m.get("receivedDateTime") or "")
    except Exception as exc:  # noqa: BLE001
        _log_scan_exc(exc, "rep absence")


def _is_auto_reply(msg: Message, subject: str) -> bool:
    """True for out-of-office / bounce / read-receipt mail.

    These carry no report and can never be "wired up", so they must not enter
    the unparsed queue -- Kimberly Cobb's OOO auto-reply sat in it for weeks
    looking like a parser gap.
    """
    if _AUTO_REPLY_SUBJECT_RE.match(subject or ""):
        return True
    auto = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto and auto != "no":
        return True
    # NB: X-Auto-Response-Suppress is NOT an auto-reply marker -- it is the
    # sender asking recipients NOT to auto-reply, and Outlook / automated
    # report senders stamp it on ordinary mail (real weekly reports included).
    return bool(msg.get("X-Autoreply") or msg.get("X-Autorespond"))


# Subjects that are transactional / administrative distributor mail, not a
# warehouse inventory report: PO + order confirmations, invoices, statements,
# delivery-appointment threads, account onboarding. These already surface any
# parse failure through scan errors, so they must not crowd the report queue.
_NON_REPORT_SUBJECT_RE = re.compile(
    r"\b(invoice|statement|vendor portal|remittance|credit memo|past due"
    r"|del appts?|delivery appointment|onboarding request|order confirmation"
    r"|confirm usf po|usf po \d|po#? ?\d)", re.I)

# Subjects/filenames that mark an actual inventory or usage report.
_REPORT_SUBJECT_RE = re.compile(
    r"\b(inventory|usage|stock|on ?hand|product usage|metric source"
    r"|assortment)", re.I)


def _is_report_shaped(sender: str, subject: str, filenames=()) -> bool:
    """Is this plausibly a warehouse inventory/usage report we failed to read?

    Gates what lands in the unparsed-report queue on /api/scan/health. Being
    from a distributor domain is not enough: PO confirmations, vendor-portal
    invoices, statement reminders and delivery-appointment threads all are, and
    they buried the queue 40-deep so a genuinely missed weekly report was
    invisible. PO/invoice parse failures already raise scan errors, so nothing
    is lost by keeping them out of here.

    A mapped report/worksheet rep always qualifies -- that is exactly the
    sender whose format change we need to hear about.
    """
    if _report_warehouse_for_sender(sender)[1] or \
            _worksheet_warehouse_for_sender(sender)[1]:
        return True
    blob = " ".join([subject or ""] + [f or "" for f in filenames])
    if _NON_REPORT_SUBJECT_RE.search(blob):
        return False
    return bool(_REPORT_SUBJECT_RE.search(blob))


def _carries_report_payload(msg: Message, subject: str) -> bool:
    """Could this message plausibly contain a report/PO we failed to parse?

    Gates the unparsed queue on /api/scan/health. A recognized distributor
    address alone is far too loose -- reps reply "thanks", "sending Monday
    afternoons", "I sent it over yesterday?" on the standing report thread, and
    every one of those looked like a parser gap. Require an actual payload: a
    data-file attachment, or a report table pasted into the body.
    """
    # A data-file attachment wins over any auto-reply signal: header and
    # subject heuristics misfire on automated senders, and a report we could
    # not read must never be hidden from the queue because of them.
    has_image = False
    for fname, payload in _attachments(msg):
        if not payload:
            continue
        low = fname.lower()
        if low.endswith(_REPORT_ATTACHMENT_EXTS):
            return True
        if low.endswith(_IMAGE_ATTACHMENT_EXTS):
            has_image = True
    # An image (a pasted USF buyer screen / Cheney usage grid) is not by
    # itself a payload -- every signature logo is one -- but it does mean we
    # don't write the message off as an auto-reply; the body test decides.
    if not has_image and _is_auto_reply(msg, subject):
        return False
    # Only the reply's OWN part counts: the quoted thread under "I will review
    # with purchasing tomorrow" still says "weekly usage", and Ross's two
    # one-line iPhone replies (1-2 Nov) sat in the queue for two weeks on it.
    # A forward is the exception -- its payload IS the quoted part.
    text, html = _text_body(msg), _html_body(msg)
    if not _FORWARD_SUBJECT_RE.match(subject or ""):
        try:
            from .usfoods_inventory_report import _own_html, _own_text
            text, html = _own_text(text), _own_html(html)
        except Exception:  # noqa: BLE001 -- fall back to the whole body
            pass
    blob = f"{text}\n{html}".lower()
    return any(mark in blob for mark in _REPORT_BODY_MARKERS)


_FORWARD_SUBJECT_RE = re.compile(r"^\s*(fwd?|fw)\s*:", re.I)


def _text_body(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            if ctype == "text/plain":
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
        for part in msg.walk():
            if part.get_content_type().startswith("text/"):
                payload = part.get_payload(decode=True) or b""
                return payload.decode(part.get_content_charset() or "utf-8",
                                      errors="replace")
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")


def _html_body(msg: Message) -> str:
    """Return the message's text/html part (the inline report table lives
    here, not in text/plain). Empty string when there is no HTML part."""
    if msg.is_multipart():
        for part in msg.walk():
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
        return ""
    if msg.get_content_type() == "text/html":
        payload = msg.get_payload(decode=True) or b""
        return payload.decode(msg.get_content_charset() or "utf-8",
                              errors="replace")
    return ""


def _decode_filename(raw) -> str:
    """Attachment filename as plain text.

    get_filename() handles RFC 2231 (``filename*=``) but NOT an RFC 2047
    encoded-word in a plain ``filename=`` -- which is what Outlook sends when
    the name has a non-ASCII character. Manassas's 10/12/2026 report arrived as
    ``=?iso-8859-1?Q?Customer_Metric_Source=A0_(1).xlsx?=`` (a non-breaking
    space in the name), so every ``.endswith(".xlsx")`` check failed and the
    report was dropped without an error or an unparsed-queue entry.
    """
    if not raw:
        return ""
    raw = str(raw)
    if "=?" in raw:
        try:
            from email.header import decode_header, make_header
            raw = str(make_header(decode_header(raw)))
        except Exception:  # noqa: BLE001 -- keep the raw name
            pass
    return raw.replace("\r", "").replace("\n", "").strip()


def _attachments(msg: Message):
    for part in msg.walk() if msg.is_multipart() else [msg]:
        disp = (part.get("Content-Disposition") or "").lower()
        if "attachment" not in disp and not part.get_filename():
            continue
        fname = _decode_filename(part.get_filename())
        payload = part.get_payload(decode=True) or b""
        yield fname, payload


def _parse_body_items(body, distributor, default_event):
    """Parse a structured body. Returns (event_type, warehouse_override, items)."""
    tags = {m.group(1).lower(): m.group(2).strip() for m in _TAG_RE.finditer(body)}
    event_type = tags.get("event", default_event).lower()
    if event_type not in ("on_hand", "restock", "usage"):
        event_type = default_event
    warehouse_override = tags.get("warehouse", "")
    items = []
    for line in body.splitlines():
        if line.strip().startswith("#"):
            continue
        m = _BODY_ITEM_RE.match(line)
        if not m:
            continue
        variety = (m.group("variety") or m.group("variety2") or "").strip()
        warehouse = (m.group("warehouse") or warehouse_override or "").strip()
        qty = float(m.group("qty"))
        # A hand-keyed line ("Plain @ Ocala, FL: 30") is a case count: the
        # SKUs are tracked in cases and that is what reps and JD type. Only a
        # line that spells out each/ea/eaches is an each figure (which the
        # apply path then divides by the case size).
        unit = (m.group("unit") or "").strip().lower()
        if unit in _BODY_EACH_WORDS:
            unit = "each"
        elif unit in ("", "cs", "case", "cases", "ca"):
            unit = "cs"
        items.append(SyncItem(
            quantity=qty,
            distributor=distributor,
            variety=variety or None,
            warehouse=warehouse or None,
            unit=unit,
        ))
    return event_type, warehouse_override, items


def _iso_from_usf_date(s: str) -> str:
    """USF stamps order_date as 'mm/dd/yy'. Convert to ISO YYYY-MM-DD.
    Returns empty string on any parse failure -- the apply path then
    falls back to the ingestion timestamp."""
    if not s:
        return ""
    # 1-2 digit month/day ("6/5/26" as well as "06/05/26") and a 2- or
    # 4-digit year: a PO printed without the leading zeros used to lose its
    # order date and fall back to the ingest time.
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\s*$", s)
    if not m:
        return ""
    mm, dd, yy = m.groups()
    if len(yy) == 4:
        year = int(yy)
    else:
        # 2-digit year window: 00-69 -> 2000s, 70-99 -> 1900s. USF POs are
        # never going to be from the 1900s but the cutoff is harmless.
        year = 2000 + int(yy) if int(yy) < 70 else 1900 + int(yy)
    try:
        return datetime(year, int(mm), int(dd)).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _iso_from_cheney_date(s: str) -> str:
    """Cheney stamps order_date as 'MM/DD/YYYY'. Convert to ISO."""
    if not s:
        return ""
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$", s)
    if not m:
        return ""
    mm, dd, yyyy = m.groups()
    return f"{int(yyyy):04d}-{int(mm):02d}-{int(dd):02d}"


def _imap_internaldate(resp_head) -> str:
    """ISO-8601 UTC of an IMAP FETCH response's INTERNALDATE, or ""."""
    try:
        import time as _time
        from datetime import timezone as _tz
        if isinstance(resp_head, str):
            resp_head = resp_head.encode("ascii", "replace")
        tt = imaplib.Internaldate2tuple(resp_head or b"")    # local time tuple
        if tt is None:
            return ""
        return datetime.fromtimestamp(_time.mktime(tt), tz=_tz.utc
                                      ).isoformat().replace("+00:00", "Z")
    except Exception:  # noqa: BLE001 -- never let this break a scan
        return ""


def _received_at_from_message(msg) -> str:
    """ISO-8601 UTC of the message's Date header, or "" if unusable.

    Ordering signal for two copies of the same PO -- US Foods amends without
    bumping the revision number, so the token alone can't decide which is
    later. See integrations/po_revision.
    """
    raw = ""
    try:
        raw = msg.get("Date") or ""
    except Exception:  # noqa: BLE001 -- never let this break a scan
        return ""
    if not raw:
        return ""
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(raw)
    except Exception:  # noqa: BLE001
        return ""
    if dt is None:
        return ""
    try:
        from datetime import timezone as _tz
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_tz.utc)
        return dt.astimezone(_tz.utc).isoformat().replace("+00:00", "Z")
    except Exception:  # noqa: BLE001
        return ""


def _usfoods_po_to_events(pdf_bytes, distributor, msg_id, subject,
                          received_at="", sender="", filename=""):
    """Parse a US Foods PO PDF and convert each line to a restock EmailEvent.

    Returns (events, errors). Errors are strings suitable for
    ``ScanResult.errors`` — e.g., unmapped USF item numbers or an unknown
    ship-to DC. One event is emitted per ``UsFoodsPOLine`` with an
    ``event_type`` of ``"restock"``.
    """
    events = []
    errors = []
    try:
        po = _usfoods_parse_po_pdf(pdf_bytes)
    except Exception as exc:  # noqa: BLE001
        _log_scan_exc(exc, "usfoods PO PDF")
        errors.append(f"usfoods PO PDF parse failed ({subject!r}) -- see server log")
        return events, errors

    _zero = _zero_line_po_error(po, pdf_bytes, subject, filename)
    if _zero:
        errors.append(_zero)
        return events, errors
    from .po_health import po_integrity_gate as _gate
    if _bad := _gate("usfoods", po, subject):   # lines != printed TOTALS: hold
        return events, errors + [_bad]

    if po.unmapped_items:
        errors.append(
            f"usfoods PO {po.po_number or '?'}: unmapped USF item #s "
            f"{sorted(set(po.unmapped_items))} — add them to "
            "usfoods_po_parser.USF_ITEM_TO_VARIETY"
        )
    if po.lines and not po.po_number:
        # Without a PO number the lines would be applied as a plain restock:
        # straight onto on-hand, no on_order row, no revision dedup, and
        # re-added on every re-scan of the email.
        errors.append(
            f"usfoods PO ({subject!r}): {len(po.lines)} line(s) but no PO "
            "number found in the PDF -- skipped. Check _PO_HEADER_RE against "
            "this layout."
        )
        return events, errors
    if po.lines and not po.warehouse:
        errors.append(
            f"usfoods PO {po.po_number or '?'}: ship-to DC "
            f"{po.ship_to_city or '<not found>'!r} did not resolve -- "
            f"{len(po.lines)} line(s) skipped. Add it to "
            "usfoods_po_parser.USF_DC_CITY_TO_WAREHOUSE or check the "
            "ship-to block regex."
        )

    for line in _sum_split_lines(po.lines):
        if not line.variety or not po.warehouse:
            continue
        events.append(EmailEvent(
            event_type="restock",
            item=SyncItem(
                quantity=line.quantity,
                distributor=distributor,
                variety=line.variety,
                warehouse=po.warehouse,
                unit=(line.unit or "cases").lower(),
                case_cost=line.net_cost,
                case_size=line.case_size,
                distributor_sku=line.usf_item_no,
            ),
            source_message_id=msg_id,
            source_subject=subject,
            po_number=po.po_number or "",
            po_revision=po.po_revision or "",
            po_order_date=_iso_from_usf_date(po.order_date),
            source_received_at=received_at or "",
            source_sender=sender or "",
        ))

    return events, errors


def _sum_split_lines(lines):
    """Collapse a PO document to ONE line per resolved variety.

    Cheney sometimes lists the same bagel on two lines of one PO (Ocala
    054511767347, 2026-09-28: Poppy 8 + 8, Everything 48 + 24, Cinnamon
    Raisin 8 + 24 ... 16 lines, 9 varieties, 224 cs). Downstream dedup in
    sync_inventory._apply_events keeps the MAX quantity per SKU, because by
    then two 8 cs Poppy events look exactly like the same line read from
    both mailboxes -- so that PO booked 152 cs. Here the line position still
    tells a split line from a duplicate, so sum first. Unresolved lines
    (no variety) are passed through untouched so the caller's error path
    still sees them.
    """
    merged = {}
    order = []
    out = []
    for line in lines:
        v = getattr(line, "variety", "") or ""
        if not v:
            out.append(line)
            continue
        if v in merged:
            merged[v].quantity = float(merged[v].quantity or 0) + float(line.quantity or 0)
            continue
        merged[v] = copy.copy(line)
        order.append(v)
    return out + [merged[v] for v in order]


def _cheney_po_to_events(pdf_bytes, distributor, msg_id, subject,
                         received_at="", sender="", filename=""):
    """Parse a Cheney Brothers PO PDF and convert each line to a restock
    EmailEvent.

    Returns (events, errors). One event is emitted per ``CheneyPOLine``
    with an ``event_type`` of ``"restock"``. The PO number is preserved
    exactly as printed on the PDF (leading zeros retained). Cheney POs
    don't expose a revision number, so ``po_revision`` is emitted as ``""``.
    Cheney's ``Mfg#`` column is the same H&H internal SKU code that US
    Foods uses, so variety resolution shares ``hh_mfg_codes``.
    """
    events = []
    errors = []
    try:
        po = _cheney_parse_po_pdf(pdf_bytes)
    except Exception as exc:  # noqa: BLE001
        _log_scan_exc(exc, "cheney PO PDF")
        errors.append(f"cheney PO PDF parse failed ({subject!r}) -- see server log")
        return events, errors

    _zero = _zero_line_po_error(po, pdf_bytes, subject, filename)
    if _zero:
        errors.append(_zero)
        return events, errors
    from .po_health import po_integrity_gate as _gate
    if _bad := _gate("cheney", po, subject):    # unreadable item rows: hold
        return events, errors + [_bad]

    if po.unmapped_items:
        errors.append(
            f"cheney PO {po.po_number or '?'}: unmapped Mfg# codes "
            f"{sorted(set(po.unmapped_items))} — add them to "
            "hh_mfg_codes.HH_MFG_CODE_TO_VARIETY"
        )
    for w in getattr(po, "warnings", None) or []:
        errors.append(f"cheney PO {po.po_number or '?'}: warning: {w}")
    if po.lines and not po.po_number:
        errors.append(
            f"cheney PO ({subject!r}): {len(po.lines)} line(s) but no PO "
            "number found in the PDF -- skipped. Check _PO_NUMBER_RE against "
            "this layout."
        )
        return events, errors
    if po.lines and not po.warehouse:
        errors.append(
            f"cheney PO {po.po_number or '?'}: ship-to DC "
            f"{po.ship_to_city or '<not found>'!r} did not resolve -- "
            f"{len(po.lines)} line(s) skipped. Add it to "
            "cheney_po_parser.CHENEY_DC_CITY_TO_WAREHOUSE or check the "
            "ship-to block regex."
        )

    for line in _sum_split_lines(po.lines):
        if not line.variety or not po.warehouse:
            continue
        events.append(EmailEvent(
            event_type="restock",
            item=SyncItem(
                quantity=line.quantity,
                distributor=distributor,
                variety=line.variety,
                warehouse=po.warehouse,
                unit=(line.quantity_um or "CS").lower(),
                case_cost=line.net_cost,
                case_size=line.case_size,
                distributor_sku=line.mfg_code,
            ),
            source_message_id=msg_id,
            source_subject=subject,
            po_number=po.po_number or "",
            po_revision="",
            po_order_date=_iso_from_cheney_date(po.order_date),
            source_received_at=received_at or "",
            source_sender=sender or "",
        ))

    return events, errors


def _cw_learned() -> dict:
    """CW item # -> variety learned from the POs on file. {} on any failure."""
    try:
        from inventory_tracker import load_chefs_warehouse_pos
        from .chefs_warehouse_po_parser import learned_items
        return learned_items(load_chefs_warehouse_pos())
    except Exception as exc:  # noqa: BLE001 -- learning is optional
        _log_scan_exc(exc, "chefs-warehouse learned items")
        return {}


def _chefs_warehouse_po_to_record(pdf_bytes, msg_id, subject):
    """Parse a Chefs Warehouse PO PDF into a serializable record.

    Returns (record_or_none, errors). The record is a plain dict (so it
    can ride alongside EmailEvent serializations through
    /api/email/ingest-events without dataclass-asdict in the caller).
    CW POs are NOT converted to EmailEvent objects because they do not
    feed the inventory tab -- see chefs_warehouse_po_parser for the full
    rationale.
    """
    errors = []
    try:
        dc_code = _cw_dc_code_from_subject(subject)
        po = _cw_parse_po_pdf(pdf_bytes, dc_code=dc_code, learned=_cw_learned())
    except Exception as exc:  # noqa: BLE001
        _log_scan_exc(exc, "chefs-warehouse PO PDF")
        errors.append(f"chefs-warehouse PO PDF parse failed ({subject!r}) -- see server log")
        return None, errors

    if not po.po_number:
        errors.append(
            f"chefs-warehouse PO ({subject!r}): no PO# found in PDF -- "
            "skipped."
        )
        return None, errors

    if po.unmapped_descriptions:
        errors.append(
            f"chefs-warehouse PO {po.po_number}: unmapped descriptions "
            f"{sorted(set(po.unmapped_descriptions))} -- add them to "
            "chefs_warehouse_po_parser.CW_DESCRIPTION_TO_VARIETY"
        )
    if po.ship_to_id and not po.warehouse:
        errors.append(
            f"chefs-warehouse PO {po.po_number}: unknown ship-to id "
            f"{po.ship_to_id!r} ({po.ship_to_city!r}) -- add it to "
            "chefs_warehouse_po_parser.CW_SHIP_TO_TO_WAREHOUSE"
        )

    total_cs = sum(l.quantity for l in po.lines
                   if (l.quantity_um or "").upper() == "CS")
    record = {
        "po_number":    po.po_number,
        "po_revision":  po.po_revision or "",
        "distributor":  "Chefs Warehouse",
        "warehouse":    po.warehouse or "",
        "dc_code":      po.dc_code or "",
        "subject_dc_code": po.subject_dc_code or "",
        "ship_to_id":   po.ship_to_id or "",
        "ship_to_name": po.ship_to_name or "",
        "ship_to_city": po.ship_to_city or "",
        "ship_to_state":po.ship_to_state or "",
        "ship_to_zip":  po.ship_to_zip or "",
        "order_date":   po.order_date or "",
        "delivery_date":po.delivery_date or "",
        "buyer_id":     po.buyer_id or "",
        "buyer_name":   po.buyer_name or "",
        "total_usd":    po.total_usd,
        "total_cs":     round(total_cs, 2),
        "lines": [
            {
                "line_no":     L.line_no,
                "vendor_item": L.vendor_item or "",
                "cw_item":     L.cw_item or "",
                "description": L.description or "",
                "variety":     L.variety or "",
                "sliced":      bool(L.sliced),
                "pack":        L.pack or "",
                "pack_um":     L.pack_um or "",
                "case_size":   L.case_size,
                "qty":         L.quantity,
                "unit":        (L.quantity_um or "cs").lower(),
                "unit_cost":   L.unit_cost,
                "ext_cost":    L.ext_cost,
            }
            for L in po.lines
        ],
        "source":            "Email Inbox",
        "source_subject":    subject[:200],
        "source_message_id": msg_id,
    }
    return record, errors


def _looks_like_inventory_worksheet(subject: str) -> bool:
    """Heuristic: does this subject look like a weekly inventory worksheet?

    Used only to decide whether to surface an "unknown rep" error for an
    .xlsx from a sender that isn't yet mapped -- so a new warehouse rep's
    first worksheet doesn't get silently dropped, while unrelated
    spreadsheets stay quiet.
    """
    s = (subject or "").lower()
    return "inventory" in s and ("usage" in s or "weekly" in s)


_SUBJECT_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4})")


def _count_date_from_subject(subject: str) -> str:
    """Extract the report's own count date from an inventory-report subject.

    US Foods reps title the weekly report with the count date, e.g.
    "Weekly Bagel Inventory & Usage Report - H&H Bagels - 6/29/26". That date
    -- not when the rep happened to email it -- is the true "as of" date, so a
    report sent a day late (subject 6/8, emailed 6/9) still records 6/8. The
    trailing date wins if several appear. Returns ISO "YYYY-MM-DD", or "" when
    the subject carries no date (Cheney sheets and reply threads then fall
    back to the send date upstream).
    """
    if not _looks_like_inventory_worksheet(subject):
        return ""
    last = None
    for last in _SUBJECT_DATE_RE.finditer(subject or ""):
        pass
    if not last:
        return ""
    mo, da, yr = (int(g) for g in last.groups())
    if yr < 100:
        yr += 2000
    try:
        return datetime(yr, mo, da).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _inventory_worksheet_to_events(xlsx_bytes, sender, msg_id, subject):
    """Parse a "Bagel Inventory and Weekly Usage" .xlsx into on_hand events.

    A warehouse rep emails a per-variety worksheet of current cases on hand
    (CS OH) and average weekly usage (WKLY USE). Each line becomes one
    ``on_hand`` EmailEvent whose SyncItem also carries ``weekly_usage`` so the
    apply path refreshes both the on-hand quantity and the usage reference.

    The warehouse is resolved from the sending rep's email address (the file
    never names it -- see bagel_inventory_worksheet.REP_EMAIL_TO_WAREHOUSE).

    Returns (events, errors). Unknown reps and unmapped MFG codes are surfaced
    as errors rather than silently dropped.
    """
    events = []
    errors = []
    distributor, warehouse = _worksheet_warehouse_for_sender(sender)
    if not warehouse:
        errors.append(
            f"inventory worksheet ({subject!r}): unknown rep {sender!r} -- add "
            "them to bagel_inventory_worksheet.REP_EMAIL_TO_WAREHOUSE"
        )
        return events, errors

    try:
        sheet = _parse_inventory_worksheet(
            xlsx_bytes, distributor=distributor, warehouse=warehouse,
        )
    except Exception as exc:  # noqa: BLE001
        _log_scan_exc(exc, "inventory worksheet")
        errors.append(f"inventory worksheet parse failed ({subject!r}) -- see server log")
        return events, errors

    if sheet.unmapped_codes:
        errors.append(
            f"inventory worksheet ({warehouse}): unmapped MFG codes "
            f"{sorted(set(sheet.unmapped_codes))} -- add them to "
            "hh_mfg_codes.HH_MFG_CODE_TO_VARIETY"
        )

    for w in getattr(sheet, "warnings", None) or []:
        errors.append(f"partial parse: inventory worksheet ({warehouse}): {w}")
    if getattr(sheet, "bad_cells", None):
        errors.append(
            f"inventory worksheet ({warehouse}): on-hand cell is not a number "
            f"for {'; '.join(sheet.bad_cells[:8])} -- row(s) skipped, the "
            "previous count stands for those SKUs"
        )

    for line in sheet.lines:
        if not line.variety:
            continue
        events.append(EmailEvent(
            event_type="on_hand",
            item=SyncItem(
                quantity=line.cases_on_hand,
                distributor=distributor,
                variety=line.variety,
                warehouse=warehouse,
                unit="cs",
                case_size=_WORKSHEET_CASE_SIZE,
                weekly_usage=line.weekly_usage,
                distributor_sku=line.usf_item_no or None,
            ),
            source_message_id=msg_id,
            source_subject=subject,
        ))

    return events, errors


def _usfoods_inventory_report_to_events(html, text, sender, msg_id, subject,
                                        xlsx=None):
    """Parse a "Weekly Bagel Inventory & Usage Report" pasted into the email
    body into on_hand events.

    The report is an HTML body table, a text/plain fallback, or a .xlsx
    attachment of current cases on hand plus a weekly usage figure. Each
    mapped row becomes one ``on_hand``
    EmailEvent whose SyncItem also carries ``weekly_usage`` (the nearest
    forecast week), so the apply path refreshes both the on-hand quantity and
    the usage reference -- identical semantics to the .xlsx worksheet path.

    The ``ON ORDER`` column is intentionally NOT emitted as a restock: the open
    PO is ingested separately from its own confirmation, and the report body
    excludes it from CURRENT ON HAND, so applying it here would double count.
    It rides along as ``reported_on_order`` for the read-only cross-check in
    integrations/ingest_health.

    The warehouse is resolved from the sending rep. This function self-detects
    a report (returns no events for unrelated mail) and only surfaces an
    "unknown rep" error when a report table is actually present, so a new DC
    rep's first report isn't silently dropped while ordinary mail stays quiet.

    Returns (events, errors).
    """
    events = []
    errors = []
    distributor, warehouse = _report_warehouse_for_sender(sender)
    if not warehouse:
        # someone standing in for an away rep (their auto-reply named them)
        from .rep_absence import cover_for
        from .rep_map import sender_address as _addr_of
        distributor, warehouse = cover_for(_addr_of(sender))
    report = None
    if xlsx is not None:
        report = _parse_report_xlsx(
            xlsx, distributor=distributor or "", warehouse=warehouse or "",
        )
    if report is None and (html or text):
        report = _parse_report_html(
            html or "", distributor=distributor or "", warehouse=warehouse or "",
        )
        if report is None:
            report = _parse_report_text(
                text or "", distributor=distributor or "", warehouse=warehouse or "",
            )
    if report is None:
        # A mapped rep's reply whose ONLY report table sits in the quoted
        # thread ("running late, will send tomorrow"): that is last week's
        # count, not a new one. Hold it and say so. Other senders (JD's own
        # replies quote the table too) stay quiet.
        if warehouse and xlsx is None and _quoted_only_report(html or "", text or ""):
            errors.append(
                f"{REPORT_HELD_PREFIX}{warehouse} ({subject!r}): the only "
                "inventory table is in the QUOTED thread below the reply -- "
                "not applied (it is the previous report riding on a reply)"
            )
        return events, errors  # not an inventory & usage report

    if not warehouse:
        # Only a table that lists OUR bagels, or mail that calls itself the
        # report, is a new rep's count. "Holiday Promo" (12/21/2026) was a
        # 194-item US Foods sale list with a "Current On Hand" column.
        if not any(ln.variety for ln in report.lines) \
                and not _looks_like_inventory_worksheet(subject):
            return events, errors
        errors.append(
            f"inventory & usage report ({subject!r}): unknown rep {sender!r} -- "
            "add them to usfoods_inventory_report.REPORT_SENDER_TO_WAREHOUSE"
        )
        return events, errors

    if report.unmapped_codes:
        errors.append(
            f"inventory & usage report ({warehouse}): unmapped MFG codes "
            f"{sorted(set(report.unmapped_codes))} -- add them to "
            "hh_mfg_codes.HH_MFG_CODE_TO_VARIETY"
        )

    for w in getattr(report, "warnings", None) or []:
        errors.append(f"partial parse: inventory & usage report ({warehouse}): {w}")
    if getattr(report, "bad_cells", None):
        errors.append(
            f"inventory & usage report ({warehouse}): on-hand cell is not a "
            f"number for {'; '.join(report.bad_cells[:8])} -- row(s) skipped, "
            "the previous count stands for those SKUs"
        )

    for line in report.lines:
        if not line.variety:
            continue
        events.append(EmailEvent(
            event_type="on_hand",
            item=SyncItem(
                quantity=line.cases_on_hand,
                distributor=distributor,
                variety=line.variety,
                warehouse=warehouse,
                unit="cs",
                case_size=_REPORT_CASE_SIZE,
                weekly_usage=line.weekly_usage,
                distributor_sku=line.usf_item_no or None,
            ),
            source_message_id=msg_id,
            source_subject=subject,
            reported_on_order=line.on_order,
        ))

    return events, errors


def _msg_date_iso(msg) -> str:
    """Best-effort ISO timestamp for when a message was sent (its Date header).

    Used as the "count as of" date for inventory reports: a rep sends the
    report when the count is taken, so the sent date is the closest uniform
    proxy for when the warehouse count was completed. Returns "" if the Date
    header is missing or unparseable.
    """
    raw = msg.get("Date") if hasattr(msg, "get") else None
    if not raw:
        return ""
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return ""
    if dt is None:
        return ""
    # count_date is compared as a STRING against other count dates
    # (sync_inventory on_hand branch). A sender's local offset
    # ("...T12:51:00-04:00") sorts before the same instant in UTC
    # ("...T16:51:00Z"), so normalise to the same form as
    # _received_at_from_message.
    from datetime import timezone as _tz
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz.utc)
    return dt.astimezone(_tz.utc).isoformat().replace("+00:00", "Z")


def _decode_subject(raw) -> str:
    """Decode an RFC 2047-encoded MIME Subject header to plain text.

    Outlook encodes the whole subject as an encoded-word (e.g.
    "=?utf-8?B?...?=") whenever it contains a non-ASCII character such as the
    em-dash in "Weekly Bagel Inventory & Usage Report — H&H Bagels - 6/29/26".
    The raw header (what msg.get returns under the compat32 parser) is then
    unreadable, which hid the report's count date from _count_date_from_subject
    and the worksheet heuristic. Decode + unfold so both see real text.
    """
    if not raw:
        return ""
    try:
        from email.header import decode_header, make_header
        return str(make_header(decode_header(str(raw)))).replace("\n", " ").replace("\r", " ")
    except Exception:  # noqa: BLE001 -- fall back to the raw header
        return str(raw)


def _is_internal_address(addr: str) -> bool:
    """True for an @hhbagels.com address (incl. the ms.hhbagels.com tenant)."""
    dom = (addr or "").rsplit("@", 1)[-1].lower() if "@" in (addr or "") else ""
    return dom == "hhbagels.com" or dom.endswith(".hhbagels.com")


def _guarded(errors: list, label: str, fn, *args, **kwargs):
    """Run one attachment/body parser; on an exception record an error for
    THAT part and return None, so the rest of the message still parses.

    A ragged or cp1252 .csv riding along with a weekly report used to raise
    out of parse_message_with_errors, losing every event in the email -- and
    the caller's except path skipped the unparsed queue, so nothing showed
    on /api/scan/health (review 2026-10-22). The full exception goes to the
    server log; the error text carries no exception detail (CodeQL
    py/stack-trace-exposure -- scan errors are returned to API callers).
    """
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        _log_scan_exc(exc, f"scan part {label}")
        errors.append(f"{label}: could not be read (see server log) -- "
                      "the rest of the message was parsed")
        return None


def _log_scan_exc(exc, ctx: str = "") -> None:
    """Full exception to the server log (stderr) only. Scan error STRINGS are
    returned to API callers and persisted on /api/scan/health, so they must
    never carry exception text (CodeQL py/stack-trace-exposure; same rule as
    core.errors._log_exc, duplicated so integrations/ stays importable
    stand-alone by the cron scripts)."""
    import sys as _sys
    import traceback as _tb
    print(f"[scan error {ctx}] {type(exc).__name__}: {exc}\n{_tb.format_exc()}",
          file=_sys.stderr)


# The MIME Date header is written by the SENDER. It dates every count
# (count_date) and orders two copies of a PO (source_received_at), so a wrong
# clock -- or a deliberate one -- could post-date a count past every later one
# or make a stale PO copy the newest. When the caller knows when the mailbox
# actually RECEIVED the message (Graph receivedDateTime), a Date outside this
# window around it is not believed.
DATE_HEADER_MAX_AHEAD = timedelta(hours=24)
DATE_HEADER_MAX_BEHIND = timedelta(days=7)


def _iso_utc(value: str):
    try:
        from datetime import timezone as _tz
        dt = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=_tz.utc) if dt.tzinfo is None else dt.astimezone(_tz.utc)


def _trusted_sent_time(date_iso: str, received_iso: str):
    """(iso to use, error or None). ``date_iso`` is the Date header normalised
    to UTC, ``received_iso`` the mailbox's own receive time (may be "")."""
    recv = _iso_utc(received_iso) if received_iso else None
    if recv is None:
        return date_iso, None
    recv_iso = recv.isoformat().replace("+00:00", "Z")
    sent = _iso_utc(date_iso) if date_iso else None
    if sent is None:
        return recv_iso, None          # no usable Date header: use receipt
    if sent - recv > DATE_HEADER_MAX_AHEAD or recv - sent > DATE_HEADER_MAX_BEHIND:
        return recv_iso, (
            f"Date header {date_iso} is implausible against the mailbox "
            f"receive time {recv_iso}; using the receive time.")
    return date_iso, None


def _message_identity(msg, message_id: Optional[str] = None) -> str:
    """MIME Message-ID, else the caller's (Graph internetMessageId), else a
    content hash (``<sha1-...@hash.local>``) -- never empty."""
    mid = str(msg.get("Message-ID", "") or "").strip()
    if mid:
        return mid
    mid = str(message_id or "").strip()
    if mid:
        return mid
    import hashlib
    try:
        raw = msg.as_bytes()
    except Exception:  # noqa: BLE001 -- odd charset: hash the string form
        raw = str(msg).encode("utf-8", errors="replace")
    return f"<sha1-{hashlib.sha1(raw).hexdigest()}@hash.local>"


def parse_message_with_errors(msg, sender_address: Optional[str] = None,
                              received_at: Optional[str] = None,
                              message_id: Optional[str] = None):
    """Extract events + CW POs from an email message, surfacing non-fatal issues.

    ``sender_address`` -- when the caller has Graph's ``from.emailAddress``
    (the server-side scan does), pass it: it is authoritative over the MIME
    From: header for every sender -> distributor / rep / warehouse decision.

    ``received_at`` -- Graph's ``receivedDateTime`` for the message, when the
    caller has it. The sender-written Date header is used for count dates and
    PO ordering only while it is plausible against this (_trusted_sent_time).

    ``message_id`` -- Graph's ``internetMessageId``, when the caller has it.
    Used when the MIME has no Message-ID header; with neither, a content hash
    stands in, so every event still carries a stable, per-message id (an empty
    one made unrelated messages collide in every msg-id dedup).

    Attachment precedence:
      1. Distributor PO PDF attachment routed by sender domain:
           - US Foods (usfoods.com)        -> per-line ``restock`` events
           - Cheney Brothers (cheneybrothers.com) -> per-line ``restock`` events
           - Chefs Warehouse (chefswarehouse.com) -> CW PO record (NOT
             an EmailEvent; written to data/chefs_warehouse_pos.json)
      2. Any .csv attachment -> event type inferred from filename.
      3. Structured text body (tag lines) -> fallback if no attachments
         produced events.

    Returns (events, errors, cw_pos). ``cw_pos`` is a list of CW PO
    dicts; empty for non-CW messages.
    """
    subject = _decode_subject(msg.get("Subject", ""))
    msg_id = _message_identity(msg, message_id)
    # Graph's from address, when the caller has it, is the sender of record:
    # the MIME header is attacker-shaped text (display names) -- see
    # rep_map.sender_address.
    from_hdr = (str(sender_address).strip() if sender_address
                else str(msg.get("From", "")))
    from .rep_map import sender_address as _real_address
    _mailbox_received = str(received_at or "").strip()
    sent_iso, _date_err = _trusted_sent_time(_msg_date_iso(msg), _mailbox_received)

    body = _text_body(msg)
    body_tags = {m.group(1).lower(): m.group(2).strip()
                 for m in _TAG_RE.finditer(body or "")}
    # The "# distributor:" body tag is an H&H-internal convenience (hand-keyed
    # test/backfill mail). From anyone else it let a body line re-route the
    # message's PDFs through a distributor PO parser, so honour it only from
    # @hhbagels.com.
    _tag_dist = (body_tags.get("distributor")
                 if _is_internal_address(_real_address(from_hdr)) else None)
    distributor = (_tag_dist
                   or _distributor_from_sender(from_hdr)
                   or "Unassigned")

    events = []
    errors = []
    cw_pos: list[dict] = []

    # 1) Distributor PO PDF attachments (real POs arrive as PDFs, not CSVs).
    # The Date header orders two copies of the same PO -- USF amends without
    # bumping the revision number (see integrations/po_revision).
    # Every part below runs through _guarded(): one unreadable attachment
    # records an error for itself and the rest of the message still parses.
    received_at, _ = _trusted_sent_time(_received_at_from_message(msg),
                                        _mailbox_received)
    for fname, payload in _attachments(msg):
        if not fname.lower().endswith(".pdf"):
            continue
        if distributor == "US Foods":
            got = _guarded(errors, f"PO PDF {fname!r}", _usfoods_po_to_events,
                           payload, distributor, msg_id, subject,
                           received_at=received_at, sender=from_hdr,
                           filename=fname)
            if got:
                events.extend(got[0])
                errors.extend(got[1])
        elif distributor == "Cheney Brothers":
            got = _guarded(errors, f"PO PDF {fname!r}", _cheney_po_to_events,
                           payload, distributor, msg_id, subject,
                           received_at=received_at, sender=from_hdr,
                           filename=fname)
            if got:
                events.extend(got[0])
                errors.extend(got[1])
        elif distributor == "Chefs Warehouse":
            got = _guarded(errors, f"PO PDF {fname!r}",
                           _chefs_warehouse_po_to_record, payload, msg_id, subject)
            if got:
                record, d_errs = got
                if record is not None:
                    # document identity, so an older copy can't replace a newer
                    record.setdefault("source_received_at", received_at or "")
                    record.setdefault("source_sender", from_hdr or "")
                    cw_pos.append(record)
                errors.extend(d_errs)
        else:
            continue

    # 1a) Cheney per-facility inventory & usage .xlsx (warehouse from the
    #     filename: H&HRVB../H&HOcala../H&HPuntaGorda..). Ross sends one sheet
    #     per FL facility; each mapped row -> on_hand event with weekly_usage.
    # The report branches (1a-1c) are gated on "no COUNT read yet", not on
    # "no events yet": a message carrying both a PO PDF and the weekly report
    # used to lose the report, because the PO's restock events came first.
    def _no_count_yet():
        return not any(e.event_type in ("on_hand", "usage_rate") for e in events)

    if _no_count_yet() and not cw_pos and distributor == "Cheney Brothers":
        from .cheney_inventory_report import parse_report_xlsx as _cheney_report_xlsx

        def _cheney_part(payload, fname):
            c_events, c_errs = _cheney_report_xlsx(payload, fname)
            built = [EmailEvent(
                event_type=d["event_type"],
                item=SyncItem(**d["item"]),
                source_message_id=msg_id,
                source_subject=subject,
                count_date=d.get("count_date", ""),
                # Keep the parser's provenance ("cheney-xlsx:<file>#N"):
                # this on-hand figure came out of the worksheet CELLS, which
                # outranks an OCR'd screenshot of the same workbook.
                parser_source=d.get("source_message_id", ""),
            ) for d in c_events]
            return built, c_errs

        for fname, payload in _attachments(msg):
            if not fname.lower().endswith(".xlsx"):
                continue
            got = _guarded(errors, f"xlsx {fname!r}", _cheney_part, payload, fname)
            if got:
                events.extend(got[0])
                errors.extend(got[1])

    # 1b) US Foods inventory & usage report .xlsx attachments (Manassas
    #     "Product Usage" / La Mirada "SM Inventory"). A DC rep attaches an
    #     .xlsx of current on hand + weekly usage; each mapped row -> on_hand
    #     event with weekly_usage. Self-detected by header, so it claims these
    #     reports BEFORE the older CS OH / WKLY USE worksheet branch below --
    #     whose subject heuristic would otherwise misfire on the shared
    #     "Weekly … Inventory & Usage Report" subject. Only USF senders /
    #     known report reps, only when nothing else produced events.
    report_xlsx_handled = False
    if _no_count_yet() and not cw_pos:
        for fname, payload in _attachments(msg):
            if not fname.lower().endswith(".xlsx"):
                continue
            if distributor != "US Foods" and not _report_warehouse_for_sender(from_hdr)[1]:
                continue
            got = _guarded(errors, f"xlsx {fname!r}",
                           _usfoods_inventory_report_to_events,
                           "", "", from_hdr, msg_id, subject, xlsx=payload)
            x_events, x_errs = got if got else ([], [])
            if x_events or x_errs:
                events.extend(x_events)
                errors.extend(x_errs)
                report_xlsx_handled = True
                break  # one report per message

    # 1b2) Inventory-worksheet .xlsx attachments (CS OH / WKLY USE layout from
    #      a warehouse rep). Distinct from the report .xlsx above; handled only
    #      if the report parser didn't claim the message. Warehouse keyed off
    #      the sender.
    if _no_count_yet() and not cw_pos and not report_xlsx_handled:
        for fname, payload in _attachments(msg):
            if not fname.lower().endswith(".xlsx"):
                continue
            _dist, _wh = _worksheet_warehouse_for_sender(from_hdr)
            if not (_wh or _looks_like_inventory_worksheet(subject)):
                continue  # not a worksheet rep and subject doesn't look like one
            got = _guarded(errors, f"xlsx {fname!r}", _inventory_worksheet_to_events,
                           payload, from_hdr, msg_id, subject)
            if got:
                events.extend(got[0])
                errors.extend(got[1])

    # 1c) Inventory & usage report pasted into the message body (no
    #     attachment). A US Foods DC rep emails an HTML table of current cases
    #     on hand plus a weekly usage forecast; each mapped row -> on_hand
    #     event with weekly_usage. Warehouse is keyed off the sending rep.
    #     Only runs when nothing else produced events, and self-detects a
    #     report so unrelated mail stays quiet.
    if _no_count_yet() and not cw_pos:
        got = _guarded(errors, "body report table",
                       lambda: _usfoods_inventory_report_to_events(
                           _html_body(msg), body, from_hdr, msg_id, subject))
        if got:
            events.extend(got[0])
            errors.extend(got[1])

    # 2) CSV attachments. Read from memory (no /tmp file) through the
    #    encoding- and ragged-row-tolerant reader; one bad CSV only costs itself.
    #    Steps 2 and 3 run only for an internal or known-distributor sender
    #    (see _sender_may_send_raw_events).
    _raw_ok = _sender_may_send_raw_events(from_hdr)
    for fname, payload in _attachments(msg):
        if not fname.lower().endswith(".csv"):
            continue
        if not _raw_ok:
            errors.append(
                f"csv {fname!r} ({subject[:80]!r}): ignored -- sender "
                f"{_real_address(from_hdr) or '?'} is not internal or a "
                "known distributor/rep")
            continue
        event_type = _infer_event_type_from_filename(fname)
        items = _guarded(errors, f"csv {fname!r}",
                         lambda b: list(read_csv_bytes(b, distributor=distributor)),
                         payload)
        for sync_item in items or []:
            events.append(EmailEvent(
                event_type=event_type,
                item=sync_item,
                source_message_id=msg_id,
                source_subject=subject,
            ))

    # 3) Structured body (only if no attachment produced events or CW POs)
    if body and not events and not cw_pos and _raw_ok:
        got = _guarded(errors, "body tag lines", _parse_body_items,
                       body, distributor, "on_hand")
        event_type, _, items = got if got else ("on_hand", "", [])
        for it in items:
            events.append(EmailEvent(
                event_type=event_type,
                item=it,
                source_message_id=msg_id,
                source_subject=subject,
            ))

    # Stamp the count "as of" date (the report email's sent date) onto on-hand
    # and usage-rate events so the apply path records last_count_at /
    # last_usage_report_at as the true count date, not the scan/ingest time.
    # Prefer the count date the rep put in the report subject (US Foods titles
    # each report with it, e.g. "... - 6/29/26"); fall back to the email's sent
    # date only when the subject has none. This keeps a late-sent report dated
    # to its count day, not its delivery day.
    _count_iso = _count_date_from_subject(subject) or sent_iso
    # Reps post new weeks on a standing thread, so a subject date can be a
    # week (or a month) older than the table in the body. Honour the subject
    # date only when the email was sent within a few days of it; otherwise
    # the send date is the count date (JD's rule for undated subjects).
    if _count_iso and sent_iso and _count_iso != sent_iso:
        try:
            _gap = (datetime.fromisoformat(sent_iso[:10])
                    - datetime.fromisoformat(_count_iso[:10])).days
        except ValueError:
            _gap = 0
        if _gap > 5 or _gap < -1:
            errors.append(
                f"count date {_count_iso[:10]} from the subject is {_gap} day(s) "
                f"from the send date {sent_iso[:10]}; using the send date."
            )
            _count_iso = sent_iso
    if _count_iso:
        for _e in events:
            if _e.event_type in ("on_hand", "usage_rate") and not _e.count_date:
                _e.count_date = _count_iso
    # And the email's received time on every count that lacks one: the apply
    # path dates an otherwise undated count by it (sync_inventory.
    # _with_count_date_fallback) and refuses a count with neither.
    _rcv_stamp = _mailbox_received or sent_iso
    if _rcv_stamp:
        for _e in events:
            if (_e.event_type in ("on_hand", "usage_rate")
                    and not _e.source_received_at):
                _e.source_received_at = _rcv_stamp

    # Only worth saying when the message actually produced something dated.
    if _date_err and (events or cw_pos):
        errors.append(f"{subject[:80]!r}: {_date_err}")

    return events, errors, cw_pos


def parse_message(msg):
    """Thin wrapper over parse_message_with_errors that discards diagnostics.

    Returns events only -- callers that need CW POs should use
    ``parse_message_with_errors`` directly.
    """
    events, _, _ = parse_message_with_errors(msg)
    return events


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class EmailInboxClient:
    """Scans a mailbox (MS 365 -> IMAP -> local dumps) for inventory events."""

    name = "Email Inbox"

    def _has_ms365_credentials(self):
        return bool(
            os.environ.get("MS365_TENANT_ID")
            and os.environ.get("MS365_CLIENT_ID")
            and os.environ.get("MS365_CLIENT_SECRET")
            and os.environ.get("MS365_USER")
        )

    def _has_imap_credentials(self):
        return bool(
            os.environ.get("EMAIL_IMAP_HOST")
            and os.environ.get("EMAIL_IMAP_USER")
            and os.environ.get("EMAIL_IMAP_PASSWORD")
        )

    def dumps_path(self):
        return Path(__file__).parent / "email_dumps"

    def source(self):
        if self._has_ms365_credentials():
            return "ms365"
        if self._has_imap_credentials():
            return "imap"
        if self.dumps_path().exists() and any(self.dumps_path().glob("*.eml")):
            return "dumps"
        return "unconfigured"

    def scan(self, max_messages=300, filter_override=None):
        src = self.source()
        result = ScanResult(source=src)
        if src == "ms365":
            self._scan_ms365(result, max_messages, filter_override=filter_override)
        elif src == "imap":
            self._scan_imap(result, max_messages)
        elif src == "dumps":
            self._scan_dumps(result, max_messages)
        else:
            raise NotConfiguredError(
                "Email scan is not configured. Set Microsoft 365 credentials "
                "(MS365_TENANT_ID, MS365_CLIENT_ID, MS365_CLIENT_SECRET, "
                "MS365_USER) for OAuth via Microsoft Graph, or fall back to "
                "IMAP (EMAIL_IMAP_HOST / EMAIL_IMAP_USER / "
                "EMAIL_IMAP_PASSWORD), or drop sample .eml files in "
                f"{self.dumps_path()}. See "
                "integrations/examples/email_dump.example.eml for the body "
                "format and .env.example for the full set of env vars."
            )
        result.errors = drop_superseded_partials(result.errors, result.events)
        return result

    def _ms365_token(self):
        tenant = os.environ["MS365_TENANT_ID"]
        body = urllib.parse.urlencode({
            "client_id": os.environ["MS365_CLIENT_ID"],
            "client_secret": os.environ["MS365_CLIENT_SECRET"],
            "scope": os.environ.get("MS365_SCOPE", GRAPH_DEFAULT_SCOPE),
            "grant_type": "client_credentials",
        }).encode()
        token_url = GRAPH_TOKEN_URL_FMT.format(tenant=urllib.parse.quote(tenant))
        req = urllib.request.Request(
            token_url,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise _graph_error("POST", token_url, exc) from exc
        token = payload.get("access_token")
        if not token:
            raise NotConfiguredError(
                f"Microsoft 365 token request failed: {payload!r}. Verify the "
                "app registration has Mail.Read (Application) permission with "
                "admin consent granted."
            )
        return token

    def _graph_get(self, url, token, accept="application/json"):
        """GET a Graph URL, retrying a throttle or a transient failure.

        Up to _GRAPH_GET_RETRIES retries on 429 / 5xx / a network error or
        timeout, waiting Retry-After when Graph sends it (capped) and 1-2-4 s
        otherwise. One 503 on a message download used to cost that message
        for the whole scan -- and with nothing queued, for good if it was at
        the edge of the window. Retrying is bounded per client by
        _GRAPH_RETRY_BUDGET_S so a Graph outage cannot run the scan past the
        gunicorn worker timeout: once the budget is spent, calls fail fast.
        """
        import time as _time
        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {token}", "Accept": accept},
                method="GET",
            )
            started = _time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return resp.read(), resp.headers
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or 500 <= exc.code < 600
                delay = _retry_after_seconds(exc.headers) if retryable else None
                err = _graph_error("GET", url, exc)
                cause = exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                retryable, delay = True, None
                err = RuntimeError(
                    f"Microsoft Graph GET {url.split('?', 1)[0]} failed "
                    f"({type(exc).__name__})")
                cause = exc
            spent = getattr(self, "_retry_spent_s", 0.0) + (_time.monotonic() - started)
            if delay is None:
                delay = float(2 ** (attempt - 1))
            if (not retryable or attempt > _GRAPH_GET_RETRIES
                    or spent + delay > _GRAPH_RETRY_BUDGET_S):
                self._retry_spent_s = spent
                raise err from cause
            self._retry_spent_s = spent + delay
            _sleep(delay)

    def _graph_patch(self, url, token, body):
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="PATCH",
        )
        try:
            with urllib.request.urlopen(req, timeout=30):
                pass
        except urllib.error.HTTPError as exc:
            raise _graph_error("PATCH", url, exc) from exc

    def _scan_ms365(self, result, max_messages, filter_override=None):
        token = self._ms365_token()
        # MS365_USER may be a single UPN or a comma-separated list. Each
        # mailbox is scanned up to max_messages independently so we don't
        # have to decide a priori how to split a shared budget. All share
        # the same tenant / app / token, so one Mail.Read admin-consent
        # covers every mailbox in the list.
        users_raw = os.environ.get("MS365_USER", "")
        users = [u.strip() for u in users_raw.split(",") if u.strip()]
        if not users:
            raise NotConfiguredError(
                "MS365_USER is empty. Set it to a mailbox UPN, or a comma-"
                "separated list of UPNs to scan multiple mailboxes."
            )
        # Default: every folder except Sent Items / Drafts / Deleted Items /
        # Junk / Outbox (folder=None) -- an Outlook rule or a drag into a
        # subfolder used to hide a report or PO from the scan for good.
        # MS365_FOLDER set to anything but "Inbox" is an explicit override and
        # scans that one folder, as before; MS365_SCAN_ALL_FOLDERS=off
        # restores Inbox-only.
        folder = (None if _scan_all_folders_enabled()
                  else (os.environ.get("MS365_FOLDER", "Inbox") or "Inbox").strip())
        mark_read = os.environ.get("MS365_MARK_READ") == "1"
        # Default: no $filter at all, so both read and unread messages are
        # returned (bounded by max_messages and $orderby desc). Set
        # MS365_FILTER to narrow it, e.g. "receivedDateTime ge 2026-01-01T00:00:00Z".
        # filter_override (passed by an API caller) wins when set; this lets
        # /api/email/scan accept a one-shot lookback_days without mutating
        # the env var on the running gunicorn worker.
        filt = (filter_override or os.environ.get("MS365_FILTER", "") or "").strip()

        for upn in users:
            try:
                self._scan_ms365_mailbox(
                    result, token, upn, folder, filt, mark_read, max_messages,
                )
            except Exception as exc:  # noqa: BLE001
                # Keep going so a permission problem on one shared mailbox
                # doesn't kill the scan of the others.
                _log_scan_exc(exc, f"ms365 mailbox {upn}")
                result.errors.append(f"{MAILBOX_FAILURE_PREFIX}ms365 {upn} -- "
                                     "see server log")

    def _excluded_folder_ids(self, user, token):
        """(excluded ids, junk ids) for one mailbox, resolved from Graph's
        well-known folder names, including their subfolders.

        Sent Items, Drafts and Deleted Items MUST resolve -- scanning our own
        sent mail would apply JD's outgoing CSVs -- so a failure there raises
        and the caller falls back to Inbox-only. Junk and Outbox are optional.
        Junk is excluded on purpose: it is where spoofed "from a rep" mail
        lands; a known sender's message found there is flagged, not applied.
        """
        def _one(name):
            raw, _ = self._graph_get(
                f"{GRAPH_BASE}/users/{user}/mailFolders/{name}"
                "?$select=id,childFolderCount", token)
            return json.loads(raw.decode("utf-8"))

        def _children(fid, depth=0):
            out = set()
            if depth >= 3:
                return out
            raw, _ = self._graph_get(
                f"{GRAPH_BASE}/users/{user}/mailFolders/{urllib.parse.quote(fid)}"
                "/childFolders?$select=id,childFolderCount&$top=200", token)
            for c in json.loads(raw.decode("utf-8")).get("value", []):
                if c.get("id"):
                    out.add(c["id"])
                    if int(c.get("childFolderCount") or 0) > 0:
                        out |= _children(c["id"], depth + 1)
            return out

        excluded, junk = set(), set()
        for name in _EXCLUDED_WELL_KNOWN_FOLDERS:
            required = name in _REQUIRED_EXCLUDED_FOLDERS
            try:
                f = _one(name)
                ids = {f["id"]}
                if int(f.get("childFolderCount") or 0) > 0:
                    ids |= _children(f["id"])
            except Exception:  # noqa: BLE001
                if required:
                    raise
                continue
            excluded |= ids
            if name == "junkemail":
                junk |= ids
        return excluded, junk

    def _scan_ms365_mailbox(self, result, token, upn, folder, filt, mark_read,
                            max_messages):
        user = urllib.parse.quote(upn)
        top = min(max_messages, 50)
        excluded_ids, junk_ids = set(), set()
        if folder is None:
            try:
                excluded_ids, junk_ids = self._excluded_folder_ids(user, token)
            except Exception as exc:  # noqa: BLE001
                _log_scan_exc(exc, f"ms365 folder ids {upn}")
                result.errors.append(folders_error(upn))
                folder = "Inbox"
            else:
                _k = scan_error_issue_key(folders_error(upn))
                if _k:
                    result.resolved_keys.append(_k)
        if folder is not None:
            # MS365_FOLDER may be a display name ("Distributors"): Graph only
            # takes well-known names and ids in the path. A lookup failure
            # propagates -> mailbox failure for this UPN, not a silent 404.
            folder = urllib.parse.quote(resolve_mail_folder(
                folder, upn,
                lambda url: json.loads(self._graph_get(url, token)[0].decode("utf-8"))),
                safe="")
        q = {
            "$top": str(top),
            "$select": ("id,internetMessageId,parentFolderId,subject,from,"
                        "toRecipients,ccRecipients,receivedDateTime,isRead,"
                        "hasAttachments,bodyPreview"),
            "$orderby": "receivedDateTime desc",
        }
        if filt:
            q["$filter"] = filt
            # Graph errors as InefficientFilter when hasAttachments is in
            # the filter alongside $orderby on receivedDateTime. Drop the
            # sort — pages still come back, just not strictly date-ordered.
            if "hasAttachments" in filt:
                q.pop("$orderby", None)
        # NB: never put `hasAttachments eq true` in this $filter -- Graph
        # answers 504 on it for these mailboxes.
        if folder is None:
            list_url = (f"{GRAPH_BASE}/users/{user}/messages"
                        f"?{urllib.parse.urlencode(q)}")
        else:
            list_url = (f"{GRAPH_BASE}/users/{user}/mailFolders/{folder}/messages"
                        f"?{urllib.parse.urlencode(q)}")

        fetched = 0
        pages = 0
        # Page ceiling so a date-only lookback over a high-volume mailbox can't
        # walk unbounded metadata pages (80 * $top<=50 ~= 4000 messages
        # screened per mailbox, well beyond any real lookback window).
        cut_mid_page = False
        while list_url and fetched < max_messages and pages < _MAX_LIST_PAGES:
            pages += 1
            raw, _ = self._graph_get(list_url, token)
            page = json.loads(raw.decode("utf-8"))
            messages = page.get("value", [])
            for _i, m in enumerate(messages):
                if fetched >= max_messages:
                    # Budget spent with listed messages left on this page.
                    cut_mid_page = any(
                        not filt or _msg_event_candidate(x) for x in messages[_i:]
                        if not (excluded_ids
                                and x.get("parentFolderId") in excluded_ids))
                    break
                mid = m.get("id")
                if not mid:
                    continue
                if excluded_ids and m.get("parentFolderId") in excluded_ids:
                    if m.get("parentFolderId") in junk_ids:
                        self._flag_junk(result, m, upn)
                    continue
                result.messages_seen += 1
                # Pre-qualify each listed message by sender/recipient before
                # downloading its MIME, on ANY bounded lookback (filt set) --
                # not only attachment-only sweeps. We qualify if the sender or
                # any To/Cc recipient maps to a known distributor domain or a
                # mapped inventory-report / worksheet rep (see
                # _msg_event_candidate). This keeps the gunicorn budget bounded
                # to mail that can actually produce events, while letting the
                # listing include body-pasted reports a `hasAttachments` filter
                # would have hidden server-side (e.g. the US Foods Zebulon
                # weekly inventory report -- its only attachment is an inline
                # signature image).
                #
                # Crucially: rejected messages `continue` BEFORE incrementing
                # `fetched`, so max_messages bounds the count of QUALIFIED
                # (MIME-fetched) messages, not pages scanned -- a wide lookback
                # can page deep through Graph without ballooning the budget.
                _note_rep_absence(m)
                if filt and not _msg_event_candidate(m):
                    continue
                fetched += 1
                mime_url = f"{GRAPH_BASE}/users/{user}/messages/{mid}/$value"
                # Graph's from address is the sender of record for every
                # rep/distributor decision -- never the MIME display name.
                _graph_from = (((m.get("from") or {}).get("emailAddress") or {})
                               .get("address") or "")
                try:
                    mime_bytes, _ = self._graph_get(mime_url, token, accept="text/plain")
                except Exception as exc:  # noqa: BLE001
                    # Retries are spent. Not a parser gap -- but the message
                    # was NOT read, so queue it: if it never downloads, it
                    # must not simply age out of the window unseen.
                    _log_scan_exc(exc, f"ms365 fetch {upn}")
                    _fid = m.get("internetMessageId") or mid
                    _fsubj = m.get("subject") or ""
                    result.errors.append(
                        fetch_failed_error(upn, _fsubj, _graph_from))
                    result.unparsed.append({
                        "kind": "fetch", "reason": "fetch failed", "id": _fid,
                        "mailbox": upn, "sender": _graph_from,
                        "subject": _fsubj, "filenames": [],
                        "received": m.get("receivedDateTime") or "", "sent": "",
                    })
                    result.issues.append({
                        "key": f"fetch-failed:{_fid}",
                        "message": (f"{_fsubj[:120]!r} from {_graph_from or '?'} "
                                    f"({upn}) could not be downloaded from "
                                    "Microsoft Graph after retries -- it has "
                                    "not been read"),
                        "severity": "error",
                    })
                    continue
                # Downloaded: any earlier "could not be downloaded" alert for
                # this very message is resolved, whatever this scan's window.
                _okid = m.get("internetMessageId") or mid
                result.fetched_ids.append(_okid)
                result.resolved_keys.append(f"fetch-failed:{_okid}")
                _k = scan_error_issue_key(fetch_failed_error(
                    upn, m.get("subject") or "", _graph_from))
                if _k:
                    result.resolved_keys.append(_k)
                try:
                    msg = email.message_from_bytes(mime_bytes)
                    events, errs, cw_pos = parse_message_with_errors(
                        msg, sender_address=_graph_from or None,
                        received_at=m.get("receivedDateTime") or None,
                        message_id=m.get("internetMessageId") or None)
                except Exception as exc:  # noqa: BLE001
                    _log_scan_exc(exc, f"ms365 message {upn}")
                    result.errors.append(
                        f"ms365 parse failed for {upn}:{m.get('subject', mid)!r} -- "
                        "see server log"
                    )
                    continue
                result.errors.extend(errs)
                if events or cw_pos:
                    result.messages_parsed += 1
                    result.events.extend(events)
                    result.cw_pos.extend(cw_pos)
                    if mark_read and not m.get("isRead"):
                        try:
                            self._graph_patch(
                                f"{GRAPH_BASE}/users/{user}/messages/{mid}",
                                token,
                                {"isRead": True},
                            )
                        except Exception as exc:  # noqa: BLE001
                            _log_scan_exc(exc, "ms365 mark-read")
                            result.errors.append(
                                f"ms365 mark-read failed for {upn}:{mid} -- see server log"
                            )
                else:
                    # Recognized distributor/rep SENDER but nothing parsed --
                    # a likely format change or parser gap. Record it so the
                    # silent miss shows up on /api/scan/health instead of just
                    # being a number that never appeared.
                    _snd = (((m.get("from") or {}).get("emailAddress") or {})
                            .get("address") or "")
                    _subj = m.get("subject") or ""
                    _known = (_distributor_from_sender(_snd)
                              or _report_warehouse_for_sender(_snd)[1]
                              or _worksheet_warehouse_for_sender(_snd)[1])
                    try:
                        _fnames = [f for f, _p in _attachments(msg)]
                        _queue = bool(_known
                                      and _is_report_shaped(_snd, _subj, _fnames)
                                      and _carries_report_payload(msg, _subj))
                    except Exception as exc:  # noqa: BLE001
                        # An odd charset / MIME part must not take the whole
                        # mailbox loop down (that is now a mailbox failure);
                        # a known sender's unreadable mail is queued instead.
                        _log_scan_exc(exc, "unparsed check")
                        _fnames, _queue = [], bool(_known)
                    # A purchase order that was dropped WHOLE (zero lines, no
                    # PO number, unknown ship-to, unreadable PDF): distributor
                    # sender + a .pdf + no events. The report gate above keeps
                    # PO mail out of the queue on purpose, so admit it here.
                    _po_errs = [e for e in errs if is_po_failure(e)]
                    _po_dropped = bool(
                        _po_errs and _distributor_from_sender(_snd)
                        and any((f or "").lower().endswith(".pdf")
                                for f in _fnames))
                    _ukey = m.get("internetMessageId") or mid
                    _held = [e for e in errs if is_report_held(e)]
                    if _held:
                        _queue = True
                        _hwh = (_report_warehouse_for_sender(_snd)[1]
                                or _worksheet_warehouse_for_sender(_snd)[1] or "?")
                        result.issues.append({
                            "key": f"report-held:{_hwh}:{_ukey}",
                            "message": f"{_held[0]} -- from {_snd} ({upn})",
                            "severity": "warn",
                        })
                    if _po_dropped:
                        result.issues.append({
                            "key": f"po-parse:{_ukey}",
                            "message": (f"{_subj[:120]!r} from {_snd} "
                                        f"({upn}): {_po_errs[0]}"),
                            "severity": "error",
                        })
                    if _queue or _po_dropped:
                        result.unparsed.append({
                            "kind": "po" if (_po_dropped and not _queue) else "report",
                            "reason": (_po_errs[0][:200] if _po_dropped
                                       else _held[0][:200] if _held
                                       else "no events parsed"),
                            "id": _ukey,
                            "mailbox": upn,
                            "sender": _snd,
                            "subject": m.get("subject") or "",
                            # The attachment names that made it report-shaped:
                            # prune_unparsed_reports re-judges with them, or a
                            # report recognized only by its filename was
                            # pruned in the very scan that queued it.
                            "filenames": _fnames,
                            "received": m.get("receivedDateTime") or "",
                            # Date header, normalised like a count_date: a
                            # manual ingest of this message is stamped with it,
                            # which is what lets the entry self-heal.
                            "sent": _msg_date_iso(msg),
                        })
            list_url = page.get("@odata.nextLink")

        # The loop stopped with more of the window unread: the message budget
        # ran out, or the page cap did. Older mail in the lookback was NOT
        # looked at -- say so instead of reporting a clean scan. (Only for a
        # bounded window; an unfiltered scan is "the newest N" by design.)
        if filt and (list_url or cut_mid_page):
            why = (f"the {max_messages}-message budget" if fetched >= max_messages
                   else f"the {_MAX_LIST_PAGES}-page listing cap")
            result.truncated.append(upn)
            result.errors.append(
                f"scan truncated: {upn} stopped at {why} with older mail in "
                "the window unread -- raise max_messages or shorten "
                "lookback_days")

    @staticmethod
    def _flag_junk(result, m, upn):
        """A known distributor / rep sender's message sitting in Junk Email:
        not applied (Junk is where spoofed mail goes), but a person should
        look -- it may be this week's report."""
        snd = (((m.get("from") or {}).get("emailAddress") or {}).get("address") or "")
        if not _sender_is_known_source(snd):
            return
        key = m.get("internetMessageId") or m.get("id")
        text = (f"mail from {snd} ({(m.get('subject') or '')[:80]!r}, received "
                f"{m.get('receivedDateTime') or '?'}) is in the Junk Email "
                f"folder of {upn} -- NOT scanned. Move it to the Inbox if it "
                "is genuine.")
        result.errors.append(text)
        result.issues.append({"key": f"junk-mail:{key}", "message": text,
                              "severity": "warn"})

    def _scan_imap(self, result, max_messages):
        host = os.environ["EMAIL_IMAP_HOST"]
        port = int(os.environ.get("EMAIL_IMAP_PORT", "993"))
        user = os.environ["EMAIL_IMAP_USER"]
        pw = os.environ["EMAIL_IMAP_PASSWORD"]
        folder = os.environ.get("EMAIL_IMAP_FOLDER", "INBOX")
        mark_read = os.environ.get("EMAIL_IMAP_MARK_READ") == "1"
        search = os.environ.get("EMAIL_IMAP_SEARCH")
        if not search:
            since = (datetime.utcnow() - timedelta(days=7)).strftime("%d-%b-%Y")
            search = f"(UNSEEN SINCE {since})"

        ctx = ssl.create_default_context()
        with imaplib.IMAP4_SSL(host, port, ssl_context=ctx) as imap:
            imap.login(user, pw)
            imap.select(folder)
            typ, data = imap.search(None, search)
            if typ != "OK":
                result.errors.append(f"{MAILBOX_FAILURE_PREFIX}IMAP search failed: {data!r}")
                return
            ids = (data[0] or b"").split()[:max_messages]
            result.messages_seen = len(ids)
            for msg_id in ids:
                # BODY.PEEK[] leaves \Seen alone: RFC822 marked every fetched
                # message read, and only un-marked the ones that parsed -- so a
                # report that failed to parse vanished from "(UNSEEN ...)" for
                # good after one scan.
                # INTERNALDATE is the server's receive time: the count date
                # of last resort for a report whose Date header is missing.
                typ, msg_data = imap.fetch(msg_id, "(INTERNALDATE BODY.PEEK[])")
                if typ != "OK" or not msg_data or not msg_data[0] \
                        or not isinstance(msg_data[0], tuple):
                    result.errors.append(f"IMAP fetch failed for {msg_id!r}")
                    continue
                raw = msg_data[0][1]
                try:
                    msg = email.message_from_bytes(raw)
                    events, errs, cw_pos = parse_message_with_errors(
                        msg, received_at=_imap_internaldate(msg_data[0][0]) or None)
                except Exception as exc:  # noqa: BLE001
                    _log_scan_exc(exc, "imap parse")
                    result.errors.append(f"parse failed for {msg_id!r} -- see server log")
                    continue
                result.errors.extend(errs)
                if events or cw_pos:
                    result.messages_parsed += 1
                    result.events.extend(events)
                    result.cw_pos.extend(cw_pos)
                    if mark_read:
                        try:
                            imap.store(msg_id, "+FLAGS", "\\Seen")
                        except Exception as exc:  # noqa: BLE001
                            _log_scan_exc(exc, "imap mark-read")
                            result.errors.append(
                                f"IMAP mark-read failed for {msg_id!r}")
                else:
                    self._queue_unparsed(result, msg, errs, "imap:" + user)

    @staticmethod
    def _queue_unparsed(result, msg, errs, mailbox):
        """The ms365 unparsed-queue rule for a MIME-only path (IMAP): a known
        distributor / rep sender's report-shaped mail, or a distributor PDF
        whose PO was dropped whole, that produced no events."""
        from .rep_map import sender_address as _real
        subj = _decode_subject(msg.get("Subject", ""))
        snd = _real(str(msg.get("From", "")))
        known = (_distributor_from_sender(snd)
                 or _report_warehouse_for_sender(snd)[1]
                 or _worksheet_warehouse_for_sender(snd)[1])
        if not known:
            return
        try:
            fnames = [f for f, _p in _attachments(msg)]
            queue = bool(_is_report_shaped(snd, subj, fnames)
                         and _carries_report_payload(msg, subj))
        except Exception as exc:  # noqa: BLE001
            _log_scan_exc(exc, "unparsed check")
            fnames, queue = [], True
        po_errs = [e for e in errs if is_po_failure(e)]
        po_dropped = bool(po_errs and _distributor_from_sender(snd)
                          and any((f or "").lower().endswith(".pdf")
                                  for f in fnames))
        held = [e for e in errs if is_report_held(e)]
        if held:
            queue = True
        if not (queue or po_dropped):
            return
        result.unparsed.append({
            "kind": "po" if (po_dropped and not queue) else "report",
            "reason": (po_errs[0][:200] if po_dropped
                       else held[0][:200] if held else "no events parsed"),
            "id": _message_identity(msg),
            "mailbox": mailbox,
            "sender": snd,
            "subject": subj,
            "filenames": fnames,
            "received": _received_at_from_message(msg) or "",
            "sent": _msg_date_iso(msg),
        })

    def _scan_dumps(self, result, max_messages):
        paths = sorted(self.dumps_path().glob("*.eml"))[:max_messages]
        result.messages_seen = len(paths)
        for path in paths:
            try:
                with open(path, "rb") as f:
                    msg = email.message_from_bytes(f.read())
                events, errs, cw_pos = parse_message_with_errors(msg)
            except Exception as exc:  # noqa: BLE001
                _log_scan_exc(exc, "dump parse")
                result.errors.append(f"{path.name}: parse failed -- see server log")
                continue
            result.errors.extend(errs)
            if events or cw_pos:
                result.messages_parsed += 1
                result.events.extend(events)
                result.cw_pos.extend(cw_pos)


__all__ = [
    "EmailInboxClient",
    "EmailEvent",
    "ScanResult",
    "parse_message",
    "parse_message_with_errors",
    "_chefs_warehouse_po_to_record",
    "_usfoods_po_to_events",
    "_cheney_po_to_events",
    "_inventory_worksheet_to_events",
    "_usfoods_inventory_report_to_events",
]
        
