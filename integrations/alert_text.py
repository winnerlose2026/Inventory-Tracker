"""Turns feed-health issues into something a person can act on.

core.feed_health stores what the code saw ("partial parse: ... NO usage column
was found"). This module decides, for each issue, WHO it is for and says it in
plain words. Three tiers:

  now      JD has to do something today. Emailed as soon as it appears.
  soon     JD has to do something this week. Waits for the morning email.
  tracker  The software's problem, not JD's: a layout it could not read, a
           download it will retry. Never emails on its own. After
           AUTOFIX_DAYS without clearing it is promoted to "soon", so nothing
           is hidden for good.

describe() returns {tier, group, title, why, do, link}. Issues with the same
``group`` are one line in the email: the Plainfield letter was three issues
(po-parse, scan-po-failure, unparsed) and three separate emails a day.

Adding a new issue key? Add a rule here. A key with no rule still shows up,
cleaned of code names: "now" when its severity is error, else "soon".
"""
from __future__ import annotations

import re
import urllib.parse
from datetime import date, datetime, timezone

NOW, SOON, TRACKER = "now", "soon", "tracker"
AUTOFIX_DAYS = 3
_ASK_CLAUDE = ("Open a chat in the Unified Inventory List project and say "
               "“fix the tracker alert: {title}”.")

# "-- add them to module.CONSTANT", "(expected Cases / ...)", "Headers seen: ..."
_CODE_TAIL_RE = re.compile(
    r"\s*(?:--|—)\s*add (?:them|it) to [\w.]+|\s*Headers seen:.*$"
    r"|\s*\(expected [^)]*\)|\s*\((?:see server log)\)|\s*-- see server log", re.S)


