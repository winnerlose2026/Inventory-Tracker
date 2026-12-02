"""2026-12 review fixes: what a Lineage quote may prove.

* an "on site" line about the PICKUP at Woodside is not an arrival;
* a posted "delivered" needs a plain, contiguous confirmation line (no
  "..." stitching, no negation);
* the delivery token can't set the fields only the server decides;
* schedule / pickup dates must be dates the quote states;
* a split-truck PO (1202942 / 1202942A) is held until every truck is in.
"""
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "tests")

import pytest

from integrations import po_delivery as D
from test_po_delivery import (KEY, NOW, ROJEAN, SCHEDULED_1015, _inv, _requested,
                              _routes, _synced)

H_FULL = {"X-Inventory-Token": "tok"}
H_DELIVERY = {"X-Inventory-Token": "dtok"}


# --- 1. on-site pickup lines -------------------------------------------------

@pytest.mark.parametrize("text", [
    "Per dispatch, the driver is on site for pickup.",
    "The driver is on site at Woodside to load.",
    "Truck is checked in at the bakery for pickup",
    "Driver is at the dock now for pick up 1100AM/16th",
])
def test_on_site_for_pickup_is_not_an_arrival(text):
    assert D.confirmation_lines(text) == []


def test_on_site_at_the_receiving_dock_still_counts():
    got = D.confirmation_lines('Per dispatch, "the driver is on site for waiting to unload."')
    assert [k for _l, k in got] == ["on_site"]


# --- 2. posted "delivered" quotes ------------------------------------------

NOT_YET = "This has not delivered yet. Appointment is set for 10/21 at 0800AM."


def _post_delivered(monkeypatch, text, quote, headers, delivered_at="2026-10-15T07:52:00-05:00"):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    synced = _synced(messages={"<x@lineage>": {
        "from": ROJEAN, "sent": "2026-10-15T16:31:23Z", "conversation_id": "conv1",
        "text": text}})
    c, store = _routes(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {"393072B2": rec},
                       synced=synced)
    ev = {"po_number": "393072B2", "event": "delivered", "delivered_at": delivered_at,
          "evidence": {"message_id": "<x@lineage>", "sender": ROJEAN,
                       "sent": "2026-10-15T16:31:23Z", "quote": quote}}
    out = c.post("/api/pos/delivery/events", json={"events": [ev]}, headers=headers).get_json()
    return out["results"][0], store


def test_quote_in_text_alone_accepts_the_stitched_negation():
    # the helper only proves the words exist -- why the route needs more
    assert D.quote_in_text("has not delivered yet. Appointment is set for 10/21", NOT_YET)


@pytest.mark.parametrize("headers", [H_FULL, H_DELIVERY])
@pytest.mark.parametrize("text,quote", [
    (NOT_YET, "has not delivered yet. Appointment is set for 10/21"),
    ("This has not delivered yet as of 10/15 0752AM -- rescheduled.",
     "delivered yet as of 10/15 0752AM"),
    ("It was delivered 10/15 at the old dock, but the receiver hasn't signed.",
     "delivered 10/15"),
    ("Delivered 0752AM/15th per the carrier.\nSomeone said ... ok",
     "Delivered 0752AM/15th ... ok"),
])
def test_a_hedged_or_stitched_quote_cannot_release_a_po(monkeypatch, headers, text, quote):
    res, store = _post_delivered(monkeypatch, text, quote, headers,
                                 delivered_at="2026-10-15T07:52:00-05:00")
    assert not res["applied"], res
    assert store["tracking"]["393072B2"]["status"] == "requested"


@pytest.mark.parametrize("headers", [H_FULL, H_DELIVERY])
def test_a_plain_confirmation_line_still_releases(monkeypatch, headers):
    res, store = _post_delivered(monkeypatch, "Yes, this shows delivered 0752AM/15th.",
                                 "this shows delivered 0752AM/15th", headers)
    assert res["applied"], res
    assert store["inv"][KEY]["on_order"] == []


def test_a_piece_that_drops_the_lines_date_is_refused(monkeypatch):
    res, _ = _post_delivered(monkeypatch, "Yes, this shows delivered 10/07.",
                             "this shows delivered", H_FULL,
                             delivered_at="2026-10-15T07:52:00-05:00")
    assert not res["applied"], res


