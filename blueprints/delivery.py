"""Lineage delivery tracking routes -- scheduled ETA, changes, confirmed arrival.

The free-text reading of Lineage's replies happens in the "Lineage PO delivery
check" scheduled task (a cloud task since 10/15 -- no laptop -- holding only
the limited DELIVERY_API_TOKEN); these routes are what it talks to:

  POST /api/pos/delivery/sync-threads    fetch the "Quote and Schedule" threads
                                         (server-side Graph), register each open
                                         PO they list, return the threads + the
                                         messages to read; caches what it read
  POST /api/pos/delivery/events          apply what the task read (scheduled /
                                         rescheduled / delivered), each with its
                                         evidence -- which must quote a message
                                         the sync actually read, from Lineage or
                                         the DC; moves the PO's dates and, on
                                         delivery, releases it into on-hand
  POST /api/pos/delivery/send-followups  the SERVER writes and sends the due
                                         follow-ups (fixed recipients/wording),
                                         threaded, and records them
  POST /api/pos/delivery/chased          record a follow-up sent by hand
  GET  /api/pos/delivery                 tracked POs + what follow-up is due

Rules live in integrations/po_delivery.py; the rollover hold in
inventory_tracker._delivery_gate.
"""
import json
import re
import os
import urllib.parse
from datetime import datetime, timedelta, timezone

from flask import Blueprint, g, jsonify, request

from core.errors import _log_exc, _safe_err
from core.util import with_data_lock

delivery_bp = Blueprint("delivery", __name__)

THREAD_SUBJECT = "Quote and Schedule"
# Lineage also answers on one-off threads ("H&H Bagels PO Delivery Status",
# "H&H Bagels PO 3795383T Delivery Status", "... PO Delivery - PO 0145...").
# Those are read as EVIDENCE only -- their delivery confirmations can be
# quoted (lead times, history), but nothing is ever registered or chased on
# them and no follow-up is ever sent on them.
EVIDENCE_SUBJECT = "Delivery"
MESSAGE_CACHE_DAYS = 120


def _now():
    return datetime.now(timezone.utc)


def _scope() -> str:
    """'delivery' when the caller holds only the limited DELIVERY_API_TOKEN
    (set by the app's auth gate), else 'full' (session or the main token)."""
    return getattr(g, "auth_scope", "") or "full"


def _ledger_by_po() -> dict:
    from blueprints.pos import build_po_ledger
    from integrations.po_delivery import norm_po
    return {norm_po(r.get("po_number") or ""): r for r in build_po_ledger()}


def _closed_reason(ledger_rec) -> str:
    """Why a tracked PO is no longer worth following up, or ''. Canceling a
    PO removes its pending rows, so a canceled USF/Cheney PO drops out of the
    ledger altogether; a canceled CW PO stays in it as "canceled"."""
    if ledger_rec is None:
        return "no longer in the PO ledger (canceled or removed)"
    if (ledger_rec.get("status") or "") in ("canceled", "cancelled"):
        return "canceled in the tracker"
    return ""


def _is_open(ledger_rec, trk) -> bool:
    """Still worth following up: on order (not arrived / canceled), or tracked
    and not yet confirmed delivered -- but never a PO the ledger says is
    canceled or no longer has. Until 10/22 a tracked "requested" PO stayed
    open forever, so a canceled PO kept getting "could you send the pickup
    date" emails to Lineage every 44 h."""
    from integrations.po_delivery import HOLD_STATUSES, awaiting_final
    if _closed_reason(ledger_rec):
        return False
    # Arrived on a third-party carrier's word: still chase Lineage for the
    # final confirmation (JD 11/17), even though the ledger says arrived.
    if trk and awaiting_final(trk):
        return True
    # The ledger says ARRIVED only when nothing of the PO is still pending
    # (an operator marked it arrived, or it was absorbed into a count). A
    # tracking record nobody ever confirmed used to keep such a PO "open",
    # and Lineage kept getting "can you confirm it delivered" about stock
    # already on the shelf.
    if (ledger_rec.get("status") or "") == "arrived":
        return False
    if trk and trk.get("status") in HOLD_STATUSES:
        return True
    return (ledger_rec.get("status") or "") not in ("arrived", "canceled", "cancelled")


def _stamp_closed(tracking: dict, ledger: dict, now) -> list:
    """Stamp closed_reason on held records whose PO the ledger dropped or
    canceled (cleared again if it comes back, e.g. /api/admin/uncancel-po).
    Mutates ``tracking``; returns the keys that changed."""
    from integrations.po_delivery import HOLD_STATUSES, awaiting_final
    changed = []
    for key, rec in list(tracking.items()):
        why = (_closed_reason(ledger.get(key))
               if rec.get("status") in HOLD_STATUSES or awaiting_final(rec) else "")
        if why and rec.get("closed_reason") != why:
            tracking[key] = {**rec, "closed_reason": why, "closed_at": now.isoformat()}
            changed.append(key)
        elif not why and rec.get("closed_reason"):
            tracking[key] = {k: v for k, v in rec.items()
                             if k not in ("closed_reason", "closed_at")}
            changed.append(key)
    return changed


def _apply_to_inventory(po_key: str, rec: dict) -> dict:
    """Mirror a tracking change onto the PO's pending rows (dates shown on the
    Pending tab). The hold / release itself is decided by the rollover gate,
    which reads the tracking file -- load_inventory() below already applies it,
    so a confirmed delivery rolls into on-hand right here."""
    from inventory_tracker import load_inventory, save_inventory
    from integrations.po_delivery import delivered_local, norm_po, wall_time
    inv = load_inventory()
    updated = 0
    items = []
    st = rec.get("status")
    for key, item in inv.items():
        for e in (item.get("on_order") or []):
            if norm_po(e.get("po_number") or "") != po_key:
                continue
            if ((e.get("arrival_source") or "") == "operator"
                    and e.get("arrival_confirmed")):
                continue          # a human marked it Arrived: that wins
            before = dict(e)
            if st == "scheduled" and rec.get("delivery_appt"):
                local = wall_time(rec["delivery_appt"])
                e["arrival_date"] = local
                e["eta"] = local
                e["arrival_source"] = "lineage"
                if rec.get("pickup_at") and e.get("ship_date_source") != "freight":
                    e["ship_date"] = wall_time(rec["pickup_at"])
                    e["ship_date_source"] = "lineage"
            elif st == "delivered" and rec.get("delivered_at"):
                local = delivered_local(rec)      # date only when no time given
                e["arrival_date"] = local
                e["eta"] = local
                e["arrival_source"] = "lineage-delivered"
            if (rec.get("pickup_at") and st != "delivered"
                    and e.get("ship_date_source") != "freight"):
                e["ship_date"] = wall_time(rec["pickup_at"])
                e["ship_date_source"] = "lineage"
            if e != before:
                updated += 1
                if item.get("name") not in items:
                    items.append(item.get("name") or key)
    if updated:
        save_inventory(inv)
    return {"entries_updated": updated, "items": items}


@delivery_bp.route("/api/pos/delivery", methods=["GET"])
def api_delivery_list():
    from inventory_tracker import load_po_delivery
    from integrations.po_delivery import summary
    try:
        show_all = (request.args.get("all") or "0") == "1"
        tracking = load_po_delivery()
        ledger = _ledger_by_po()
        now = _now()
        out = []
        for key, rec in tracking.items():
            lr = ledger.get(key)
            if not show_all and not _is_open(lr, rec):
                continue
            out.append({**summary(rec, now), "po_number": rec.get("po_number") or key,
                        "ledger_status": (lr or {}).get("status", "not_in_tracker"),
                        "distributor": (lr or {}).get("distributor", ""),
                        "warehouse": (lr or {}).get("warehouse", ""),
                        "total_cs": (lr or {}).get("total_cs", 0),
                        "thread": rec.get("thread") or {}})
        out.sort(key=lambda r: (r["status"], r["delivery_appt"] or r["requested_at"]))
        try:
            from inventory_tracker import load_po_delivery_labels
            lab = load_po_delivery_labels() or {}
            labels_status = {k: lab.get(k) for k in ("updated_at", "last_wanted",
                                                     "last_patched", "last_errors")}
            labels_status["labeled_messages"] = len(lab.get("labeled") or {})
        except Exception:  # noqa: BLE001
            labels_status = {}
        return jsonify({"ok": True, "count": len(out), "pos": out,
                        "needs_human": [r["po_number"] for r in out
                                        if r.get("needs_human")],
                        **_sync_report(now),
                        "mailbox_labels": labels_status})
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "delivery-list")
        return jsonify({"ok": False, "error": _safe_err(exc), "pos": []}), 200


def _load_thread_cache() -> dict:
    """The thread cache, or {} when it can't be read. It is a MIRROR of the
    mailbox (rebuilt by every sync), so an unreadable copy is discarded
    rather than failing the sync that would replace it."""
    from inventory_tracker import load_po_delivery_threads
    try:
        cache = load_po_delivery_threads()
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "delivery thread cache unreadable -- starting empty")
        return {}
    return cache if isinstance(cache, dict) else {}


def _sync_report(now) -> dict:
    """What the last sync-threads left for people to see: how old it is, its
    errors, the PO numbers on Quote and Schedule threads that the tracker
    never booked (the lost-PO detector) and the ones requested from Lineage
    although the ledger already says arrived."""
    from integrations.po_delivery import parse_dt
    cache = _load_thread_cache()
    synced = parse_dt(cache.get("synced_at") or "")
    return {
        "synced_at": cache.get("synced_at") or "",
        "synced_age_minutes": (round((now - synced).total_seconds() / 60.0, 1)
                               if synced else None),
        "sync_errors": list(cache.get("errors") or []),
        "not_in_tracker": list(cache.get("not_in_tracker") or []),
        "requested_but_arrived": list(cache.get("requested_but_arrived") or []),
    }


def _is_evidence_subject(subject: str) -> bool:
    """A one-off Lineage delivery thread about our POs (not Quote and Schedule)."""
    import re as _re
    s = (subject or "").lower()
    return ("delivery" in s and THREAD_SUBJECT.lower() not in s
            and bool(_re.search(r"\bpo\b|po#|h&h", s)))


_MAX_THREAD_PAGES = 6
_MAX_HELD_PO_SEARCH = 25


def _held_po_numbers() -> list:
    """Tracked POs still waiting on a delivery confirmation (requested /
    scheduled, not closed), normalized, newest request first, capped."""
    from inventory_tracker import load_po_delivery
    from integrations.po_delivery import HOLD_STATUSES, awaiting_final, norm_po
    recs = [(r.get("requested_at") or "", norm_po(r.get("po_number") or k))
            for k, r in (load_po_delivery() or {}).items()
            if (r.get("status") in HOLD_STATUSES or awaiting_final(r))
            and not r.get("closed_reason")]
    recs.sort(reverse=True)
    return [p for _t, p in recs if p][:_MAX_HELD_PO_SEARCH]


