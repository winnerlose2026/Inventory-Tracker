"""Lineage delivery tracking: scheduled ETA -> changes -> confirmed arrival.

JD 2026-10-15: "We need to know the anticipated ETA when it's scheduled,
anytime the arrival date changes, and confirmation when the PO actually
arrives at the warehouse. Once arrival confirmation lands, the PO needs to be
updated in the Pending POs tab and flow through to the inventory tab." And:
hold a PO in Pending until Lineage confirms delivery, even past its
appointment.

Messages quoted below are real lines from the Quote and Schedule threads.
"""
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, ".")

import inventory_tracker as it
from integrations import po_delivery as D

NOW = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
ROJEAN = "rwilt@onelineage.com"
BELINDA = "bmorris@onelineage.com"

REQUEST_1012 = """Good afternoon,
We are looking to have these POs picked up from our woodside location. Please advise what size truck and how many will be sent over.
Order
Quantity: 20 pallets (1120 cases) of fresh frozen bagels
Pick-up Location: H&H Bagels, 54-18 37th Avenue, Woodside, NY 11377.
Weight: 20,000 lbs
Address: US Foods, 13400 Hollister Road, Houston, TX 77086.
Receiving Hours: 8am – 5pm PST **APPT REQUIRED**
Receiving/Scheduling Phone: 713-868-1301
PO #: 393072B2
Invoice #: 1025827
Order
Quantity: 6 pallets (336 cases) of frozen bagels
Pick-up Location: H&H Bagels, 54-18 37th Avenue, Woodside, NY 11377.
Weight: 6,000 lbs
Address: Cheney Brothers Inc, 1 Cheney Way, Riviera Beach, FL 33404.
Receiving Hours: 7am – 4pm EST **APPT REQUIRED**
Receiving/Scheduling Phone: 1-800-432-1341
PO #: 014511763291
Invoice #: 1025931
Please let me know if you have any questions.
Thanks!
-Isaiah"""

SCHEDULED_1015 = {
    "po_number": "393072B2", "event": "scheduled",
    "delivery_appt": "2026-10-19T08:00:00-05:00",
    "pickup_at": "2026-10-16T13:00:00-04:00", "confirmation_no": "18021721",
    "evidence": {"message_id": "<a@lineage>", "sender": ROJEAN,
                 "sent": "2026-10-15T14:49:57Z",
                 "quote": "Delivery moved ... Appointment: 10/19/2026 8:00 AM "
                          "Appointment Confirmation #: 18021721 PO # 393072B2"}}


def _sched_on(appt: str, **kw) -> dict:
    """SCHEDULED_1015 moved to ``appt``, with a quote that states that day
    (apply_event checks a schedule's date against its quote)."""
    ev = dict(SCHEDULED_1015, delivery_appt=appt, **kw)
    ev["evidence"] = dict(SCHEDULED_1015["evidence"], **(kw.get("evidence") or {}),
                          quote=f"Appointment: {int(appt[5:7])}/{int(appt[8:10])}/"
                                f"{appt[:4]} 8:00 AM PO # 393072B2")
    return ev


def _requested(po="393072B2", sent="2026-10-12T19:16:29Z"):
    return {"po_number": po, "event": "requested",
            "thread": {"conversation_id": "c1", "subject": "Quote and Schedule - 2 Orders"},
            "evidence": {"message_id": "<req>", "sent": sent, "quote": f"PO #: {po}"}}


# ---------------------------------------------------------------------------
# H&H's request
# ---------------------------------------------------------------------------

def test_request_blocks_are_read_per_po():
    blocks = D.parse_request_blocks(REQUEST_1012)
    assert [b["po_number"] for b in blocks] == ["393072B2", "014511763291"]
    assert blocks[0]["address"] == "US Foods, 13400 Hollister Road, Houston, TX 77086"
    assert blocks[0]["quantity"].startswith("20 pallets (1120 cases)")
    assert blocks[1]["address"].startswith("Cheney Brothers Inc")
    assert blocks[1]["invoice"] == "1025931"


def test_a_follow_up_naming_one_po_still_counts():
    assert [b["po_number"] for b in
            D.parse_request_blocks("Please add this one too.\nPO #: 5903413Y\n")] == ["5903413Y"]


def test_legal_footer_is_cut_from_replies():
    t = D.clean_body("This order is all set\nRojean Wilt\nThe information contained "
                     "in this message and any accompanying documents is confidential")
    assert t.startswith("This order is all set") and "confidential" not in t


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

def test_requested_scheduled_rescheduled_delivered():
    rec, ch, err = D.apply_event(None, _requested(), NOW)
    assert err is None and ch and rec["status"] == "requested"

    first = dict(SCHEDULED_1015, delivery_appt="2026-10-22T09:00:00-05:00",
                 evidence=dict(SCHEDULED_1015["evidence"], sent="2026-10-15T13:34:59Z",
                               quote="Appointment: 10/22/2026 9:00 AM"))
    rec, ch, err = D.apply_event(rec, first, NOW)
    assert err is None and rec["status"] == "scheduled"
    assert rec["delivery_appt"] == "2026-10-22T09:00:00-05:00"

    rec, ch, err = D.apply_event(rec, dict(SCHEDULED_1015, event="rescheduled"), NOW)
    assert err is None and ch["before"]["delivery_appt"] == "2026-10-22T09:00:00-05:00"
    assert rec["delivery_appt"] == "2026-10-19T08:00:00-05:00"
    assert rec["confirmation_no"] == "18021721"

    later = NOW + timedelta(days=4)
    rec, ch, err = D.apply_event(rec, {
        "po_number": "393072B2", "event": "delivered",
        "delivered_at": "2026-10-19T07:52:00-05:00",
        "evidence": {"message_id": "<d>", "sender": BELINDA, "sent": "2026-10-19T15:00:00Z",
                     "quote": "Yes, this shows delivered 0752AM/19th."}}, later)
    assert err is None and rec["status"] == "delivered"
    assert [e["event"] for e in rec["events"]] == ["requested", "scheduled",
                                                   "rescheduled", "delivered"]
    # every change keeps the line that said it
    assert rec["events"][-1]["evidence"]["quote"].startswith("Yes, this shows delivered")


