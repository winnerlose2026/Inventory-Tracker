"""PO delivery tracking with Lineage: scheduled ETA -> changes -> confirmed arrival.

H&H's outbound loads go through Lineage (3PL). Isaiah opens one email thread
per batch -- subject "Quote and Schedule - N Orders" -- listing each PO in a
block (Quantity / Pick-up / Weight / Address / Receiving Hours / PO # /
Invoice #). Lineage (Belinda Morris, Rojean Wilt, Dylan Arnold, the
LTransSolutionsEast inbox) answers on that thread in free text: "the driver
will arrive at 1000AM/18th for pickup and delivery is set for 0800AM/20th",
"Appointment: 10/19/2026 8:00 AM ... PO # 393072B2", "will not deliver on 7/07
... re-requested for 7/10", "Yes, this shows delivered 10/07".

This module is the deterministic half (the free text is read by the Lineage
follow-up scheduled task, which posts structured events here; since 10/15 the
task runs in the cloud with a limited DELIVERY_API_TOKEN and the SERVER writes
and sends the follow-up emails, so no laptop is involved):

  * a per-PO tracking record (data/po_delivery.json) with a small state
    machine -- requested -> scheduled (appointment, may be re-scheduled) ->
    delivered -- and the evidence (sender, send time, verbatim quote) for
    every change;
  * the plausibility rules an event must pass before it can move a date;
  * when a follow-up is due (no appointment yet / appointment passed with no
    delivery confirmation);
  * parsing the PO blocks out of H&H's own request email;
  * checking an event's quote against the message the mailbox really holds,
    and composing the follow-up (fixed recipients and wording).

ARRIVAL IS CONFIRMATION-DRIVEN (JD, 2026-10-15): while a PO is tracked here
and not yet confirmed delivered, the inventory rollover HOLDS it in Pending
POs even after its appointment passes; it lands in on-hand only when Lineage
(or the receiving DC) confirms delivery, dated to the actual delivery time.
Only an operator marking the PO Arrived (with a date) on the Pending tab
overrides the hold (arrival_confirmed); an expected arrival date typed there
is an estimate and the PO stays held until Lineage / the DC confirms.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

CARRIER = "Lineage"

HOLD_STATUSES = ("requested", "scheduled")
EVENTS = ("requested", "scheduled", "rescheduled", "picked_up", "delivered", "released",
          "pickup_scheduled")

# Senders whose word can move a date. H&H's own staff only open requests.
CARRIER_DOMAINS = ("onelineage.com", "lineagelogistics.com")
RECEIVER_DOMAINS = ("usfoods.com", "cheneybrothers.com", "chefswarehouse.com")
HH_DOMAINS = ("hhbagels.com",)
# Carriers Lineage hands loads to (JD 11/17: "treat that confirmation from
# third-party carriers as the same as Lineage, but still get final
# confirmation from Lineage too"). Their "delivered" marks the PO arrived
# right away (delivery_final False); Lineage / the DC is then asked to
# confirm, and their answer makes it final (and can correct the date).
# More domains: env DELIVERY_CARRIER_DOMAINS="a.com,b.com".
THIRD_PARTY_CARRIER_DOMAINS = ("bozelt.com", "ffex.net")
CARRIER_NAMES = {"bozelt.com": "Bozel", "ffex.net": "FFE"}

# Follow-up cadence.
SCHEDULE_ASK_AFTER = timedelta(hours=44)     # no appointment ~2 business days in
CONFIRM_ASK_AFTER = timedelta(hours=3)       # appointment passed, no confirmation
REPEAT_ASK_AFTER = timedelta(hours=16)       # at most ~once per run pair

# Plausibility windows for a reported date.
APPT_PAST_LIMIT = timedelta(days=45)
APPT_FUTURE_LIMIT = timedelta(days=90)
DELIVERED_FUTURE_SLACK = timedelta(hours=2)

# Follow-ups the server sends itself (POST /api/pos/delivery/send-followups).
# Recipients are fixed here -- JD chose them 2026-10-15 -- so the caller (the
# cloud scheduled task, holding only the limited DELIVERY_API_TOKEN) can
# trigger a follow-up but never choose who gets it or what it says.
FOLLOWUP_FROM = "jd@hhbagels.com"
FOLLOWUP_TO = ("bmorris@onelineage.com", "LTransSolutionsEast@onelineage.com",
               "rwilt@onelineage.com", "dyarnold@onelineage.com")
# Gabo is NOT on the follow-ups (JD 11/17): he only gets the Woodside pickup
# notice (PICKUP_NOTICE_TO), not the back-and-forth.
FOLLOWUP_CC = ("Isaiah@hhbagels.com",)
# Who prepares POs for departure at the Woodside bakery: one short email per
# new / changed Lineage pickup date (blueprints/delivery._send_pickup_notices).
# Override with env PICKUP_NOTICE_TO="a@hhbagels.com,b@hhbagels.com".
PICKUP_NOTICE_TO_DEFAULT = ("Gabo@hhbagels.com",)
PICKUP_ORIGIN_TZ = "America/New_York"     # Woodside, NY
from zoneinfo import ZoneInfo as _ZI
_ET = _ZI("America/New_York")
THREAD_QUIET_FOR = timedelta(hours=4)    # someone wrote on the thread just now: wait
SYNC_FRESH_FOR = timedelta(minutes=45)   # follow-ups only off a just-read mailbox
MAX_FOLLOWUP_EMAILS = 10                 # per call
# Both holds below count WEEKDAY time only (weekday_elapsed): Belinda's
# Friday 3:43 PM reply on PO 7135734C had "expired" by Monday 9:51 AM under a
# 48-clock-hour rule, and the server asked her again.
ANSWERED_HOLD_FOR = timedelta(hours=48)  # Lineage replied since our last ask: don't re-ask
# Priority distributors get a shorter wait after Lineage answers (JD 12/7):
# Belinda's 12/3 "still working on delivery appt" for Cheney Riviera Beach PO
# 014511791574 held every chase for 48 weekday hours, the 9:50 AM cron missed
# the end of the hold by 9 minutes, and the priority load sat 4 days with no
# appointment and no nudge. US Foods and Cheney POs wait 24 weekday hours.
PRIORITY_DISTRIBUTORS = ("us foods", "cheney")
PRIORITY_HOLD_FOR = timedelta(hours=24)


def is_priority_distributor(distributor: str) -> bool:
    d = (distributor or "").strip().lower()
    return any(k in d for k in PRIORITY_DISTRIBUTORS)
REPORTER_QUIET_FOR = timedelta(hours=24) # Lineage / the dock wrote about a PO: no chase
SIGNATURE = ("Thanks,\nJD\n\nJD Gross | Director of Bakery Operations | H&H Bagels\n"
             "office 646-669-8934\n109 West 27th Street, Suite #3B, New York, NY 10001")


def norm_po(s: str) -> str:
    """Same normalisation as core.util._norm_po_key (kept import-free)."""
    t = str(s or "").strip().upper()
    if t.startswith("HHB-") or t.startswith("HHB "):
        t = t[4:]
    return t.strip().strip(".").strip()


def parse_dt(raw: str) -> Optional[datetime]:
    """ISO date/datetime -> aware UTC datetime (naive input read as UTC)."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw[-1:] in ("Z", "z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if not 2020 <= dt.year <= 2100:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None \
        else dt.astimezone(timezone.utc)


def wall_time(raw: str) -> str:
    """The local wall-clock part of an ISO datetime, offset dropped
    ("2026-10-19T08:00:00-05:00" -> "2026-10-19T08:00:00"). This is what the
    Pending tab and the count-absorption date compare should see: the date
    the receiving dock wrote down, not its UTC equivalent."""
    raw = (raw or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?))?", raw)
    if not m:
        return ""
    t = m.group(2) or "00:00:00"
    if len(t) == 5:
        t += ":00"
    return f"{m.group(1)}T{t}"


# ---------------------------------------------------------------------------
# Does a delivery confirmation give a TIME, or only a date?
# ---------------------------------------------------------------------------
# Half of Lineage's confirmations carry no time ("Yes, this shows delivered
# 10/07.", "This shows it delivered 10/21.", "This shows delivered."), and the
# task filled one in (12:00 local, or the appointment). The rollover then
# treated that made-up time as exact: a 09:00 CT count on the delivery day
# was "stamped before the confirmed delivery" and the whole PO was added on
# top of a count that already held it (review 2026-10-22). The record now
# says whether its time is real (delivered_time_known); only a real time may
# use the exact-time rules.

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
           "nov", "dec")
_DATE_TOKEN = re.compile(
    r"\b(?P<iy>\d{4})-(?P<im>\d{2})-(?P<id>\d{2})\b"                    # 2026-10-19
    r"|\b(?P<m>\d{1,2})/(?P<d>\d{1,2})(?:/\d{2,4})?\b"                  # 10/19[/2026]
    r"|\b(?P<mn>" + "|".join(_MONTHS) + r")[a-z]*\.?\s+(?P<md>\d{1,2})"
    r"(?:st|nd|rd|th)?\b(?:,?\s*\d{4}\b)?"                              # Oct 19[, 2026]
    r"|/?\b(?P<od>\d{1,2})(?:st|nd|rd|th)\b",                           # 19th, /21st
    re.I)
_TIME_TOKEN = re.compile(
    r"\b\d{1,2}:\d{2}\b"                                      # 8:00, 08:00
    r"|\b\d{1,4}\s*(?:a\.?m\.?|p\.?m\.?)(?![a-z])",           # 8 AM, 0800AM, 1556PM
    re.I)
_MILITARY_TIME = re.compile(r"\b(?:[01]\d|2[0-3])[0-5]\d\b")  # 1225 (in "1225/12th")


def quote_dates(quote: str) -> list:
    """[(month or None, day)] for every date a quote states."""
    out = []
    for m in _DATE_TOKEN.finditer(quote or ""):
        if m.group("iy"):
            out.append((int(m.group("im")), int(m.group("id"))))
        elif m.group("m"):
            out.append((int(m.group("m")), int(m.group("d"))))
        elif m.group("mn"):
            out.append((_MONTHS.index(m.group("mn").lower()[:3]) + 1, int(m.group("md"))))
        elif m.group("od"):
            out.append((None, int(m.group("od"))))
    return [(mo, d) for mo, d in out if 1 <= d <= 31 and (mo is None or 1 <= mo <= 12)]


def quote_has_time(quote: str) -> bool:
    """Does the quote state a clock time? "8:00", "8 AM", "0800AM/19th",
    "1556PM/13th", or a bare 24-hour "1225" (Belinda's "1225/12th") when the
    quote also states a date -- a bare 4-digit number alone isn't trusted."""
    q = quote or ""
    has_date = bool(_DATE_TOKEN.search(q))
    rest = _DATE_TOKEN.sub(" ", q)
    if _TIME_TOKEN.search(rest):
        return True
    return has_date and bool(_MILITARY_TIME.search(rest))


def _last_delivered_quote(rec: dict) -> str:
    ev = next((e for e in reversed(rec.get("events") or [])
               if e.get("event") == "delivered"), {})
    return str((ev.get("evidence") or {}).get("quote") or "")


def delivered_time_known(rec: dict) -> bool:
    """Is the record's delivered_at time real (stated by Lineage / the DC)?
    The stored flag wins; records from before 2026-10-22 have none, so it is
    read off their delivered quote (no migration)."""
    raw = str((rec or {}).get("delivered_at") or "")
    if not re.search(r"T\d{2}:\d{2}", raw):
        return False                       # a bare date has no time to know
    flag = (rec or {}).get("delivered_time_known")
    if isinstance(flag, bool):
        return flag
    return quote_has_time(_last_delivered_quote(rec or {}))


def delivered_local(rec: dict) -> str:
    """The dock's wall-clock delivery time -- or, when Lineage gave only a
    date, that date at 00:00 (shown without a time)."""
    local = wall_time((rec or {}).get("delivered_at") or "")
    if local and not delivered_time_known(rec):
        return local[:10] + "T00:00:00"
    return local


def _domain(addr: str) -> str:
    return (addr or "").rsplit("@", 1)[-1].lower().strip()


def sender_may_report(addr: str) -> bool:
    d = _domain(addr)
    return any(d == x or d.endswith("." + x)
               for x in CARRIER_DOMAINS + RECEIVER_DOMAINS)


def _third_party_domains() -> tuple:
    extra = [d.strip().lower().lstrip("@")
             for d in os.environ.get("DELIVERY_CARRIER_DOMAINS", "").split(",")
             if d.strip()]
    return tuple(THIRD_PARTY_CARRIER_DOMAINS) + tuple(extra)


def is_third_party_carrier(addr: str) -> bool:
    d = _domain(addr)
    return bool(d) and any(d == x or d.endswith("." + x) for x in _third_party_domains())


# Lineage's freight-billing system. JD 12/14: "if Lineage sends an invoice,
# it means that the PO has been delivered" -- a final confirmation.
LINEAGE_INVOICE_DOMAINS = ("blujaysolutions.net",)
LINEAGE_INVOICE_SENDER = "noreply@tms.blujaysolutions.net"