def _fetch_thread_messages(lookback_days: int, subject: str = THREAD_SUBJECT,
                           keep=None, query: str = "") -> tuple:
    """Every message whose subject matches ``subject`` (default: the "Quote
    and Schedule" threads) in the mailboxes, deduped across them (preferring
    JD's copy, whose Graph id a threaded reply needs). ``keep`` filters by
    subject; the default keeps subjects containing ``subject``."""
    from blueprints.email import _graph_json, _graph_token
    from integrations.email_scanner import GRAPH_BASE
    from integrations.po_delivery import clean_body, parse_dt
    token = _graph_token()
    if not token:
        raise RuntimeError("MS365 not configured")
    since = _now() - timedelta(days=lookback_days)
    users = [u.strip() for u in os.environ.get("MS365_USER", "").split(",") if u.strip()]
    users.sort(key=lambda u: 0 if u.lower().startswith("jd@") else 1)
    found, errors = {}, []
    search = urllib.parse.quote(f'"{query}"' if query else f'"subject:{subject}"')
    if keep is None:
        keep = lambda subj: subject.lower() in (subj or "").lower()  # noqa: E731
    for user in users:
        url = (f"{GRAPH_BASE}/users/{urllib.parse.quote(user)}/messages?"
               f"$search={search}&$top=100&$select=id,subject,conversationId,"
               "sentDateTime,from,toRecipients,ccRecipients,internetMessageId,"
               "uniqueBody,categories")
        pages = 0
        while url:
            if pages >= _MAX_THREAD_PAGES:
                # More mail than we read. Silently stopping here hid replies;
                # as an error it marks the read partial (which already blocks
                # follow-ups, see send-followups).
                errors.append(f"{user}: list: truncated after {pages} pages x 100 "
                              f"messages for {subject!r} -- older messages not read")
                break
            pages += 1
            try:
                page = _graph_json(url, token, {
                    "ConsistencyLevel": "eventual",
                    "Prefer": 'outlook.body-content-type="text"'}, timeout=60)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{user}: list: {_safe_err(exc)}")
                break
            oldest = None
            for m in page.get("value", []):
                sent = parse_dt(m.get("sentDateTime") or "")
                if sent is not None and (oldest is None or sent < oldest):
                    oldest = sent
                if not keep(m.get("subject") or ""):
                    continue
                if sent is None or sent < since:
                    continue
                key = m.get("internetMessageId") or m.get("id")
                if key in found:
                    continue
                addr = lambda r: ((r or {}).get("emailAddress") or {}).get("address", "").lower()
                found[key] = {
                    "graph_id": m.get("id"), "mailbox": user,
                    "message_id": m.get("internetMessageId") or "",
                    "conversation_id": m.get("conversationId") or "",
                    "subject": m.get("subject") or "",
                    "sent": m.get("sentDateTime") or "",
                    "from": addr(m.get("from")),
                    "to": [addr(r) for r in m.get("toRecipients") or []],
                    "cc": [addr(r) for r in m.get("ccRecipients") or []],
                    "categories": list(m.get("categories") or []),
                    # full text: a long request lists every PO block
                    "text": clean_body(((m.get("uniqueBody") or {}).get("content") or ""),
                                       limit=20000),
                }
            url = page.get("@odata.nextLink")
            # Graph returns $search hits newest first: once a page reaches
            # past the lookback, the rest is older still. Stopping here keeps
            # a busy mailbox (>600 hits) from reading as "truncated" -- a
            # partial sync -- on every run, which blocked follow-ups forever.
            if oldest is not None and oldest < since:
                break
    return list(found.values()), errors


@delivery_bp.route("/api/pos/delivery/sync-threads", methods=["POST"])
def api_delivery_sync_threads():
    """Fetch the Quote and Schedule threads, register each open PO they list
    (status "requested"), and return the threads that still have an open PO,
    with their messages oldest-first and the id to reply on."""
    from inventory_tracker import (
        data_lock, load_po_delivery, save_po_delivery, save_po_delivery_threads,
    )
    from integrations.po_delivery import (
        apply_event, is_hh, may_confirm_delivery, norm_po, parse_dt,
        parse_request_blocks, summary,
    )
    # A bad request is the caller's mistake, not a failed feed: 400, and the
    # delivery-sync health stays as it was (2026-12 review).
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400
    try:
        lookback = max(3, min(int(body.get("lookback_days") or 45), 120))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "lookback_days must be a whole number"}), 400
    dry_run = body.get("dry_run", False) is True or str(
        body.get("dry_run", "")).lower() in ("1", "true", "yes")
    try:
        msgs, errors = _fetch_thread_messages(lookback)
        convs: dict = {}
        for m in msgs:
            convs.setdefault(m["conversation_id"], []).append(m)
        try:
            ev_msgs, ev_errors = _fetch_thread_messages(
                lookback, subject=EVIDENCE_SUBJECT, keep=_is_evidence_subject)
        except Exception as exc:  # noqa: BLE001 -- evidence is optional
            ev_msgs, ev_errors = [], [f"evidence threads: {_safe_err(exc)}"]
        # Any thread that names a held PO in its subject OR body ("RE: Bozel
        # pickup - PO 9919425G ETA", FFE's "Pick up appointment" thread) --
        # Lineage, the dock or a third-party carrier can confirm on a thread
        # that isn't "Quote and Schedule" and doesn't say "Delivery". One
        # OR'd search, best-effort like evidence. The evidence loop below ties
        # each thread to the tracked POs it actually names.
        try:
            held = _held_po_numbers()
            if held:
                q = " OR ".join(held)
                po_msgs, po_errors = _fetch_thread_messages(
                    lookback, subject=held[0], query=q, keep=lambda subj: True)
                ev_msgs = list(ev_msgs) + po_msgs
                ev_errors = list(ev_errors) + [f"po subjects: {e}" for e in po_errors]
        except Exception as exc:  # noqa: BLE001 -- evidence is optional
            ev_errors = list(ev_errors) + [f"po subjects: {_safe_err(exc)}"]
        ev_convs: dict = {}
        _ev_seen = set()
        for m in ev_msgs:
            k = m.get("message_id") or m.get("graph_id")
            if m["conversation_id"] not in convs and k not in _ev_seen:
                _ev_seen.add(k)
                ev_convs.setdefault(m["conversation_id"], []).append(m)
        # The data lock only from here. The Graph reads above can take tens of
        # seconds and every load_inventory() -- every page of the app -- waits
        # on this lock (review 2026-10-22). Tracking is read inside it, so a
        # concurrent events post is never overwritten.
        with data_lock():
            tracking = load_po_delivery()
            ledger = _ledger_by_po()
            now = _now()
            # What this read saw -- the events route checks quotes against it and
            # send-followups replies off it. A dry run saves none of it (it
            # only reports what a real sync would do).
            cache = _load_thread_cache()
            cutoff = now - timedelta(days=MESSAGE_CACHE_DAYS)
            cached_msgs = {k: v for k, v in (cache.get("messages") or {}).items()
                           if (parse_dt(v.get("sent") or "") or now) >= cutoff}
            cache_threads = {}
            threads, registered, not_in_tracker = [], [], []
            untracked, requested_arrived = {}, {}
            # POs a person marked Arrived on the Pending POs tab: that IS the
            # confirmation the "never confirmed delivered" warning asks for
            # (JD 12/14), so they are not re-flagged.
            try:
                from inventory_tracker import load_status_overrides
                _ov = load_status_overrides() or {}
            except Exception:  # noqa: BLE001
                _ov = {}
            hand_arrived = {k for k, v in _ov.items()
                            if str((v.get("status") if isinstance(v, dict) else v) or "")
                            .lower() == "arrived"}
            for conv, ms in convs.items():
                ms.sort(key=lambda m: m["sent"])
                for m in ms:
                    if m["message_id"]:
                        cached_msgs[m["message_id"]] = {
                            k: m.get(k) for k in ("from", "sent", "conversation_id",
                                                  "subject", "text", "graph_id", "mailbox",
                                                  "categories")}
                requested = []
                for m in ms:
                    if not is_hh(m["from"]):
                        continue
                    for blk in parse_request_blocks(m["text"]):
                        if norm_po(blk["po_number"]) not in {norm_po(b["po_number"]) for b in requested}:
                            requested.append({**blk, "request_message_id": m["message_id"],
                                              "request_sent": m["sent"]})
                if not requested:
                    # A reply whose subject was edited ("RE: Quote and Schedule
                    # - 5 Orders - ETAs for 9751114C and 9919425G") is a NEW
                    # Outlook conversation with no request blocks. It used to be
                    # dropped here, so Belinda's "9919425G-delivered" on it was
                    # never read (11/17). Read it like a one-off delivery thread:
                    # cached, tied to the POs it names, never chased or replied on.
                    ev_convs.setdefault(conv, []).extend(ms)
                    continue
                jd_copy = next((m for m in reversed(ms)
                                if m["mailbox"].lower().startswith("jd@")), None)
                req_pos = [norm_po(b["po_number"]) for b in requested]
                cache_threads[conv] = {
                    "conversation_id": conv, "subject": ms[0]["subject"],
                    "reply_to_graph_id": (jd_copy or {}).get("graph_id", ""),
                    "reply_to_message_id": (jd_copy or {}).get("message_id", ""),
                    "reply_subject": (jd_copy or ms[-1])["subject"],
                    "last_sent": ms[-1]["sent"], "last_from": ms[-1]["from"],
                    "po_numbers": req_pos + _named_tracked_pos(ms, tracking, req_pos, ledger),
                }
                open_pos = []
                for blk in requested:
                    key = norm_po(blk["po_number"])
                    lr, trk = ledger.get(key), tracking.get(key)
                    _seen = {"po_number": blk["po_number"], "conversation_id": conv,
                             "subject": ms[0]["subject"],
                             "request_sent": blk.get("request_sent") or "",
                             "address": blk.get("address", ""),
                             "quantity": blk.get("quantity", "")}
                    if lr is None and trk is None:
                        not_in_tracker.append(blk["po_number"])
                        untracked[key] = _seen
                        continue
                    if not _is_open(lr, trk):
                        # Sent to Lineage, never confirmed -- yet the ledger
                        # already says arrived: it rolled in on a date, or a
                        # count absorbed it, with no delivery on record.
                        if ((trk is None or trk.get("status") in ("requested", "scheduled"))
                                and lr is not None and key not in hand_arrived
                                and (lr.get("status") or "") == "arrived"):
                            requested_arrived[key] = {
                                **_seen, "arrival_date": lr.get("arrival_date") or "",
                                "arrival_kind": lr.get("arrival_kind") or ""}
                        continue
                    if trk is None:
                        rec, change, err = apply_event(None, {
                            "po_number": (lr or {}).get("po_number") or blk["po_number"],
                            "event": "requested",
                            "thread": {"conversation_id": conv, "subject": ms[0]["subject"]},
                            "request": {k: blk[k] for k in ("quantity", "address",
                                                            "receiving_hours", "invoice")},
                            "evidence": {"message_id": blk["request_message_id"],
                                         "sender": "", "sent": blk["request_sent"],
                                         "quote": f"PO #: {blk['po_number']}"}}, now)
                        if not err and change:
                            tracking[key] = rec
                            registered.append(rec["po_number"])
                        trk = tracking.get(key)
                    open_pos.append({
                        "po_number": (lr or {}).get("po_number") or blk["po_number"],
                        "distributor": (lr or {}).get("distributor", ""),
                        "warehouse": (lr or {}).get("warehouse", ""),
                        "total_cs": (lr or {}).get("total_cs", 0),
                        "ledger_status": (lr or {}).get("status", ""),
                        "destination": blk.get("address", ""),
                        "quantity": blk.get("quantity", ""),
                        "receiving_hours": blk.get("receiving_hours", ""),
                        "tracking": summary(trk, now) if trk else None,
                    })
                if not open_pos:
                    continue
                reply_to = next((m for m in reversed(ms)
                                 if m["mailbox"].lower().startswith("jd@")), ms[-1])
                threads.append({
                    "conversation_id": conv, "subject": ms[0]["subject"],
                    "reply_to_graph_id": reply_to["graph_id"],
                    "reply_to_message_id": reply_to.get("message_id", ""),
                    "reply_to_mailbox": reply_to.get("mailbox", ""),
                    "reply_subject": reply_to["subject"],
                    "open_pos": open_pos,
                    "messages": [{**{k: m[k] for k in ("message_id", "sent", "from",
                                                        "to", "cc")},
                                  "text": m["text"][:1500]} for m in ms],
                })
            # Evidence-only threads: cache what Lineage wrote, with the POs each
            # thread names (ledger PO numbers found in its subject / messages), so
            # a delivery confirmation there can be quoted. Never registered,
            # never chased, never replied on (send-followups skips them).
            import re as _re
            evidence_threads = []
            for conv, ms in ev_convs.items():
                if not any(may_confirm_delivery(m["from"]) for m in ms):
                    continue
                ms.sort(key=lambda m: m["sent"])
                blob = " ".join([ms[0]["subject"]] + [m["text"] for m in ms]).upper()
                toks = set(_re.findall(r"[A-Z0-9]{5,14}", blob))
                # "1202942A" is a split truck of all-digit PO 1202942
                toks |= {t[:-1] for t in toks
                         if t[-1].isalpha() and t[:-1].isdigit()}
                pos = sorted({t for t in toks if t in ledger or t in tracking})
                if not pos:
                    continue
                for m in ms:
                    if m["message_id"]:
                        cached_msgs[m["message_id"]] = {
                            k: m.get(k) for k in ("from", "sent", "conversation_id",
                                                  "subject", "text", "graph_id", "mailbox",
                                                  "categories")}
                cache_threads[conv] = {
                    "conversation_id": conv, "subject": ms[0]["subject"],
                    "reply_to_graph_id": "", "reply_subject": ms[-1]["subject"],
                    "last_sent": ms[-1]["sent"], "last_from": ms[-1]["from"],
                    "po_numbers": pos, "evidence_only": True,
                }
                evidence_threads.append({"conversation_id": conv,
                                         "subject": ms[0]["subject"],
                                         "po_numbers": pos, "messages": len(ms)})
            # ev_errors stay out of `errors`: the cache's errors gate follow-ups,
            # and an unread evidence thread can't change whether one is due.
            closed = _stamp_closed(tracking, ledger, now)
            if (registered or closed) and not dry_run:
                save_po_delivery(tracking)
            # A partial read is still cached (its messages are real, so quotes can
            # be checked against them) but marked, and send-followups won't chase
            # off it: a reply in the mailbox we couldn't read might answer the ask.
            new_cache = {"synced_at": now.isoformat(), "lookback_days": lookback,
                         "errors": list(errors), "messages": cached_msgs,
                         "threads": cache_threads,
                         # Kept for GET /api/pos/delivery and po_health: these
                         # used to be computed here and dropped.
                         "not_in_tracker": sorted(untracked.values(),
                                                  key=lambda u: u["po_number"]),
                         "requested_but_arrived": sorted(
                             requested_arrived.values(), key=lambda u: u["po_number"])}
            # Which PO(s) each message is about (mailbox labels) and the
            # Lineage / DC dates no PO could be matched to (Pending tab).
            try:
                labels, unmatched = _message_plan(new_cache, tracking, ledger)
            except Exception as exc:  # noqa: BLE001 -- never fail the sync
                _log_exc(exc, "delivery-sync-threads plan")
                labels, unmatched = {}, {}
            for conv, notes in unmatched.items():
                if conv in cache_threads:
                    cache_threads[conv]["unmatched"] = notes
            # A dry run reads (and verifies against) the cache it built, saved
            # nowhere; a real sync saves it first.
            read_cache = new_cache if dry_run else None
            if not dry_run:
                save_po_delivery_threads(new_cache)
                _start_labeling(labels, cached_msgs)
            # Firm appointment changes ("scheduled for 11/11 at 8:30 AM") too,
            # from Lineage or the DC, on any thread about the PO (JD 11/10).
            try:
                rescheduled = _apply_server_schedules(dry_run=dry_run, cache=read_cache)
            except Exception as exc:  # noqa: BLE001 -- never fail the sync
                _log_exc(exc, "delivery-sync-threads schedule")
                rescheduled = [{"applied": False, "reason": _safe_err(exc)}]
            # Planned pickups from Woodside ("Pickup 1100AM/16th"); the
            # bakery's notice for any new / changed one goes out below,
            # after the data lock is released (JD 11/17).
            try:
                pickups = _apply_server_pickups(dry_run=dry_run, cache=read_cache)
            except Exception as exc:  # noqa: BLE001 -- never fail the sync
                _log_exc(exc, "delivery-sync-threads pickup")
                pickups = [{"applied": False, "reason": _safe_err(exc)}]
            # Plain confirmations ("This shows delivered 0900AM/22nd") are
            # applied right here, so the Pending tab moves as soon as the
            # mail is read -- not at the task's next 9:22 / 3:22 run.
            try:
                confirmed = _apply_server_confirmations(dry_run=dry_run, cache=read_cache)
            except Exception as exc:  # noqa: BLE001 -- never fail the sync
                _log_exc(exc, "delivery-sync-threads confirm")
                confirmed = [{"applied": False, "reason": _safe_err(exc)}]
            if (confirmed or rescheduled) and not dry_run:
                # the task reads open_pos off this response: show it the new state
                fresh = load_po_delivery()
                for t in threads:
                    for op in t["open_pos"]:
                        rk = norm_po(op["po_number"])
                        if rk in fresh:
                            op["tracking"] = summary(fresh[rk], now)
            threads.sort(key=lambda t: t["messages"][-1]["sent"], reverse=True)
            if not dry_run:
                _record_sync(True, f"{len(threads)} open thread(s), {len(registered)} "
                                   f"registered, {len(untracked)} not in tracker"
                                   + (f"; PARTIAL read: {errors[0]}" if errors else ""),
                             partial=bool(errors), synced_at=now.isoformat())
            result = {"ok": True, "lookback_days": lookback, "dry_run": dry_run,
                      "synced_at": now.isoformat(),
                      "requested_but_arrived": sorted(requested_arrived),
                      "confirmed_by_server": confirmed,
                      "rescheduled_by_server": rescheduled,
                      "pickups_by_server": pickups,
                      "pickup_notice": None,
                      "threads": threads, "registered": registered,
                      "closed": [tracking[k].get("po_number") or k for k in closed
                                 if tracking[k].get("closed_reason")],
                      "not_in_tracker": sorted(set(not_in_tracker)),
                      "evidence_threads": evidence_threads,
                      "evidence_errors": ev_errors,
                      "errors": errors}
        # The bakery's pickup notice: a Graph send, so never under the data
        # lock (_send_pickup_notices claims / rolls back under it itself).
        try:
            result["pickup_notice"] = _send_pickup_notices(dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 -- never fail the sync
            _log_exc(exc, "delivery-sync-threads pickup notice")
            result["pickup_notice"] = {"sent": False, "error": _safe_err(exc)}
        return jsonify(result)
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "delivery-sync-threads")
        # 500, not 200: the scheduler and the follow-up cron only look at the
        # HTTP status, and a sync that failed every 20 minutes looked healthy.
        if not dry_run:
            _record_sync(False, _safe_err(exc))
        return jsonify({"ok": False, "error": _safe_err(exc), "threads": [],
                        **_safe_sync_age()}), 500


