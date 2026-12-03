"""JD 12/3: no follow-up that repeats what Lineage already said.

Replays the "Quote and Schedule - 13 Orders" thread. On 12/1 Belinda wrote
that four loads won't process until Mon 12/07, to ship 12/11 (one of them
typed "0 14511795050"), and that the 12/04 loads' appointments wouldn't be
known until Thursday morning. The server still asked about 1266050 /
2897175G on 12/2 ("You sent an email asking about these yesterday") and
about 014511795050 on 12/3 ("sent this information twice already")."""
from datetime import datetime, timezone

from integrations import po_delivery as D

UTC = timezone.utc
BEL = "bmorris@onelineage.com"
POS = ["014511791574", "014511795050", "054511790047", "1266050", "2897175G",
       "2842504C", "1248798"]

REQ = {"from": "jd@hhbagels.com", "sent": "2026-11-27T16:14:52Z",
       "text": "Hi team,\nWe are looking to have these POs picked up ...\n"
               + "\n".join(f"PO #: {p}" for p in POS)}
ASK_1201 = {"from": "jd@hhbagels.com", "sent": "2026-12-01T14:51:40Z",
            "text": "Hi team,\n" + "\n".join(
                f"- PO {p} (X): could you send the pickup date and the delivery "
                "appointment (date and time)?" for p in
                ("014511791574", "014511795050", "054511790047", "1248798"))}
BEL_1201 = {"from": BEL, "sent": "2026-12-01T15:00:33Z",
            "text": "These orders were just processed yesterday to ship this week 12/04, "
                    "dispatch work on the appts we won't know anything until Thursday "
                    "morning. Also, there were 4 loads out of 13 that was requested to "
                    "ship 12/11.\nWe will not process until next Monday 12/07, to ship "
                    "12/11\n1266050-\n2897175G\n2842504C\n0 14511795050\n"
                    "Belinda Morris\nLogistics Specialist, Senior\n46500 Humboldt Dr."}
JD_THANKS = {"from": "jd@hhbagels.com", "sent": "2026-12-01T15:02:22Z",
             "text": "Thanks for the update here."}
ASK_1202 = {"from": "jd@hhbagels.com", "sent": "2026-12-02T20:51:24Z",
            "text": "Hi team,\n- PO 1266050 (X): could you send the pickup date?\n"
                    "- PO 2897175G (X): could you send the pickup date?"}
BEL_1202 = {"from": BEL, "sent": "2026-12-02T23:23:59Z",
            "text": "You sent an email asking about these yesterday, there was an email "
                    "sent to ship these 12/11. These will not be dispatched until next "
                    "week\n *\nPO 1266050 (Chefs Warehouse, Hanover, MD): could you send "
                    "the pickup date\n *\nPO 2897175G (US Foods, Zebulon, NC): could you "
                    "send the pickup date\nBelinda Morris"}
BEL_1203 = {"from": BEL, "sent": "2026-12-03T14:59:35Z",
            "text": "- PO 014511791574 pickup 1400PM/3rd, still working on delivery appt\n"
                    "- PO 014511795050 ship 12/11 sent this information twice already\n"
                    "- PO 054511790047 Pickup 1400PM/3rd delivery 0900AM/10th\n"
                    "- PO 1248798 pickup 1400PM/3rd, still working on delivery appt"}


def _rec(po):
    return {"po_number": po, "status": "requested", "requested_at": REQ["sent"]}


def _held(po, msgs, now):
    return D.told_to_wait(_rec(po), "schedule", msgs, POS, now)


def test_po_typed_with_a_stray_space_is_still_that_po():
    assert D.names_po("0 14511795050", "014511795050")
    assert D.names_po("1266050-", "1266050")
    assert not D.names_po("1266051", "1266050")


def test_12_2_ask_would_have_waited_for_the_ship_date_she_gave():
    msgs = [REQ, ASK_1201, BEL_1201, JD_THANKS]
    now = datetime(2026, 12, 2, 20, 51, tzinfo=UTC)
    for po in ("1266050", "2897175G", "2842504C", "014511795050"):
        why = _held(po, msgs, now)
        assert why and "until Thu 12/10" in why, (po, why)
    # ...and still on Monday 12/7 (processing day), until the day before shipping
    assert _held("1266050", msgs, datetime(2026, 12, 7, 20, 0, tzinfo=UTC))
    assert _held("1266050", msgs, datetime(2026, 12, 10, 18, 0, tzinfo=UTC)) is None


def test_the_12_4_loads_wait_for_thursday_morning_not_the_12_11_date():
    msgs = [REQ, ASK_1201, BEL_1201, JD_THANKS]
    why = _held("054511790047", msgs, datetime(2026, 12, 3, 14, 51, tzinfo=UTC))
    assert why and "until Thu 12/03" in why
    # Thursday afternoon: the general line no longer holds it (the 2-day answer
    # hold from 12/1 10 AM has run out too) -- the 3:22 PM run may ask
    assert _held("054511790047", msgs, datetime(2026, 12, 3, 20, 22, tzinfo=UTC)) is None