def is_lineage_invoice(addr: str) -> bool:
    """Only Lineage's own billing sender: BluJay is a multi-tenant TMS, so
    other shippers' and carriers' mail comes from the same domain."""
    return (addr or "").strip().lower() == LINEAGE_INVOICE_SENDER


def may_confirm_delivery(addr: str) -> bool:
    """Who can mark a PO delivered: Lineage, the receiving DC, Lineage's
    freight invoice, or a known third-party carrier (provisional -- see
    awaiting_final)."""
    return (sender_may_report(addr) or is_lineage_invoice(addr)
            or is_third_party_carrier(addr))


def reporter_name(addr: str) -> str:
    d = _domain(addr)
    if is_lineage_invoice(addr):
        return "Lineage (freight invoice)"
    if any(d == x or d.endswith("." + x) for x in CARRIER_DOMAINS):
        return CARRIER
    for dom, name in CARRIER_NAMES.items():
        if d == dom or d.endswith("." + dom):
            return name
    if any(d == x or d.endswith("." + x) for x in RECEIVER_DOMAINS):
        return "the receiving DC"
    return d or "a carrier"


def awaiting_final(rec: dict) -> bool:
    """Delivered on a third-party carrier's word only: the PO counts as
    arrived, but Lineage / the DC still has to confirm. Records from before
    this field existed are final."""
    rec = rec or {}
    return rec.get("status") == "delivered" and rec.get("delivery_final") is False


def is_hh(addr: str) -> bool:
    d = _domain(addr)
    return any(d == x or d.endswith("." + x) for x in HH_DOMAINS)


# ---------------------------------------------------------------------------
# H&H's request email
# ---------------------------------------------------------------------------

_PO_LINE = re.compile(r"^\s*PO\s*#?\s*:?\s*([A-Z0-9][A-Z0-9-]{4,15})\b", re.I | re.M)
_FIELD = re.compile(r"^\s*(Quantity|Address|Pick-?up Location|Receiving Hours|"
                    r"Invoice\s*#?)\s*:\s*(.+?)\s*$", re.I | re.M)


def parse_request_blocks(text: str) -> list:
    """PO blocks from an H&H "Quote and Schedule" request body.

    Returns [{po_number, quantity, address, receiving_hours, invoice}] in
    order. Each block is segmented on its own "PO #" line: the Quantity /
    Address / Receiving Hours lines ABOVE it (back to the previous PO line)
    are its own, and the "Invoice #" line just below it. Isaiah doesn't always
    write "Quantity:" ("2 pallets (112 cases) of fresh frozen bagels", 10/02),
    so the PO line is the only reliable separator. A lone "please add PO X"
    follow-up still counts.
    """
    text = text or ""
    pos = list(_PO_LINE.finditer(text))
    out, seen = [], set()
    for i, m in enumerate(pos):
        po = m.group(1).strip()
        key = norm_po(po)
        if key in seen or not re.search(r"\d", key):
            continue
        seen.add(key)
        head = text[(pos[i - 1].end() if i else 0):m.start()]
        tail = text[m.end():(pos[i + 1].start() if i + 1 < len(pos) else len(text))]
        fields = {}
        for k, v in _FIELD.findall(head):
            fields[k.lower().replace("-", "").replace(" ", "").rstrip("#")] = v
        inv = re.search(r"^\s*Invoice\s*#?\s*:\s*(\S+)", tail, re.I | re.M)
        qty = fields.get("quantity", "")
        if not qty:
            q = re.search(r"^\s*(\d+\s+pallets?\b.*?)\s*$", head, re.I | re.M)
            qty = q.group(1) if q else ""
        out.append({
            "po_number": po,
            "quantity": qty,
            "address": fields.get("address", "").rstrip("."),
            "receiving_hours": fields.get("receivinghours", ""),
            "invoice": inv.group(1).strip("# ") if inv else "",
        })
    return out


_SIGNOFF = re.compile(
    r"(The information contained in this message|#exclaimer#|"
    r"This email message and any attachments|CONFIDENTIALITY NOTICE)", re.I)