def _record_feed(feed: str, ok: bool, detail: str, **extra) -> None:
    try:
        from core import feed_health
        feed_health.record(feed, ok, detail, **extra)
    except Exception:  # noqa: BLE001 -- health must never break the job
        pass


def _record_sync(ok: bool, detail: str, **extra) -> None:
    _record_feed("delivery-sync", ok, detail, **extra)


def _safe_sync_age() -> dict:
    try:
        rep = _sync_report(_now())
        return {"synced_at": rep["synced_at"],
                "synced_age_minutes": rep["synced_age_minutes"]}
    except Exception:  # noqa: BLE001
        return {"synced_at": "", "synced_age_minutes": None}


def _answers_only(msg: dict, po_key: str, pos_on_thread: list, cache: dict) -> bool:
    """Is ``msg`` a reply to an H&H message that asked about ``po_key`` and no
    other PO on the thread? (JD's follow-up "- PO 1209157 (...): can you
    confirm it delivered" -> Lineage: "This shows delivered.")

    Also true when that H&H message asked about several POs, ``po_key``
    among them, and the reply says it speaks for all of them ("Both shows
    delivered today" -- 5-Orders thread, 11/5)."""
    from integrations.po_delivery import (INTERNAL_TEST_PREFIX, is_ack, is_hh,
                                          names_po, own_text, parse_dt,
                                          speaks_for_all)
    sent = parse_dt(msg.get("sent") or "")
    conv = msg.get("conversation_id") or ""
    earlier = []
    for m in (cache.get("messages") or {}).values():
        if m.get("conversation_id") != conv or not is_hh(m.get("from") or ""):
            continue
        if (m.get("text") or "").lstrip().startswith(INTERNAL_TEST_PREFIX):
            continue
        t = parse_dt(m.get("sent") or "")
        if t is None or sent is None or t >= sent:
            continue
        earlier.append((t, m))
    # The H&H message being answered: the latest one, passing over a bare
    # "Thanks so much" that names no PO (JD 11/11: a thank-you between the
    # ask and Lineage's answer used to make the answer unattributable).
    prev = None
    for t, m in sorted(earlier, key=lambda x: x[0], reverse=True):
        own_m = own_text(m.get("text") or "")
        if is_ack(own_m) and not any(names_po(own_m, p) for p in pos_on_thread):
            continue
        prev = (t, m)
        break
    if prev is None:
        return False
    text = own_text(prev[1].get("text") or "")
    asked = [p for p in dict.fromkeys(pos_on_thread) if names_po(text, p)]
    if asked == [po_key]:
        return True
    return len(asked) > 1 and po_key in asked and speaks_for_all(msg.get("text") or "")


def _named_tracked_pos(ms: list, tracking: dict, already: list,
                       ledger: dict | None = None) -> list:
    """Tracked POs a Quote and Schedule thread talks about without a "PO #:"
    request block for them (JD 12/8). Outlook split the 13 Orders thread when
    JD's 12/4 note added three new orders; every reply after that -- JD's asks
    about 1248798 / 1253297 / 1260828 / 1260827 / 1248799 and Belinda's
    "1248798-delivery 1200Pm/16th" -- landed on the split thread, which only
    listed the new orders. Her dates were tagged "PO ? - needs review" and
    could never be applied. A tracked PO named in a message's own words on the
    thread belongs to it -- but only one still open: tracking keeps delivered
    and closed records forever, and a passing "same dock as <old PO>" must not
    turn a one-order thread into a multi-PO one (Lineage's bare "This shows
    delivered" would then match nothing)."""
    from integrations.po_delivery import names_po, own_text
    texts = [own_text(m.get("text") or "") for m in ms]
    seen = set(already)
    out = []
    for key, rec in tracking.items():
        if key in seen or (rec or {}).get("closed_reason"):
            continue
        if ledger is not None and not _is_open(ledger.get(key), rec):
            continue
        if any(names_po(t, key) for t in texts):
            out.append(key)
            seen.add(key)
    return out