# --- 3. the delivery token can't set server-only fields ---------------------

def test_delivery_token_cannot_claim_a_known_time_or_an_estimate(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    synced = _synced(messages={"<x@lineage>": {
        "from": ROJEAN, "sent": "2026-10-15T16:31:23Z", "conversation_id": "conv1",
        "text": "This shows delivered 10/15."}})
    c, store = _routes(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {"393072B2": rec},
                       synced=synced)
    ev = {"po_number": "393072B2", "event": "delivered",
          "delivered_at": "2026-10-15T07:52:00-05:00", "time_known": True,
          "source": "server", "date_estimated": False,
          "evidence": {"message_id": "<x@lineage>", "sender": ROJEAN,
                       "sent": "2026-10-15T16:31:23Z", "quote": "This shows delivered 10/15"}}
    out = c.post("/api/pos/delivery/events", json={"events": [ev]},
                 headers=H_DELIVERY).get_json()
    assert out["results"][0]["applied"], out
    rec = store["tracking"]["393072B2"]
    assert rec["delivered_time_known"] is False      # the quote states no time
    assert rec["events"][-1].get("source") != "server"


def test_full_token_keeps_time_known(monkeypatch):
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    synced = _synced(messages={"<x@lineage>": {
        "from": ROJEAN, "sent": "2026-10-15T16:31:23Z", "conversation_id": "conv1",
        "text": "This shows delivered 10/15."}})
    c, store = _routes(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {"393072B2": rec},
                       synced=synced)
    ev = {"po_number": "393072B2", "event": "delivered",
          "delivered_at": "2026-10-15T07:52:00-05:00", "time_known": True,
          "evidence": {"message_id": "<x@lineage>", "quote": "This shows delivered 10/15"}}
    out = c.post("/api/pos/delivery/events", json={"events": [ev]}, headers=H_FULL).get_json()
    assert out["results"][0]["applied"], out
    assert store["tracking"]["393072B2"]["delivered_time_known"] is True


# --- 4. schedule / pickup dates must match the quote ------------------------

def test_a_schedule_must_carry_the_date_its_quote_gives():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    bad = dict(SCHEDULED_1015, delivery_appt="2026-10-22T08:00:00-05:00")
    _, ch, err = D.apply_event(rec, bad, NOW)
    assert ch is None and "quote says 10/19" in err
    _, ch, err = D.apply_event(rec, dict(bad, event="rescheduled"), NOW)
    assert ch is None and "quote says 10/19" in err
    _, ch, err = D.apply_event(rec, SCHEDULED_1015, NOW)
    assert ch and not err


def test_a_pickup_must_carry_the_date_its_quote_gives():
    rec, _, _ = D.apply_event(None, _requested(), NOW)
    ev = {"po_number": "393072B2", "event": "pickup_scheduled",
          "pickup_at": "2026-10-17T11:00:00-04:00",
          "evidence": {"message_id": "<p>", "sender": ROJEAN, "sent": "2026-10-15T14:00:00Z",
                       "quote": "PO#393072B2-Pickup 1100AM/16th and delivery 1000AM/18th"}}
    _, ch, err = D.apply_event(rec, ev, NOW)
    assert ch is None and "quote says day 16, day 18" in err
    _, ch, err = D.apply_event(rec, dict(ev, pickup_at="2026-10-16T11:00:00-04:00"), NOW)
    assert ch and not err


def test_picked_up_before_the_po_was_sent_is_refused():
    rec, _, _ = D.apply_event(None, _requested(sent="2026-10-12T19:16:29Z"), NOW)
    ev = {"po_number": "393072B2", "event": "picked_up",
          "pickup_at": "2026-10-09T15:56:00-04:00",
          "evidence": {"message_id": "<p>", "sender": ROJEAN, "sent": "2026-10-15T14:00:00Z",
                       "quote": "This was picked up 10/09"}}
    _, ch, err = D.apply_event(rec, ev, NOW)
    assert ch is None and "before the PO was even sent" in err
    # one day of slack, like delivered
    ok = dict(ev, pickup_at="2026-10-12T09:00:00-04:00",
              evidence=dict(ev["evidence"], quote="This was picked up 10/12"))
    _, ch, err = D.apply_event(rec, ok, NOW)
    assert ch and not err


# --- 12. split trucks ----------------------------------------------------------

def test_names_po_reads_a_split_truck_token():
    assert D.names_po("1202942A-delivered", "1202942")
    assert D.names_po("PO 1202942 shows delivered", "1202942")
    assert not D.names_po("1202942AB-delivered", "1202942")
    assert not D.names_po("393072B2X", "393072B2")           # letters only for all-digit POs
    assert D.split_trucks("1202942A-delivered, 1202942B on the way", "1202942") == {
        "1202942A", "1202942B"}
    assert D.split_trucks("393072B2", "393072B") == set()


CW = "1202942"
CW_LEDGER = {CW: {"po_number": CW, "status": "in_transit", "distributor": "Chefs Warehouse",
                  "warehouse": "Hanover, MD", "total_cs": 224.0}}


def _cw_rec():
    rec, _, _ = D.apply_event(None, _requested(po=CW, sent="2026-10-12T19:16:29Z"), NOW)
    return rec


def _cw_cache(msgs):
    out = {"synced_at": NOW.isoformat(), "errors": [], "messages": {}, "threads": {
        "conv9": {"conversation_id": "conv9", "subject": "Quote and Schedule - 1 Order",
                  "reply_to_graph_id": "r9", "po_numbers": [CW]}}}
    for i, (text, sent) in enumerate(msgs):
        out["messages"][f"<m{i}>"] = {"from": ROJEAN, "sent": sent,
                                      "conversation_id": "conv9", "text": text}
    return out


def test_one_truck_of_a_split_po_does_not_release_it():
    import blueprints.delivery as B
    cache = _cw_cache([
        ("1202942 will go on two trucks: 1202942A and 1202942B.", "2026-10-14T12:00:00Z"),
        ("This shows delivered 10/15", "2026-10-15T16:00:00Z"),     # bare: one truck
        ("1202942A-delivered 0800AM/15th", "2026-10-15T16:10:00Z"),
    ])
    assert B._split_unconfirmed(CW, cache) == {"1202942B"}
    assert B._server_confirmations({CW: _cw_rec()}, CW_LEDGER, cache, NOW) == []


def test_split_po_releases_when_every_truck_is_in_dated_by_the_last():
    import blueprints.delivery as B
    cache = _cw_cache([
        ("1202942 will go on two trucks: 1202942A and 1202942B.", "2026-10-14T12:00:00Z"),
        ("1202942A-delivered 0800AM/14th", "2026-10-14T16:10:00Z"),
        ("1202942B-delivered 0930AM/15th", "2026-10-15T16:10:00Z"),
    ])
    assert B._split_unconfirmed(CW, cache) == set()
    [ev] = B._server_confirmations({CW: _cw_rec()}, CW_LEDGER, cache, NOW)
    assert ev["delivered_at"].startswith("2026-10-15T09:30"), ev
    assert "1202942B" in ev["evidence"]["quote"]


def test_a_posted_delivery_for_a_split_po_waits_for_every_truck(monkeypatch):
    cache = _cw_cache([
        ("1202942 will go on two trucks: 1202942A and 1202942B.", "2026-10-14T12:00:00Z"),
        ("1202942A-delivered 0800AM/15th", "2026-10-15T16:10:00Z"),
    ])
    c, store = _routes(monkeypatch, _inv(eta="2026-10-28T00:00:00"), {CW: _cw_rec()},
                       synced=cache, extra_ledger=CW_LEDGER)
    ev = {"po_number": CW, "event": "delivered", "delivered_at": "2026-10-15T08:00:00-04:00",
          "evidence": {"message_id": "<m1>", "quote": "1202942A-delivered 0800AM/15th"}}
    out = c.post("/api/pos/delivery/events", json={"events": [ev]}, headers=H_FULL).get_json()
    res = out["results"][0]
    assert not res["applied"] and "1202942B" in res["reason"], res