def test_replay_is_a_no_op():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    rec, _, _ = D.apply_event(rec, SCHEDULED_1015, NOW)
    again, ch, err = D.apply_event(rec, SCHEDULED_1015, NOW)
    assert ch is None and err is None and len(again["events"]) == 2


def test_an_older_message_cannot_overwrite_a_newer_appointment():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    rec, _, _ = D.apply_event(rec, SCHEDULED_1015, NOW)          # sent 14:49
    stale = dict(SCHEDULED_1015, delivery_appt="2026-10-22T09:00:00-05:00",
                 evidence=dict(SCHEDULED_1015["evidence"], sent="2026-10-15T13:34:59Z"))
    _, ch, err = D.apply_event(rec, stale, NOW)
    assert ch is None and "stale" in err


def test_only_lineage_or_the_dock_can_move_a_date():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    ev = dict(SCHEDULED_1015, evidence=dict(SCHEDULED_1015["evidence"],
                                            sender="isaiah@hhbagels.com"))
    _, ch, err = D.apply_event(rec, ev, NOW)
    assert ch is None and "can't report" in err
    ev = dict(SCHEDULED_1015, evidence=dict(SCHEDULED_1015["evidence"], quote=""))
    assert "evidence.quote" in D.apply_event(rec, ev, NOW)[2]
    # the receiving DC can
    ev = dict(SCHEDULED_1015, evidence=dict(SCHEDULED_1015["evidence"],
                                            sender="tom.foley@usfoods.com"))
    assert D.apply_event(rec, ev, NOW)[2] is None


def test_implausible_dates_are_refused():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    bad = dict(SCHEDULED_1015, delivery_appt="2027-06-01T08:00:00-05:00")
    assert "implausible" in D.apply_event(rec, bad, NOW)[2]
    future = {"po_number": "393072B2", "event": "delivered",
              "delivered_at": "2026-10-19T08:00:00-05:00",
              "evidence": {"sender": BELINDA, "sent": "x", "quote": "delivered"}}
    assert "future" in D.apply_event(rec, future, NOW)[2]
    early = dict(future, delivered_at="2026-10-01T08:00:00-04:00")
    assert "before the PO" in D.apply_event(rec, early, NOW)[2]


def test_a_delivered_po_cannot_be_reopened_by_a_late_schedule_line():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    rec, _, _ = D.apply_event(rec, {
        "po_number": "393072B2", "event": "delivered",
        "delivered_at": "2026-10-15T09:00:00-05:00",
        "evidence": {"sender": BELINDA, "sent": "2026-10-15T16:00:00Z",
                     "quote": "this shows delivered"}}, NOW)
    _, ch, err = D.apply_event(rec, SCHEDULED_1015, NOW)
    assert ch is None and "already confirmed delivered" in err


# ---------------------------------------------------------------------------
# When to follow up
# ---------------------------------------------------------------------------

def test_follow_up_rules():
    rec, _, _ = D.apply_event(None, _requested(sent="2026-10-14T19:00:00Z"), NOW)
    assert D.chase_due(rec, NOW) is None                         # 23 h in
    assert D.chase_due(rec, NOW + timedelta(hours=22)) == "schedule"

    rec, _, _ = D.apply_event(rec, SCHEDULED_1015, NOW)
    appt = datetime(2026, 10, 19, 13, 0, tzinfo=timezone.utc)   # 8:00 CT
    assert D.chase_due(rec, appt + timedelta(hours=2)) is None
    assert D.awaiting_confirmation(rec, appt + timedelta(hours=2))
    t = appt + timedelta(hours=3)
    assert D.chase_due(rec, t) == "confirm_delivery"
    rec = D.record_chase(rec, "confirm_delivery", t)
    assert D.chase_due(rec, t + timedelta(hours=6)) is None     # not twice a day
    assert D.chase_due(rec, t + timedelta(hours=18)) == "confirm_delivery"


def test_summary_shows_the_docks_wall_clock():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    rec, _, _ = D.apply_event(rec, SCHEDULED_1015, NOW)
    s = D.summary(rec, NOW)
    assert s["delivery_appt_local"] == "2026-10-19T08:00:00"
    assert s["confirmation_no"] == "18021721" and not s["awaiting_confirmation"]


# ---------------------------------------------------------------------------
# The rollover holds until confirmed
# ---------------------------------------------------------------------------

KEY = "plain bagel 4oz [usf - houston]"


def _inv(eta="2026-10-10T00:00:00", source=""):
    entry = {"po_number": "393072B2", "qty": 224.0, "unit": "cs",
             "ordered_at": "2026-09-28T00:00:00", "eta": eta, "lead_days": 30}
    if source:
        entry["arrival_source"] = source
        entry["arrival_date"] = eta
    return {KEY: {"name": "Plain Bagel 4oz [USF - Houston]", "quantity": 72.0,
                  "unit": "cs", "warehouse": "Houston, TX",
                  "last_count_at": "2026-10-13T14:26:49Z", "on_order": [entry]}}


def _roll(monkeypatch, inv, tracking):
    monkeypatch.setattr(it, "load_po_delivery", lambda: tracking)
    it._rollover_on_order(inv)
    return inv[KEY]


def test_untracked_po_rolls_over_at_its_eta_as_before(monkeypatch):
    item = _roll(monkeypatch, _inv(eta="2026-10-14T00:00:00"), {})
    assert item["quantity"] == 296.0 and item["on_order"] == []