def _message_pos(msg: dict, pos: list, cache: dict) -> list:
    """The PO(s) on the thread a message is about: the ones it names; else,
    from Lineage / the DC, the only PO on the thread or the PO(s) the H&H
    message it answers asked about. An H&H message is about what it names."""
    from integrations.po_delivery import is_hh, names_po, own_text
    own = own_text(msg.get("text") or "")
    named = [p for p in pos if names_po(own, p)]
    if named or is_hh(msg.get("from") or ""):
        return named
    if len(pos) == 1:
        return list(pos)
    return [p for p in pos if _answers_only(msg, p, pos, cache)]


def _message_plan(cache: dict, tracking: dict, ledger: dict) -> tuple:
    """({message_id: [labels]}, {conversation_id: [unmatched date notes]}).
    A Lineage / DC message with a delivery date that can't be tied to a PO on
    a multi-PO thread gets NEEDS_REVIEW_LABEL and an unmatched note."""
    from integrations.po_delivery import (NEEDS_REVIEW_LABEL, date_lines, is_auto_reply,
                                          po_label, sender_may_report, short_place)
    threads = cache.get("threads") or {}
    labels, unmatched = {}, {}

    def label(p):
        trk, lr = tracking.get(p) or {}, ledger.get(p) or {}
        return po_label(trk.get("po_number") or lr.get("po_number") or p,
                        lr.get("distributor", ""),
                        short_place(lr.get("warehouse", ""),
                                    (trk.get("request") or {}).get("address", "")))

    for mid, m in (cache.get("messages") or {}).items():
        conv = m.get("conversation_id") or ""
        th = threads.get(conv)
        if not th:
            continue
        pos = list(dict.fromkeys(th.get("po_numbers") or []))
        if not pos:
            continue
        msg = {**m, "_id": mid}
        about = _message_pos(msg, pos, cache)
        if about:
            labels[mid] = [label(p) for p in about]
            continue
        if not sender_may_report(m.get("from") or "") or is_auto_reply(m):
            continue
        dl = date_lines(m.get("text") or "")
        if dl:
            labels[mid] = [NEEDS_REVIEW_LABEL]
            unmatched.setdefault(conv, []).append({
                "message_id": mid, "sender": m.get("from") or "",
                "sent": m.get("sent") or "", "quote": dl[0],
                "subject": m.get("subject") or ""})
    return labels, unmatched


LABEL_DAYS = 30          # only messages this recent get labeled
LABEL_CAP = 60           # Graph PATCHes per sync (the rest go next sync)


def _label_mailbox(labels: dict, msgs: dict, labeled: dict, now, call_for=None) -> tuple:
    """Add each message's PO labels to its Outlook categories in JD's mailbox.
    A label is added once per message: if JD removes it, it stays removed.
    Existing categories are kept. Returns (labeled, patched, errors)."""
    from integrations.po_delivery import parse_dt
    call_for = call_for or _graph_call
    cutoff = now - timedelta(days=LABEL_DAYS)
    patched, errors, calls = 0, [], {}
    for mid, want in labels.items():
        m = msgs.get(mid) or {}
        box = (m.get("mailbox") or "").strip()
        if not (box.lower().startswith("jd@") and m.get("graph_id")):
            continue
        sent = parse_dt(m.get("sent") or "")
        if sent is None or sent < cutoff:
            continue
        prior = set(labeled.get(mid) or [])
        new = [x for x in want if x not in prior]
        if not new:
            continue
        if patched >= LABEL_CAP:
            break
        existing = list(m.get("categories") or [])
        cats = list(dict.fromkeys(existing + new))
        try:
            if cats != existing:
                if box not in calls:
                    calls[box] = call_for(box)
                call, url = calls[box]
                call("PATCH", f"{url}/{urllib.parse.quote(m['graph_id'])}",
                     {"categories": cats})
                patched += 1
            labeled[mid] = sorted(prior | set(new))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{mid}: {_safe_err(exc)}")
            if len(errors) >= 3:
                break
    keep = set(msgs)
    return {k: v for k, v in labeled.items() if k in keep}, patched, errors


def _run_labeling(labels: dict, msgs: dict) -> None:
    from inventory_tracker import (data_lock, load_po_delivery_labels,
                                   save_po_delivery_labels)
    try:
        labeled = dict((load_po_delivery_labels() or {}).get("labeled") or {})
        labeled, patched, errors = _label_mailbox(labels, msgs, labeled, _now())
        with data_lock():
            save_po_delivery_labels({"updated_at": _now().isoformat(), "labeled": labeled,
                                     "last_wanted": len(labels),
                                     "last_patched": patched, "last_errors": errors})
        print(f"[delivery-labels] wanted={len(labels)} patched={patched} "
              f"errors={errors[:3]}", flush=True)
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "delivery-label-mailbox")


def _start_labeling(labels: dict, msgs: dict) -> None:
    """Label off the request thread (Graph calls never hold the data lock or
    slow the sync's reply). Off in tests and where MS365 isn't set up."""
    import threading
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if (not labels or not os.environ.get("MS365_USER")
            or os.environ.get("DELIVERY_LABELS", "1") == "0"):
        print(f"[delivery-labels] skipped: labels={len(labels)} "
              f"ms365_user={'set' if os.environ.get('MS365_USER') else 'unset'}", flush=True)
        return
    threading.Thread(target=_run_labeling, args=(labels, dict(msgs)), daemon=True).start()


def _verify_evidence(ev: dict, po_key: str, cache: dict, tracked: bool = True) -> tuple:
    """Check an event's evidence against what the last sync read from the
    mailbox. Returns (event, None) with sender / sent replaced by the
    mailbox's own values, or (event, reason) when it can't be trusted: the
    message wasn't read, its thread doesn't list this PO, the quote isn't in
    it, or -- on a thread about several POs -- nothing ties the message to
    THIS PO. (The sender rule -- Lineage or the DC only -- is apply_event's.)"""
    from integrations.po_delivery import (delivered_quote_problem, names_po,
                                          own_text, quote_in_text)
    evid = dict(ev.get("evidence") or {})
    msg = (cache.get("messages") or {}).get(str(evid.get("message_id") or ""))
    if not msg:
        return ev, ("evidence.message_id isn't a message the last sync read "
                    "(run sync-threads, then quote a message from it)")
    th = (cache.get("threads") or {}).get(msg.get("conversation_id") or "") or {}
    if po_key not in (th.get("po_numbers") or []):
        return ev, "that message's thread doesn't list this PO"
    if not quote_in_text(str(evid.get("quote") or ""), msg.get("text") or ""):
        return ev, "evidence.quote isn't in that message (quote it word for word)"
    # A thread about several POs: a line proves something about THIS PO only
    # if the message names it in its own text, or answers an H&H message that
    # asked about it alone. Otherwise "Yes this shows delivered" on the
    # 393072B2 / 014511763291 thread could release either (review 10/22).
    pos_on_thread = list(dict.fromkeys(th.get("po_numbers") or []))
    if (len(pos_on_thread) > 1
            and not names_po(own_text(msg.get("text") or ""), po_key)
            and not _answers_only(msg, po_key, pos_on_thread, cache)):
        return ev, (f"that thread covers {len(pos_on_thread)} POs and the message "
                    f"doesn't say which -- quote a message that names {po_key}, or "
                    f"one answering an H&H message that asked about {po_key} alone")
    # A delivery releases the PO into on-hand: the quote must be a plain,
    # contiguous confirmation line of that message -- not words stitched
    # with "..." or cut out of "This has not delivered yet" (2026-12 review).
    kind = str(ev.get("event") or "").strip().lower()
    if kind == "delivered":
        why = delivered_quote_problem(str(evid.get("quote") or ""),
                                      msg.get("text") or "")
        if why:
            return ev, why
    # A schedule read off a one-off delivery thread can't START tracking a PO:
    # tracking holds the PO out of on-hand, and nothing can chase a PO that
    # isn't on a Quote and Schedule thread (it would sit held, unchased).
    if th.get("evidence_only") and not tracked and kind in ("scheduled", "rescheduled"):
        return ev, ("this PO isn't tracked, and a schedule from a one-off delivery "
                    "thread can't start tracking it (only the Quote and Schedule "
                    "request does)")
    evid["sender"] = msg.get("from") or ""
    evid["sent"] = msg.get("sent") or evid.get("sent") or ""
    return {**ev, "evidence": evid}, None


def _split_trucks_named(key: str, cache: dict) -> tuple:
    """(trucks, confirmed) for an all-digit PO that Lineage split across
    trucks: every "<PO><letter>" token Lineage / the DC / a carrier wrote on
    a thread listing the PO, and the ones a plain confirmation line
    (po_delivery.confirmation_lines) speaks for -- the line names the token,
    or the message names that one truck token alone.

    1202942 (CW, 11/23): Lineage billed the second truck as 1202942A. A
    bare "This shows delivered" for one truck used to release the WHOLE PO."""
    from integrations.po_delivery import (confirmation_lines, may_confirm_delivery,
                                          own_text, split_trucks)
    convs = {c for c, th in (cache.get("threads") or {}).items()
             if key in (th.get("po_numbers") or [])}
    trucks, confirmed = set(), set()
    if not convs or not key.isdigit():
        return trucks, confirmed
    for m in (cache.get("messages") or {}).values():
        if (m.get("conversation_id") or "") not in convs:
            continue
        if not may_confirm_delivery(m.get("from") or ""):
            continue
        own = own_text(m.get("text") or "")
        named = split_trucks(own, key)
        trucks |= named | split_trucks(m.get("subject") or "", key)
        for line, _kind in confirmation_lines(m.get("text") or ""):
            on_line = split_trucks(line, key)
            if on_line:
                confirmed |= on_line
            elif len(named) == 1:
                confirmed |= named
    return trucks, confirmed


def _split_unconfirmed(key: str, cache: dict) -> set:
    """The split-truck tokens of PO ``key`` not yet confirmed delivered."""
    trucks, confirmed = _split_trucks_named(key, cache)
    return trucks - confirmed


# What only the server may decide about an event: whether its time is real
# (time_known -- the quote decides, quote_has_time), whether its date is an
# estimate, and that the server read it itself (source "server").
_SERVER_ONLY_FIELDS = ("force", "time_known", "date_estimated", "source")