def _dt(raw):
    try:
        d = datetime.fromisoformat(str(raw or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def clean(message: str) -> str:
    """The stored message without code names and column dumps."""
    text = _CODE_TAIL_RE.sub("", str(message or "")).replace(" -- ", ". ")
    text = " ".join(text.split()).strip(" .")
    text = re.sub(r"(\. )([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    return (text[:1].upper() + text[1:] + ".") if text else ""


def day_words(iso: str, weekday: bool = False) -> str:
    try:
        d = date.fromisoformat(str(iso)[:10])
    except ValueError:
        return ""
    out = f"{d.strftime('%b')} {d.day}"
    return f"{d.strftime('%a')}, {out}" if weekday else out


def _mailto(to: str, subject: str, body: str) -> str:
    q = urllib.parse.urlencode({"subject": subject, "body": body},
                               quote_via=urllib.parse.quote)
    return f"mailto:{urllib.parse.quote(to, safe='@')}?{q}"


def _first(name: str) -> str:
    return (name or "").split(" ")[0]


def _subject_in(msg: str) -> str:
    m = re.search(r"""PO PDF '([^']+)'|["']([^"']{4,120})["']\s+from""", msg)
    return next((g for g in (m.groups() if m else ()) if g), "")


def _sender_in(msg: str) -> str:
    m = re.search(r"from ([\w.+-]+@[\w.-]+\.\w+)", msg)
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# Rules: fn(key, message, now) -> partial dict
# ---------------------------------------------------------------------------

def _warehouse_stale(key, msg, now):
    from integrations.rep_absence import for_warehouse
    from integrations.rep_registry import (CHASE_HOUSTON_SCREENSHOT, WAREHOUSES,
                                           chase_recipients, person_names)
    wh = key.split(":", 1)[1]
    m = re.search(r"in (\d+) days? \(last: ([\d-]+)\)", msg)
    days, last = (m.group(1), day_words(m.group(2))) if m else ("8+", "")
    city = wh.split(",")[0]
    out = {"tier": SOON, "title": f"{city}’s count is {days} days old",
           "why": (f"Last count: {last}. " if last else "")
                  + f"Until a new one arrives, {city}’s on-hand is an estimate."}
    screenshot = (WAREHOUSES.get(wh) or {}).get("chase_variant") == CHASE_HOUSTON_SCREENSHOT
    ask = (f"Could you send the current on-hand and weekly usage for our H&H "
           f"bagels in {city}?"
           + (" A screenshot of the buyer screen is perfect." if screenshot else ""))
    away = for_warehouse(wh, now)
    if away:
        name, cover = away["name"], away["cover"]
        back = day_words(away["until"], weekday=True)
        out["why"] = (f"{name} is out of office" + (f" until {back}" if back else "")
                      + ". " + out["why"])
        if cover:
            who = cover["name"]
            out["do"] = (f"Email {who}, who is covering for {_first(name)}"
                         + (f", or wait for {_first(name)} on {back}." if back else "."))
            out["link"] = (f"Email {_first(who)}", _mailto(
                cover["email"], f"H&H Bagels: {city} inventory this week",
                f"Hi {_first(who)},\n\n{_first(name)}'s out-of-office said you're "
                f"covering. {ask}\n\nThanks,\nJD"))
        else:
            out["do"] = (f"Nothing yet if you can wait for {_first(name)}"
                         + (f" on {back}." if back else " to return."))
        return out
    reps = chase_recipients(wh)
    if reps:
        name = person_names().get(reps[0], reps[0])
        out["do"] = (f"Nudge {name} yourself. The automatic reminders "
                     "haven’t brought in a count.")
        out["link"] = (f"Email {_first(name)}", _mailto(
            reps[0], f"H&H Bagels: {city} inventory this week",
            f"Hi {_first(name)},\n\n{ask}\n\nThanks,\nJD"))
    else:
        out["do"] = "Ask the warehouse for a current count."
    return out


def _lost_po(key, msg, now):
    subj, snd = _subject_in(msg), _sender_in(msg)
    return {"tier": NOW, "group": "lost-po:" + (subj or key),
            "title": "An order email couldn’t be read",
            "why": (f"“{subj}”" + (f" from {snd}" if snd else "") + ". " if subj
                    else clean(msg) + " ")
                   + "If it is an order, it isn’t on Pending POs and production "
                     "can’t see it.",
            "do": "Open that email. If it’s a purchase order, add it on the "
                  "Pending POs tab. If not, ignore this."}


def _po(key):
    return "PO " + key.split(":", 1)[1].strip()


def _po_untracked(key, msg, now):
    return {"tier": NOW, "title": f"{_po(key)} is missing from the tracker",
            "why": clean(msg),
            "do": "Find the PO email and add it on the Pending POs tab."}


def _po_chase(key, msg, now):
    return {"tier": NOW, "title": f"{_po(key)}: Lineage hasn’t confirmed delivery",
            "why": clean(msg),
            "do": "Call Lineage or the warehouse, then mark the PO Arrived."}


def _po_total(key, msg, now):
    return {"tier": NOW, "title": f"{_po(key)} doesn’t add up",
            "why": clean(msg),
            "do": "Compare it with the PDF and correct the lines on Pending POs."}


def _po_stuck(key, msg, now):
    absorb = "Absorb into count" in msg
    return {"tier": SOON, "title": f"{_po(key)} looks stuck in Pending",
            "why": clean(msg),
            "do": ("On Pending POs, press “Absorb into count” for this PO."
                   if absorb else "Mark it Arrived, or cancel it, on Pending POs.")}


def _po_arrived(key, msg, now):
    return {"tier": SOON, "title": f"{_po(key)} shows Arrived but nobody confirmed it",
            "why": clean(msg),
            "do": "If it hasn’t landed, press Reopen on Pending POs. "
                  "Otherwise no action."}


def _po_gap(key, msg, now):
    dist, _, wh = key.split(":", 1)[1].partition("|")
    return {"tier": SOON, "title": f"{(wh or dist).split(',')[0]} is overdue for an order",
            "why": clean(msg.split("Check the mailbox")[0]),
            "do": "Ask the buyer whether an order was placed."}


def _on_order(key, msg, now):
    wh = key.split(":", 1)[1].split(",")[0]
    return {"tier": SOON, "title": f"{wh}: their “on order” doesn’t match ours",
            "why": clean(msg),
            "do": "Check Pending POs for that warehouse: one may be missing, or "
                  "already delivered."}


def _held(key, msg, now):
    wh = (key.split(":") + ["", ""])[1].split(",")[0]
    return {"tier": SOON, "title": f"{wh}: a count looked wrong, so it wasn’t used",
            "why": clean(msg),
            "do": "Ask the rep to confirm this week’s numbers."}


def _junk(key, msg, now):
    return {"tier": SOON, "title": "A distributor email is in Junk",
            "why": clean(msg), "do": "If it’s genuine, move it to the Inbox."}


def _unknown_rep(key, msg, now):
    m = re.search(r"unknown rep '([^']+)'", msg)
    who = m.group(1) if m else "someone new"
    return {"tier": SOON, "group": "unknown-rep:" + who,
            "title": f"A count came from someone new: {who}",
            "why": "The tracker doesn’t know which warehouse they report for, so "
                   "the count wasn’t used.",
            "do": "Tell Claude which warehouse they cover."}


def _password(key, msg, now):
    return {"tier": NOW, "title": "Someone may be guessing the tracker password",
            "why": clean(msg), "do": "Change the shared tracker password."}


def _data(key, msg, now):
    return {"tier": NOW, "title": {
                "inventory-empty": "The inventory is empty",
                "inventory-missing": "The inventory file is missing",
                "inventory-unreadable": "The inventory file can’t be read",
                "inventory-shrunk": "Inventory dropped sharply",
            }.get(key.split(":")[0], "A data problem needs checking"),
            "why": clean(msg)}


def _parser(title):
    def rule(key, msg, now):
        # one line per kind + warehouse / sender, however many emails hit it
        m = re.search(r"\(([A-Z][\w. ]+, [A-Z]{2})\)", msg)
        where = m.group(1) if m else ""
        kind = key.split(":")[0]
        return {"tier": TRACKER, "group": f"{kind}:{where or key}",
                "title": (f"{where.split(',')[0]}: " if where else "") + title,
                "why": clean(msg)}
    return rule


def _feed(key, msg, now):
    name = key.split(":", 1)[1]
    return {"tier": TRACKER, "group": "feed:" + name,
            "title": clean(msg).split(" has not ")[0].split(" ran ")[0]
                     + " is behind",
            "why": clean(msg)}


def _own(title):
    return lambda key, msg, now: {"tier": TRACKER, "title": title, "why": clean(msg)}


_RULES = (
    ("warehouse-stale:", _warehouse_stale),
    ("po-parse:", _lost_po), ("po-failure:", _lost_po), ("scan-po-failure:", _lost_po),
    ("po-untracked:", _po_untracked), ("po-chase:", _po_chase),
    ("po-total:", _po_total), ("po-stuck:", _po_stuck),
    ("po-arrived-unconfirmed:", _po_arrived), ("po-gap:", _po_gap),
    ("on-order-mismatch:", _on_order), ("report-held:", _held),
    ("junk-mail:", _junk), ("unknown-rep:", _unknown_rep),
    ("login-global-backoff", _password),
    ("inventory-", _data), ("data-", _data), ("save-refused", _data),
    ("audit-write-failed", _data),
    ("partial-parse:", _parser("part of a report couldn’t be read")),
    ("unparsed:", _parser("a report email couldn’t be read")),
    ("unreadable:", _parser("an attachment couldn’t be read")),
    ("unmapped:", _parser("a product name wasn’t recognized")),
    ("unmatched:", _parser("a product line matched nothing on file")),
    ("bad-cell:", _parser("a cell in a report wasn’t a number")),
    ("date-header:", _parser("an email had an impossible date")),
    ("onhand-rejected:", _parser("a count was refused as implausible")),
    ("onhand-undated:", _parser("a count had no date")),
    ("unit-rejected:", _parser("a count used an unknown unit")),
    ("sync-rejected:", _parser("a distributor sync was refused")),
    ("ingest:", _parser("an incoming count was only partly read")),
    ("fetch-failed:", _parser("an email couldn’t be downloaded yet")),
    ("truncated:", _own("The mailbox scan ran out of time")),
    ("folders:", _own("A mailbox folder list wasn’t available")),
    ("graph-subscriptions:renew-urgent", None),       # falls to the default
    ("graph-subscriptions:", _own("The mailbox connection is renewing")),
    ("feed-stale:", _feed), ("feed-failing:", _feed),
    ("books:", _own("On-hand and the ledger disagree")),
    ("burn-missing", _own("A day of usage wasn’t taken off stock")),
    ("usage-diverge:", _own("Reported usage and invoices disagree")),
    ("cheney-feed-stale", _own("Cheney’s data feed is quiet")),
    ("low-stock-alert-stale", _own("A low-stock email is waiting for a fresh count")),
    ("count-usage:", _own("Houston usage wasn’t refreshed")),
    ("history-held:", _own("Some records vanished from a history source")),
)
# These jobs carry the stock numbers: when one stops, that is today's problem.
_CRITICAL_FEEDS = ("mailbox-scan", "forecast-burn", "backup", "backup-offsite",
                   "scheduler")


def describe(key: str, rec: dict, now: datetime | None = None) -> dict:
    """One issue, for a person. Never raises: a rule that fails falls back to
    the cleaned message."""
    now = now or datetime.now(timezone.utc)
    msg = str((rec or {}).get("message") or key)
    severity = (rec or {}).get("severity") or "warn"
    out: dict = {}
    for prefix, rule in _RULES:
        if key.startswith(prefix):
            try:
                out = dict(rule(key, msg, now)) if rule else {}
            except Exception as exc:  # noqa: BLE001
                print(f"[alert_text] {prefix} rule failed: {type(exc).__name__}")
                out = {}
            break
    out.setdefault("tier", NOW if severity == "error" else SOON)
    if key.startswith(("feed-stale:", "feed-failing:")) and (
            severity == "error" or key.split(":", 1)[1] in _CRITICAL_FEEDS):
        # "error" is the watchdog's own word for a feed it requires, e.g. an
        # overdue off-site backup.
        out["tier"] = NOW
    out.setdefault("group", key)
    if not out.get("title"):
        text = clean(msg)
        out["title"] = text if len(text) <= 80 else text[:77].rsplit(" ", 1)[0] + "…"
        out["why"] = "" if out["title"] == text else text
    out.setdefault("why", "")
    first = _dt((rec or {}).get("first_seen"))
    out["days_open"] = max(0, (now - first).days) if first else 0
    out["promoted"] = False
    if out["tier"] == TRACKER and out["days_open"] >= AUTOFIX_DAYS:
        out["tier"], out["promoted"] = SOON, True
        out["why"] = (f"Hasn’t cleared by itself in {out['days_open']} days. "
                      + out["why"])
    if not out.get("do"):
        out["do"] = ("" if out["tier"] == TRACKER
                     else _ASK_CLAUDE.format(title=out["title"].rstrip(".")))
    out.setdefault("link", None)
    out["key"], out["severity"] = key, severity
    return out


_ORDER = {NOW: 0, SOON: 1, TRACKER: 2}


def build(issues: dict, now: datetime | None = None) -> list:
    """describe() for every open issue, one entry per group, most urgent first.
    Each entry carries ``keys``: every issue it stands for."""
    groups: dict = {}
    for key, rec in sorted((issues or {}).items(),
                           key=lambda kv: (kv[1] or {}).get("first_seen") or ""):
        d = describe(key, rec, now)
        cur = groups.get(d["group"])
        if cur is None:
            groups[d["group"]] = dict(d, keys=[key])
            continue
        keys = cur["keys"] + [key]
        oldest = max(cur["days_open"], d["days_open"])
        best = d if _ORDER[d["tier"]] <= _ORDER[cur["tier"]] else cur
        groups[d["group"]] = dict(best, keys=keys, days_open=oldest)
    return sorted(groups.values(),
                  key=lambda d: (_ORDER[d["tier"]], -d["days_open"], d["title"]))


__all__ = ["NOW", "SOON", "TRACKER", "AUTOFIX_DAYS", "describe", "build",
           "clean", "day_words"]