def test_you_already_asked_stops_every_ask_on_those_pos():
    msgs = [REQ, ASK_1201, BEL_1201, JD_THANKS, ASK_1202, BEL_1202]
    now = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
    why = D.told_to_wait(_rec("1266050"), "confirm_delivery", msgs, POS, now)
    assert why and "already answered" in why


def test_twice_already_on_one_line_holds_only_that_po():
    msgs = [REQ, ASK_1201, BEL_1201, JD_THANKS, ASK_1202, BEL_1202, BEL_1203]
    now = datetime(2026, 12, 3, 20, 22, tzinfo=UTC)
    assert "already answered" in _held("014511795050", msgs, now)
    # the others got real answers: wait 2 business days, no complaint hold
    for po in ("014511791574", "1248798"):
        why = _held(po, msgs, now)
        assert why and "answered about it" in why, (po, why)
    assert D.told_to_wait(_rec("1248798"), "confirm_delivery", msgs, POS, now) is None


def test_follow_up_reads_like_a_person_wrote_it():
    items = [{"po_number": "1266050", "distributor": "Chefs Warehouse",
              "warehouse": "Hanover, MD", "ask": "schedule"},
             {"po_number": "014511791574", "distributor": "Cheney Brothers",
              "warehouse": "Riviera Beach, FL", "ask": "schedule",
              "pickup_at": "2026-12-03T14:00:00-05:00"}]
    body = D.followup_body(items, greeting="Belinda", ask_for_po=False)
    assert body.startswith("Hi Belinda,")
    assert body.count("could you send") == 0 and body.count("already delivered") == 1
    assert "- PO 014511791574 (Cheney Brothers, Riviera Beach, FL) - pickup 12/3, " \
           "just need the appointment" in body
    assert D.PO_REPLY_ASK not in body
    assert D.greeting_for([REQ, BEL_1201, JD_THANKS]) == "Belinda"
    assert D.greeting_for([REQ]) == "team"


def test_reply_naming_only_other_pos_does_not_hold_this_one():
    ask = {"from": "jd@hhbagels.com", "sent": "2026-12-01T14:00:00Z",
           "text": "Hi team,\n- PO A1 (X): pickup date?\n- PO B2 (X): pickup date?\n"
                   "- PO C3 (X): pickup date?"}
    reply = {"from": BEL, "sent": "2026-12-02T14:00:00Z", "text": "A1 picks up on the 5th."}
    pos = ["A1", "B2", "C3"]
    now = datetime(2026, 12, 3, 14, 0, tzinfo=UTC)
    rec = lambda po: {"po_number": po, "status": "requested", "requested_at": "2026-11-30T12:00:00Z"}
    assert D.told_to_wait(rec("A1"), "schedule", [ask, reply], pos, now)
    for po in ("B2", "C3"):
        assert D.told_to_wait(rec(po), "schedule", [ask, reply], pos, now) is None


def test_status_notes_are_not_complaints():
    for line in ("Already sent the appointment request to the consignee, will update once confirmed",
                 "I sent it to dispatch again",
                 "As I mentioned, dispatch is working on it"):
        assert not D._COMPLAINT.search(line), line
    for line in ("sent this information twice already", "I already sent you the dates",
                 "You sent an email asking about these yesterday"):
        assert D._COMPLAINT.search(line), line
    msg = {"from": BEL, "sent": "2026-12-03T14:00:00Z",
           "text": "Already sent the appointment request to the consignee, will update"}
    now = datetime(2026, 12, 3, 20, 0, tzinfo=UTC)
    assert D.told_to_wait(_rec("1248798"), "confirm_delivery", [REQ, msg], POS, now) is None


def test_a_newer_date_replaces_an_older_hold():
    first = {"from": BEL, "sent": "2026-12-01T15:00:00Z",
             "text": "PO 1266050 will not ship until 12/11"}
    newer = {"from": BEL, "sent": "2026-12-04T15:00:00Z", "text": "PO 1266050 now ships 12/8"}
    assert _held("1266050", [REQ, first], datetime(2026, 12, 4, 14, 0, tzinfo=UTC))
    # 12/9: past the 12/7 noon hold and 2 business days after her reply
    assert _held("1266050", [REQ, first, newer], datetime(2026, 12, 9, 20, 0, tzinfo=UTC)) is None


def test_a_newer_reply_without_a_readable_date_also_replaces_an_older_hold():
    first = {"from": BEL, "sent": "2026-12-01T15:00:00Z",
             "text": "PO 1266050 will not ship until 12/11"}
    for text in ("PO 1266050 picked up this morning", "PO 1266050 now ships the 8th"):
        newer = {"from": BEL, "sent": "2026-12-04T15:00:00Z", "text": text}
        assert _held("1266050", [REQ, first], datetime(2026, 12, 4, 14, 0, tzinfo=UTC))
        assert _held("1266050", [REQ, first, newer], datetime(2026, 12, 9, 20, 0, tzinfo=UTC)) is None, text