def _apply_events(events: list, limited: bool = False, dry_run: bool = False,
                  cache: dict = None) -> dict:
    """Verify + apply delivery events (the events route, and the server's own
    confirmation reader). Caller holds the data lock. ``cache`` is the thread
    cache to verify against (default: the saved one -- a dry-run sync passes
    the one it read without saving it)."""
    from inventory_tracker import (
        load_po_delivery, load_po_delivery_threads, save_po_delivery,
    )
    from integrations.po_delivery import apply_event, norm_po, summary
    tracking = load_po_delivery()
    ledger = _ledger_by_po()
    if cache is None:
        cache = load_po_delivery_threads() or {}
    now = _now()
    results, touched = [], []
    for ev in events:
        ev = dict(ev) if isinstance(ev, dict) else {}
        key = norm_po(ev.get("po_number") or "")
        lr = ledger.get(key)
        if lr is None and key not in tracking:
            results.append({"po_number": ev.get("po_number"), "applied": False,
                            "reason": "PO not in the tracker"})
            continue
        kind = str(ev.get("event") or "").strip().lower()
        if limited:
            for k in _SERVER_ONLY_FIELDS:
                ev.pop(k, None)
            if kind not in ("scheduled", "rescheduled", "picked_up", "delivered",
                            "pickup_scheduled"):
                results.append({"po_number": ev.get("po_number"), "applied": False,
                                "reason": f"'{kind}' isn't allowed with the delivery key"})
                continue
        if kind in ("scheduled", "rescheduled", "picked_up", "delivered",
                    "pickup_scheduled"):
            ev, why = _verify_evidence(ev, key, cache, tracked=key in tracking)
            if why:
                results.append({"po_number": ev.get("po_number"), "applied": False,
                                "reason": why})
                continue
        split_override = None
        if kind == "delivered":
            waiting = _split_unconfirmed(key, cache)
            # An operator who KNOWS every truck landed (the hold reads only
            # what Lineage wrote on the threads) may override it: a delivered
            # event for the whole PO with force: true and a reason. The
            # delivery key never carries force (_SERVER_ONLY_FIELDS).
            if (waiting and ev.get("force") is True
                    and str(ev.get("reason") or "").strip()):
                split_override = {"trucks": sorted(waiting),
                                  "reason": str(ev.get("reason")).strip()[:300]}
                waiting = set()
            if waiting:
                results.append({"po_number": ev.get("po_number"), "applied": False,
                                "reason": ("split delivery: Lineage named truck(s) "
                                           + ", ".join(sorted(waiting)) + " -- held "
                                           "until each is confirmed delivered")})
                continue
        rec, change, err = apply_event(tracking.get(key), ev, now)
        if err:
            results.append({"po_number": ev.get("po_number"), "applied": False,
                            "reason": err})
            continue
        if change is None:
            results.append({"po_number": ev.get("po_number"), "applied": False,
                            "reason": "no change (already recorded)"})
            continue
        if split_override is not None:
            rec.setdefault("split_hold_overrides", []).append(
                {**split_override, "at": now.isoformat()})
        tracking[key] = rec
        touched.append(key)
        results.append({"po_number": rec["po_number"], "applied": True,
                        "change": change, "tracking": summary(rec, now),
                        "ledger_status_before": (lr or {}).get("status", "")})
        if split_override is not None:
            results[-1]["split_hold_overridden"] = split_override
    inventory = {}
    rederived = None
    if touched and not dry_run:
        save_po_delivery(tracking)
        for key in dict.fromkeys(touched):
            inventory[key] = _apply_to_inventory(key, tracking[key])
        if any(tracking[k].get("status") == "delivered" for k in touched):
            # A new confirmed delivery is a new lead-time sample: re-estimate
            # the arrivals still derived from a ship date.
            try:
                from blueprints.freight import rederive_estimated_arrivals
                rederived = rederive_estimated_arrivals(dry_run=False)
            except Exception as exc:  # noqa: BLE001 -- never fail the event
                _log_exc(exc, "delivery-events rederive")
        after = _ledger_by_po()
        for r in results:
            if r.get("applied"):
                k = norm_po(r["po_number"])
                r["inventory"] = inventory.get(k, {})
                r["ledger_status_after"] = (after.get(k) or {}).get("status", "")
    out = {"ok": True, "dry_run": dry_run, "results": results}
    if rederived is not None:
        out["arrivals_rederived"] = {k: rederived.get(k)
                                     for k in ("pos_changed", "changes")}
    return out


def apply_invoice_deliveries(invoices: "list | None" = None, dry_run: bool = False) -> dict:
    """A Lineage freight invoice means the PO was delivered (JD 12/14). For
    every invoiced PO the tracker still holds as not delivered: confirm it --
    dated to its passed delivery appointment when there is one (on or before
    the invoice date), else to the invoice date, flagged estimated (the
    latest it can have arrived; JD 11/12 "marked as arrived" matters more
    than the exact day, which a later message can correct). Idempotent."""
    from inventory_tracker import (data_lock, load_freight_invoices,
                                   load_po_delivery, load_po_delivery_threads,
                                   save_po_delivery)
    from integrations.po_delivery import (LINEAGE_INVOICE_SENDER, apply_event,
                                          awaiting_final, norm_po, parse_dt)
    results, touched = [], []
    with data_lock():
        if invoices is None:
            invoices = load_freight_invoices() or []
        tracking = load_po_delivery()
        ledger = _ledger_by_po()
        cache = load_po_delivery_threads() or {}
        now = _now()
        for invc in invoices:
            if not isinstance(invc, dict):
                continue
            ino = str(invc.get("invoice_number") or "").strip()
            idate = str(invc.get("invoice_date") or "").strip()[:10]
            idt = parse_dt(idate) if idate else None
            pos = list(invc.get("po_numbers") or []) or (
                [invc["po_number"]] if invc.get("po_number") else [])
            for po in pos:
                key = norm_po(po)
                rec, lr = tracking.get(key), ledger.get(key)
                if not key or (rec is None and lr is None):
                    continue
                # A final delivery stands; a carrier's provisional one is
                # finalized by the invoice. A ledger-arrived PO is confirmed
                # too (no stock moves -- it has no rows left on order), which
                # ends its "never confirmed delivered" warning.
                if (rec or {}).get("status") == "delivered" and not awaiting_final(rec):
                    continue
                if str((lr or {}).get("status") or "") in ("cancelled", "canceled"):
                    continue
                # One truck's invoice must not release a split PO whole.
                if _split_unconfirmed(key, cache):
                    results.append({"po_number": po, "invoice": ino, "applied": False,
                                    "reason": "split delivery: other truck(s) unconfirmed"})
                    continue
                appt = parse_dt((rec or {}).get("delivery_appt") or "")
                if appt is not None and appt > now:
                    # The tracker expects the truck later: an early invoice
                    # never moves stock in ahead of the appointment.
                    results.append({"po_number": po, "invoice": ino, "applied": False,
                                    "reason": "delivery appointment still ahead"})
                    continue
                ledger_arr = str((lr or {}).get("arrival_date") or "")[:10]
                if (rec or {}).get("status") == "delivered" and awaiting_final(rec):
                    # A carrier already gave the date: the invoice finalizes
                    # it without moving it (an estimated event keeps the date).
                    at, est = str(rec.get("delivered_at") or idate)[:10], True
                elif str((lr or {}).get("status") or "") == "arrived" and ledger_arr:
                    # Already arrived on the books: confirm on that day, so
                    # the Pending / Arrived date the operator sees stays put.
                    at, est = ledger_arr, True
                elif appt is not None and (idt is None or appt.date() <= idt.date()):
                    at, est = str(rec["delivery_appt"])[:10], False
                elif idt is not None and idt <= now:
                    at, est = idate, True
                else:
                    continue
                ev = {"po_number": po, "event": "delivered", "delivered_at": at,
                      "date_estimated": est, "time_known": False, "source": "lineage-invoice",
                      "evidence": {"message_id": str(invc.get("source_message_id") or f"invoice:{ino}"),
                                   "sender": LINEAGE_INVOICE_SENDER, "sent": idate,
                                   "quote": "Lineage billed the freight invoice for this shipment"}}
                new, change, err = apply_event(rec, ev, now)
                if err or change is None:
                    results.append({"po_number": po, "invoice": ino, "applied": False,
                                    "reason": err or "no change"})
                    continue
                tracking[key] = new
                touched.append(key)
                results.append({"po_number": po, "invoice": ino, "applied": True,
                                "delivered_at": at, "date_estimated": est})
        if touched and not dry_run:
            save_po_delivery(tracking)
            for key in dict.fromkeys(touched):
                try:
                    _apply_to_inventory(key, tracking[key])
                except Exception as exc:  # noqa: BLE001
                    _log_exc(exc, "invoice delivery -> inventory")
    return {"dry_run": dry_run, "confirmed": [r for r in results if r["applied"]],
            "skipped": [r for r in results if not r["applied"]]}


def _server_confirmations(tracking: dict, ledger: dict, cache: dict, now) -> list:
    """Delivery events the server can read off the synced threads by itself:
    one per held PO, from the oldest plain confirmation (Lineage or the DC,
    after the PO was sent) that names that PO -- on its line, in the message,
    or by answering an H&H message that asked about it alone. Each is then
    verified and applied exactly like one the task posts.

    A confirmation that says no day ("9314683Y-delivered") and has no passed
    appointment to fall back on still marks the PO arrived, dated to the day
    it was sent (po_delivery.delivered_by_sent_day, flagged estimated). A PO
    delivered on such an estimate stays readable here, so the first later
    message that states the day corrects it. Lines that state a day go first."""
    from integrations.po_delivery import (
        HOLD_STATUSES, apply_event, awaiting_final, confirmation_lines,
        delivered_at_from, delivered_by_sent_day, delivered_date_estimated,
        dock_zone, may_confirm_delivery, names_po, on_site_at, own_text,
        parse_dt, sender_may_report, split_trucks, states_a_day, wall_time,
    )
    threads = cache.get("threads") or {}
    by_conv: dict = {}
    for mid, m in (cache.get("messages") or {}).items():
        by_conv.setdefault(m.get("conversation_id") or "", []).append({**m, "_id": mid})
    events = []
    for key, rec in tracking.items():
        correcting = delivered_date_estimated(rec)
        # delivered on a carrier's word: only Lineage / the DC can finalize
        awaiting = awaiting_final(rec)
        if ((rec.get("status") not in HOLD_STATUSES and not correcting
             and not awaiting) or rec.get("closed_reason")):
            continue
        # A PO Lineage split across trucks: held until every truck it named
        # is confirmed, then dated by the latest truck's confirmation.
        trucks, _done = _split_trucks_named(key, cache)
        if trucks - _done:
            continue
        estimate_day = wall_time(rec.get("delivered_at") or "")[:10] if correcting else ""
        req = parse_dt(rec.get("requested_at") or "")
        lr = ledger.get(key) or {}
        zone = dock_zone((rec.get("request") or {}).get("address", ""),
                         lr.get("warehouse", ""))
        cands = []
        for conv, th in threads.items():
            pos = list(dict.fromkeys(th.get("po_numbers") or []))
            if key not in pos:
                continue
            for m in by_conv.get(conv, []):
                sent = parse_dt(m.get("sent") or "")
                frm = m.get("from") or ""
                final = sender_may_report(frm)
                if (sent is None or not may_confirm_delivery(frm)
                        or (awaiting and not final)
                        or (correcting and not final)
                        or (req and sent < req)):
                    continue
                own = own_text(m.get("text") or "")
                named = [p for p in pos if names_po(own, p)]
                for line, kind in confirmation_lines(m.get("text") or ""):
                    on_line = [p for p in pos if names_po(line, p)]
                    if on_line:
                        ok = on_line == [key]
                    elif named:
                        ok = named == [key]
                    else:
                        ok = len(pos) == 1 or _answers_only(m, key, pos, cache)
                    if ok and trucks:
                        ok = bool(split_trucks(line, key) or split_trucks(own, key))
                    if not ok:
                        continue
                    if kind == "on_site":
                        # the truck is at the door: arrived when this was sent
                        at = on_site_at(m.get("sent") or "", zone)
                        stated = at is not None
                    else:
                        at = delivered_at_from(line, m.get("sent") or "", zone,
                                               rec.get("delivery_appt") or "")
                        stated = states_a_day(line)
                    estimated = False
                    if at is None and not stated:
                        day = delivered_by_sent_day(m.get("sent") or "", zone)
                        at, estimated = ((day, False), True) if day else (None, False)
                    if at is None or (estimated and correcting and not awaiting):
                        continue
                    if correcting and not awaiting and at[0][:10] > estimate_day:
                        continue      # it had arrived by the estimate: never later
                    ev = {"po_number": rec.get("po_number") or key, "event": "delivered",
                          "delivered_at": at[0], "time_known": at[1], "source": "server",
                          "evidence": {"message_id": m["_id"], "sender": m.get("from"),
                                       "sent": m.get("sent"), "quote": line}}
                    if estimated:
                        ev["date_estimated"] = True
                    # a split PO arrived with its LAST truck: newest first
                    order = -sent.timestamp() if trucks else sent.timestamp()
                    cands.append((not final, not stated, kind == "on_site", order,
                                  not at[1], ev))
        # Lineage / the DC before a third-party carrier; then a line that
        # states the day; then one that says "delivered"
        # over an "on site" relay (dispatch passes that on late); then the
        # oldest message (an undated "delivered" is dated by it: the earliest
        # is the tightest); within a message, a line with a time first
        for *_rank, ev in sorted(cands, key=lambda c: c[:5]):
            ev2, why = _verify_evidence(ev, key, cache)
            if why:
                continue
            _rec, change, err = apply_event(rec, ev2, now)
            if not err and change:
                events.append(ev)
                break
    return events


