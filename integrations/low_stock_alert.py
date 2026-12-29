"""Weekly low-stock warning to the US Foods / Cheney rep teams.

JD 12/14/2026: a PO takes 3-5 weeks to land, so when a SKU drops under the
Inventory tab's Short line (6 weeks of supply; Low under 3, OUT at 0 -- see
core/stock_status.py) the DC's rep should hear about it and start getting the
next PO ready. The same 6-week line is the order plan's reorder point
(integrations/order_plan.py), so the warning goes out when the planner expects
the PO.

Rules (chosen by JD 12/14/2026):
  * Distributors: US Foods and Cheney Brothers only (not Chefs Warehouse).
  * Who (JD 12/15/2026): TO the DC's PO buyer(s) -- the people who actually
    cut the PO (rep_registry po_buyers: Lisa Athey, Jordan Beller, ...) -- cc the
    warehouse's covering reps (rep_registry.chase_recipients) plus JD + Isaiah
    (LOW_STOCK_ALERT_CC overrides). A DC with no buyer on file goes to its
    reps as before. Warehouses with the same buyers and reps (Beller / Ross for
    all three Cheney FL facilities) get ONE email.
  * What triggers: a SKU whose on-hand is OUT / Low / Short AND whose on-hand
    plus open POs is still under 6 weeks. A PO already on its way that covers
    the gap means nobody is asked for one they already cut.
  * Never: LTO categories, or a discontinued variety (planning_config
    "ordering.discontinued_varieties") -- on 12/22 and 12/29/2026 the note
    asked buyers for Whole Wheat Everything after JD had discontinued it.
  * Cadence: weekly while anything is still Short/Low -- at most one email
    per warehouse per ISO week (data/low_stock_alert_state.json), sent
    Tuesday afternoon by the in-process scheduler, after Monday's reports and
    the Mon/Tue chasers.
  * Held, not sent: a warehouse whose newest count is older than the order
    plan's count_max_days (10) -- we never warn a rep off stale numbers. The
    hold is raised as a feed-health issue so JD sees it.
  * Off switch: LOW_STOCK_REP_EMAILS=off (the run still evaluates).

The email reads like JD wrote it (preferences 12/3/2026): short, plain text,
no tables or system language.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta

import inventory_tracker as it
from core.stock_status import (LOW, LOW_WEEKS, OUT, SEVERITY, SHORT,
                               SHORT_WEEKS, classify, needs_attention)
from core.util import business_dt, business_now
from integrations.planning_config import discontinued_set

FEED = "low-stock-alert"
ISSUE_PREFIX = "low-stock-alert"
DISTRIBUTORS = ("US Foods", "Cheney Brothers")
DEFAULT_CC = ("jd@hhbagels.com", "isaiah@hhbagels.com")
DEFAULT_EXCLUDE_CATEGORIES = ("bagels-lto",)
DEFAULT_COUNT_MAX_DAYS = 10


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def enabled() -> bool:
    return (os.environ.get("LOW_STOCK_REP_EMAILS", "on").strip().lower()
            not in {"off", "0", "false", "no"})


def _cc() -> list:
    raw = os.environ.get("LOW_STOCK_ALERT_CC")
    if raw is None or not raw.strip():
        return list(DEFAULT_CC)
    return [a.strip() for a in raw.split(",") if a.strip()]


def _variety(item: dict, key: str) -> str:
    v = (item.get("variety") or "").strip()
    if v:
        return v
    name = re.sub(r"\s*\[[^\]]*\]\s*$", "", item.get("name") or key)
    return name.split(" Bagel")[0].strip() or name


def _iso_week(now: datetime) -> str:
    y, w, _ = now.isocalendar()
    return f"{y}-W{w:02d}"


# ---------------------------------------------------------------------------
# Evaluate
# ---------------------------------------------------------------------------

def evaluate(inv: dict, now: "datetime | None" = None, *,
             exclude_categories=DEFAULT_EXCLUDE_CATEGORIES,
             count_max_days: float = DEFAULT_COUNT_MAX_DAYS,
             discontinued: "set | None" = None) -> list:
    """Per warehouse (US Foods + Cheney): the SKUs to warn about.

    Returns [{warehouse, distributor, count_as_of, count_age_days, stale,
              lines: [{variety, item_key, on_hand, weekly_usage, weeks_on_hand,
                       on_order, weeks_with_on_order, status, runout_date}]}]
    -- only warehouses with at least one line. Pure."""
    now = now or business_now()
    gone = discontinued_set() if discontinued is None else discontinued
    by_wh: dict = {}
    for key, item in (inv or {}).items():
        if not isinstance(item, dict) or item.get("hidden"):
            continue
        dist = item.get("distributor") or ""
        if dist not in DISTRIBUTORS:
            continue
        wh = item.get("warehouse") or ""
        rec = by_wh.setdefault(wh, {"warehouse": wh, "distributor": dist,
                                    "count_as_of": "", "lines": []})
        lc = str(item.get("last_count_at") or "")
        if lc and (not rec["count_as_of"]
                   or (business_dt(lc) or datetime.min)
                   > (business_dt(rec["count_as_of"]) or datetime.min)):
            rec["count_as_of"] = lc
        if (item.get("category") or "") in set(exclude_categories or ()):
            continue
        if _variety(item, key).lower() in gone:
            continue
        weekly = _f(item.get("weekly_usage"))
        if weekly <= 0:
            continue                      # not stocked / no rate: nothing to say
        qty = max(0.0, _f(item.get("quantity")))
        status = classify(qty, weekly)
        if not needs_attention(status):
            continue
        on_order = sum(_f(o.get("qty")) for o in (item.get("on_order") or [])
                       if _f(o.get("qty")) > 0)
        wk_pos = (qty + on_order) / weekly
        if wk_pos >= SHORT_WEEKS:
            continue                      # a PO already on its way covers it
        wk = qty / weekly
        rec["lines"].append({
            "variety": _variety(item, key), "item_key": key,
            "on_hand": round(qty, 0), "weekly_usage": round(weekly, 1),
            "weeks_on_hand": round(wk, 1), "on_order": round(on_order, 0),
            "weeks_with_on_order": round(wk_pos, 1), "status": status,
            "runout_date": (now + timedelta(weeks=wk)).date().isoformat(),
        })
    out = []
    for wh, rec in by_wh.items():
        if not rec["lines"]:
            continue
        rec["lines"].sort(key=lambda l: (SEVERITY[l["status"]], l["weeks_on_hand"]))
        cdt = business_dt(rec["count_as_of"]) if rec["count_as_of"] else None
        age = round((now - cdt).total_seconds() / 86400.0, 1) if cdt else None
        rec["count_age_days"] = age
        rec["stale"] = age is None or age > float(count_max_days)
        out.append(rec)
    out.sort(key=lambda r: r["warehouse"])
    return out


# ---------------------------------------------------------------------------
# Compose
# ---------------------------------------------------------------------------

def _first_names(recipients: list) -> str:
    try:
        from integrations.rep_registry import person_names
        names = person_names()
    except Exception:  # noqa: BLE001
        names = {}
    firsts = []
    for a in recipients:
        n = names.get(a.lower()) or ""
        first = n.split()[0] if n and "@" not in n and " " in n else ""
        if first and first not in firsts:
            firsts.append(first)
    if not firsts:
        return "Hi,"
    if len(firsts) == 1:
        return f"Hi {firsts[0]},"
    return "Hi " + ", ".join(firsts[:-1]) + " and " + firsts[-1] + ","


def _md(iso: str) -> str:
    d = datetime.fromisoformat(iso)
    return f"{d.month}/{d.day}"


def _line_text(l: dict) -> str:
    v = l["variety"]
    if l["status"] == OUT:
        s = f"{v}: out of stock"
    else:
        s = (f"{v}: {l['on_hand']:.0f} cs on hand, about {l['weeks_on_hand']:.1f} weeks "
             f"at {l['weekly_usage']:.0f} cs/wk (runs out around {_md(l['runout_date'])})")
    if l["on_order"] > 0:
        s += f"; {l['on_order']:.0f} cs on order only gets it to {l['weeks_with_on_order']:.1f} weeks"
    return s


def compose(recipients: list, whs: list) -> "tuple[str, str]":
    """(subject, plain-text body) for one email covering ``whs``."""
    names = [w["warehouse"] for w in whs]
    short_names = [n.split(",")[0] for n in names]
    where = (short_names[0] if len(short_names) == 1
             else ", ".join(short_names[:-1]) + " & " + short_names[-1])
    urgent = any(l["status"] in (OUT, LOW) for w in whs for l in w["lines"])
    subject = (f"H&H bagels running low at {where} - next PO" if urgent
               else f"H&H bagels getting short at {where} - next PO")
    out = [_first_names(recipients), ""]
    if len(whs) == 1:
        out.append(f"Looking at this week's numbers for H&H at {names[0]}, "
                   "a few varieties are getting low:")
        out.append("")
        out += ["  - " + _line_text(l) for l in whs[0]["lines"]]
    else:
        out.append("Looking at this week's numbers, a few H&H varieties are getting low:")
        for w in whs:
            out += ["", w["warehouse"] + ":"]
            out += ["  - " + _line_text(l) for l in w["lines"]]
    out.append("")
    out.append("Since a PO usually takes us 3-5 weeks to deliver, could you start "
               "getting the next order together so it lands before these run out?")
    if urgent:
        out.append("")
        lows = [l["variety"] for w in whs for l in w["lines"] if l["status"] in (OUT, LOW)]
        lows = list(dict.fromkeys(lows))
        what = lows[0] if len(lows) == 1 else ", ".join(lows[:-1]) + " and " + lows[-1]
        verb = "is" if len(lows) == 1 else "are"
        out.append(f"{what} {verb} the tightest, so the sooner the better on "
                   f"{'that one' if len(lows) == 1 else 'those'}.")
    out += ["", "Thanks,", "JD"]
    return subject, "\n".join(out)


def group_by_recipients(whs: list) -> list:
    """[(to, rep_cc, [warehouse recs])] -- TO the PO buyer(s), cc the covering
    reps; warehouses with the same to + cc share one email. Warehouses nobody
    may be emailed about are returned with an empty ``to`` (reported, never
    sent)."""
    from integrations.rep_registry import WAREHOUSES, chase_recipients, po_recipients
    groups: dict = {}
    for w in whs:
        wh = w["warehouse"]
        reg = WAREHOUSES.get(wh) or {}
        reps = [] if reg.get("watch_only") else chase_recipients(wh)
        to = po_recipients(wh) if (reps or reg.get("po_buyers")) else []
        cc = [a for a in reps if a not in to]
        groups.setdefault((tuple(to), tuple(cc)), []).append(w)
    return [(list(t), list(c), v)
            for (t, c), v in sorted(groups.items(), key=lambda kv: kv[1][0]["warehouse"])]


# ---------------------------------------------------------------------------
# Send / state
# ---------------------------------------------------------------------------

def _state_path():
    return it.DATA_DIR / "low_stock_alert_state.json"


def _load_state() -> dict:
    try:
        st = it._read_json(_state_path(), {})
    except Exception:  # noqa: BLE001
        st = {}
    if not isinstance(st, dict):
        st = {}
    st.setdefault("sent", {})
    return st


def _send(to: list, cc: list, subject: str, body: str, key: str) -> "tuple[bool, str]":
    """Through POST /api/email/send's own view (recipient allowlist, pinned
    sender, duplicate guard), in a nested request context -- the watchdog's
    pattern."""
    try:
        from flask import current_app
        try:
            flask_app = current_app._get_current_object()
        except RuntimeError:
            import app as _app_mod
            flask_app = _app_mod.app
        from blueprints.email import api_email_send
        payload = {"to": to, "cc": cc, "subject": subject, "body": body,
                   "idempotency_key": key}
        with flask_app.test_request_context("/api/email/send", method="POST", json=payload):
            resp = flask_app.make_response(api_email_send())
            data = resp.get_json(silent=True) or {}
        if data.get("ok") and data.get("sent"):
            return True, "sent"
        if data.get("ok") and data.get("duplicate"):
            return True, "already sent"
        return False, str(data.get("error") or data.get("refused") or "send failed")[:300]
    except Exception as exc:  # noqa: BLE001
        print("[low-stock-alert] send failed: %s: %s" % (type(exc).__name__, exc),
              file=sys.stderr)
        return False, "%s (see server log)" % type(exc).__name__


def run(now: "datetime | None" = None, *, send: bool = True, force: bool = False,
        warehouses: "list | None" = None, inv: "dict | None" = None) -> dict:
    """Evaluate and (unless send=False / switched off) email the reps.

    force=True ignores this week's already-sent marker (never the stale-data
    hold). ``warehouses`` limits the run to those names."""
    now = now or business_now()
    week = _iso_week(now)
    try:
        from integrations.planning_config import load_planning_config
        cfg = load_planning_config() or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    oc = cfg.get("ordering") or {}
    excl = oc.get("exclude_categories") or DEFAULT_EXCLUDE_CATEGORIES
    max_age = float((cfg.get("data_age") or {}).get("count_max_days") or DEFAULT_COUNT_MAX_DAYS)
    if inv is None:
        inv = it.load_inventory()
    whs = evaluate(inv, now, exclude_categories=excl, count_max_days=max_age,
                   discontinued=discontinued_set(cfg))
    if warehouses:
        want = {w.strip().lower() for w in warehouses}
        whs = [w for w in whs if w["warehouse"].lower() in want]
    state = _load_state()
    new_marks: dict = {}          # this run's sent markers, merged in at the end
    do_send = send and enabled()
    emails, held = [], []
    for rcpt, rep_cc, group in group_by_recipients(whs):
        cc = list(dict.fromkeys(rep_cc + [a for a in _cc() if a.lower() not in rcpt]))
        if not rcpt:
            for w in group:
                held.append({"warehouse": w["warehouse"], "reason": "no rep we may email"})
            continue
        fresh = [w for w in group if not w["stale"]]
        for w in group:
            if w["stale"]:
                held.append({"warehouse": w["warehouse"], "stale": True, "reason":
                             "count is %s days old" % w["count_age_days"]
                             if w["count_age_days"] is not None else "no count on file"})
        due = [w for w in fresh
               if force or (state["sent"].get(w["warehouse"]) or {}).get("week") != week]
        for w in fresh:
            if w not in due:
                held.append({"warehouse": w["warehouse"], "reason": f"already emailed in {week}"})
        if not due:
            continue
        subject, body = compose(rcpt, due)
        rec = {"to": rcpt, "cc": cc, "subject": subject, "body": body,
               "warehouses": [w["warehouse"] for w in due],
               "lines": {w["warehouse"]: w["lines"] for w in due},
               "sent": False, "detail": "preview"}
        if do_send:
            key = "lowstock-%s-%s" % (week, "-".join(sorted(
                re.sub(r"[^a-z0-9]+", "", w["warehouse"].lower()) for w in due)))
            if force:
                key += "-" + now.strftime("%Y%m%d%H%M")
            ok, detail = _send(rcpt, cc, subject, body, key)
            rec["sent"], rec["detail"] = ok, detail
            if ok:
                for w in due:
                    new_marks[w["warehouse"]] = {
                        "week": week, "at": now.isoformat(timespec="seconds"),
                        "skus": [l["variety"] for l in w["lines"]],
                        "to": rcpt}
        elif send and not enabled():
            rec["detail"] = "LOW_STOCK_REP_EMAILS is off"
        emails.append(rec)
    if do_send and new_marks:
        try:
            # Re-read under the lock and merge only this run's markers, so an
            # overlapping run's markers are not written over.
            with it.data_lock():
                fresh_state = _load_state()
                fresh_state["sent"].update(new_marks)
                it._write_json(_state_path(), fresh_state)
        except Exception as exc:  # noqa: BLE001
            print("[low-stock-alert] state write failed: %s" % exc, file=sys.stderr)
    failed = [e for e in emails if do_send and not e["sent"]]
    summary = {"ok": not failed, "week": week, "sending": do_send,
               "thresholds": {"low_weeks": LOW_WEEKS, "short_weeks": SHORT_WEEKS},
               "emails": emails, "held": held,
               "warehouses_flagged": [w["warehouse"] for w in whs]}
    summary["filtered"] = bool(warehouses)
    if do_send:
        _record(summary, partial=bool(warehouses))
    return summary


def _record(summary: dict, partial: bool = False) -> None:
    """Feed + issues. A run limited to some warehouses (partial) only ever
    RAISES issues: it never clears one or records the feed ok, since it did
    not look at the other warehouses."""
    try:
        from core import feed_health
        sent = [e for e in summary["emails"] if e["sent"]]
        failed = [e for e in summary["emails"] if not e["sent"]]
        detail = "%d email(s) sent (%s)" % (
            len(sent), ", ".join(w for e in sent for w in e["warehouses"]) or "nothing due")
        if failed:
            detail += "; FAILED: " + "; ".join(
                "%s: %s" % ("/".join(e["warehouses"]), e["detail"]) for e in failed)
        if not partial or failed:
            feed_health.record(FEED, not failed, detail[:500])
        stale = [h for h in summary["held"] if h.get("stale")]
        if stale:
            feed_health.raise_issue(
                ISSUE_PREFIX + "-stale",
                "Low-stock rep email held for " + "; ".join(
                    "%s (%s)" % (h["warehouse"], h["reason"]) for h in stale)
                + " -- the warning waits for a fresh count.", "warn")
        elif not partial:
            feed_health.clear_issue(ISSUE_PREFIX + "-stale")
        if failed:
            feed_health.raise_issue(ISSUE_PREFIX + "-send", detail[:500], "error")
        elif not partial:
            feed_health.clear_issue(ISSUE_PREFIX + "-send")
    except Exception as exc:  # noqa: BLE001
        print("[low-stock-alert] feed record failed: %s" % exc, file=sys.stderr)