def clean_body(text: str, limit: int = 1500) -> str:
    """A reply's own text without the legal footer, whitespace squeezed."""
    text = _SIGNOFF.split(text or "", maxsplit=1)[0]
    text = re.sub(r"[ \t ​]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:limit]


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

def new_record(po_number: str) -> dict:
    return {"po_number": po_number, "carrier": CARRIER, "status": "requested",
            "requested_at": "", "delivery_appt": "", "pickup_at": "",
            "delivered_at": "", "confirmation_no": "", "appt_evidence_sent": "",
            "thread": {}, "request": {}, "events": [], "chases": [],
            "updated": ""}


def _evidence(ev: dict) -> dict:
    e = ev.get("evidence") or {}
    return {"message_id": str(e.get("message_id") or "")[:300],
            "sender": str(e.get("sender") or "").lower()[:200],
            "sent": str(e.get("sent") or "")[:40],
            "quote": str(e.get("quote") or "").strip()[:600]}


def _quote_date_mismatch(quote: str, raw: str, field_name: str) -> str:
    """'' when the event's local day is one the quote states (or the quote
    states none); else why not."""
    local_day = wall_time(raw)[:10]
    qd = quote_dates(quote)
    if not (qd and local_day):
        return ""
    mo, dy = int(local_day[5:7]), int(local_day[8:10])
    if any(d == dy and (m is None or m == mo) for m, d in qd):
        return ""
    said = ", ".join(f"{m}/{d}" if m else f"day {d}" for m, d in qd)
    return (f"{field_name} is {mo}/{dy} but the quote says {said} "
            "-- post the date the quote gives")


def apply_event(rec: Optional[dict], ev: dict, now: datetime) -> tuple:
    """Apply one event to a PO's record.

    Returns (record, change, error). ``change`` is None for a no-op replay;
    ``error`` (a reason string) means nothing was applied. ``now`` is aware UTC.
    """
    po = str(ev.get("po_number") or "").strip()
    kind = str(ev.get("event") or "").strip().lower()
    if not po:
        return rec, None, "po_number required"
    if kind not in EVENTS:
        return rec, None, f"event must be one of {EVENTS}"
    evid = _evidence(ev)
    rec_in = rec
    rec = dict(rec) if rec else new_record(po)
    rec.setdefault("events", [])
    rec.setdefault("chases", [])
    old = {k: rec.get(k, "") for k in
           ("status", "delivery_appt", "pickup_at", "delivered_at", "confirmation_no",
            "delivered_time_known")}
    old["delivered_date_estimated"] = delivered_date_estimated(rec)
    old["delivery_final"] = rec.get("delivery_final", "")
    old["delivery_confirmed_by"] = rec.get("delivery_confirmed_by", "")
    estimated = keep_date = False

    if kind == "picked_up" and not rec_in:
        return rec_in, None, ("PO isn't tracked yet -- a pickup is recorded on a PO "
                              "Lineage has a request, schedule or delivery for")
    if kind == "pickup_scheduled" and not rec_in:
        return rec_in, None, "PO isn't tracked yet -- a pickup date is recorded on a tracked PO"
    if kind in ("scheduled", "rescheduled", "picked_up", "delivered", "pickup_scheduled"):
        if not evid["quote"]:
            return rec, None, "evidence.quote required (the line that says it)"
        allowed = (may_confirm_delivery(evid["sender"]) if kind == "delivered"
                   else sender_may_report(evid["sender"]))
        # The planned pickup is from H&H's own Woodside dock, so H&H (JD
        # re-sequencing loads, 11/19) may set it. Delivery dates stay
        # Lineage / DC only.
        if kind == "pickup_scheduled" and not allowed:
            allowed = _domain(evid["sender"]) in HH_DOMAINS
        if not allowed:
            return rec, None, (f"{evid['sender'] or 'unknown sender'} can't report a "
                               "delivery date (Lineage or the receiving DC only"
                               + (", or a known carrier for a delivery)"
                                  if kind == "delivered" else ")"))

    if kind == "requested":
        if not rec.get("requested_at"):
            rec["requested_at"] = evid["sent"] or now.isoformat()
        for k in ("thread", "request"):
            if ev.get(k) and not rec.get(k):
                rec[k] = ev[k]
    elif kind == "released":
        rec["status"] = "released"
    elif kind in ("scheduled", "rescheduled"):
        if rec.get("status") == "delivered" and not ev.get("force"):
            return rec, None, "already confirmed delivered; a schedule can't reopen it"
        appt = parse_dt(ev.get("delivery_appt") or "")
        if appt is None:
            return rec, None, "delivery_appt must be an ISO datetime"
        if not (now - APPT_PAST_LIMIT <= appt <= now + APPT_FUTURE_LIMIT):
            return rec, None, f"delivery_appt {ev.get('delivery_appt')} is implausible"
        # A message older than the one that set the current appointment can't
        # overwrite it (the task may read a thread out of order).
        cur_ev = parse_dt(rec.get("appt_evidence_sent") or "")
        new_ev = parse_dt(evid["sent"])
        if cur_ev and new_ev and new_ev < cur_ev:
            return rec, None, "stale: a newer message already set the appointment"
        # The date posted must be one the quote states (when it states any)
        # -- for every dated event, not only "delivered" (2026-12 review: a
        # schedule / pickup quote was proven to exist, its date never checked).
        why = _quote_date_mismatch(evid["quote"], str(ev["delivery_appt"]),
                                   "delivery_appt")
        if why:
            return rec, None, why
        rec["status"] = "scheduled"
        rec["delivery_appt"] = str(ev["delivery_appt"]).strip()
        rec["appt_evidence_sent"] = evid["sent"]
        if ev.get("pickup_at"):
            if parse_dt(ev["pickup_at"]) is None:
                return rec, None, "pickup_at must be an ISO date/datetime"
            rec["pickup_at"] = str(ev["pickup_at"]).strip()
        if ev.get("confirmation_no"):
            rec["confirmation_no"] = str(ev["confirmation_no"]).strip()[:40]
    elif kind == "pickup_scheduled":
        # The PLANNED pickup from Woodside ("Pickup 1100AM/16th"). Doesn't
        # change status; drives the pickup notice to the bakery.
        if rec.get("status") == "delivered":
            return rec, None, "already delivered; a pickup date doesn't apply"
        at = parse_dt(ev.get("pickup_at") or "")
        if at is None:
            return rec, None, "pickup_at must be an ISO date/datetime"
        if not (now - timedelta(days=3) <= at <= now + APPT_FUTURE_LIMIT):
            return rec, None, f"pickup_at {ev.get('pickup_at')} is implausible"
        # Stale: any message that set the current pickup -- this reader's, or
        # the task's "scheduled" event carrying pickup_at -- newer than this
        # one wins (11/17 dry run: Belinda's 11/12 "Pickup 1100AM/16th" would
        # have undone the 4 PM set from her 11/16 note).
        sets = [parse_dt(rec.get("pickup_evidence_sent") or "")]
        sets += [parse_dt((e.get("evidence") or {}).get("sent") or "")
                 for e in rec.get("events") or [] if "pickup_at" in e]
        sets = [t for t in sets if t]
        new_ev = parse_dt(evid["sent"])
        if sets and new_ev and new_ev <= max(sets):
            return rec, None, "stale: a newer message already set the pickup"
        why = _quote_date_mismatch(evid["quote"], str(ev["pickup_at"]), "pickup_at")
        if why:
            return rec, None, why
        new_at = str(ev["pickup_at"]).strip()
        cur = rec.get("pickup_at") or ""
        if len(new_at) <= 10 and wall_time(cur)[:10] == new_at:
            return rec, None, None   # same day, no time given: keep the known time
        rec["pickup_at"] = new_at
        rec["pickup_evidence_sent"] = evid["sent"]
    elif kind == "picked_up":
        # When the truck actually left Woodside (Lineage: "picked up
        # 1556PM/13th"). Doesn't change status; it is the start of the
        # lead-time measurement (integrations/lead_times.py).
        at = parse_dt(ev.get("pickup_at") or "")
        if at is None:
            return rec, None, "pickup_at must be an ISO date/datetime"
        if at > now + DELIVERED_FUTURE_SLACK:
            return rec, None, f"pickup_at {ev.get('pickup_at')} is in the future"
        dl = parse_dt(rec.get("delivered_at") or "")
        if dl and at > dl:
            return rec, None, "pickup_at is after the confirmed delivery"
        req = parse_dt(rec.get("requested_at") or "")
        if req and at < req - timedelta(days=1):
            return rec, None, "pickup_at is before the PO was even sent to Lineage"
        why = _quote_date_mismatch(evid["quote"], str(ev["pickup_at"]), "pickup_at")
        if why:
            return rec, None, why
        rec["pickup_at"] = str(ev["pickup_at"]).strip()
    elif kind == "delivered":
        at = parse_dt(ev.get("delivered_at") or "")
        if at is None:
            return rec, None, "delivered_at must be an ISO date/datetime"
        if at > now + DELIVERED_FUTURE_SLACK:
            return rec, None, f"delivered_at {ev.get('delivered_at')} is in the future"
        req = parse_dt(rec.get("requested_at") or "")
        if req and at < req - timedelta(days=1):
            return rec, None, "delivered_at is before the PO was even sent to Lineage"
        # An operator Reopen undoes a confirmation; the cloud task re-reads the
        # same thread twice a day and would re-post the line it came from,
        # silently undoing the Reopen. Only a NEW message can re-confirm.
        evs = list(rec.get("events") or [])
        last_reopen = max((i for i, e in enumerate(evs)
                           if e.get("event") == "reopened"), default=-1)
        reopened_ids = {(e.get("evidence") or {}).get("message_id")
                        for e in evs[:max(last_reopen, 0)]
                        if e.get("event") == "delivered"} - {"", None}
        if (last_reopen >= 0 and evid["message_id"] in reopened_ids
                and not ev.get("force")):
            return rec, None, ("an operator reopened this PO after that confirmation "
                               "-- only a newer message can confirm it again")
        final = sender_may_report(evid["sender"]) or is_lineage_invoice(evid["sender"])
        was_delivered = bool(rec_in) and rec_in.get("status") == "delivered"
        provisional = was_delivered and awaiting_final(rec_in)
        if was_delivered and not provisional and not final:
            return rec, None, ("already confirmed by Lineage / the DC -- a carrier's "
                               "note doesn't change it")
        if provisional and not final:
            # carrier after carrier: keep the first word until Lineage answers
            return rec, None, ("delivered on a carrier's word already; waiting for "
                               "Lineage / the DC to confirm")
        # A date estimated from the confirmation's send day (delivered_by_sent_day)
        # marks a PO arrived; it never moves the date of one already confirmed.
        estimated = bool(ev.get("date_estimated"))
        if estimated and was_delivered:
            if provisional and final:
                # Lineage confirms the carrier's delivery without a date: final,
                # the carrier's date stands.
                rec["delivery_final"] = True
                rec["delivery_confirmed_by"] = reporter_name(evid["sender"])
                keep_date = True
            else:
                return rec, None, ("already confirmed delivered -- a confirmation with no "
                                   "delivery date doesn't move its date")
    # (still the "delivered" event) set the date unless Lineage only finalized
    if kind == "delivered" and not keep_date:
        # The date posted must be a date the quote states (when it states
        # any): the evidence check proves the line exists, not that the event
        # carries its date.
        why = _quote_date_mismatch(evid["quote"], str(ev["delivered_at"]),
                                   "delivered_at")
        if why:
            return rec, None, why
        # Is the TIME real? An explicit time_known wins; otherwise the quote
        # must state one ("0800AM/19th"). A date-only confirmation keeps its
        # day but never acts as an exact time (see delivered_time_known).
        tk = ev.get("time_known")
        if not isinstance(tk, bool):
            tk = quote_has_time(evid["quote"])
        rec["status"] = "delivered"
        rec["delivered_at"] = str(ev["delivered_at"]).strip()
        rec["delivered_time_known"] = bool(tk) and bool(
            re.search(r"T\d{2}:\d{2}", rec["delivered_at"])) and not estimated
        rec["delivered_date_estimated"] = estimated     # a stated date clears it
        rec["delivery_final"] = final
        rec["delivery_confirmed_by"] = reporter_name(evid["sender"])

    new = {k: rec.get(k, "") for k in old}
    new["delivered_date_estimated"] = delivered_date_estimated(rec)
    entry = {"event": kind, "at": now.isoformat(), **{k: new[k] for k in new
             if new[k] != old[k]}, "evidence": evid}
    if ev.get("source"):
        entry["source"] = str(ev["source"])[:40]     # "server" = read by the app itself
    if new == old and kind != "requested":
        return rec, None, None                      # replay: nothing new
    if kind == "requested" and rec["events"]:
        return rec, None, None                      # already registered
    rec["events"] = (rec["events"] + [entry])[-60:]
    rec["updated"] = now.isoformat()
    return rec, {"po_number": rec["po_number"], "event": kind,
                 "before": old, "after": new}, None


def record_chase(rec: dict, ask: str, now: datetime, message_id: str = "",
                 send_state: str = "") -> dict:
    """send_state (server-sent follow-ups): "claimed" before the draft exists,
    "draft" once createReply made it, "sent" after Graph accepted the send.
    Any of them counts as chased (REPEAT_ASK_AFTER), so a send that times out
    after the draft exists is never re-sent within 16 h."""
    rec = dict(rec)
    chase = {"at": now.isoformat(), "ask": ask, "message_id": message_id}
    if send_state:
        chase["send_state"] = send_state
    rec["chases"] = (list(rec.get("chases") or []) + [chase])[-40:]
    return rec


def reopen_delivered(rec: dict, now: datetime, note: str = "") -> dict:
    """An operator reopened a PO whose delivery was confirmed: undo the
    confirmation so the rollover gate HOLDS the PO again (Pending POs Reopen;
    before this, the restored lines rolled straight back on the next read).

    Status goes back to "scheduled" if an appointment was on file, else
    "requested"; delivered_at is cleared; the old confirmation is kept in the
    history entry so it can be audited. ``now`` is aware UTC. No-op unless the
    record is "delivered".
    """
    rec = dict(rec or {})
    if rec.get("status") != "delivered":
        return rec
    new_status = "scheduled" if rec.get("delivery_appt") else "requested"
    entry = {"event": "reopened", "by": "operator", "at": now.isoformat(),
             "status": new_status, "delivered_at": "",
             "reopened_delivered_at": rec.get("delivered_at") or "",
             "note": str(note or "")[:300],
             "evidence": {"message_id": "", "sender": "", "sent": "", "quote": ""}}
    rec["status"] = new_status
    rec["delivered_at"] = ""
    rec["delivered_time_known"] = False
    rec["events"] = (list(rec.get("events") or []) + [entry])[-60:]
    rec["updated"] = now.isoformat()
    return rec


def _last_chase(rec: dict) -> Optional[datetime]:
    ts = [parse_dt(c.get("at") or "") for c in rec.get("chases") or []]
    ts = [t for t in ts if t]
    return max(ts) if ts else None


# Follow-ups used to repeat every 16 h for as long as the PO stayed held --
# for weeks, to the same three people. After this many asks, or this long
# since the first unanswered one, the emails stop and a person takes over.
MAX_CHASES = 6
MAX_CHASE_DAYS = 21
_CHASE_RESET_EVENTS = ("scheduled", "rescheduled", "reopened")


def chase_exhausted(rec: dict, now: datetime) -> str:
    """Why automatic follow-ups on this PO have stopped, or "".

    Counts the asks sent since Lineage last moved the PO (a schedule /
    reschedule, or an operator reopen): MAX_CHASES of them, or
    MAX_CHASE_DAYS since the first, is enough -- another email will not
    help; someone has to call."""
    if rec.get("status") not in HOLD_STATUSES and not awaiting_final(rec):
        return ""
    base = max([t for t in (parse_dt(e.get("at") or "")
                            for e in rec.get("events") or []
                            if e.get("event") in _CHASE_RESET_EVENTS) if t],
               default=None)
    ts = sorted(t for t in (parse_dt(c.get("at") or "")
                            for c in rec.get("chases") or []
                            if c.get("ask") in ("schedule", "confirm_delivery",
                                                "confirm_final"))
                if t and (base is None or t >= base))
    if len(ts) >= MAX_CHASES:
        return (f"{len(ts)} follow-ups sent since "
                f"{ts[0].strftime('%Y-%m-%d')} with no answer")
    if ts and now - ts[0] >= timedelta(days=MAX_CHASE_DAYS):
        return (f"following up since {ts[0].strftime('%Y-%m-%d')} "
                f"({len(ts)} sent) with no answer")
    return ""


def needs_human(rec: dict, now: datetime) -> bool:
    return bool(chase_exhausted(rec, now))


def chase_due(rec: dict, now: datetime) -> Optional[str]:
    """'schedule' | 'confirm_delivery' | None for one PO record.

    schedule         -- sent to Lineage ~2 business days ago, still no
                        delivery appointment.
    confirm_delivery -- the appointment passed 3+ hours ago and nobody has
                        confirmed it delivered.
    Never twice within REPEAT_ASK_AFTER, and never once the follow-ups are
    exhausted (chase_exhausted -> needs_human).
    """
    st = rec.get("status")
    last = _last_chase(rec)
    if last and now - last < REPEAT_ASK_AFTER:
        return None
    if chase_exhausted(rec, now):
        return None
    if awaiting_final(rec):
        return "confirm_final"
    if st == "requested":
        since = max([t for t in (parse_dt(rec.get("requested_at") or ""), last) if t],
                    default=None)
        if since and now - since >= SCHEDULE_ASK_AFTER:
            return "schedule"
    if st == "scheduled":
        appt = parse_dt(rec.get("delivery_appt") or "")
        if appt and now - appt >= CONFIRM_ASK_AFTER:
            return "confirm_delivery"
    return None


# ---------------------------------------------------------------------------
# Evidence check + the follow-up email (server-side, no LLM needed)
# ---------------------------------------------------------------------------

_QUOTE_CHARS = str.maketrans({"‘": "'", "’": "'", "“": '"',
                              "”": '"', "–": "-", "—": "-",
                              " ": " ", "​": " "})


def norm_text(s: str) -> str:
    """Lower-case, straight quotes, single spaces: how a quote is matched."""
    return re.sub(r"\s+", " ", (s or "").translate(_QUOTE_CHARS)).strip().lower()


def quote_in_text(quote: str, text: str) -> bool:
    """Is ``quote`` really in ``text``? Whitespace / quote style don't matter;
    an ellipsis ("..." or "…") may join pieces, each of which must appear in
    order. Guards the events route: a date only moves on a line the mailbox
    actually holds."""
    body = norm_text(text)
    pieces = [norm_text(p) for p in re.split(r"\.\.\.+|…", quote or "")]
    pieces = [p for p in pieces if p]
    if not pieces or sum(len(p) for p in pieces) < 8:
        return False
    at = 0
    for p in pieces:
        i = body.find(p, at)
        if i < 0:
            return False
        at = i + len(p)
    return True


# Where a reply's own text ends and the quoted history begins.
_HISTORY_START = re.compile(
    r"^\s*(?:From:|-{2,}\s*Original Message|_{8,}|On\b[^\n]*(?:\n[^\n]*)?\bwrote:)",
    re.I | re.M)


def own_text(text: str) -> str:
    """A message's own words, above any quoted history ("From:", "-----Original
    Message", "________________", "On ... wrote:")."""
    text = text or ""
    m = _HISTORY_START.search(text)
    return text[:m.start()] if m else text


def names_po(text: str, po_key: str) -> bool:
    """Does ``text`` name the PO (as a whole token -- "PO # 393072B2",
    "1209205-shows delivered", "HHB-1209205")? An all-digit PO is also named
    by its split-truck token: Lineage bills the extra truck of CW 1202942 as
    "1202942A" (see split_trucks)."""
    p = norm_po(po_key)
    if not p:
        return False
    suffix = "[A-Z]?" if p.isdigit() else ""
    return bool(re.search(r"(?<![A-Z0-9])" + _po_pattern(p) + suffix + r"(?![A-Z0-9])",
                          (text or "").upper()))


def _po_pattern(p: str) -> str:
    """A PO as people type it: a single stray space may split it. Belinda
    wrote 014511795050 as "0 14511795050" on 12/1; matching only the exact
    token missed her answer and the server asked about it again on 12/3
    ("sent this information twice already")."""
    return "[ ]?".join(re.escape(ch) for ch in p)


def split_trucks(text: str, po_key: str) -> set:
    """The split-truck tokens ("1202942A", "1202942B") ``text`` names for an
    all-digit PO -- Lineage splits one PO across trucks and names each extra
    truck <PO><letter>. Empty for a PO that isn't all digits (US Foods PO
    numbers end in letters of their own)."""
    p = norm_po(po_key)
    if not p or not p.isdigit():
        return set()
    return set(re.findall(r"(?<![A-Z0-9])(" + re.escape(p) + r"[A-Z])(?![A-Z0-9])",
                          (text or "").upper()))


_US_ZONES = (("ET", "America/New_York"), ("CT", "America/Chicago"),
             ("MT", "America/Denver"), ("PT", "America/Los_Angeles"))


def appt_label(raw: str) -> str:
    """'2026-10-19T08:00:00-05:00' -> '10/19 8:00 AM CT' (zone read off the
    offset on that date; '' zone when the offset matches none)."""
    from zoneinfo import ZoneInfo
    raw = (raw or "").strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return wall_time(raw)
    hour = dt.hour % 12 or 12
    label = f"{dt.month}/{dt.day} {hour}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"
    if dt.tzinfo is None:
        return label
    off = dt.utcoffset()
    for abbr, zone in _US_ZONES:
        if dt.astimezone(ZoneInfo(zone)).utcoffset() == off:
            return f"{label} {abbr}"
    return label


def _md(raw: str) -> str:
    w = wall_time(raw or "")
    return f"{int(w[5:7])}/{int(w[8:10])}" if len(w) >= 10 else ""


def followup_body(items: list, greeting: str = "team",
                  ask_for_po: bool = True) -> str:
    """The follow-up, written the way JD writes: one short question per kind
    of ask, the POs listed once, and only what is actually missing (a PO with
    its pickup on file is asked for the appointment alone). items:
    [{po_number, distributor, warehouse, ask, delivery_appt, pickup_at,
    delivered_at, reported_by}].

    JD 12/3: the old text repeated the same two-sentence ask under every PO
    and the same two closing lines on every email -- it read as a script.
    ``ask_for_po`` adds the "PO # in your reply" line (JD 11/11); the route
    sends it on the first follow-up on a thread, or when Lineage's last reply
    there named no PO."""
    def where(it):
        w = ", ".join(x for x in (it.get("distributor"), it.get("warehouse")) if x)
        return f" ({w})" if w else ""

    sched = [i for i in items if i["ask"] == "schedule"]
    conf = [i for i in items if i["ask"] == "confirm_delivery"]
    final = [i for i in items if i["ask"] == "confirm_final"]
    parts = []
    if sched:
        if len(sched) == 1:
            it = sched[0]
            pk = _md(it.get("pickup_at") or "")
            parts.append(
                f"Do you have the delivery appointment for PO {it['po_number']}"
                f"{where(it)} yet? I have the pickup down for {pk}. If it has already "
                "delivered, please confirm the delivery date and time." if pk else
                f"Any update on PO {it['po_number']}{where(it)}? Looking for the "
                "pickup date and delivery appointment when you have them. "
                "If it has already delivered, please confirm the delivery date "
                "and time.")
        else:
            rows = []
            for it in sched:
                pk = _md(it.get("pickup_at") or "")
                rows.append(f"- PO {it['po_number']}{where(it)}"
                            + (f" - pickup {pk}, just need the appointment" if pk else ""))
            parts.append("Checking in on these - do you have pickup dates and delivery "
                         "appointments yet? If any have already delivered, please send "
                         "the delivery date and time.\n" + "\n".join(rows))
    if conf:
        if len(conf) == 1:
            it = conf[0]
            parts.append(f"Did PO {it['po_number']}{where(it)} deliver at its "
                         f"{appt_label(it.get('delivery_appt') or '')} appointment? "
                         "If it moved, what's the new date and time?")
        else:
            rows = [f"- PO {it['po_number']}{where(it)} - "
                    f"{appt_label(it.get('delivery_appt') or '')}" for it in conf]
            parts.append("Can you confirm these delivered at their appointments? If any "
                         "moved, just send the new time.\n" + "\n".join(rows))
    if final:
        rows = []
        for it in final:
            dl = _md(it.get("delivered_at") or "")
            if len(wall_time(it.get("delivered_at") or "")) >= 16 and \
                    wall_time(it["delivered_at"])[11:16] != "00:00":
                dl += " " + appt_label(it["delivered_at"]).split(" ", 1)[-1]
            rows.append((it, dl or "(no date given)"))
        if len(rows) == 1:
            it, dl = rows[0]
            parts.append(f"{it.get('reported_by') or 'The carrier'} shows PO "
                         f"{it['po_number']}{where(it)} delivered {dl}. Can you confirm "
                         "the delivery date and time on your end?")
        else:
            parts.append("Can you confirm these deliveries on your end?\n" + "\n".join(
                f"- PO {it['po_number']}{where(it)} - {it.get('reported_by') or 'the carrier'} "
                f"shows delivered {dl}" for it, dl in rows))
    if ask_for_po:
        parts.append(PO_REPLY_ASK)
    return f"Hi {greeting},\n\n" + "\n\n".join(parts) + "\n\n" + SIGNATURE


# JD 11/11: on a thread about several POs, "This order is set for delivery at
# 11/13 @0900AM" doesn't say which order -- ask for the PO # on every chase.
PO_REPLY_ASK = ("Please include the PO # in your reply so we can match each "
                "date to the right order.")


# ---------------------------------------------------------------------------
# Mailbox labels (JD 11/11): an Outlook category per message naming the PO(s)
# it is about -- "PO 7135734C \u00b7 USF La Mirada" -- so the multi-PO Quote and
# Schedule threads can be read and filtered by order. The subject is never
# changed: a new subject starts a new Exchange conversation, splitting the
# thread for everyone on it and hiding the fork from the sync.
# ---------------------------------------------------------------------------

NEEDS_REVIEW_LABEL = "PO ? - needs review"
_DIST_SHORT = (("us foods", "USF"), ("usf", "USF"), ("cheney", "Cheney"),
               ("chef", "CW"))
_STATE_ZIP = re.compile(r"^[A-Z]{2}\.?(?:\s+\d{5}(?:-\d{4})?)?$")


def short_place(warehouse: str = "", address: str = "") -> str:
    """'La Mirada, CA' -> 'La Mirada'; else the city out of an address
    ('US Foods, 15155 Northam Street, La Mirada, CA 90638' -> 'La Mirada',
    '..., Ocala FL 34475' -> 'Ocala')."""
    w = (warehouse or "").split(",")[0].strip()
    if w:
        return w
    parts = [p.strip() for p in (address or "").split(",") if p.strip()]
    for i in range(len(parts) - 1, 0, -1):
        if _STATE_ZIP.match(parts[i].upper()):
            return parts[i - 1]
        m = re.match(r"^(.*?[A-Za-z])\s+[A-Z]{2}\.?\s+\d{5}", parts[i])
        if m and not re.search(r"\d", m.group(1)):
            return m.group(1).strip()
    return ""


def po_label(po_number: str, distributor: str = "", place: str = "") -> str:
    d = (distributor or "").lower()
    short = next((s for k, s in _DIST_SHORT if k in d), "")
    where = " ".join(x for x in (short, place) if x)
    return f"PO {po_number} \u00b7 {where}" if where else f"PO {po_number}"


_DATE_CUE = re.compile(
    r"\b(?:deliver\w*|pick(?:ed)?\s*-?up|arriv\w*|appointment|appt|scheduled|"
    r"rescheduled|set\s+for|booked|ETA)\b", re.I)


def date_lines(text: str) -> list:
    """Lines in a message's own words that put a date on a delivery / pickup /
    appointment -- firm or not ("This order is set for delivery at 11/13
    @0900AM", "This was picked up 11/03"). Used to flag a Lineage message
    that carries a date but names no PO, for a person to match."""
    out = []
    for raw in re.split(r"[\n]|(?<=[.!?])\s+(?=[A-Z])", own_text(text or "")):
        line = raw.strip().strip(".!").strip()
        if line and len(line) <= 220 and _DATE_CUE.search(line) and quote_dates(line):
            out.append(line)
    return out


_REQUEST = re.compile(
    r"\?|\b(?:please|pls|need|send|confirm|update|advise|let\s+(?:us|me)\s+know|"
    r"can\s+you|could\s+you|when|where|status|eta|escalat\w*)\b", re.I)


def is_ack(text: str) -> bool:
    """A short H&H note that asks nothing ("Thanks so much for getting us the
    info") -- not the message a following Lineage reply is answering."""
    own = own_text(text or "").strip()
    return len(own) < 400 and not _REQUEST.search(own)


INTERNAL_TEST_PREFIX = "TEST (internal"   # H&H-only test replies: never "activity"


# Out-of-office / auto-replies are never an answer and never "activity"
# (Belinda's 11/6 OOO landed seconds after a chase she had already answered).
_AUTO_REPLY_SUBJECT = re.compile(
    r"^\s*(?:automatic\s+reply|auto(?:matic)?[- ]?reply|out\s+of\s+(?:the\s+)?office)\b",
    re.I)
_AUTO_REPLY_TEXT = re.compile(
    r"\b(?:out\s+of\s+(?:the\s+)?office|I\s+will\s+(?:be\s+)?return(?:ing)?|"
    r"I\s+am\s+(?:currently\s+)?away|on\s+vacation|limited\s+access\s+to\s+(?:my\s+)?e-?mail)\b",
    re.I)


def is_auto_reply(msg: dict) -> bool:
    """An automatic / out-of-office reply (by subject, or a short body that
    reads like one)."""
    if _AUTO_REPLY_SUBJECT.search(msg.get("subject") or ""):
        return True
    own = own_text(msg.get("text") or "").strip()
    return len(own) < 600 and bool(_AUTO_REPLY_TEXT.search(own))


# A reply naming no PO that answers an H&H message about SEVERAL POs speaks for
# all of them only when it says so: "Both shows delivered today" (Belinda,
# 11/5, 5-Orders thread, answering the chase for 014511767346 + 054511767347).
_COLLECTIVE = re.compile(r"\b(?:both|all|each|every|these|those|they)\b", re.I)


def speaks_for_all(text: str) -> bool:
    return bool(_COLLECTIVE.search(own_text(text or "")))


def asked_in_answered(msg: dict, messages: list, po_numbers: list) -> list:
    """The POs asked about in the H&H message ``msg`` answers: the latest H&H
    message on the thread before it, passing over internal test notes and a
    bare "thanks" that names no PO. [] when there is none or it names no PO."""
    sent = parse_dt(msg.get("sent") or "")
    if sent is None:
        return []
    earlier = []
    for m in messages:
        t = parse_dt(m.get("sent") or "")
        if t is None or t >= sent or not is_hh(m.get("from") or ""):
            continue
        if (m.get("text") or "").lstrip().startswith(INTERNAL_TEST_PREFIX):
            continue
        earlier.append((t, own_text(m.get("text") or "")))
    for _t, own in sorted(earlier, key=lambda x: x[0], reverse=True):
        if is_ack(own) and not any(names_po(own, p) for p in po_numbers):
            continue
        return [p for p in po_numbers if names_po(own, p)]
    return []


def answered_since_chase(rec: dict, messages: list, po_numbers: list,
                         now: datetime, priority: bool = False) -> Optional[str]:
    """Did Lineage / the dock reply on this thread AFTER our last follow-up
    about this PO (and within ANSWERED_HOLD_FOR)? Then the ball is in our
    court -- the reply needs reading, not another ask. Returns the hold
    reason, or None. A reply naming other POs only doesn't count. One naming
    none counts for the POs the H&H message it answers asked about -- or,
    when that message named none (or there is none), for every PO on the
    thread. Auto-replies never count.

    Before this, a reply the server couldn't read ("Both shows delivered
    today") was invisible to the chase rule, so the next run asked again.

    11/9 21:10 UTC, 8-Orders thread: Belinda's "Reaching out to dispatch to
    confirm." answered JD's ask about 1226134 alone, but (naming no PO) it
    held 064511780513, 1220440 and 9314683Y for the full 48 h -- two missed
    days of follow-ups on two passed appointments.

    ``priority`` (US Foods / Cheney POs) shortens the hold to
    PRIORITY_HOLD_FOR."""
    hold_for = PRIORITY_HOLD_FOR if priority else ANSWERED_HOLD_FOR
    last = _last_chase(rec)
    if last is None:
        return None
    key = norm_po(rec.get("po_number") or "")
    pos = [norm_po(p) for p in po_numbers]
    for m in sorted(messages, key=lambda m: m.get("sent") or "", reverse=True):
        sent = parse_dt(m.get("sent") or "")
        if sent is None or sent <= last or weekday_elapsed(sent, now) >= hold_for:
            continue
        if not sender_may_report(m.get("from") or "") or is_auto_reply(m):
            continue
        named = [p for p in pos if names_po(own_text(m.get("text") or ""), p)]
        if named and key not in named:
            continue
        if not named:
            asked = asked_in_answered(m, messages, pos)
            if asked and key not in asked:
                continue      # it answered an ask about other POs
        return (f"{m.get('from')} replied {sent.strftime('%m/%d %H:%M')} UTC after the "
                "last follow-up -- that reply needs reading, not another ask")
    return None


def weekday_elapsed(since: datetime, now: datetime) -> timedelta:
    """Time between ``since`` and ``now`` not counting Saturdays and Sundays
    (Eastern calendar days) -- nobody at Lineage answers over a weekend, so a
    Friday reply is still "recent" on Monday morning."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    a, b = since.astimezone(tz), now.astimezone(tz)
    if b <= a:
        return timedelta(0)
    total = timedelta(0)
    cur = a
    while cur < b:
        nxt = min(b, (cur + timedelta(days=1)).replace(hour=0, minute=0, second=0,
                                                       microsecond=0))
        if cur.weekday() < 5:
            total += nxt - cur
        cur = nxt
    return total


UNREAD_REPLY_PREFIX = "needs a person: "
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
# Lineage people whose names sit alone in their signature block.
_SIG_NAMES = re.compile(r"\b(belinda morris|rojean wilt|dylan arnold|ltranssolutionseast)\b",
                        re.IGNORECASE)

# Signature / footer lines Lineage's mail client appends: not "words".
_SIG_NOISE = re.compile(
    r"(logistics specialist(, senior)?|supervisor, logistics|46500 humboldt( dr\.?)?|novi|united states|"
    r"onelineage\.com|nasdaq: line|the information contained in this message.*|"
    r"#exclaimer#|\bm: ?\+?[\d\s().-]+|\bt: ?\+?[\d\s().-]+|\bmi\b|48377)",
    re.IGNORECASE | re.DOTALL)


def no_words(m: dict) -> bool:
    """A reply with no words of its own once the signature is gone -- in
    practice a pasted screenshot (the text view drops pictures, inline or
    attached). 12/11 Belinda answered JD's "appointment at Zebulon for
    2897175G?" with only a screenshot of it (12/14 8-9 AM); the server read
    that as silence and lined up the same question again (JD's rule 12/11:
    never re-ask what they answered in the last 2 business days)."""
    # Outlook signatures carry zero-width spaces ("Belinda Morris\u200b\u200b");
    # left in, the name line never matched and her 12/11 screenshot reply
    # read as words -- the server re-asked her about 2897175G on 12/14.
    text = _ZERO_WIDTH.sub("", own_text(m.get("text") or ""))
    words = _SIG_NOISE.sub(" ", text)
    words = _SIG_NAMES.sub(" ", words)
    return not re.sub(r"[^A-Za-z0-9]", "", words)


def quiet_pos(messages: list, po_numbers: list, now: datetime) -> dict:
    """POs on a thread someone wrote about recently -> {po_key: reason}.

    * Lineage / the receiving dock: a message naming a PO holds that PO for
      REPORTER_QUIET_FOR of weekday time (they are on it; a chase on top is
      noise). One naming no PO holds the POs the H&H message it answers
      asked about for that long -- and, when that can't be told, every PO
      on the thread for THREAD_QUIET_FOR only.
    * anyone else (H&H): THREAD_QUIET_FOR, named POs or all.
    A busy thread about one PO therefore doesn't hold back another."""
    quiet = {}
    for m in sorted(messages, key=lambda m: m.get("sent") or ""):
        sent = parse_dt(m.get("sent") or "")
        if not sent:
            continue
        text = m.get("text") or ""
        if text.lstrip().startswith(INTERNAL_TEST_PREFIX) or is_auto_reply(m):
            continue
        reporter = sender_may_report(m.get("from") or "")
        recent = now - sent < THREAD_QUIET_FOR
        if reporter and no_words(m):
            # A reply with no words (a pasted screenshot): the answer is in
            # something the server can't read. Hold what the H&H message it
            # answers asked about (every PO only when that can't be told) for
            # 2 business days -- JD's 12/11 rule, which postdates the 24 h
            # priority hold -- and say "read it", so the caller raises it.
            if weekday_elapsed(sent, now) < ANSWERED_HOLD_FOR:
                targets = asked_in_answered(m, messages, po_numbers) or list(po_numbers)
                why = (f"{UNREAD_REPLY_PREFIX}{m.get('from')} replied with no words "
                       f"(a picture?) on {sent.astimezone(_ET).strftime('%a %m/%d %I:%M %p')} "
                       "ET -- read it before asking again")
                for p in targets:
                    quiet[p] = why
            continue
        if not recent and not (reporter and weekday_elapsed(sent, now) < REPORTER_QUIET_FOR):
            continue
        up = text.upper() if not reporter else own_text(text).upper()
        named = [p for p in po_numbers
                 if re.search(r"(?<![A-Z0-9])" + _po_pattern(norm_po(p)) + r"(?![A-Z0-9])",
                              up)]
        targets = named
        if not named:
            asked = asked_in_answered(m, messages, po_numbers) if reporter else []
            targets = asked or (po_numbers if recent else [])
        if not targets:
            continue
        mins = int((now - sent).total_seconds() // 60)
        ago = (f"{mins} min ago" if mins < 120 else
               f"on {sent.astimezone(_ET).strftime('%a %m/%d %I:%M %p')} ET")
        why = (f"{m.get('from') or 'someone'} wrote about it {ago} "
               "-- giving them time")
        for p in targets:
            quiet[p] = why
    return quiet


# ---------------------------------------------------------------------------
# Read the answer before asking again (JD 12/3). On 12/1 Belinda wrote that
# 1266050 / 2897175G / 2842504C / 014511795050 "will not process until next
# Monday 12/07, to ship 12/11"; the server asked her for their pickup and
# appointment anyway on 12/2 (the 24 h reporter hold had run out and nothing
# read her dates) -- "You sent an email asking about these yesterday" -- and
# on 12/3 asked about 014511795050 again ("sent this information twice
# already"). It also asked about the 12/4 loads at 9:51 AM on the Thursday
# she'd said nobody would know anything until. A person reads the reply,
# waits for the day it names, and stops when told they're repeating
# themselves. These rules hold a follow-up; they never send one.
# ---------------------------------------------------------------------------

ANSWER_HOLD_FOR = timedelta(hours=48)     # weekday time after a real answer about the PO
COMPLAINT_HOLD_FOR = timedelta(hours=72)  # "already sent this": 3 business days off
WAIT_HINT_MAX = timedelta(days=21)        # never trust a "wait until" further out than this

# Only a line that says the information was already given TO US. A status note
# ("already sent the appointment request to the consignee", "sent it to
# dispatch again", "as I mentioned") is progress, not a complaint.
_COMPLAINT = re.compile(
    r"\balready\s+(?:sent|gave|given|provided|told|answered|replied|responded)"
    r"\s+(?:you|us|this|that|these|those)\b"
    r"|\bsent\s+(?:this|that|these|those)"
    r"(?:\s+(?:info\w*|email|update|dates?|answers?))?\s+"
    r"(?:twice|already|before|again|earlier)\b"
    r"|\bsent\s+you\b[^.\n]{0,30}?\b(?:twice|already|before|earlier)\b"
    r"|\b(?:asked|asking|emailed)\s+about\s+(?:these|this|them|it|that)\s+"
    r"(?:yesterday|already|before|again|earlier|twice)\b"
    r"|\b(?:twice|two\s+times|three\s+times)\s+already\b", re.I)
_SHIP_CUE = re.compile(r"\b(?:ship\w*|pick(?:ed)?\s*-?\s*up|load\w*|dispatch\w*|"
                       r"process\w*)\b", re.I)
_WD = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_UNTIL_DAY = re.compile(
    r"\buntil\s+(?:next\s+)?(?P<wd>mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?"
    r"(?:\s+(?P<part>morning|am|afternoon|evening|pm|eod|end\s+of\s+(?:the\s+)?day))?",
    re.I)
_NEXT_WEEK = re.compile(r"\bnext\s+week\b", re.I)
_UNTIL_TOMORROW = re.compile(r"\buntil\s+tomorrow\b", re.I)
# One whitespace char, not \s+: a run of spaces before a lookahead that fails
# is quadratic (CodeQL py/polynomial-redos). Use _split_lines, which collapses
# runs of blanks first.
_LINE_SPLIT = re.compile(r"\n|(?<=[.!?])\s(?=[A-Z])")
_BLANK_RUN = re.compile(r"[^\S\n]+")


def _split_lines(text: str) -> list:
    """Stripped, non-empty lines and sentences of `text`."""
    return [ln.strip() for ln in _LINE_SPLIT.split(_BLANK_RUN.sub(" ", text or ""))
            if ln.strip()]


def _at(day: datetime, hour: int) -> datetime:
    return day.replace(hour=hour, minute=0, second=0, microsecond=0)


def _business_day_before(day: datetime) -> datetime:
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def wait_hints(line: str, sent: datetime) -> list:
    """When ``line`` (a Lineage sentence) says the answer won't exist yet:
    aware datetimes before which asking again is premature.

    * "until <day> [morning|afternoon]" -> that day, noon (5 PM for afternoon)
    * "until next week"/"... next week"  -> the next Monday, noon
    * a date in a ship / pickup / dispatch / process sentence -> noon the
      business day before it (that's when the appointment is set), or the
      date itself, noon, when it follows "until"
    Bare ordinals ("1400PM/3rd") are dock times, not plans: ignored."""
    local = sent.astimezone(_ET)
    out = []
    for m in _UNTIL_DAY.finditer(line):
        wd = _WD[m.group("wd").lower()[:3]]
        ahead = (wd - local.weekday()) % 7 or 7
        part = (m.group("part") or "").lower()
        hour = 17 if part and part not in ("morning", "am") else 12
        out.append(_at(local + timedelta(days=ahead), hour))
    if _UNTIL_TOMORROW.search(line):
        out.append(_at(local + timedelta(days=1), 12))
    if _NEXT_WEEK.search(line):
        out.append(_at(local + timedelta(days=7 - local.weekday()), 12))
    ship = bool(_SHIP_CUE.search(line))
    for m in _DATE_TOKEN.finditer(line):
        if m.group("od"):
            continue
        dates = quote_dates(m.group(0))
        if not dates or dates[0][0] is None:
            continue
        mo, d = dates[0]
        day = None
        for y in (local.year, local.year + 1):
            try:
                cand = local.replace(year=y, month=mo, day=d)
            except ValueError:
                continue
            if cand >= local - timedelta(days=60):
                day = cand
                break
        if day is None:
            continue
        before = line[max(0, m.start() - 30):m.start()].lower()
        if "until" in before:
            out.append(_at(day, 12))
        elif ship:
            out.append(_at(_business_day_before(day), 12))
    return [h for h in out if h - local <= WAIT_HINT_MAX]


def told_to_wait(rec: dict, ask: str, messages: list, po_numbers: list,
                 now: datetime, priority: bool = False) -> Optional[str]:
    """Why a follow-up on this PO would repeat what Lineage / the dock already
    said -- or None. Reads every non-auto reply on the thread:

    * a line about this PO (or a general line in a reply to an ask about it)
      saying "you asked yesterday" / "sent this twice already" -> no ask of
      any kind for COMPLAINT_HOLD_FOR (weekday time);
    * a stated wait ("will not process until Monday 12/07, to ship 12/11",
      "won't know anything until Thursday morning") -> no schedule ask
      before that day. A reply that names the PO waits for the LATEST day
      it gives; a general line covering POs it doesn't name, the EARLIEST;
    * any real answer about the PO -> no schedule ask for ANSWER_HOLD_FOR
      (weekday time), whether or not we had asked yet -- PRIORITY_HOLD_FOR
      instead when ``priority`` (US Foods / Cheney POs). The complaint hold
      and stated waits are unchanged.
    """
    answer_hold = PRIORITY_HOLD_FOR if priority else ANSWER_HOLD_FOR
    key = norm_po(rec.get("po_number") or "")
    pos = list(dict.fromkeys(norm_po(p) for p in (po_numbers or []) if p))
    if key and key not in pos:
        pos.append(key)
    requested = parse_dt(rec.get("requested_at") or "")
    reason = complaint = None
    for m in sorted(messages, key=lambda m: m.get("sent") or ""):
        sent = parse_dt(m.get("sent") or "")
        frm = m.get("from") or ""
        if sent is None or sent > now or not sender_may_report(frm) or is_auto_reply(m):
            continue
        own = own_text(m.get("text") or "")
        named = [p for p in pos if names_po(own, p)]
        asked = asked_in_answered(m, messages, pos)
        if key in named:
            how = "named"
        elif named:
            # It names other POs only. Its PO-less sentences ("we won't know
            # anything until Thursday") still cover this PO when our ask listed
            # it, but the reply is no answer about it and no complaint.
            if key not in asked:
                continue
            how = "others"
        elif key in asked or not asked:
            how = "general"
        else:
            continue
        who = person_name(frm) or reporter_name(frm) or frm
        day = sent.astimezone(_ET).strftime("%a %m/%d")
        lines = _split_lines(own)

        for ln in lines if how != "others" else ():
            if not _COMPLAINT.search(ln):
                continue
            ln_named = [p for p in pos if names_po(ln, p)]
            if (key in ln_named or (not ln_named and how in ("named", "general"))) \
                    and weekday_elapsed(sent, now) < COMPLAINT_HOLD_FOR:
                complaint = (f"{who} said on {day} this was already answered -- no "
                             "more automatic follow-ups on it for 3 business days")
        if ask != "schedule":
            continue

        if how == "named":
            hints = [h for ln in lines if names_po(ln, key) for h in wait_hints(ln, sent)]
            # A bare PO list under a general sentence ("...to ship 12/11\n1266050-")
            # takes that sentence's dates -- never another PO's line.
            hints = hints or [h for ln in lines if not any(names_po(ln, p) for p in pos)
                              for h in wait_hints(ln, sent)]
            hold = max(hints) if hints else None
            # Any newer reply that names this PO replaces older holds, with or
            # without dates we can read ("picked up this morning").
            reason = None
        else:
            hints = [h for ln in lines if not any(names_po(ln, p) for p in pos)
                     for h in wait_hints(ln, sent)]
            hold = min(hints) if hints else None
        if hold and now < hold:
            reason = (f"{who} wrote on {day} that there's nothing to report until "
                      f"{hold.strftime('%a %m/%d')} -- asking again then, not before")
            continue
        if how != "others" and (requested is None or sent >= requested) \
                and weekday_elapsed(sent, now) < answer_hold:
            span = "1 business day" if priority else "2 business days"
            reason = (f"{who} answered about it on {day} -- giving them {span} "
                      "before asking again")
    return complaint or reason


# ---------------------------------------------------------------------------
# Every email to Lineage, whoever writes it (JD 12/11). Belinda told us on
# 12/10 that La Mirada moved 3209214C to 0900AM/23rd with pickup 1100AM/18th;
# on 12/11 US Foods confirmed the same appointment to us, the tracker took the
# date from US Foods' email, and a session "updated" Belinda with it at 12:36:
# "I sent this information to you yesterday." The follow-up job already reads
# the thread before asking (told_to_wait); one-off sends through
# /api/email/send did not. lineage_already_said() is that check for any send.
# ---------------------------------------------------------------------------

LINEAGE_DOMAINS = ("onelineage.com", "lineagelogistics.com")
REPEAT_LOOKBACK = timedelta(days=30)
_ASK_RE = re.compile(
    r"\?|\b(?:can|could|would)\s+you\b|\bplease\s+(?:send|confirm|advise|let\s+(?:us|me)\s+know)"
    r"|\bany\s+update\b|\bdo\s+you\s+have\b|\blooking\s+for\b|\bchecking\s+in\b", re.I)
# Something we are telling them, not just asking: a shortage, a damage, a move.
_NEWS_RE = re.compile(
    r"\b(?:short|shortage|damaged?|missing|over|broken|crushed|rejected|refused|wrong|"
    r"moved|changed|rescheduled|delayed|cancel(?:l?ed)?)\b", re.I)
# News that is not a date move: a cancel, a rejection, a shortage. An email with
# one of these says more than the appointment it repeats.
_BAD_NEWS_RE = re.compile(
    r"\b(?:short|shortage|damaged?|missing|over|broken|crushed|rejected|refused|wrong|"
    r"cancel(?:l?ed)?)\b", re.I)
_PICKUP_RE = re.compile(r"\bpick(?:-?up|ing|ed|s)?\b", re.I)
# A street address in a signature ("109 West 27th Street, Suite #3B") has a
# date-looking number but states no appointment.
# Only a house number plus a street-type word, or a state and zip, counts: a
# bare "way", "floor" or 5-digit appointment number is ordinary prose.
_ADDR_RE = re.compile(
    r"\b\d{1,5}\s+(?:(?:[A-Z][\w.]*|\d+(?:st|nd|rd|th))\s+){1,3}"
    r"(?i:street|st|avenue|ave|road|rd|boulevard|blvd|drive|highway|hwy|lane|ln)\b"
    r"|\b[A-Z]{2},?\s+\d{5}(?:-\d{4})?\b")
_CLOCK_RE = re.compile(
    r"\b(?P<h>\d{1,2}):(?P<m>\d{2})\s*(?P<ap>[ap])?\.?m?\b"
    r"|\b(?P<hm>\d{1,4})\s*(?P<ap2>[ap])\.?m\.?(?![a-z])", re.I)


def is_lineage_addr(addr: str) -> bool:
    """Lineage's own domains, subdomains included."""
    d = _domain(addr)
    return any(d == x or d.endswith("." + x) for x in LINEAGE_DOMAINS)


def _clock_minutes(text: str) -> set:
    """Minutes after midnight for every clock time in `text` ("9:00 AM",
    "0900AM", "1556PM"), dates removed first."""
    out = set()
    for m in _CLOCK_RE.finditer(_DATE_TOKEN.sub(" ", text or "")):
        if m.group("h") is not None:
            h, mi, ap = int(m.group("h")), int(m.group("m")), (m.group("ap") or "").lower()
        else:
            raw, ap = m.group("hm"), (m.group("ap2") or "").lower()
            h, mi = (int(raw), 0) if len(raw) <= 2 else (int(raw[:-2]), int(raw[-2:]))
        if ap == "p" and h < 12:
            h += 12
        elif ap == "a" and h == 12:
            h = 0
        if h < 24 and mi < 60:
            out.add(h * 60 + mi)
    return out


def _line_fact(line: str):
    """(role, (month|None, day), minutes) when the line states exactly one date
    and one clock time, else None. role is "pickup" or "delivery"."""
    dates = {d for d in quote_dates(line) if d[1]}
    times = _clock_minutes(line)
    if len(dates) != 1 or len(times) != 1:
        return None
    return ("pickup" if _PICKUP_RE.search(line) else "delivery",
            next(iter(dates)), next(iter(times)))


def _same_fact(ours, theirs) -> bool:
    (r1, (m1, d1), t1), (r2, (m2, d2), t2) = ours, theirs
    return r1 == r2 and t1 == t2 and d1 == d2 and (m1 is None or m2 is None or m1 == m2)


def lineage_already_said(body_text: str, tracking: dict, cache: dict,
                         now: datetime, distributors: Optional[dict] = None,
                         reply_to: str = "") -> list:
    """POs this email to Lineage would ask or tell them about again. Each hit
    {po_number, kind, why}: kind "repeat" when every appointment the email
    states for the PO (pickup or delivery, date AND time) is what Lineage said
    in its latest dated message about it (last 30 days); kind "ask" when the
    email only asks about a PO that told_to_wait() says not to ask about yet,
    or that Lineage already confirmed delivered. An email that gives a date or
    a fact of its own is news, never an ask. When unsure, nothing is refused:
    the check exists to stop a repeat, not to hold back an update."""
    own = own_text(body_text or "")
    lines = _split_lines(own)
    named = [k for k in tracking if k and names_po(own, k)]
    msgs = list((cache or {}).get("messages", {}).values())
    threads = (cache or {}).get("threads") or {}
    # reply_to is the Graph id the send endpoint gets; the cache is keyed by
    # internetMessageId and keeps the Graph id in graph_id. Accept either.
    replied = None
    if reply_to:
        replied = (cache or {}).get("messages", {}).get(reply_to) or next(
            (m for m in msgs if reply_to in (m.get("graph_id"), m.get("id"))), None)
    hits = []
    for key in named:
        rec = tracking.get(key) or {}
        scope = [ln for ln in lines if names_po(ln, key)] if len(named) > 1 else lines
        dated = [ln for ln in scope if any(d[1] for d in quote_dates(ln))
                 and not (_ADDR_RE.search(ln) and not names_po(ln, key)
                          and not _CLOCK_RE.search(ln))]
        ours = [_line_fact(ln) for ln in dated]
        convs = {c for c, t in threads.items() if key in (t.get("po_numbers") or [])}
        pmsgs = [m for m in msgs if (m.get("conversation_id") or "") in convs
                 or names_po(own_text(m.get("text") or ""), key)]
        # Lineage's latest dated statement about the PO. Older ones were
        # replaced by it, so a date moving back to one of them is news.
        latest = None
        for m in pmsgs:
            frm = (m.get("from") or "").lower()
            sent = parse_dt(m.get("sent") or "")
            if (not is_lineage_addr(frm) or sent is None
                    or now - sent > REPEAT_LOOKBACK or is_auto_reply(m)):
                continue
            mt = own_text(m.get("text") or "")
            if not names_po(mt, key):
                continue
            others = [k for k in tracking if k != key and names_po(mt, k)]
            mscope = [ln for ln in _split_lines(mt) if not others or names_po(ln, key)]
            # A line that asks us something states nothing Lineage told us.
            told = [ln for ln in mscope if not _ASK_RE.search(ln)]
            facts = [(f, ln) for ln in told for f in [_line_fact(ln)] if f]
            if any(d[1] for ln in told for d in quote_dates(ln)) and (
                    latest is None or sent > latest[0]):
                latest = (sent, frm, facts)
        asked_us = bool(replied and is_lineage_addr(replied.get("from") or "")
                        and names_po(own_text(replied.get("text") or ""), key)
                        and _ASK_RE.search(own_text(replied.get("text") or "")))
        if (dated and all(ours) and latest and latest[2] and not asked_us
                and not any(_BAD_NEWS_RE.search(ln) for ln in scope)
                and all(any(_same_fact(o, t) for t, _ln in latest[2]) for o in ours)):
            sent, frm, facts = latest
            line = next(ln for t, ln in facts if any(_same_fact(o, t) for o in ours))
            hits.append({"po_number": key, "kind": "repeat",
                         "why": f"{person_name(frm) or frm} already told us this on "
                                f"{sent.astimezone(_ET).strftime('%a %m/%d %I:%M %p')}: "
                                f"\"{line[:140]}\""})
            continue
        if dated or any(_NEWS_RE.search(ln) for ln in scope):
            continue                       # it gives a date or a fact: not a bare ask
        if any(_ASK_RE.search(ln) for ln in scope):
            if rec.get("status") == "delivered" and rec.get("delivery_final") is not False:
                hits.append({"po_number": key, "kind": "ask",
                             "why": "already confirmed delivered "
                                    f"{(rec.get('delivered_at') or '')[:10]}"})
                continue
            appt = parse_dt(rec.get("delivery_appt") or "")
            kind = "confirm_delivery" if appt and appt < now else "schedule"
            # Same inputs as the follow-up job: this PO's threads, their POs,
            # and the shorter US Foods / Cheney hold.
            priority = is_priority_distributor(
                rec.get("distributor") or (distributors or {}).get(key) or "")
            for c in sorted(convs) or [""]:
                tpos = list(dict.fromkeys((threads.get(c) or {}).get("po_numbers") or [key]))
                cmsgs = [m for m in pmsgs if (m.get("conversation_id") or "") == c] if c else pmsgs
                why = told_to_wait(rec, kind, cmsgs, tpos, now, priority=priority)
                if why:
                    hits.append({"po_number": key, "kind": "ask", "why": why})
                    break
    return hits


# The people who answer on the Lineage threads, for a greeting and a hold
# reason that read like a person wrote them.
PEOPLE = {"bmorris@onelineage.com": "Belinda", "rwilt@onelineage.com": "Rojean",
          "dyarnold@onelineage.com": "Dylan"}


def person_name(addr: str) -> str:
    return PEOPLE.get((addr or "").strip().lower(), "")


def greeting_for(messages: list) -> str:
    """'Belinda' when she is the last Lineage person who wrote on the thread,
    else 'team' (the shared scheduling mailbox, or nobody yet)."""
    for m in sorted(messages or [], key=lambda m: m.get("sent") or "", reverse=True):
        frm = m.get("from") or ""
        if sender_may_report(frm) and not is_auto_reply(m):
            return person_name(frm) or "team"
    return "team"


def reply_subject(subject: str) -> str:
    s = (subject or "").strip()
    return s if re.match(r"^re\s*:", s, re.I) else f"RE: {s}"


def awaiting_confirmation(rec: dict, now: datetime) -> bool:
    appt = parse_dt(rec.get("delivery_appt") or "")
    return rec.get("status") == "scheduled" and bool(appt) and appt <= now


def summary(rec: dict, now: datetime) -> dict:
    """What the Pending POs tab and the follow-up task need to see."""
    last = (rec.get("events") or [{}])[-1]
    lc = _last_chase(rec)
    return {
        "carrier": rec.get("carrier") or CARRIER,
        "status": rec.get("status") or "",
        "requested_at": rec.get("requested_at") or "",
        "delivery_appt": rec.get("delivery_appt") or "",
        "delivery_appt_local": wall_time(rec.get("delivery_appt") or ""),
        "pickup_at": rec.get("pickup_at") or "",
        "delivered_at": rec.get("delivered_at") or "",
        "delivered_local": delivered_local(rec),
        "delivered_time_known": (delivered_time_known(rec)
                                 if rec.get("delivered_at") else None),
        "delivered_date_estimated": delivered_date_estimated(rec),
        "closed_reason": rec.get("closed_reason") or "",
        "confirmation_no": rec.get("confirmation_no") or "",
        "awaiting_confirmation": awaiting_confirmation(rec, now),
        # Delivered on a third-party carrier's word; Lineage still to confirm.
        "awaiting_final": awaiting_final(rec),
        "delivery_final": (rec.get("status") == "delivered" and not awaiting_final(rec)),
        "delivery_confirmed_by": rec.get("delivery_confirmed_by") or "",
        "chase_due": chase_due(rec, now),
        # Follow-ups exhausted (MAX_CHASES / MAX_CHASE_DAYS): no more emails
        # go out; a person has to call Lineage or the DC.
        "needs_human": needs_human(rec, now),
        "needs_human_reason": chase_exhausted(rec, now),
        "last_chased_at": lc.isoformat() if lc else "",
        "chase_count": len(rec.get("chases") or []),
        "last_event": {"event": last.get("event", ""),
                       "quote": (last.get("evidence") or {}).get("quote", ""),
                       "sender": (last.get("evidence") or {}).get("sender", ""),
                       "sent": (last.get("evidence") or {}).get("sent", "")},
        "thread_subject": (rec.get("thread") or {}).get("subject", ""),
        "destination": (rec.get("request") or {}).get("address", ""),
    }


# ---------------------------------------------------------------------------
# Reading a delivery confirmation on the SERVER (no scheduled task needed)
# ---------------------------------------------------------------------------
# Until 11/4 only the twice-a-weekday cloud task read Lineage's replies, so a
# confirmation that landed at 10:30 AM sat until 3:22 PM (a Friday-evening
# one until Monday), and one the task misread never landed at all: 7728445G
# (Zebulon) showed "Awaiting delivery confirmation" for two days after
# Belinda's 11/2 detention notice gave its arrival and departure times, and
# the server kept asking her about it. The server now reads the plain,
# unambiguous confirmations itself every time it syncs the threads (every
# 20 minutes, scheduler.py). Anything hedged, partial or about several POs
# at once is left for the task / a person -- a wrong "delivered" releases a
# PO into on-hand, a missed one only waits for the next read.

_CONFIRM = re.compile(r"\bdelivered\b", re.I)
# Words that make a "delivered" line a question, a plan or a problem.
_HEDGE = re.compile(
    r"n't\b|\?|\b(?:not|never|no|if|whether|confirm|confirming|can|could|would|"
    r"please|will|to\s+be|waiting|pending|yet|missed|reschedul\w*|attempt\w*|"
    r"expected|should|eta|when|once|until|before|tomorrow|tonight)\b", re.I)
# Words that put the whole message beyond a plain confirmation.
_PROBLEM = re.compile(
    r"\b(?:partial\w*|short\w*|damag\w*|refus\w*|reject\w*|overage|missing|"
    r"not\s+delivered|undeliver\w*|returned|claim|wrong|remaining|left\s+on)\b",
    re.I)
# A "delivered" that is not a delivery to the receiving dock, or not all of it
# (2026-11 review: any unhedged "delivered" sentence released the WHOLE PO):
#   "delivered to our terminal / the cross-dock / the carrier / a driver"
#   "delivered 18 of 20 pallets", "only 18 pallets delivered",
#   "delivered, but ..."
_NOT_FULL = re.compile(
    r"\bdelivered\s+to\s+(?:our|the|a)\s+(?:terminal|cross.?dock|carrier|driver)\b|"
    r"\b\d+\s+of\s+\d+\b|\bonly\b|\bbut\b", re.I)
# Not a delivery at all yet -- and it holds back the rest of the message the
# way a hedged "delivered" line does.
_NOT_YET = re.compile(r"\bout\s+for\s+delivery\b", re.I)
_ARRIVAL = re.compile(r"^\s*Arrival\s+Time\s*:\s*(\S.*?)\s*$", re.I | re.M)
# The truck is AT the receiving dock: "Per dispatch, \"the driver is on site
# for waiting to unload.\"" (Belinda, Fri 11/13 3:43 PM ET, PO 7135734C -- La
# Mirada). The load has reached the DC; only the unload is left. Before
# 11/16 nothing but the word "delivered" counted, so the PO sat held all
# weekend and was chased again Monday.
_ON_SITE = re.compile(
    r"\b(?:driver|truck|trailer|load|carrier)\b[^.?!]{0,40}?"
    r"\b(?:on[\s-]?site|at\s+the\s+(?:dock|door|receiver)|checked[\s-]+in)\b",
    re.I)
_ON_SITE_HEDGE = re.compile(
    r"n't\b|\?|\b(?:not|never|no|if|whether|will|should|expected|eta|when|once|"
    r"until|before|tomorrow|tonight|yet|scheduled|appt|appointment)\b", re.I)
# An "on site" line about the PICKUP end -- the truck at H&H's Woodside dock
# to load ("Per dispatch, the driver is on site for pickup.", "The driver is
# on site at Woodside to load.", "Truck is checked in at the bakery for
# pickup") -- is not the truck at the receiving dock (2026-12 review: those
# lines released the PO into on-hand the day it LEFT).
_ON_SITE_PICKUP = re.compile(
    r"\bpick(?:ed|ing)?[\s-]?ups?\b|\bto\s+load\b|\bfor\s+load(?:ing)?\b|"
    r"\bloading\b|\bloaded\b|\bwoodside\b|\bbakery\b|\borigin\b|\bshipper\b|"
    r"\bh\s*&\s*h\b", re.I)
_DEPARTURE = re.compile(r"^\s*Departure\s+Time\s*:\s*\S", re.I | re.M)
_SENTENCE = re.compile(r"[^\n.!?]+(?:[.!](?!\d)|$)", re.M)
# A line that opens with its own PO number ("9314683Y-had to reach out ...",
# "PO 1220440: shows delivered") speaks for that PO alone.
_PO_LED = re.compile(r"^\s*(?:PO\s*#?\s*:?\s*)?(?=[A-Z0-9]*\d)[A-Z0-9]{5,16}\s*[-\u2013\u2014:]",
                     re.I)

_STATE_ZONES = {
    **{s: "America/New_York" for s in ("NY", "NJ", "CT", "MA", "PA", "MD", "DE",
                                        "DC", "VA", "NC", "SC", "GA", "FL", "OH",
                                        "MI", "IN")},
    **{s: "America/Chicago" for s in ("IL", "TX", "TN", "WI", "MN", "MO", "AL",
                                       "MS", "LA", "AR", "OK", "KS", "IA")},
    **{s: "America/Denver" for s in ("CO", "UT", "NM", "AZ")},
    **{s: "America/Los_Angeles" for s in ("CA", "WA", "OR", "NV")},
}


_EAST_TN = re.compile(r"\b(?:alcoa|knoxville|maryville|chattanooga)\b", re.I)


def dock_zone(*places: str) -> str:
    """IANA zone of the receiving dock from an address or a "City, ST"
    warehouse label; Eastern when nothing says."""
    for p in places:
        # East Tennessee (Alcoa / Knoxville) keeps Eastern time; the state
        # table below would put it an hour off.
        if _EAST_TN.search(str(p or "")):
            return "America/New_York"
        for st in re.findall(r"\b([A-Z]{2})\b\.?\s*(?:\d{5})?\s*$|,\s*([A-Z]{2})\b",
                             str(p or "")):
            for s in st:
                if s in _STATE_ZONES:
                    return _STATE_ZONES[s]
    return "America/New_York"


def _clock(quote: str) -> Optional[tuple]:
    """(hour, minute) a confirmation line states, or None. "0800AM", "543AM",
    "8:00 AM", "1556PM", "1225" (24-hour, only next to a date)."""
    rest = _DATE_TOKEN.sub(" ", quote or "")
    m = re.search(r"\b(\d{1,2}):(\d{2})\s*(a\.?m\.?|p\.?m\.?)?(?![a-z])", rest, re.I) \
        or re.search(r"\b(\d{1,4})\s*(a\.?m\.?|p\.?m\.?)(?![a-z])", rest, re.I)
    if m and ":" in m.group(0):
        h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "")
    elif m:
        digits, ap = m.group(1), m.group(2)
        h, mi = (int(digits), 0) if len(digits) <= 2 else (int(digits[:-2]), int(digits[-2:]))
    else:
        mm = _MILITARY_TIME.search(rest) if _DATE_TOKEN.search(quote or "") else None
        if not mm:
            return None
        h, mi, ap = int(mm.group(0)[:2]), int(mm.group(0)[2:]), ""
    ap = ap.lower().replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    return (h, mi) if 0 <= h <= 23 and 0 <= mi <= 59 else None


def _day(quote: str, sent_local: datetime) -> Optional[datetime]:
    """The (naive) calendar day a line states, resolved against the day the
    message was sent: "2nd" -> this month or last; "11/2" -> this year or last.
    Never later than the send day."""
    qd = quote_dates(quote)
    if not qd:
        # "delivered today" / "delivered yesterday": relative to the send day
        if re.search(r"\btoday\b", quote or "", re.I):
            return datetime(sent_local.year, sent_local.month, sent_local.day)
        if re.search(r"\byesterday\b", quote or "", re.I):
            return (datetime(sent_local.year, sent_local.month, sent_local.day)
                    - timedelta(days=1))
        return None
    mo, d = qd[0]
    y = sent_local.year
    if mo is None:
        mo = sent_local.month
        if d > sent_local.day:
            mo -= 1
            if mo == 0:
                mo, y = 12, y - 1
    try:
        day = datetime(y, mo, d)
    except ValueError:
        return None
    if day.date() > sent_local.date():
        try:
            day = datetime(y - 1, mo, d)
        except ValueError:
            return None
    return day


def confirmation_lines(text: str) -> list:
    """Plain delivery confirmations in a message's own words, as (line, kind):
    "delivered" for "This shows delivered 0900AM/22nd" / "7236706H-delivered"
    / "This load delivered 11/2"; "arrival" for a detention notice's
    "Arrival Time: 543AM/2nd" (it only exists once the truck unloaded, and
    only counts next to a Departure time). Empty when the message hedges or
    reports a problem anywhere.

    A hedged line that opens with its own PO number holds back only that PO
    (Belinda 11/12: "064511780513-shows delivered / 1220440-shows delivered /
    9314683Y-had to reach out to dispatch to confirm if delivered" -- the
    third line used to discard the first two). The other lines then count
    only when they, too, name their PO."""
    own = own_text(text or "")
    if _PROBLEM.search(own):
        return []
    out = []
    scoped_hedge = False
    for raw in _SENTENCE.findall(own):
        line = raw.strip().strip(".!").strip()
        if (line and not _CONFIRM.search(line) and _ON_SITE.search(line)
                and not _ON_SITE_HEDGE.search(line)
                and not _ON_SITE_PICKUP.search(line)):
            out.append((line, "on_site"))
            continue
        if not line or not (_CONFIRM.search(line) or _NOT_YET.search(line)):
            continue
        if _HEDGE.search(line) or _NOT_FULL.search(line) or _NOT_YET.search(line):
            if _PO_LED.match(line):
                scoped_hedge = True   # that PO is left to a reader; the rest stand
                continue
            return []            # one hedged "delivered" line: leave it to a reader
        out.append((line, "delivered"))
    if scoped_hedge:
        out = [(ln, k) for ln, k in out if _PO_LED.match(ln)]
    if _DEPARTURE.search(own):
        for m in _ARRIVAL.finditer(own):
            line = m.group(0).strip()
            if quote_dates(line):
                out.append((line, "arrival"))
    return out


def delivered_quote_problem(quote: str, text: str) -> str:
    """Why a "delivered" event's quote can't release a PO, or "".

    quote_in_text only proves the words are in the message; stitched with
    "..." or cut out of a hedged sentence they can say the opposite ("has
    not delivered yet. Appointment is set for 10/21" passed, 2026-12
    review). A delivery is released only on a quote that is one contiguous
    piece of text holding a whole line confirmation_lines() accepts in that
    same message -- which already refuses a message that hedges or reports a
    problem anywhere -- and that adds no hedge of its own around it."""
    q = quote or ""
    if re.search(r"\.\.\.+|\u2026", q):
        return "a delivery quote must be one contiguous line (no '...' joins)"
    nq = norm_text(q)
    if _PROBLEM.search(nq) or _NOT_YET.search(nq):
        return "the quote reports a problem or says it hasn't delivered"
    core = nq.strip(" .!'\"")
    for line, kind in confirmation_lines(text or ""):
        nl = norm_text(line).strip(" .!'\"")
        if not nl or not core:
            continue
        if nl not in nq:
            # A piece of the line ("this shows delivered 10/07" out of "Yes,
            # this shows delivered 10/07") still counts if it keeps what
            # makes the line a confirmation, and every date the line gives.
            if core not in nl or len(core) < 8:
                continue
            says = {"delivered": _CONFIRM, "on_site": _ON_SITE,
                    "arrival": _ARRIVAL}.get(kind)
            if says is not None and not says.search(core):
                continue
            if sorted(quote_dates(core)) != sorted(quote_dates(nl)):
                continue
        hedge = {"delivered": _HEDGE, "on_site": _ON_SITE_HEDGE}.get(kind)
        if hedge is not None and hedge.search(nq):
            continue
        if kind == "delivered" and _NOT_FULL.search(nq):
            continue
        if kind == "on_site" and _ON_SITE_PICKUP.search(nq):
            continue
        return ""
    return ("the quote isn't a plain delivery confirmation in that message "
            "(hedged, partial, about a pickup, or not a whole confirmation line)")


def delivered_at_from(line: str, sent: str, zone: str,
                      appt: str = "") -> Optional[tuple]:
    """(delivered_at ISO, time_known) for a confirmation line, or None.
    A stated day (+ time when given, in the dock's zone); no day -> the
    appointment's day, if the appointment had passed when the line was sent."""
    from zoneinfo import ZoneInfo
    sent_dt = parse_dt(sent)
    if sent_dt is None:
        return None
    tz = ZoneInfo(zone)
    sent_local = sent_dt.astimezone(tz)
    line = delivery_part(line) or line   # "picked up 1556PM/13th, delivered 0651AM/21st"
    day = _day(line, sent_local)
    if day is None:
        a = parse_dt(appt)
        if a is None or a > sent_dt:
            return None
        return a.astimezone(tz).strftime("%Y-%m-%d"), False
    clk = _clock(line)
    if clk is None:
        return day.strftime("%Y-%m-%d"), False
    local = day.replace(hour=clk[0], minute=clk[1]).replace(tzinfo=tz)
    if local > sent_local + DELIVERED_FUTURE_SLACK:
        return None
    return local.isoformat(timespec="seconds"), True


def on_site_at(sent: str, zone: str) -> Optional[tuple]:
    """(delivered_at ISO, time_known) for an "on site" line: the moment it
    was SENT, in the dock's zone -- the truck was at the door by then.
    Dispatch relays it minutes after check-in, so the time is the best one
    anyone will state; a later "delivered <time>" still wins (it is read
    first: a stated day outranks this)."""
    from zoneinfo import ZoneInfo
    sent_dt = parse_dt(sent)
    if sent_dt is None:
        return None
    return sent_dt.astimezone(ZoneInfo(zone)).isoformat(timespec="seconds"), True


def states_a_day(line: str) -> bool:
    """Does a confirmation line say WHEN it delivered (a date, "today",
    "yesterday")? "9314683Y-delivered" doesn't."""
    part = delivery_part(line) or line or ""
    return bool(quote_dates(part)) or bool(
        re.search(r"\b(?:today|yesterday)\b", part, re.I))


def delivered_by_sent_day(sent: str, zone: str) -> Optional[str]:
    """For a confirmation that gives no delivery day and has no passed
    appointment to fall back on: the day (dock zone) the confirmation was
    sent -- the LATEST the PO can have arrived. The record is flagged
    delivered_date_estimated.

    JD 11/12: "it's more important that it's marked as arrived than getting
    the exact arrival date correct, which can always be corrected later."
    Before this, Belinda's "9314683Y-delivered" (Chicago, no appointment ever
    booked) left the PO held in Pending with nothing left to chase.

    Late, not early: a count taken before the truck could have arrived must
    never look like it already holds the PO (it would swallow the receipt).
    A later message that states the day replaces it (_server_confirmations),
    and the Freight tab doesn't learn transit from it (lead_times)."""
    from zoneinfo import ZoneInfo
    sent_dt = parse_dt(sent)
    if sent_dt is None:
        return None
    return sent_dt.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d")


def delivered_date_estimated(rec: dict) -> bool:
    """Is the record's delivery DAY an estimate (delivered_by_sent_day) rather
    than one Lineage / the DC stated? The stored flag wins. A record confirmed
    before the flag existed is read off its quote (no migration), like
    delivered_time_known: no day stated and no appointment to have dated it
    -- 9314683Y, posted by hand 11/12 off "9314683Y-delivered"."""
    rec = rec or {}
    if rec.get("status") != "delivered" or not rec.get("delivered_at"):
        return False
    flag = rec.get("delivered_date_estimated")
    if isinstance(flag, bool):
        return flag
    q = _last_delivered_quote(rec)
    return bool(q) and not states_a_day(q) and not rec.get("delivery_appt")


# ---------------------------------------------------------------------------
# Appointment changes the server reads itself (2026-11-10)
# ---------------------------------------------------------------------------
# JD: "I want these updated arrival dates to automatically get updated in the
# dashboard as they are sent." Miss that prompted it: Cheney's Marbel Fox wrote
# "We show this PO scheduled for 11/11 at 8:30 AM" on a one-off
# "PO 064511780513 - Delivery appointment help" thread; the Pending tab kept
# Lineage's earlier 11/18 because only the twice-daily task read schedules,
# and it only reads the Quote and Schedule threads. Like confirmation_lines,
# only FIRM statements are read: a request, a question or a conditional
# ("if you are able ... otherwise 11/18") is left for a person -- a wrong
# appointment date is cosmetic (the PO stays held either way), a guessed one
# from a conditional is not worth showing.

_APPT_CUE = re.compile(
    r"\b(?:scheduled|rescheduled|appointment|appt|moved\s+to|pushed\s+to|"
    r"set\s+for|booked|will\s+(?:now\s+)?deliver|delivering|deliver(?:s|y)?\s+(?:on|for))\b",
    re.I)
_APPT_HEDGE = re.compile(
    r"\?|n't\b|\b(?:if|unless|otherwise|whether|request\w*|ask\w*|can|could|"
    r"would|please|try\w*|hop\w*|possible|possibly|tentative\w*|pending|maybe|"
    r"not|no|need\w*|want\w*|prefer\w*|instead\s+of|was\s+given|received|"
    r"capacity|delivered|picked)\b", re.I)


_PICKUP_CUE = re.compile(r"\bpick(?:ed|ing)?[\s-]?up", re.I)
_DELIVERY_WORD = re.compile(r"\bdeliver\w*", re.I)


def delivery_part(line: str) -> str:
    """The part of a line that is about the DELIVERY. Belinda puts both on one
    line -- "014511780511-pickup 1100AM/16th and delivery is set for
    1000AM/18th" -- and the first date / time there is the pickup (11/11: the
    server booked the 11/16 11:00 pickup as the delivery appointment, and
    re-booked it on every sync after the task corrected it). A line with no
    pickup cue is all delivery; one with a pickup cue is read from its first
    "deliver..." word up to the next pickup cue; "" when it has no delivery
    word at all (a pickup time is not a delivery appointment)."""
    line = line or ""
    if not _PICKUP_CUE.search(line):
        return line
    d = _DELIVERY_WORD.search(line)
    if not d:
        return ""
    p = _PICKUP_CUE.search(line, d.end())
    return line[d.start():p.start() if p else len(line)]


def appointment_lines(text: str) -> list:
    """Firm delivery-appointment statements in a message's own words:
    "We show this PO scheduled for 11/11 at 8:30 AM", "Appointment: 10/19/2026
    8:00 AM", "Delivery moved to 0830AM/18th". Each line must state a day
    (in its delivery part -- see delivery_part). A hedged / conditional /
    requesting line is skipped, and a message whose firm lines disagree on the
    day is skipped whole (ambiguous)."""
    own = own_text(text or "")
    if _PROBLEM.search(own):
        return []
    out = []
    for raw in re.split(r"[\n]|(?<=[.!?])\s+(?=[A-Z])", own):
        line = raw.strip().strip(".!").strip()
        if not line or len(line) > 220:
            continue
        if not (_APPT_CUE.search(line) and quote_dates(delivery_part(line))):
            continue
        if _APPT_HEDGE.search(line):
            continue
        out.append(line)
    days = {quote_dates(delivery_part(l))[0] for l in out}
    return out if len(days) == 1 else []


def appointment_from(line: str, sent: str, zone: str,
                     current_appt: str = "") -> Optional[str]:
    """ISO appointment (dock zone offset) for an appointment line, or None.
    The day is resolved FORWARD from the send day ("18th" sent 11/9 -> 11/18;
    "1/4" sent 12/28 -> next January). With no time stated, the current
    appointment's time is kept; with neither, nothing is read."""
    from zoneinfo import ZoneInfo
    sent_dt = parse_dt(sent)
    if sent_dt is None:
        return None
    tz = ZoneInfo(zone)
    s = sent_dt.astimezone(tz)
    line = delivery_part(line)       # never the pickup's day / time
    qd = quote_dates(line)
    if not qd:
        return None
    mo, d = qd[0]
    y = s.year
    if mo is None:
        mo = s.month
        if d < s.day:
            mo += 1
            if mo == 13:
                mo, y = 1, y + 1
    elif (mo, d) < (s.month, s.day) and (s.month - mo) % 12 > 2:
        y += 1                       # "1/4" written in late December
    try:
        day = datetime(y, mo, d)
    except ValueError:
        return None
    clk = _clock(line)
    if clk is None:
        cur = parse_dt(current_appt)
        if cur is None:
            return None
        cur = cur.astimezone(tz)
        clk = (cur.hour, cur.minute)
    local = day.replace(hour=clk[0], minute=clk[1]).replace(tzinfo=tz)
    if local < s - timedelta(days=1):
        return None                  # a past day isn't a new appointment
    return local.isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Planned pickups from Woodside, read by the server (2026-11-17)
# ---------------------------------------------------------------------------
# JD: Gabo "only needs to know which PO is getting picked up from the Woodside
# Bakery and which date to prepare the POs for departure". Belinda writes
# "PO#014511780511-Pickup 1100AM/16th and delivery 1000AM/18th"; Rojean
# "Driver will arrive at 1000AM/18th for pickup". Firm lines only, like
# appointment_lines.

_PICKUP_HEDGE = re.compile(
    r"\?|n't\b|\b(?:if|unless|otherwise|whether|request\w*|ask\w*|can|could|"
    r"would|please|try\w*|hop\w*|possible|possibly|tentative\w*|pending|maybe|"
    r"not|no|need\w*|want\w*|prefer\w*|instead\s+of|picked|arrived|loaded|"
    r"delivered)\b", re.I)


def pickup_part(line: str) -> str:
    """The part of a line about the PICKUP: from the pickup cue to the next
    "deliver..." word; if no date follows the cue ("arrive at 1000AM/18th for
    pickup"), the words before it, back to the previous delivery word."""
    line = line or ""
    m = _PICKUP_CUE.search(line)
    if not m:
        return ""
    d = _DELIVERY_WORD.search(line, m.end())
    after = line[m.start():d.start() if d else len(line)]
    if quote_dates(after):
        return after
    before_start = 0
    for dm in _DELIVERY_WORD.finditer(line, 0, m.start()):
        before_start = dm.end()
    return line[before_start:m.end()]


def pickup_lines(text: str) -> list:
    """Firm pickup-date statements in a message's own words. A message whose
    firm pickup lines disagree on the day is skipped whole."""
    own = own_text(text or "")
    out = []
    for raw in re.split(r"[\n]|(?<=[.!?])\s+(?=[A-Z])", own):
        line = raw.strip().strip(".!").strip()
        if not line or len(line) > 220:
            continue
        part = pickup_part(line)
        if not (part and quote_dates(part)):
            continue
        if _PICKUP_HEDGE.search(line):
            continue
        out.append(line)
    days = {quote_dates(pickup_part(l))[0] for l in out}
    return out if len(days) == 1 else []


def pickup_from(line: str, sent: str) -> Optional[str]:
    """ISO pickup (Woodside time) for a pickup line, or None. Day resolved
    forward from the send day; no time stated -> date only."""
    from zoneinfo import ZoneInfo
    sent_dt = parse_dt(sent)
    if sent_dt is None:
        return None
    tz = ZoneInfo(PICKUP_ORIGIN_TZ)
    s = sent_dt.astimezone(tz)
    part = pickup_part(line)
    qd = quote_dates(part)
    if not qd:
        return None
    mo, d = qd[0]
    y = s.year
    if mo is None:
        mo = s.month
        if d < s.day:
            mo += 1
            if mo == 13:
                mo, y = 1, y + 1
    elif (mo, d) < (s.month, s.day) and (s.month - mo) % 12 > 2:
        y += 1
    try:
        day = datetime(y, mo, d)
    except ValueError:
        return None
    if day.date() < (s - timedelta(days=1)).date():
        return None                  # a past day isn't a planned pickup
    clk = _clock(part)
    if clk is None:
        return day.date().isoformat()
    return day.replace(hour=clk[0], minute=clk[1], tzinfo=tz).isoformat(timespec="seconds")


def pickup_notice_to() -> tuple:
    env = [a.strip() for a in os.environ.get("PICKUP_NOTICE_TO", "").split(",") if a.strip()]
    return tuple(env) or PICKUP_NOTICE_TO_DEFAULT


def pickup_label(raw: str) -> str:
    """'2026-11-16T11:00:00-05:00' -> 'Monday 11/16, 11:00 AM'; a date only ->
    'Monday 11/16'."""
    local = wall_time(raw or "")
    if len(local) < 10:
        return raw or ""
    try:
        day = datetime.fromisoformat(local[:10])
    except ValueError:
        return local
    out = f"{day.strftime('%A')} {day.month}/{day.day}"
    if len(local) >= 16 and local[11:16] != "00:00":
        h, mi = int(local[11:13]), int(local[14:16])
        out += f", {h % 12 or 12}:{mi:02d} {'AM' if h < 12 else 'PM'}"
    return out


def pickup_notice(items: list) -> tuple:
    """(subject, body) for the bakery. items: [{po_number, distributor,
    warehouse, total_cs, pickup_at, previous}] -- previous is the pickup the
    bakery was last told about ('' for a new one)."""
    items = sorted(items, key=lambda i: (i.get("pickup_at") or "", i["po_number"]))
    if len(items) == 1:
        it = items[0]
        subject = (f"{'UPDATED ' if it.get('previous') else ''}Woodside pickup: PO "
                   f"{it['po_number']} - {pickup_label(it['pickup_at'])}")
    else:
        subject = f"Woodside pickups: {len(items)} POs"
    lines = []
    for it in items:
        where = ", ".join(x for x in (it.get("distributor"), it.get("warehouse")) if x)
        cs = it.get("total_cs") or 0
        line = (f"- PO {it['po_number']}"
                + (f" ({where})" if where else "")
                + (f", {int(cs) if float(cs).is_integer() else cs} cases" if cs else "")
                + f": pickup {pickup_label(it['pickup_at'])}")
        if it.get("previous"):
            line += f"  (CHANGED - was {pickup_label(it['previous'])})"
        lines.append(line)
    body = ("Hi Gabo,\n\nLineage has scheduled the following pickup"
            + ("s" if len(items) > 1 else "") + " from the Woodside bakery. "
            "Please have the PO" + ("s" if len(items) > 1 else "")
            + " ready for departure:\n\n" + "\n".join(lines) + "\n\n" + SIGNATURE)
    return subject, body