def _server_schedules(tracking: dict, ledger: dict, cache: dict, now) -> list:
    """Appointment changes the server can read off the synced threads by
    itself (po_delivery.appointment_lines): firm "scheduled for 11/11 at 8:30
    AM" statements from Lineage or the receiving DC, on any thread about the
    PO -- Quote and Schedule or a one-off delivery thread. Messages are taken
    oldest first so the latest firm date wins; each event is verified and
    applied exactly like one the task posts (stale / implausible refused)."""
    from integrations.po_delivery import (
        HOLD_STATUSES, apply_event, appointment_from, appointment_lines,
        dock_zone, is_auto_reply, names_po, own_text, parse_dt, sender_may_report,
    )
    threads = cache.get("threads") or {}
    by_conv: dict = {}
    for mid, m in (cache.get("messages") or {}).items():
        by_conv.setdefault(m.get("conversation_id") or "", []).append({**m, "_id": mid})
    events = []
    for key, rec in tracking.items():
        if rec.get("status") not in HOLD_STATUSES or rec.get("closed_reason"):
            continue
        req = parse_dt(rec.get("requested_at") or "")
        lr = ledger.get(key) or {}
        zone = dock_zone((rec.get("request") or {}).get("address", ""),
                         lr.get("warehouse", ""))
        cands = []
        for conv, th in threads.items():
            pos = list(dict.fromkeys(th.get("po_numbers") or []))
            if key not in pos:
                continue
            for m in by_conv.get(conv, []):
                sent = parse_dt(m.get("sent") or "")
                if (sent is None or not sender_may_report(m.get("from") or "")
                        or (req and sent < req) or is_auto_reply(m)):
                    continue
                own = own_text(m.get("text") or "")
                named = [p for p in pos if names_po(own, p)]
                for line in appointment_lines(m.get("text") or ""):
                    on_line = [p for p in pos if names_po(line, p)]
                    if on_line:
                        ok = on_line == [key]
                    elif named:
                        ok = named == [key]
                    else:
                        ok = len(pos) == 1 or _answers_only(m, key, pos, cache)
                    if ok:
                        cands.append((sent, m, line))
        work = rec
        for _sent, m, line in sorted(cands, key=lambda c: c[0]):
            appt = appointment_from(line, m.get("sent") or "", zone,
                                    work.get("delivery_appt") or "")
            if appt is None:
                continue
            ev = {"po_number": rec.get("po_number") or key,
                  "event": "rescheduled" if work.get("delivery_appt") else "scheduled",
                  "delivery_appt": appt, "source": "server",
                  "evidence": {"message_id": m["_id"], "sender": m.get("from"),
                               "sent": m.get("sent"), "quote": line}}
            ev2, why = _verify_evidence(ev, key, cache, tracked=True)
            if why:
                continue
            nxt, change, err = apply_event(work, ev2, now)
            if err or not change:
                continue
            work = nxt
            events.append(ev)
    return events


def _server_pickups(tracking: dict, ledger: dict, cache: dict, now) -> list:
    """Planned Woodside pickups the server reads itself (po_delivery.
    pickup_lines) from Lineage, on any thread about a held PO. Oldest first,
    so the latest firm date wins."""
    from integrations.po_delivery import (
        HOLD_STATUSES, apply_event, is_auto_reply, names_po, own_text, parse_dt,
        pickup_from, pickup_lines, sender_may_report,
    )
    threads = cache.get("threads") or {}
    by_conv: dict = {}
    for mid, m in (cache.get("messages") or {}).items():
        by_conv.setdefault(m.get("conversation_id") or "", []).append({**m, "_id": mid})
    events = []
    for key, rec in tracking.items():
        if rec.get("status") not in HOLD_STATUSES or rec.get("closed_reason"):
            continue
        req = parse_dt(rec.get("requested_at") or "")
        cands = []
        for conv, th in threads.items():
            pos = list(dict.fromkeys(th.get("po_numbers") or []))
            if key not in pos:
                continue
            for m in by_conv.get(conv, []):
                sent = parse_dt(m.get("sent") or "")
                if (sent is None or not sender_may_report(m.get("from") or "")
                        or (req and sent < req) or is_auto_reply(m)):
                    continue
                own = own_text(m.get("text") or "")
                named = [p for p in pos if names_po(own, p)]
                for line in pickup_lines(m.get("text") or ""):
                    on_line = [p for p in pos if names_po(line, p)]
                    if on_line:
                        ok = on_line == [key]
                    elif named:
                        ok = named == [key]
                    else:
                        ok = len(pos) == 1 or _answers_only(m, key, pos, cache)
                    if ok:
                        cands.append((sent, m, line))
        work = rec
        for _sent, m, line in sorted(cands, key=lambda c: c[0]):
            at = pickup_from(line, m.get("sent") or "")
            if at is None:
                continue
            ev = {"po_number": rec.get("po_number") or key, "event": "pickup_scheduled",
                  "pickup_at": at, "source": "server",
                  "evidence": {"message_id": m["_id"], "sender": m.get("from"),
                               "sent": m.get("sent"), "quote": line}}
            ev2, why = _verify_evidence(ev, key, cache, tracked=True)
            if why:
                continue
            nxt, change, err = apply_event(work, ev2, now)
            if err or not change:
                continue
            work = nxt
            events.append(ev)
    return events


def _apply_server_pickups(dry_run: bool = False, cache: dict = None) -> list:
    from inventory_tracker import load_po_delivery, load_po_delivery_threads
    if cache is None:
        cache = load_po_delivery_threads() or {}
    events = _server_pickups(load_po_delivery(), _ledger_by_po(), cache, _now())
    if not events:
        return []
    out = _apply_events(events, dry_run=dry_run, cache=cache)
    return [{k: r.get(k) for k in ("po_number", "applied", "reason", "change")}
            for r in out.get("results") or []]


def _send_new_mail(sender: str, to, cc, subject: str, body_text: str) -> None:
    """A new (not threaded) email from ``sender``'s mailbox."""
    from integrations.email_scanner import GRAPH_BASE
    call, _box = _graph_call(sender)
    rc = lambda addrs: [{"emailAddress": {"address": a}} for a in addrs]  # noqa: E731
    call("POST", f"{GRAPH_BASE}/users/{urllib.parse.quote(sender)}/sendMail", {
        "message": {"subject": subject,
                    "body": {"contentType": "Text", "content": body_text},
                    "toRecipients": rc(to), "ccRecipients": rc(cc)},
        "saveToSentItems": True})


def _pickup_day_end(day: str):
    """End of a date-only pickup day in Woodside's zone (PICKUP_ORIGIN_TZ),
    as aware UTC; None when it isn't a date."""
    from zoneinfo import ZoneInfo
    from integrations.po_delivery import PICKUP_ORIGIN_TZ
    try:
        d = datetime.fromisoformat(str(day).strip()[:10])
    except ValueError:
        return None
    end = (d + timedelta(days=1)).replace(tzinfo=ZoneInfo(PICKUP_ORIGIN_TZ))
    return end.astimezone(timezone.utc)


def _send_pickup_notices(dry_run: bool = False) -> dict:
    """Email the bakery (po_delivery.pickup_notice_to) about every held PO
    whose Lineage pickup from Woodside is new or changed and still ahead.
    One email per run. Call it WITHOUT the data lock held: the notice is
    claimed (recorded) under the lock, sent outside it -- a Graph send can
    take 30 s and every page of the app waits on that lock -- and then
    rolled back under the lock if the send failed, so it is never sent twice
    and a failure retries on the next sync (the send-followups claim
    pattern)."""
    from inventory_tracker import data_lock, load_po_delivery, save_po_delivery
    from integrations.po_delivery import (
        FOLLOWUP_FROM, HOLD_STATUSES, parse_dt, pickup_notice, pickup_notice_to,
    )
    with data_lock():
        tracking = load_po_delivery()
        ledger = _ledger_by_po()
        now = _now()
        items = []
        for key, rec in tracking.items():
            at = rec.get("pickup_at") or ""
            dt = parse_dt(at)
            if (rec.get("status") not in HOLD_STATUSES or rec.get("closed_reason")
                    or dt is None):
                continue
            if len(at) <= 10:
                # date only: still ahead until that day ends at Woodside
                # (parse_dt reads a bare date as UTC midnight -- 7 PM the
                # evening before in New York)
                dt = _pickup_day_end(at) or dt + timedelta(days=1)
            if dt < now:
                continue                 # already gone
            told = (rec.get("pickup_notice") or {}).get("pickup_at") or ""
            if told == at:
                continue
            lr = ledger.get(key) or {}
            items.append({"key": key, "po_number": rec.get("po_number") or key,
                          "distributor": lr.get("distributor", ""),
                          "warehouse": lr.get("warehouse", ""),
                          "total_cs": lr.get("total_cs", 0),
                          "pickup_at": at, "previous": told})
        if not items:
            return {"sent": False, "po_numbers": []}
        subject, body = pickup_notice(items)
        out = {"sent": False, "po_numbers": [i["po_number"] for i in items],
               "to": list(pickup_notice_to()), "subject": subject}
        if dry_run:
            out["body"] = body
            return out
        # 1) claim under the lock: a concurrent sync now sees these as told
        before = {i["key"]: tracking[i["key"]].get("pickup_notice") for i in items}
        claimed = {}
        for i in items:
            notice = {"pickup_at": i["pickup_at"], "at": now.isoformat(),
                      "previous": i["previous"], "to": list(pickup_notice_to())}
            tracking[i["key"]] = {**tracking[i["key"]], "pickup_notice": notice}
            claimed[i["key"]] = notice
        save_po_delivery(tracking)
    # 2) send outside the lock
    try:
        _send_new_mail(FOLLOWUP_FROM, pickup_notice_to(), (), subject, body)
        out["sent"] = True
        return out
    except Exception as exc:  # noqa: BLE001 -- retry next sync
        _log_exc(exc, "delivery pickup notice")
        out["error"] = _safe_err(exc)
    # 3) the send failed: roll back the claims this run made (only where
    #    nothing newer replaced them meanwhile)
    with data_lock():
        tracking = load_po_delivery()
        for k, prev in before.items():
            if k not in tracking or tracking[k].get("pickup_notice") != claimed[k]:
                continue
            r = dict(tracking[k])
            if prev is None:
                r.pop("pickup_notice", None)
            else:
                r["pickup_notice"] = prev
            tracking[k] = r
        save_po_delivery(tracking)
    return out