def test_tracked_po_is_held_past_its_date_until_confirmed(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    item = _roll(monkeypatch, _inv(), {"393072B2": rec})
    assert item["quantity"] == 72.0 and len(item["on_order"]) == 1

    rec, _, err = D.apply_event(rec, _sched_on("2026-10-14T08:00:00-05:00",
                                               pickup_at=""), NOW)
    assert not err, err
    item = _roll(monkeypatch, _inv(eta="2026-10-14T08:00:00", source="lineage"),
                 {"393072B2": rec})
    assert item["quantity"] == 72.0, "appointment passed, nobody confirmed: hold"


def test_confirmed_delivery_rolls_in_dated_to_the_delivery(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    rec, _, _ = D.apply_event(rec, {
        "po_number": "393072B2", "event": "delivered",
        "delivered_at": "2026-10-15T07:52:00-05:00",
        "evidence": {"sender": BELINDA, "sent": "2026-10-15T16:00:00Z",
                     "quote": "this shows delivered 0752AM/15th"}}, NOW)
    item = _roll(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {"393072B2": rec})
    assert item["quantity"] == 296.0 and item["on_order"] == []
    audit = it._rollover_stage()["audit"][-1]
    assert audit["eta"].startswith("2026-10-15")


def test_delivery_inside_a_later_count_is_absorbed_not_added(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(sent="2026-10-01T12:00:00Z"), NOW)
    rec, _, _ = D.apply_event(rec, {
        "po_number": "393072B2", "event": "delivered",
        "delivered_at": "2026-10-07T07:00:00-04:00",
        "evidence": {"sender": BELINDA, "sent": "2026-10-08T13:55:08Z",
                     "quote": "Yes, this shows delivered 10/07."}}, NOW)
    item = _roll(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {"393072B2": rec})
    # the 10/13 count already includes the 10/07 delivery
    assert item["quantity"] == 72.0 and item["on_order"] == []


def test_an_operators_expected_arrival_does_not_override_the_hold(monkeypatch):
    # JD 2026-11-10: a tracked PO counts only once arrival is confirmed.
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    item = _roll(monkeypatch, _inv(eta="2026-10-14T00:00:00", source="operator"),
                 {"393072B2": rec})
    assert item["quantity"] == 72.0 and len(item["on_order"]) == 1


def test_an_operator_marking_it_arrived_overrides_the_hold(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    inv = _inv(eta="2026-10-14T00:00:00", source="operator")
    inv[KEY]["on_order"][0]["arrival_confirmed"] = True
    item = _roll(monkeypatch, inv, {"393072B2": rec})
    assert item["quantity"] == 296.0


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

ROJEAN_1015 = ("Delivery moved to Monday.\nAppointment: 10/19/2026 8:00 AM\n"
               "Appointment Confirmation #: 18021721\nPO # 393072B2")


def _synced(messages=None, synced_h=0.1, last_h=6.0, errors=None,
            pos=("393072B2",), reply_id="r1-jd", base=True):
    """A sync-threads cache as the last read left it."""
    msgs = {"<a@lineage>": {"from": ROJEAN, "sent": "2026-10-15T14:49:57Z",
                            "conversation_id": "conv1", "text": ROJEAN_1015},
            "<d@lineage>": {"from": ROJEAN, "sent": "2026-10-15T16:31:23Z",
                            "conversation_id": "conv1",
                            "text": "Delivered 0752AM/15th"}} if base else {}
    msgs.update(messages or {})
    return {"synced_at": (NOW - timedelta(hours=synced_h)).isoformat(),
            "errors": list(errors or []), "messages": msgs,
            "threads": {"conv1": {
                "conversation_id": "conv1", "subject": "Quote and Schedule - 2 Orders",
                "reply_to_graph_id": reply_id,
                "reply_subject": "RE: Quote and Schedule - 2 Orders",
                "last_sent": (NOW - timedelta(hours=last_h)).isoformat(),
                "last_from": ROJEAN, "po_numbers": list(pos)}}}


def _routes(monkeypatch, inv, tracking, ledger_status="in_transit", synced=None,
            extra_ledger=None):
    import blueprints.delivery as B
    from app import app
    store = {"tracking": tracking, "inv": inv,
             "threads": synced if synced is not None else _synced(),
             "sent": []}
    monkeypatch.setattr(it, "load_po_delivery", lambda: store["tracking"])
    monkeypatch.setattr(it, "save_po_delivery", lambda d: store.update(tracking=d))
    monkeypatch.setattr(it, "load_po_delivery_threads", lambda: store["threads"])
    monkeypatch.setattr(it, "save_po_delivery_threads", lambda d: store.update(threads=d))
    monkeypatch.setattr(it, "load_inventory", lambda: (it._rollover_on_order(store["inv"]), store["inv"])[1])
    monkeypatch.setattr(it, "save_inventory", lambda d: store.update(inv=d))
    ledger = {"393072B2": {"po_number": "393072B2", "status": ledger_status,
                           "distributor": "US Foods", "warehouse": "Houston, TX",
                           "total_cs": 1120.0}}
    ledger.update(extra_ledger or {})
    monkeypatch.setattr(B, "_ledger_by_po", lambda: ledger)
    monkeypatch.setattr(B, "_now", lambda: NOW)

    drafts = {}

    def create(sender, reply_to, internet_message_id="", conversation_id=""):
        draft_id = f"draft-{len(drafts) + 1}"
        drafts[draft_id] = {"from": sender, "reply_to": reply_to}
        return draft_id

    def send(sender, draft_id, to, cc, subject, body):
        store["sent"].append({**drafts[draft_id], "to": list(to), "cc": list(cc),
                              "subject": subject, "body": body})
    monkeypatch.setattr(B, "_create_reply", create)
    monkeypatch.setattr(B, "_send_draft", send)
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    monkeypatch.setenv("DELIVERY_API_TOKEN", "dtok")
    return app.test_client(), store


def test_events_route_moves_dates_and_releases_on_delivery(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    c, store = _routes(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {"393072B2": rec})
    h = {"X-Inventory-Token": "tok"}
    out = c.post("/api/pos/delivery/events", json={"events": [SCHEDULED_1015]},
                 headers=h).get_json()
    assert out["ok"] and out["results"][0]["applied"], out
    e = store["inv"][KEY]["on_order"][0]
    assert e["arrival_date"] == "2026-10-19T08:00:00" and e["arrival_source"] == "lineage"
    assert e["ship_date"] == "2026-10-16T13:00:00"

    bad = c.post("/api/pos/delivery/events", json={"events": [
        {"po_number": "NOPE123", "event": "delivered"}]}, headers=h).get_json()
    assert bad["results"][0]["reason"] == "PO not in the tracker"

    delivered = {"po_number": "393072B2", "event": "delivered",
                 "delivered_at": "2026-10-15T07:52:00-05:00",
                 "evidence": {"message_id": "<d@lineage>", "sender": ROJEAN,
                              "sent": "2026-10-15T16:31:23Z",
                              "quote": "Delivered 0752AM/15th"}}
    out = c.post("/api/pos/delivery/events", json={"events": [delivered]},
                 headers=h).get_json()
    assert out["results"][0]["applied"], out
    assert store["inv"][KEY]["quantity"] == 296.0 and store["inv"][KEY]["on_order"] == []


def test_chased_route_records_the_follow_up(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    c, store = _routes(monkeypatch, _inv(), {"393072B2": rec})
    out = c.post("/api/pos/delivery/chased", json={
        "po_numbers": ["393072B2", "X1"], "ask": "schedule", "message_id": "m"},
        headers={"X-Inventory-Token": "tok"}).get_json()
    assert out["recorded"] == ["393072B2"] and out["not_tracked"] == ["X1"]
    assert store["tracking"]["393072B2"]["chases"][0]["ask"] == "schedule"


def test_sync_threads_registers_open_pos_and_returns_jds_reply_id(monkeypatch):
    import blueprints.delivery as B
    import blueprints.email as E
    c, store = _routes(monkeypatch, _inv(eta="2026-10-10T00:00:00"), {})
    monkeypatch.setenv("MS365_USER", "JD@ms.hhbagels.com,info@ms.hhbagels.com")
    monkeypatch.setattr(E, "_graph_token", lambda: "g")
    iso = lambda h: (NOW - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def msg(mid, h, sender, text, mailbox_tag=""):
        return {"id": mid + mailbox_tag, "subject": "RE: Quote and Schedule - 2 Orders",
                "conversationId": "conv1", "sentDateTime": iso(h),
                "internetMessageId": f"<{mid}>",
                "from": {"emailAddress": {"address": sender}},
                "toRecipients": [], "ccRecipients": [],
                "uniqueBody": {"content": text}}

    jd = [msg("req", 70, "Isaiah@hhbagels.com", REQUEST_1012, "-jd"),
          msg("r1", 2, ROJEAN, "This order is all set\nThe information contained in this message", "-jd")]
    info = [msg("r1", 2, ROJEAN, "This order is all set", "-info")]

    def graph(url, token, extra=None, timeout=30):
        return {"value": jd if "/users/JD%40" in url else info}
    monkeypatch.setattr(E, "_graph_json", graph)
    out = c.post("/api/pos/delivery/sync-threads", json={},
                 headers={"X-Inventory-Token": "tok"}).get_json()
    assert out["ok"], out
    assert out["registered"] == ["393072B2"]
    assert out["not_in_tracker"] == ["014511763291"]
    t = out["threads"][0]
    assert t["reply_to_graph_id"] == "r1-jd"
    assert [p["po_number"] for p in t["open_pos"]] == ["393072B2"]
    assert t["open_pos"][0]["destination"].startswith("US Foods, 13400 Hollister")
    assert t["messages"][-1]["text"] == "This order is all set"
    # The cache already held Rojean's 10/15 "Appointment: 10/19/2026 8:00 AM
    # ... PO # 393072B2": the server reads firm appointments itself (11/10).
    rec = store["tracking"]["393072B2"]
    assert rec["status"] == "scheduled"
    assert rec["delivery_appt"] == "2026-10-19T08:00:00-05:00"     # Houston dock
    assert [g["po_number"] for g in out["rescheduled_by_server"] if g["applied"]] == ["393072B2"]
    # what it read is cached for the quote check and the follow-ups
    th = store["threads"]["threads"]["conv1"]
    assert th["po_numbers"] == ["393072B2", "014511763291"]
    assert th["reply_to_graph_id"] == "r1-jd" and th["last_from"] == ROJEAN
    assert store["threads"]["messages"]["<r1>"]["text"] == "This order is all set"
    assert store["threads"]["synced_at"] == NOW.isoformat()
    # and the hold is now on: its 10/10 ETA has passed, it stays pending
    it.load_inventory()
    assert store["inv"][KEY]["quantity"] == 72.0
    assert len(store["inv"][KEY]["on_order"]) == 1


# ---------------------------------------------------------------------------
# Pending POs tab (the ledger)
# ---------------------------------------------------------------------------

def _ledger(monkeypatch, inv, tracking):
    import blueprints.pos as P
    monkeypatch.setattr(it, "load_inventory", lambda: inv)
    monkeypatch.setattr(it, "load_usage", lambda: [])
    monkeypatch.setattr(it, "load_chefs_warehouse_pos", lambda: [])
    monkeypatch.setattr(it, "load_canceled_pos", lambda: {})
    monkeypatch.setattr(it, "load_status_overrides", lambda: {})
    monkeypatch.setattr(it, "load_po_delivery", lambda: tracking)
    monkeypatch.setattr(P, "_freight_ship_date_index", lambda: {})
    return {r["po_number"]: r for r in P.build_po_ledger()}


def test_ledger_shows_the_appointment_and_never_calls_a_held_po_arrived(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    rec, _, err = D.apply_event(rec, _sched_on("2026-10-14T08:00:00-05:00"), NOW)
    assert not err, err
    inv = _inv(eta="2026-10-14T08:00:00", source="lineage")
    r = _ledger(monkeypatch, inv, {"393072B2": rec})["393072B2"]
    assert r["status"] != "arrived", "appointment passed but unconfirmed"
    assert r["arrival_date"] == "2026-10-14T08:00:00"
    assert r["ship_date"] == "2026-10-16T13:00:00" and r["ship_date_source"] == "lineage"
    assert r["delivery"]["awaiting_confirmation"] is True
    assert r["delivery"]["confirmation_no"] == "18021721"

    # untracked, the same past date reads as arrived (unchanged behaviour)
    r = _ledger(monkeypatch, _inv(eta="2026-10-14T08:00:00", source="freight"),
                {})["393072B2"]
    assert r["status"] == "arrived" and "delivery" not in r


def test_blocks_without_a_quantity_label_keep_their_own_address():
    """10/02 '6 Orders': the Bronx blocks say '2 pallets (112 cases) ...' with
    no 'Quantity:' label; each PO must still get its own destination."""
    text = ("Order\nQuantity: 4 pallets (224 cases) of fresh frozen bagels\n"
            "Address: Chef’s Warehouse, 2801 South Western Avenue, Chicago, IL. 60608.\n"
            "PO #: 1209157\nInvoice #: 1025806\nOrder\n"
            "2 pallets (112 cases) of fresh frozen bagels\nWeight: 2,000 lbs\n"
            "Address: Dairyland USA Corporation, 240 Food Center Drive, Bronx, NY. 10474\n"
            "PO #: 1209205\nInvoice #: 1025807\n")
    b = D.parse_request_blocks(text)
    assert [x["po_number"] for x in b] == ["1209157", "1209205"]
    assert b[0]["address"].startswith("Chef’s Warehouse, 2801 South Western")
    assert b[1]["address"].startswith("Dairyland USA")
    assert b[1]["quantity"].startswith("2 pallets (112 cases)")
    assert [x["invoice"] for x in b] == ["1025806", "1025807"]


# ---------------------------------------------------------------------------
# No laptop (10/15): limited key, evidence checked, server-sent follow-ups
# ---------------------------------------------------------------------------

def test_a_date_only_moves_on_a_line_the_mailbox_really_holds(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    c, store = _routes(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {"393072B2": rec},
                       synced=_synced(messages={
                           "<hh@x>": {"from": "isaiah@hhbagels.com",
                                      "sent": "2026-10-15T15:00:00Z",
                                      "conversation_id": "conv1",
                                      "text": "Lineage says delivered 0752AM/15th"},
                           "<other@lineage>": {"from": ROJEAN, "sent": "2026-10-15T15:00:00Z",
                                               "conversation_id": "conv9",
                                               "text": "Delivered 0752AM/15th"}}))
    h = {"X-Inventory-Token": "tok"}

    def post(**evid):
        ev = {"po_number": "393072B2", "event": "delivered",
              "delivered_at": "2026-10-15T07:52:00-05:00",
              "evidence": {"sender": ROJEAN, "sent": "2026-10-15T16:31:23Z", **evid}}
        return c.post("/api/pos/delivery/events", json={"events": [ev]},
                      headers=h).get_json()["results"][0]

    assert "isn't a message the last sync read" in post(
        message_id="<made-up>", quote="Delivered 0752AM/15th")["reason"]
    assert "isn't in that message" in post(
        message_id="<d@lineage>", quote="Delivered 0700AM/15th")["reason"]
    assert "doesn't list this PO" in post(
        message_id="<other@lineage>", quote="Delivered 0752AM/15th")["reason"]
    # the sender is the mailbox's, not the caller's: H&H can't confirm a delivery
    assert "can't report a delivery date" in post(
        message_id="<hh@x>", quote="says delivered 0752AM/15th")["reason"]
    assert store["inv"][KEY]["on_order"], "nothing released"
    # line breaks / ellipsis in the quote are fine
    ok = c.post("/api/pos/delivery/events", json={"events": [SCHEDULED_1015]},
                headers=h).get_json()["results"][0]
    assert ok["applied"], ok
    assert store["tracking"]["393072B2"]["events"][-1]["evidence"]["sender"] == ROJEAN


def test_the_delivery_key_opens_only_the_delivery_routes(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    c, store = _routes(monkeypatch, _inv(), {"393072B2": rec})
    d = {"X-Inventory-Token": "dtok"}
    assert c.get("/api/pos/delivery", headers=d).get_json()["ok"]
    assert c.get("/api/pos/ledger", headers=d).status_code == 401
    assert c.post("/api/email/send", json={"to": "x@y.com"}, headers=d).status_code == 401
    assert c.post("/api/email/ingest-events", json={}, headers=d).status_code == 401
    assert c.post("/api/pos/delivery/chased", json={"po_numbers": ["393072B2"],
                                                    "ask": "schedule"},
                  headers=d).status_code == 401
    r = c.post("/api/pos/delivery/events", json={"events": [
        {"po_number": "393072B2", "event": "released"}]}, headers=d).get_json()
    assert "isn't allowed with the delivery key" in r["results"][0]["reason"]
    assert store["tracking"]["393072B2"]["status"] == "requested"
    r = c.post("/api/pos/delivery/events", json={"events": [SCHEDULED_1015]},
               headers=d).get_json()
    assert r["results"][0]["applied"], r
    assert c.get("/api/pos/delivery", headers={"X-Inventory-Token": "nope"}).status_code == 401


def test_server_sends_one_threaded_follow_up_per_thread_and_records_it(monkeypatch):
    houston, _, _ = D.apply_event(None, _requested(sent="2026-10-12T19:16:29Z"), NOW)
    houston, _, err = D.apply_event(houston, _sched_on("2026-10-15T08:00:00-05:00"), NOW)
    assert not err, err
    cheney, _, _ = D.apply_event(None, _requested("014511763291",
                                                  sent="2026-10-12T19:16:29Z"), NOW)
    c, store = _routes(
        monkeypatch, _inv(), {"393072B2": houston, "014511763291": cheney},
        synced=_synced(pos=("393072B2", "014511763291"), base=False),
        extra_ledger={"014511763291": {"po_number": "014511763291",
                                       "status": "in_transit",
                                       "distributor": "Cheney Brothers",
                                       "warehouse": "Riviera Beach, FL"}})
    d = {"X-Inventory-Token": "dtok"}
    dry = c.post("/api/pos/delivery/send-followups", json={"dry_run": True},
                 headers=d).get_json()
    assert dry["ok"] and dry["emails"][0]["would_send"] and store["sent"] == []

    out = c.post("/api/pos/delivery/send-followups", json={}, headers=d).get_json()
    assert out["ok"] and out["sent"] == 1, out
    [mail] = store["sent"]
    assert mail["from"] == "jd@hhbagels.com" and mail["reply_to"] == "r1-jd"
    assert mail["to"] == list(D.FOLLOWUP_TO) and mail["cc"] == list(D.FOLLOWUP_CC)
    assert mail["subject"] == "RE: Quote and Schedule - 2 Orders"
    assert ("Did PO 393072B2 (US Foods, Houston, TX) deliver at its "
            "10/15 8:00 AM CT appointment?") in mail["body"]
    assert ("Any update on PO 014511763291 (Cheney Brothers, Riviera Beach, FL)? "
            "Looking for the pickup date and delivery appointment") in mail["body"]
    assert mail["body"].count("PO 014511763291") == 1      # no script repeated per PO
    assert mail["body"].rstrip().endswith("New York, NY 10001")
    asks = {k: [x["ask"] for x in v["chases"]] for k, v in store["tracking"].items()}
    assert asks == {"393072B2": ["confirm_delivery"], "014511763291": ["schedule"]}

    again = c.post("/api/pos/delivery/send-followups", json={}, headers=d).get_json()
    assert again["sent"] == 0 and again["emails"] == [], "never twice within 16 h"


def test_follow_ups_wait_for_a_fresh_full_read_and_a_quiet_po(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(sent="2026-10-12T19:16:29Z"), NOW)
    for synced, why in ((_synced(synced_h=2, base=False), "not synced"),
                        (_synced(errors=["info@: list: boom"], base=False), "partial read")):
        c, store = _routes(monkeypatch, _inv(), {"393072B2": dict(rec)}, synced=synced)
        out = c.post("/api/pos/delivery/send-followups", json={},
                     headers={"X-Inventory-Token": "dtok"}).get_json()
        assert not out["ok"] and why in out["error"] and store["sent"] == []

    def recent(text, h=1, sender=ROJEAN):
        return {"<n@x>": {"from": sender, "conversation_id": "conv1", "text": text,
                          "sent": (NOW - timedelta(hours=h)).isoformat()}}
    cheney, _, _ = D.apply_event(None, _requested("014511763291",
                                                  sent="2026-10-12T19:16:29Z"), NOW)
    cheney_ledger = {"014511763291": {"po_number": "014511763291", "status": "in_transit",
                                      "distributor": "Cheney Brothers",
                                      "warehouse": "Riviera Beach, FL"}}

    def run(msgs):
        c, store = _routes(monkeypatch, _inv(),
                           {"393072B2": dict(rec), "014511763291": dict(cheney)},
                           synced=_synced(msgs, pos=("393072B2", "014511763291"),
                                          base=False),
                           extra_ledger=cheney_ledger)
        out = c.post("/api/pos/delivery/send-followups", json={},
                     headers={"X-Inventory-Token": "dtok"}).get_json()
        return out, store

    # a reply naming no PO ("This order is all set") holds the whole thread
    out, store = run(recent("This order is all set"))
    assert out["sent"] == 0 and "giving them time" in out["emails"][0]["skipped"]
    assert store["sent"] == [] and store["tracking"]["393072B2"]["chases"] == []
    # a reply about one PO holds only that one
    out, store = run(recent("Checking on PO 393072B2, will advise"))
    assert out["sent"] == 1 and out["emails"][0]["po_numbers"] == ["014511763291"]
    assert list(out["emails"][0]["held_back"]) == ["393072B2"]
    assert "393072B2" not in store["sent"][0]["body"]
    assert store["tracking"]["393072B2"]["chases"] == []
    # JD 12/3: a Lineage answer 5 h old still holds the schedule asks (2 business
    # days) -- asking again the same afternoon reads as not reading her reply
    out, store = run(recent("This order is all set", h=5))
    assert out["sent"] == 0 and "answered about it" in out["emails"][0]["skipped"]
    # an internal test reply, or an H&H note older than 4 h: not activity
    for msgs in (recent("TEST (internal, ignore): threading check", sender="jd@hhbagels.com"),
                 recent("Following up internally", h=5, sender="isaiah@hhbagels.com")):
        out, store = run(msgs)
        assert out["sent"] == 1 and out["emails"][0]["po_numbers"] == ["014511763291",
                                                                      "393072B2"]


def test_appt_label_reads_the_zone_off_the_offset():
    assert D.appt_label("2026-10-19T08:00:00-05:00") == "10/19 8:00 AM CT"
    assert D.appt_label("2026-10-21T07:00:00-04:00") == "10/21 7:00 AM ET"
    assert D.appt_label("2026-12-02T13:30:00-05:00") == "12/2 1:30 PM ET"   # EST
    assert D.appt_label("2026-10-20T09:00:00-07:00") == "10/20 9:00 AM PT"
    assert D.quote_in_text("Delivery moved ... Appointment: 10/19/2026 8:00 AM",
                           ROJEAN_1015)
    assert not D.quote_in_text("Appointment: 10/19/2026 8:00 AM ... Delivery moved",
                               ROJEAN_1015), "pieces must appear in order"
    assert not D.quote_in_text("...", ROJEAN_1015)


def test_no_second_ask_after_lineage_answered_the_first(monkeypatch):
    """11/6: Belinda had answered the 11/5 chase ("Both shows delivered
    today"); the server couldn't read it and asked again. A reply after our
    last ask holds the next one (for ANSWERED_HOLD_FOR); an auto-reply or a
    reply about a different PO doesn't."""
    rec, _, _ = D.apply_event(None, _requested(sent="2026-10-12T19:16:29Z"), NOW)
    rec["status"] = "scheduled"
    rec["delivery_appt"] = "2026-10-14T08:00:00-05:00"
    rec = D.record_chase(rec, "confirm_delivery", NOW - timedelta(hours=20), "m1")
    assert D.chase_due(rec, NOW) == "confirm_delivery"

    def run(text, h=19, sender=BELINDA, subject="RE: Quote and Schedule - 2 Orders"):
        msgs = {"<ans@x>": {"from": sender, "conversation_id": "conv1", "text": text,
                            "subject": subject,
                            "sent": (NOW - timedelta(hours=h)).isoformat()}}
        c, store = _routes(monkeypatch, _inv(), {"393072B2": dict(rec)},
                           synced=_synced(msgs, pos=("393072B2", "014511763291"), base=False))
        return c.post("/api/pos/delivery/send-followups", json={},
                      headers={"X-Inventory-Token": "dtok"}).get_json(), store

    out, store = run("Both shows delivered today")
    assert out["sent"] == 0 and store["sent"] == []
    assert "needs reading" in out["emails"][0]["held_back"]["393072B2"]
    # an out-of-office is not an answer
    out, store = run("I will be out of the office Friday and return Monday.",
                     subject="Automatic reply: Quote and Schedule - 2 Orders")
    assert out["sent"] == 1
    # a reply naming only another PO is not an answer about this one
    out, _ = run("014511763291 delivered 10/15")
    assert out["sent"] == 1
    # a reply from before our last ask doesn't hold the next one
    for h in (21, 49):
        out, _ = run("Both shows delivered today", h=h)
        assert out["sent"] == 1, h


def test_create_reply_retries_with_a_fresh_id_after_a_400(monkeypatch):
    """12/14: createReply 400'd on a stored Graph id for 4 days. The message
    is found again by internetMessageId and the reply retried."""
    import io
    import json as _j
    import urllib.error
    import blueprints.delivery as B
    calls = []

    def call(method, url, data=None):
        calls.append((method, url))
        if method == "POST" and "/old-id/createReply" in url:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(
                b'{"error":{"code":"ErrorInvalidIdMalformed","message":"Id is malformed."}}'))
        if method == "GET":
            return _j.dumps({"value": [{"id": "new-id", "isDraft": False}]})
        return _j.dumps({"id": "draft-1"})
    monkeypatch.setattr(B, "_graph_call", lambda sender: (call, "https://g/users/jd/messages"))
    assert B._create_reply("jd@hhbagels.com", "old-id", "<m@x>") == "draft-1"
    assert any("/new-id/createReply" in u for _, u in calls)


def test_create_reply_400_without_a_match_says_why(monkeypatch):
    import io
    import urllib.error
    import pytest
    import blueprints.delivery as B

    def call(method, url, data=None):
        if method == "GET":
            return '{"value": []}'
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(
            b'{"error":{"code":"ErrorInvalidIdMalformed","message":"Id is malformed."}}'))
    monkeypatch.setattr(B, "_graph_call", lambda sender: (call, "https://g/users/jd/messages"))
    with pytest.raises(RuntimeError, match="ErrorInvalidIdMalformed"):
        B._create_reply("jd@hhbagels.com", "old-id", "<m@x>")


def test_a_lineage_reply_with_no_words_holds_what_was_asked():
    """12/11 Belinda answered JD's 2897175G appointment question with only a
    screenshot; on 12/14 the server was about to ask again."""
    from datetime import datetime, timezone
    from integrations.po_delivery import quiet_pos, no_words, UNREAD_REPLY_PREFIX
    ask = {"from": "jd@hhbagels.com", "sent": "2026-12-11T16:41:00+00:00",
           "text": "Checking in on PO 2897175G. Can you send the appointment?"}
    sent = datetime(2026, 12, 11, 16, 51, tzinfo=timezone.utc)
    now = datetime(2026, 12, 14, 21, 0, tzinfo=timezone.utc)
    pic = {"from": "bmorris@onelineage.com", "sent": sent.isoformat(),
           "text": "Belinda Morris\nLogistics Specialist, Senior\n46500 Humboldt Dr.\n,\nNovi\n"
                   "m: +1 (248) 6574856\nonelineage.com | Nasdaq: LINE"}
    assert no_words(pic)
    q = quiet_pos([ask, pic], ["2897175G", "2842504C"], now)
    assert set(q) == {"2897175G"} and q["2897175G"].startswith(UNREAD_REPLY_PREFIX)
    # a short reply that names a PO has words: the old rules apply
    assert not no_words(dict(pic, text="1266050 ok\nBelinda Morris"))
    assert not no_words(dict(pic, text="No\nBelinda Morris"))     # a typed answer
    # past two business days the hold ends
    assert "2897175G" not in quiet_pos([ask, pic], ["2897175G"],
                                       datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc))


def test_a_lineage_invoice_confirms_the_po_delivered(monkeypatch):
    """JD 12/14: a Lineage freight invoice means the PO was delivered."""
    import blueprints.delivery as B
    rec_sched, _, _ = D.apply_event(None, _requested(), NOW)
    rec_sched, _, err = D.apply_event(rec_sched, SCHEDULED_1015, NOW)
    assert not err
    store = {"tracking": {"393072B2": rec_sched}}
    monkeypatch.setattr(it, "load_po_delivery", lambda: store["tracking"])
    monkeypatch.setattr(it, "save_po_delivery", lambda d: store.update(tracking=d))
    monkeypatch.setattr(B, "_ledger_by_po", lambda: {"393072B2": {"status": "in_transit"}})
    monkeypatch.setattr(B, "_now", lambda: NOW + timedelta(days=10))
    monkeypatch.setattr(B, "_apply_to_inventory", lambda k, r: {})
    invs = [{"invoice_number": "7012345678", "invoice_date": "2026-10-23",
             "po_numbers": ["393072B2"]}]
    out = B.apply_invoice_deliveries(invs)
    assert [c["po_number"] for c in out["confirmed"]] == ["393072B2"]
    rec = store["tracking"]["393072B2"]
    assert rec["status"] == "delivered" and rec["delivered_at"].startswith("2026-10-19")
    assert rec["delivery_final"] and "invoice" in rec["delivery_confirmed_by"]
    # idempotent
    assert B.apply_invoice_deliveries(invs)["confirmed"] == []


def test_an_invoice_never_releases_ahead_of_the_appointment(monkeypatch):
    import blueprints.delivery as B
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    rec, _, err = D.apply_event(rec, SCHEDULED_1015, NOW)
    assert not err
    store = {"tracking": {"393072B2": rec}}
    monkeypatch.setattr(it, "load_po_delivery", lambda: store["tracking"])
    monkeypatch.setattr(it, "save_po_delivery", lambda d: store.update(tracking=d))
    monkeypatch.setattr(it, "load_po_delivery_threads", lambda: {})
    monkeypatch.setattr(B, "_ledger_by_po", lambda: {"393072B2": {"status": "arrived"}})
    monkeypatch.setattr(B, "_apply_to_inventory", lambda k, r: {})
    invs = [{"invoice_number": "7", "invoice_date": NOW.date().isoformat(),
             "po_numbers": ["393072B2"]}]
    monkeypatch.setattr(B, "_now", lambda: NOW)          # appointment 10/19 still ahead
    out = B.apply_invoice_deliveries(invs)
    assert out["confirmed"] == [] and "ahead" in out["skipped"][0]["reason"]
    monkeypatch.setattr(B, "_now", lambda: NOW + timedelta(days=10))
    out = B.apply_invoice_deliveries(invs)              # ledger already arrived: still confirmed
    assert [c["po_number"] for c in out["confirmed"]] == ["393072B2"]


def test_only_lineages_billing_sender_counts_as_an_invoice():
    assert D.is_lineage_invoice("noreply@tms.blujaysolutions.net")
    assert not D.is_lineage_invoice("alerts@othercarrier.blujaysolutions.net")


def test_an_invoice_keeps_the_arrival_date_of_an_arrived_po(monkeypatch):
    import blueprints.delivery as B
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    store = {"tracking": {"393072B2": rec}}
    monkeypatch.setattr(it, "load_po_delivery", lambda: store["tracking"])
    monkeypatch.setattr(it, "save_po_delivery", lambda d: store.update(tracking=d))
    monkeypatch.setattr(it, "load_po_delivery_threads", lambda: {})
    monkeypatch.setattr(B, "_ledger_by_po", lambda: {"393072B2": {
        "status": "arrived", "arrival_date": "2026-10-20T00:00:00"}})
    monkeypatch.setattr(B, "_apply_to_inventory", lambda k, r: {})
    monkeypatch.setattr(B, "_now", lambda: NOW + timedelta(days=10))
    out = B.apply_invoice_deliveries([{"invoice_number": "7", "invoice_date": "2026-10-30",
                                        "po_numbers": ["393072B2"]}])
    assert [c["delivered_at"] for c in out["confirmed"]] == ["2026-10-20"]
    assert store["tracking"]["393072B2"]["delivered_at"].startswith("2026-10-20")


def test_create_reply_falls_back_to_another_message_in_the_thread(monkeypatch):
    """12/14: ErrorInvalidReferenceItem on the thread's newest message (not
    one Outlook can reply to); the next real message in the thread is used."""
    import io
    import json as _j
    import urllib.error
    import blueprints.delivery as B
    tried = []

    def call(method, url, data=None):
        if method == "GET" and "internetMessageId" in url:
            return '{"value": []}'
        if method == "GET":
            return _j.dumps({"value": [
                {"id": "bad", "receivedDateTime": "2026-12-11T18:38:00Z"},
                {"id": "receipt", "subject": "Read: Quote", "receivedDateTime": "2026-12-12T00:00:00Z"},
                {"id": "good", "receivedDateTime": "2026-12-11T18:18:00Z"}]})
        tried.append(url)
        if "/bad/" in url:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(
                b'{"error":{"code":"ErrorInvalidReferenceItem","message":"no"}}'))
        return _j.dumps({"id": "draft-9"})
    monkeypatch.setattr(B, "_graph_call", lambda sender: (call, "https://g/users/jd/messages"))
    assert B._create_reply("jd@hhbagels.com", "bad", "<m@x>", "conv1") == "draft-9"
    assert any("/good/createReply" in u for u in tried)
    assert not any("/receipt/" in u for u in tried)


def test_a_signature_with_zero_width_spaces_still_reads_as_no_words():
    from integrations.po_delivery import no_words
    sig = ("Belinda Morris  ​​​​\nLogistics Specialist, Senior\n"
           "46500 Humboldt Dr.\n,\nNovi\n,\nMI\n48377   ,       United States\n"
           "m: +1 (248) 6574856\nonelineage.com   | Nasdaq: LINE\n"
           "The information contained in this message is confidential.")
    assert no_words({"text": sig})
    assert not no_words({"text": "No\nBelinda Morris​"})
