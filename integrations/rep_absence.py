"""Who is out of office, until when, and who covers for them.

A warehouse rep's automatic reply already says all three. Tom Foley's, on
2026-12-24: "out of the office the week of the 28th and returning January 4th.
Rob Hanson will be covering emails. ROBERT.HANSON@usfoods.com". Nobody read it,
so a week later the alert said only "Houston has not sent a count in 8 days".

The mailbox scan calls note() for every automatic reply. The alert email uses
for_warehouse() to name the person to ask instead, and the report parsers use
cover_for() so the cover's own report lands on the right warehouse.

Trust: only an auto-reply from a rep in the registry counts, and only a cover
at the same company (same email domain). A cover stops being trusted
COVER_GRACE_DAYS after the rep is back.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

COVER_GRACE_DAYS = 3
UNDATED_DAYS = 7        # an auto-reply with no return date counts this long
KEEP_DAYS = 45

_MONTHS = {m: i + 1 for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
     "nov", "dec"))}
_DAY = (r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
        r"(?P<d>\d{1,2})(?:st|nd|rd|th)?|(?P<m2>\d{1,2})/(?P<d2>\d{1,2})(?:/\d{2,4})?)")
_BACK_RE = re.compile(r"\b(?:return(?:ing|s)?|back|until|till)\b[^\n]{0,40}?\b" + _DAY,
                      re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_COVER_WORD_RE = re.compile(
    r"\bcover(?:ing|age)?\b|\bcontact\b|\breach out\b|\bassist|\bin my absence\b"
    r"|\bimmediate\b|\burgent\b", re.I)
_COVER_NAME_RE = re.compile(
    r"\b([A-Z][a-z]+(?: [A-Z][a-z'-]+)+) (?:will be |is |will )?cover")


def _path():
    import inventory_tracker as it
    return it.DATA_DIR / "rep_absences.json"


def _load() -> dict:
    import inventory_tracker as it
    rec = it._read_json(_path(), {})
    return rec if isinstance(rec, dict) else {}


def _dt(raw):
    try:
        d = datetime.fromisoformat(str(raw or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def return_date(text: str, received: datetime) -> str:
    """"YYYY-MM-DD" the sender says they are back, or ""."""
    m = _BACK_RE.search(text or "")
    if not m:
        return ""
    mon = _MONTHS[m["mon"].lower()] if m["mon"] else int(m["m2"])
    day = int(m["d"] or m["d2"])
    for year in (received.year, received.year + 1):
        try:
            d = date(year, mon, day)
        except ValueError:
            return ""
        if d >= received.date():
            # "back" more than four months out is a misread, not a holiday
            return d.isoformat() if (d - received.date()).days <= 120 else ""
    return ""


def cover_of(text: str, own_address: str) -> dict:
    """{"name", "email"} of the colleague who covers, or {}."""
    own = (own_address or "").lower()
    domain = own.rsplit("@", 1)[-1]
    if not _COVER_WORD_RE.search(text or ""):
        return {}
    for raw in _EMAIL_RE.findall(text or ""):
        addr = raw.lower().strip(".'")
        if addr == own or addr.rsplit("@", 1)[-1] != domain:
            continue
        nm = _COVER_NAME_RE.search(text)
        name = nm.group(1) if nm else " ".join(
            p.capitalize() for p in re.split(r"[._]", addr.split("@")[0]) if p)
        return {"name": name[:60], "email": addr}
    return {}


def note(sender: str, subject: str, text: str, received: str) -> bool:
    """Record one automatic reply. True when it changed what is on file."""
    from integrations.rep_registry import warehouses_for_address
    addr = (sender or "").strip().lower()
    got = _dt(received)
    if got is None or not warehouses_for_address(addr):
        return False
    until, cover = return_date(text, got), cover_of(text, addr)
    if not until and not cover:
        return False                      # a bounce, or an unreadable one
    rec = {"received": got.strftime("%Y-%m-%dT%H:%M:%SZ"), "until": until,
           "cover": cover}
    import inventory_tracker as it
    with it.data_lock():
        data = _load()
        old = data.get(addr) or {}
        if old == rec or str(old.get("received") or "") > rec["received"]:
            return False
        data[addr] = rec
        cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
        data = {k: v for k, v in data.items()
                if (_dt((v or {}).get("until") or (v or {}).get("received"))
                    or cutoff) >= cutoff or k == addr}
        it._write_json(_path(), data)
    return True


def _active(rec: dict, now: datetime, grace: int = 0) -> bool:
    got = _dt((rec or {}).get("received"))
    if got is None or got > now + timedelta(hours=1):
        return False
    if rec.get("until"):
        return now.date().isoformat() < (
            date.fromisoformat(rec["until"]) + timedelta(days=grace)).isoformat()
    return now - got <= timedelta(days=UNDATED_DAYS + grace)


def for_warehouse(warehouse: str, now: datetime | None = None) -> dict:
    """{"name", "email", "until", "cover": {...}} when EVERY rep we chase for
    this warehouse is away; else {}."""
    from integrations.rep_registry import chase_recipients, person_names
    now = now or datetime.now(timezone.utc)
    reps = chase_recipients(warehouse)
    if not reps:
        return {}
    data = _load()
    away = [(r, data.get(r)) for r in reps if _active(data.get(r) or {}, now)]
    if len(away) != len(reps):
        return {}
    addr, rec = away[0]
    return {"name": person_names().get(addr, addr), "email": addr,
            "until": rec.get("until") or "", "cover": rec.get("cover") or {}}


def covers(now: datetime | None = None) -> dict:
    """{cover's email: warehouse} for everyone standing in right now. Left
    out, because the mail would not say which warehouse it is about: the cover
    of a rep with several warehouses, and one person covering for reps at
    different warehouses. Their count then raises "unknown rep" instead."""
    from integrations.rep_registry import warehouses_for_address
    now = now or datetime.now(timezone.utc)
    seen: dict = {}
    for addr, rec in _load().items():
        cover = ((rec or {}).get("cover") or {}).get("email")
        if cover and _active(rec, now, COVER_GRACE_DAYS):
            seen.setdefault(cover, set()).update(warehouses_for_address(addr))
    return {c: next(iter(whs)) for c, whs in seen.items() if len(whs) == 1}


def cover_for(address: str, now: datetime | None = None) -> tuple:
    """(distributor, warehouse) a stand-in is reporting for, or (None, None).
    Never raises: a scan must not fail on this."""
    try:
        from integrations.rep_registry import distributor_of
        wh = covers(now).get((address or "").strip().lower())
        return (distributor_of().get(wh), wh) if wh else (None, None)
    except Exception:  # noqa: BLE001
        return None, None