def _apply_server_schedules(dry_run: bool = False, cache: dict = None) -> list:
    """Read + apply the firm appointment changes now in the thread cache.
    Caller holds the data lock. Returns the applied results."""
    from inventory_tracker import load_po_delivery, load_po_delivery_threads
    if cache is None:
        cache = load_po_delivery_threads() or {}
    events = _server_schedules(load_po_delivery(), _ledger_by_po(), cache, _now())
    if not events:
        return []
    out = _apply_events(events, dry_run=dry_run, cache=cache)
    return [{k: r.get(k) for k in ("po_number", "applied", "reason", "change")}
            for r in out.get("results") or []]


def _apply_server_confirmations(dry_run: bool = False, cache: dict = None) -> list:
    """Read + apply the plain confirmations now in the thread cache.
    Caller holds the data lock. Returns the applied results."""
    from inventory_tracker import load_po_delivery, load_po_delivery_threads
    if cache is None:
        cache = load_po_delivery_threads() or {}
    events = _server_confirmations(load_po_delivery(), _ledger_by_po(), cache, _now())
    if not events:
        return []
    out = _apply_events(events, dry_run=dry_run, cache=cache)
    return [{k: r.get(k) for k in ("po_number", "applied", "reason", "change",
                                   "ledger_status_after")}
            for r in out.get("results") or []]


@delivery_bp.route("/api/pos/delivery/events", methods=["POST"])
@with_data_lock
def api_delivery_events():
    """Apply events read off the threads. Body {events:[{po_number, event,
    delivery_appt?, pickup_at?, delivered_at?, confirmation_no?, evidence:
    {message_id, sender, sent, quote}}], dry_run}. Dates are ISO with the
    receiving dock's UTC offset. Each result says what moved, or why not."""
    try:
        body = request.get_json(silent=True) or {}
        dry_run = bool(body.get("dry_run", False))
        events = body.get("events") or []
        if not isinstance(events, list):
            return jsonify({"ok": False, "error": "events must be a list"}), 400
        out = _apply_events(events, limited=_scope() == "delivery", dry_run=dry_run)
        return jsonify(out)
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "delivery-events")
        return jsonify({"ok": False, "error": _safe_err(exc), "results": []}), 200


@delivery_bp.route("/api/pos/delivery/chased", methods=["POST"])
@with_data_lock
def api_delivery_chased():
    """Record follow-ups sent: {po_numbers:[...], ask, message_id}."""
    from inventory_tracker import load_po_delivery, save_po_delivery
    from integrations.po_delivery import norm_po, record_chase
    try:
        body = request.get_json(silent=True) or {}
        ask = str(body.get("ask") or "").strip()
        if ask not in ("schedule", "confirm_delivery", "other"):
            return jsonify({"ok": False, "error": "ask must be schedule | confirm_delivery | other"}), 400
        tracking = load_po_delivery()
        now = _now()
        done, missing = [], []
        for po in body.get("po_numbers") or []:
            key = norm_po(po)
            if key not in tracking:
                missing.append(po)
                continue
            tracking[key] = record_chase(tracking[key], ask, now,
                                         str(body.get("message_id") or ""))
            done.append(tracking[key]["po_number"])
        if done and not body.get("dry_run"):
            save_po_delivery(tracking)
        return jsonify({"ok": True, "recorded": done, "not_tracked": missing})
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "delivery-chased")
        return jsonify({"ok": False, "error": _safe_err(exc)}), 200


def _graph_call(sender: str):
    """(call, box) for Graph requests from ``sender``'s mailbox -- the same
    calls /api/email/send makes."""
    import urllib.request
    from core.http import _TRUSTED_OUTBOUND_HOSTS
    from integrations.email_scanner import GRAPH_BASE, EmailInboxClient
    token = EmailInboxClient()._ms365_token()

    def call(method, url, data=None):
        if (urllib.parse.urlparse(url).hostname or "").lower() not in _TRUSTED_OUTBOUND_HOSTS:
            raise ValueError("refusing outbound request to untrusted host")
        payload = None if data is None else json.dumps(data).encode("utf-8")
        headers = {"Authorization": f"Bearer {token}"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return raw.decode("utf-8", "replace") if raw else ""

    return call, f"{GRAPH_BASE}/users/{urllib.parse.quote(sender)}/messages"


def _graph_error_text(exc) -> str:
    """Graph's own error code + message from an HTTPError body ('' if none)."""
    try:
        body = exc.read().decode("utf-8", "replace")  # type: ignore[attr-defined]
        err = (json.loads(body) or {}).get("error") or {}
        return ("%s: %s" % (err.get("code") or "", err.get("message") or "")).strip(": ")[:300]
    except Exception:  # noqa: BLE001
        return ""


def _resolve_graph_id(sender: str, internet_message_id: str) -> str:
    """The CURRENT Graph id of a message in ``sender``'s mailbox, found by its
    permanent internetMessageId. Graph ids change when a message is moved
    between folders (Inbox rules, archiving), so a stored id can go stale."""
    if not internet_message_id:
        return ""
    call, box = _graph_call(sender)
    flt = urllib.parse.quote("internetMessageId eq '%s'" % internet_message_id.replace("'", "''"))
    res = json.loads(call("GET", f"{box}?$filter={flt}&$select=id,isDraft,parentFolderId&$top=5") or "{}")
    for m in res.get("value") or []:
        if not m.get("isDraft") and m.get("id"):
            return m["id"]
    return ""


_NOT_REPLYABLE = re.compile(r"^\s*(read:|automatic reply|undeliverable|recall:|accepted:|declined:|tentative:)",
                            re.IGNORECASE)


def _conversation_candidates(sender: str, conversation_id: str, skip: set) -> list:
    """Graph ids of the other messages in ``sender``'s copy of the thread
    that can take a reply, newest first (drafts, read receipts, auto-replies,
    recalls and meeting responses left out)."""
    if not conversation_id:
        return []
    call, box = _graph_call(sender)
    flt = urllib.parse.quote("conversationId eq '%s'" % conversation_id.replace("'", "''"))
    res = json.loads(call("GET", f"{box}?$filter={flt}&$select=id,isDraft,subject,"
                                 "receivedDateTime&$top=50") or "{}")
    rows = [m for m in res.get("value") or []
            if m.get("id") and m["id"] not in skip and not m.get("isDraft")
            and not _NOT_REPLYABLE.match(m.get("subject") or "")]
    rows.sort(key=lambda m: m.get("receivedDateTime") or "", reverse=True)
    return [m["id"] for m in rows]


def _create_reply(sender: str, reply_to_graph_id: str, internet_message_id: str = "",
                  conversation_id: str = "") -> str:
    """createReply on the thread's latest message; returns the draft id.

    12/14: three Lineage follow-ups failed 4 days running with a bare
    "HTTP 400" on createReply. On a 400/404 the message is looked up again by
    its internetMessageId and the reply retried once; Graph's own error text
    goes into the raised error so the next failure says why."""
    import urllib.error
    call, box = _graph_call(sender)
    uq = urllib.parse.quote
    try:
        raw = call("POST", f"{box}/{uq(reply_to_graph_id)}/createReply")
    except urllib.error.HTTPError as exc:
        why = _graph_error_text(exc)
        if exc.code not in (400, 404):
            raise RuntimeError(f"HTTP {exc.code} {why}".strip()) from exc
        tried = {reply_to_graph_id}
        candidates = []
        fresh = _resolve_graph_id(sender, internet_message_id)
        if fresh and fresh not in tried:
            candidates.append(fresh)
        # 12/14: "ErrorInvalidReferenceItem -- the reference item does not
        # support the requested operation": the newest message in the thread
        # was not one Outlook can reply to. Fall back to the thread's newest
        # message that is.
        try:
            candidates += [c for c in _conversation_candidates(
                sender, conversation_id, tried | set(candidates))]
        except Exception as exc2:  # noqa: BLE001
            _log_exc(exc2, "createReply: list thread")
        raw, last = None, why
        for cand in candidates[:3]:
            try:
                raw = call("POST", f"{box}/{uq(cand)}/createReply")
                break
            except urllib.error.HTTPError as exc3:
                last = _graph_error_text(exc3) or f"HTTP {exc3.code}"
        if raw is None:
            raise RuntimeError(f"HTTP {exc.code} {why} (no other message in the thread "
                               f"could take a reply; last: {last})".strip()) from exc
    draft = json.loads(raw or "{}")
    draft_id = draft.get("id")
    if not draft_id:
        raise RuntimeError("createReply returned no draft id")
    return draft_id


def _send_draft(sender: str, draft_id: str, to, cc, subject: str, body_text: str) -> None:
    """Fill the reply draft (fixed recipients / wording) and send it."""
    call, box = _graph_call(sender)
    uq = urllib.parse.quote
    rc = lambda addrs: [{"emailAddress": {"address": a}} for a in addrs]  # noqa: E731
    call("PATCH", f"{box}/{uq(draft_id)}", {
        "subject": subject, "body": {"contentType": "Text", "content": body_text},
        "toRecipients": rc(to), "ccRecipients": rc(cc)})
    call("POST", f"{box}/{uq(draft_id)}/send")


def _set_chase_state(keys, claim: str, message_id: str = None, send_state: str = None,
                     drop: bool = False) -> None:
    """Under the data lock: re-read tracking and update (or drop) the chases
    this run recorded with message_id ``claim`` on ``keys``."""
    from inventory_tracker import data_lock, load_po_delivery, save_po_delivery
    with data_lock():
        tracking = load_po_delivery()
        for key in keys:
            rec = tracking.get(key)
            if not rec:
                continue
            chases = []
            for c in rec.get("chases") or []:
                if c.get("message_id") == claim:
                    if drop:
                        continue
                    c = dict(c)
                    if message_id is not None:
                        c["message_id"] = message_id
                    if send_state is not None:
                        c["send_state"] = send_state
                chases.append(c)
            tracking[key] = {**rec, "chases": chases}
        save_po_delivery(tracking)


@delivery_bp.route("/api/pos/delivery/send-followups", methods=["POST"])
def api_delivery_send_followups():
    """Write and send the follow-ups that are due, one threaded email per
    Quote and Schedule thread, then record them. Body {dry_run}.

    Everything about the email is decided here, not by the caller: who is due
    (po_delivery.chase_due), the recipients (FOLLOWUP_TO / FOLLOWUP_CC), the
    wording (followup_body), and the thread (the NEWEST Quote and Schedule thread
    listing the PO, from the last sync). Guards: the sync must be fresh
    (SYNC_FRESH_FOR) and complete; a PO someone wrote about on ANY cached
    thread in the last THREAD_QUIET_FOR is held back (po_delivery.quiet_pos),
    and so is one Lineage / the dock already replied about since our last ask
    (po_delivery.answered_since_chase -- auto-replies don't count), one they
    said to wait on, answered in the last 2 business days, or told us they'd
    already answered (po_delivery.told_to_wait);
    a canceled PO, or one the ledger no longer has, is never chased; at most
    MAX_FOLLOWUP_EMAILS.

    Graph calls run OUTSIDE the data lock (every page waits on it). Each email
    is claimed under the lock first -- its POs re-checked as still due and a
    chase recorded -- so two overlapping runs can't both send it; the chase is
    then stamped "draft" once createReply succeeds and "sent" after the send.
    A send that fails AFTER the draft exists still counts as chased (no resend
    within 16 h: Graph may have sent it) and is reported."""
    import uuid
    from inventory_tracker import (
        data_lock, load_po_delivery, load_po_delivery_threads, save_po_delivery,
    )
    from integrations.po_delivery import (
        FOLLOWUP_CC, FOLLOWUP_FROM, FOLLOWUP_TO, MAX_FOLLOWUP_EMAILS,
        SYNC_FRESH_FOR, answered_since_chase, chase_due, is_priority_distributor, followup_body, greeting_for,
        names_po, own_text, parse_dt, quiet_pos, record_chase, reply_subject,
        sender_may_report, told_to_wait,
    )
    try:
        body = request.get_json(silent=True) or {}
        dry_run = bool(body.get("dry_run", False))
        now = _now()
        with data_lock():
            cache = load_po_delivery_threads() or {}
            synced = parse_dt(cache.get("synced_at") or "")
            if synced is None or now - synced > SYNC_FRESH_FOR:
                _record_feed("lineage-followups", False,
                             "refused: threads not synced recently")
                return jsonify({"ok": False, "error": "threads not synced in the last "
                                f"{int(SYNC_FRESH_FOR.total_seconds() // 60)} min -- "
                                "run sync-threads first", "emails": []}), 200
            if cache.get("errors"):
                _record_feed("lineage-followups", False,
                             "refused: the last sync was a partial read")
                return jsonify({"ok": False, "error": "the last sync couldn't read every "
                                "mailbox; not following up off a partial read",
                                "sync_errors": cache["errors"], "emails": []}), 200
            threads = cache.get("threads") or {}
            tracking = load_po_delivery()
            ledger = _ledger_by_po()
            closed = _stamp_closed(tracking, ledger, now)
            if closed and not dry_run:
                save_po_delivery(tracking)

        # "Someone just wrote about it", per PO, across EVERY cached thread that
        # names it -- a Lineage answer on a newer thread, or on a one-off
        # "PO ... Delivery Status" thread, holds the chase too.
        by_conv: dict = {}
        for m in (cache.get("messages") or {}).values():
            by_conv.setdefault(m.get("conversation_id") or "", []).append(m)
        quiet_by_conv = {c: quiet_pos(by_conv.get(c, []), t.get("po_numbers") or [], now)
                         for c, t in threads.items()}
        # A Lineage reply with no words (a screenshot) holds its POs; a person
        # has to read it, so say so where JD looks (12/14, 2897175G).
        if not dry_run:
            try:
                from core import feed_health
                from integrations.po_delivery import UNREAD_REPLY_PREFIX
                unread = sorted({f"{p}: {why[len(UNREAD_REPLY_PREFIX):]}"
                                 for q in quiet_by_conv.values() for p, why in q.items()
                                 if why.startswith(UNREAD_REPLY_PREFIX)})
                if unread:
                    feed_health.raise_issue(
                        "lineage-unread-reply",
                        "Lineage answered with a picture the tracker can't read -- "
                        "open it and record the date: " + "; ".join(unread)[:600], "warn")
                else:
                    feed_health.clear_issue("lineage-unread-reply")
            except Exception as exc:  # noqa: BLE001
                _log_exc(exc, "lineage unread-reply issue")

        groups, no_thread, held_by_conv = {}, [], {}
        for key, rec in tracking.items():
            lr = ledger.get(key)
            if not _is_open(lr, rec):
                continue
            ask = chase_due(rec, now)
            if not ask:
                continue
            # The NEWEST Quote and Schedule thread listing the PO -- not the one
            # it was first registered from: when Isaiah re-requests a PO on a
            # new thread, that is where Lineage is answering.
            # Among those, one JD can reply on: a newer thread with no copy in
            # his mailbox (it names the PO in passing) must not hide the older
            # thread that has one.
            listing = [c for c, t in threads.items()
                       if key in (t.get("po_numbers") or []) and not t.get("evidence_only")]
            conv = max([c for c in listing if threads[c].get("reply_to_graph_id")] or listing,
                       key=lambda c: threads[c].get("last_sent") or "", default="")
            if not conv:
                no_thread.append(rec.get("po_number") or key)
                continue
            item = {"key": key, "po_number": rec.get("po_number") or key, "ask": ask,
                    "distributor": (lr or {}).get("distributor", ""),
                    "warehouse": (lr or {}).get("warehouse", ""),
                    "delivery_appt": rec.get("delivery_appt") or "",
                    "delivered_at": rec.get("delivered_at") or "",
                    "pickup_at": rec.get("pickup_at") or "",
                    "reported_by": rec.get("delivery_confirmed_by") or ""}
            why = next((q[key] for q in quiet_by_conv.values() if key in q), None)
            # US Foods / Cheney: 24 h after a Lineage answer, not 48 (JD 12/7).
            priority = is_priority_distributor(item["distributor"])
            if not why:
                # Lineage already answered our last ask (on any thread naming
                # the PO): read that reply, don't send the same ask again.
                why = next((a for c, t in threads.items()
                            if key in (t.get("po_numbers") or [])
                            for a in [answered_since_chase(
                                rec, by_conv.get(c, []),
                                list(dict.fromkeys(t.get("po_numbers") or [])), now,
                                priority=priority)]
                            if a), None)
            if not why:
                # Read what they said before asking: a date they gave ("won't
                # process until Monday 12/07, to ship 12/11"), any real answer
                # in the last 2 business days, or "you already asked" (JD 12/3).
                why = next((w for c, t in threads.items()
                            if key in (t.get("po_numbers") or [])
                            for w in [told_to_wait(
                                rec, ask, by_conv.get(c, []),
                                list(dict.fromkeys(t.get("po_numbers") or [])), now,
                                priority=priority)]
                            if w), None)
            if why:
                held_by_conv.setdefault(conv, {})[item["po_number"]] = why
                continue
            groups.setdefault(conv, []).append(item)

        emails = []
        for conv in sorted(set(groups) | set(held_by_conv),
                           key=lambda c: threads[c].get("last_sent") or ""):
            th = threads[conv]
            items = sorted(groups.get(conv, []), key=lambda i: i["po_number"])
            held = held_by_conv.get(conv, {})
            out = {"conversation_id": conv, "subject": reply_subject(th.get("reply_subject")
                                                                     or th.get("subject")),
                   "po_numbers": [i["po_number"] for i in items],
                   "asks": {i["po_number"]: i["ask"] for i in items},
                   "to": list(FOLLOWUP_TO), "cc": list(FOLLOWUP_CC),
                   "sent": False}
            if held:
                out["held_back"] = held
            if not items:
                out["skipped"] = "; ".join(sorted(set(held.values())))
                emails.append(out)
                continue
            if not th.get("reply_to_graph_id"):
                out["skipped"] = "no copy of this thread in JD's mailbox to reply on"
                emails.append(out)
                continue
            if len([e for e in emails if e.get("sent") or e.get("would_send")
                    or e.get("send_state")]) >= MAX_FOLLOWUP_EMAILS:
                out["skipped"] = f"over the {MAX_FOLLOWUP_EMAILS}-email cap for one run"
                emails.append(out)
                continue
            # Write it like a person on this thread would: greet whoever last
            # answered, and ask for PO #s only on the first follow-up here or
            # when their last reply didn't name one.
            msgs = by_conv.get(conv, [])
            thread_pos = th.get("po_numbers") or []
            first_here = not any((tracking.get(k) or {}).get("chases") for k in thread_pos)
            last_reply = next((m for m in sorted(msgs, key=lambda m: m.get("sent") or "",
                                                 reverse=True)
                               if sender_may_report(m.get("from") or "")), None)
            named_po = bool(last_reply) and any(
                names_po(own_text(last_reply.get("text") or ""), k) for k in thread_pos)
            style = {"greeting": greeting_for(msgs),
                     "ask_for_po": first_here or not named_po}
            out["body"] = followup_body(items, **style)
            if dry_run:
                out["would_send"] = True
                emails.append(out)
                continue

            # 1) Claim: still due (an event or another run may have landed
            #    since the read above)? Record the chase before any Graph call.
            claim = f"claim:{uuid.uuid4().hex}"
            with data_lock():
                tracking = load_po_delivery()
                still = [i for i in items if i["key"] in tracking
                         and chase_due(tracking[i["key"]], now) == i["ask"]]
                for i in still:
                    tracking[i["key"]] = record_chase(tracking[i["key"]], i["ask"], now,
                                                      claim, send_state="claimed")
                if still:
                    save_po_delivery(tracking)
            if len(still) != len(items):
                items = still
                out["po_numbers"] = [i["po_number"] for i in items]
                out["asks"] = {i["po_number"]: i["ask"] for i in items}
                if not items:
                    out["skipped"] = "no longer due (chased or updated meanwhile)"
                    out.pop("body", None)
                    emails.append(out)
                    continue
                out["body"] = followup_body(items, **style)
            keys = [i["key"] for i in items]
            # 2) createReply. Nothing exists yet if it fails: drop the claim.
            try:
                draft_id = _create_reply(FOLLOWUP_FROM, th["reply_to_graph_id"],
                                         th.get("reply_to_message_id") or "",
                                         th.get("conversation_id") or conv)
            except Exception as exc:  # noqa: BLE001
                _set_chase_state(keys, claim, drop=True)
                out["error"] = _safe_err(exc, "graph createReply")
                emails.append(out)
                continue
            _set_chase_state(keys, claim, message_id=draft_id, send_state="draft")
            out["draft_id"] = draft_id
            out["send_state"] = "draft"
            # 3) Fill + send. A failure here may still have sent (a timeout on
            #    the reply): the chase stays recorded as "draft" -- no resend
            #    within 16 h -- and the error says to check JD's Drafts.
            try:
                _send_draft(FOLLOWUP_FROM, draft_id, FOLLOWUP_TO, FOLLOWUP_CC,
                            out["subject"], out["body"])
            except Exception as exc:  # noqa: BLE001
                out["error"] = (_safe_err(exc, "graph send") + " -- the reply draft "
                                "exists, so this counts as chased (no resend for 16 h); "
                                "check JD's Drafts / Sent Items")
                emails.append(out)
                continue
            _set_chase_state(keys, draft_id, send_state="sent")
            out["send_state"] = "sent"
            out["sent"] = True
            emails.append(out)
        _n_sent = sum(1 for e in emails if e.get("sent"))
        _n_err = sum(1 for e in emails if e.get("error"))
        if not dry_run:
            _record_feed("lineage-followups", _n_err == 0 and not no_thread,
                         f"sent {_n_sent}, {_n_err} failed, "
                         f"{len(no_thread)} due with no thread", sent=_n_sent)
        return jsonify({"ok": True, "dry_run": dry_run,
                        "synced_at": cache.get("synced_at"),
                        "emails": emails,
                        "sent": sum(1 for e in emails if e.get("sent")),
                        "unconfirmed_sends": [e["conversation_id"] for e in emails
                                              if e.get("send_state") == "draft"],
                        "closed": [tracking[k].get("po_number") or k for k in closed
                                   if (tracking.get(k) or {}).get("closed_reason")],
                        "due_without_thread": no_thread})
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "delivery-send-followups")
        _record_feed("lineage-followups", False, _safe_err(exc))
        return jsonify({"ok": False, "error": _safe_err(exc), "emails": []}), 200
